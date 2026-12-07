#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors
"""
Data Extraction Agent

AI-powered component that extracts structured data from markdown-formatted research papers.
Uses swappable AI generators (Mistral, Gemini, etc.) via dependency injection.

The agent focuses on extracting relevant information for a specific research topic
(e.g., biological traits, distribution, etc.) from the provided text.

Loads topic-specific extraction prompts from:
1. Session cache (for custom topics)
2. Extraction prompts directory (for predefined topics)
3. Default template (fallback)
"""

import os
import json
from pathlib import Path
from typing import Dict, Any, List, Optional
from haystack import component
from haystack.dataclasses import ChatMessage

# Import registries and utilities
from core.registries.topic_registry import StandardTopicRegistry
from core.registries.context_registry import ContextPromptRegistry
from core.services.species_context_service import get_wrong_species
from functionalities.extraction.utils.prompt_loader import load_prompt_with_fallback, format_synonym_note
from functionalities.extraction.utils.paragraph_resolver import ParagraphResolver
from functionalities.extraction.utils.tool_args import coerce_tool_args, text_tool_calls


# Mapping from research topics to prompt filenames - loaded from centralized registry
TOPIC_PROMPT_MAPPING = StandardTopicRegistry.get_prompt_file_mapping()

# Mapping from context keys to prompt filenames
CONTEXT_PROMPT_MAPPING = ContextPromptRegistry.get_prompt_file_mapping()

# Sent after the tool results in a feedback round (#118): the model sees what each
# find_passage call returned and may search again.
_SEARCH_AGAIN = (
    "Above are the passages find_passage returned for your calls. For each call whose "
    "passage does not contain the fact you meant, call find_passage again with the same "
    "field_name and other distinctive words from the sentence that states it. Also call it "
    "for facts on this topic you have not asked for yet. If every passage is right and "
    "nothing is missing, make no calls and reply DONE."
)

# Observability guard for find_passage tool calls per source-topic. All calls are
# always processed; exceeding this only logs a warning so a runaway model is visible.
_MAX_TOOL_CALLS_WARN = 200


def _classify_api_error(exc: Exception) -> tuple:
    """
    Classify an API exception into a user-facing error type and message.
    Matches on the string representation to handle Haystack's wrapped exceptions.
    Returns (error_type, user_message).
    """
    msg = str(exc).lower()
    if "429" in msg or "rate" in msg or "too many" in msg:
        return ("rate_limit", "Mistral API rate limit reached — try again in a few minutes.")
    if "503" in msg or "unavailable" in msg or ("service" in msg and "error" in msg):
        return ("service_unavailable", "Mistral AI is temporarily unavailable. Please try again shortly.")
    if "401" in msg or "unauthorized" in msg or "api key" in msg or "apikey" in msg:
        return ("auth_error", "Mistral API key rejected — check your secrets.toml.")
    if "context" in msg or "too long" in msg or ("token" in msg and ("limit" in msg or "exceed" in msg)):
        return ("token_limit", "Document too long for Mistral — the PDF may need to be split.")
    return ("unknown", f"Extraction error: {exc}")


@component
class DataExtractionAgent:
    """
    Haystack component that uses AI to extract structured data from markdown text.

    The AI generator is injected at initialization, allowing easy swapping between
    Mistral, Gemini, OpenAI, or other providers following the Haystack pattern.
    """

    def __init__(
        self,
        generator: Any,
        prompts_directory: Optional[str] = None,
        coverage_check: bool = True,
        bm25_alpha: float | None = None,
        feedback_rounds: int = 0,
        index_tables: bool = False,
    ):
        """
        Initialize the data extraction agent.

        Args:
            generator: Any Haystack ChatGenerator (MistralChatGenerator,
                      GoogleAIGeminiChatGenerator, OpenAIChatGenerator, etc.)
            prompts_directory: Optional path to directory containing prompt files.
                              If None, uses default location: components/SEP_components/extraction prompts/
            coverage_check: If True, run a second LLM pass after initial extraction to
                            catch facts the first pass missed. Improves recall at the cost
                            of one additional LLM call per source-topic pair.
            bm25_alpha: Override BM25 weight in hybrid scoring. None → default (0.85).
                        Pass 0.50 for context extraction where fields are terse metadata
                        with zero BM25 token overlap.
            feedback_rounds: After the first reply, show the model what each
                        find_passage call returned and let it search again, at most this
                        many times (#118). 0 = off: the model never sees the results.
            index_tables: Make each table row a searchable passage (#119).
        """
        self.generator = generator
        self.coverage_check = coverage_check
        self._bm25_alpha = bm25_alpha
        self.feedback_rounds = feedback_rounds
        self.index_tables = index_tables
        # Optional callback(label) — set externally before pipeline.run().
        self.progress_callback = None

        # Set prompts directory for topic-specific prompts
        if prompts_directory is None:
            # Default to extraction/prompts/topics/ (relative to extraction/ module root)
            self.prompts_directory = os.path.join(
                os.path.dirname(__file__),
                '..',
                'prompts',
                'topics'
            )
        else:
            self.prompts_directory = prompts_directory

        # Context prompts directory (default to extraction/prompts/contexts/)
        self.context_prompts_directory = os.path.join(
            os.path.dirname(__file__),
            '..',
            'prompts',
            'contexts'
        )

        # Cache for loaded prompts (shared between topic and context prompts)
        self._prompt_cache = {}

    @component.output_types(
        extracted_data=Dict[str, Any],
        extraction_status=str,
        error_message=Optional[str],
        error_type=Optional[str],
        fields_extracted=int
    )
    def run(
        self,
        markdown_text: str,
        species_name: str,
        research_topic: str,
        search_terms: List[str],
        universal_id: str = "",
        session_id: Optional[str] = None,
        synonym_list: Optional[List[str]] = None
    ) -> Dict[str, Any]:
        """
        Extract structured data from markdown text using AI.

        Args:
            markdown_text: Markdown-formatted text from PDF
            species_name: Name of the species being researched
            research_topic: Research topic (e.g., "biological characteristics")
            search_terms: List of search terms used to find this source
            universal_id: Universal species ID for species context cache lookup
            session_id: Explicit session ID for species context cache path (pass from
                        pipeline caller to avoid Streamlit thread-context loss)
            synonym_list: All valid name variants for this species (from species_resolver)

        Returns:
            Dict containing:
                - extracted_data: Dict with format {field_name: {value, reasoning}}
                - extraction_status: "success" or "failed"
                - error_message: Error description if failed, None otherwise
                - fields_extracted: Number of fields successfully extracted
        """
        if self.progress_callback:
            self.progress_callback("Extracting data")
        try:
            # Build paragraph index for this document (used by find_passage tool)
            resolver = ParagraphResolver(markdown_text, bm25_alpha=self._bm25_alpha,
                                         index_tables=self.index_tables)
            # Paper summary fields need the model's own short value (#96).
            is_context = ContextPromptRegistry.is_context_key(research_topic)
            find_passage_tool = resolver.make_haystack_tool(require_value=is_context)

            # Build the extraction prompt
            prompt = self._build_prompt(
                markdown_text=markdown_text,
                species_name=species_name,
                research_topic=research_topic,
                search_terms=search_terms,
                universal_id=universal_id,
                session_id=session_id,
                synonym_list=synonym_list
            )

            # First pass: call LLM — makes parallel find_passage tool calls, one per fact.
            messages = [ChatMessage.from_user(prompt)]
            result = self.generator.run(messages=messages, tools=[find_passage_tool])
            assistant_msg = result["replies"][0]

            # Calls written as reply text count too (#88): they used to be dropped.
            tool_calls = assistant_msg.tool_calls or text_tool_calls(assistant_msg.text)

            if not tool_calls:
                # LLM found nothing relevant in this document — valid empty result
                return {
                    "extracted_data": {},
                    "extraction_status": "success",
                    "error_message": None,
                    "fields_extracted": 0
                }

            results: list = []
            extracted_data = self._collect_tool_calls(tool_calls, find_passage_tool, results)
            if self.feedback_rounds and assistant_msg.tool_calls:
                self._search_again(messages, assistant_msg, results, find_passage_tool, extracted_data)

            # Coverage check pass: ask the LLM to review what it may have missed.
            # Uses a fresh ParagraphResolver so dedup state from the first pass doesn't
            # prevent the second pass from retrieving already-used paragraphs.
            if self.coverage_check and extracted_data:
                fresh_resolver = ParagraphResolver(markdown_text, bm25_alpha=self._bm25_alpha,
                                                   index_tables=self.index_tables)
                fresh_tool = fresh_resolver.make_haystack_tool()
                coverage_prompt = self._build_coverage_prompt(
                    markdown_text=markdown_text,
                    species_name=species_name,
                    research_topic=research_topic,
                    already_extracted=list(extracted_data.keys())
                )
                cov_result = self.generator.run(
                    messages=[ChatMessage.from_user(coverage_prompt)],
                    tools=[fresh_tool]
                )
                cov_reply = cov_result["replies"][0]
                cov_calls = cov_reply.tool_calls or text_tool_calls(cov_reply.text)
                if cov_calls:
                    new_fields = self._collect_tool_calls(cov_calls, fresh_tool)
                    added = 0
                    for field_name, field_data in new_fields.items():
                        # Skip fields whose passage duplicates a first-pass result
                        if field_name not in extracted_data and field_data.get("candidate_source_quote"):
                            extracted_data[field_name] = field_data
                            added += 1
                    if added:
                        print(f"[CoverageCheck] Added {added} new field(s) in second pass")

            fields_found = sum(1 for f in extracted_data.values() if f.get("candidate_source_quote"))
            return {
                "extracted_data": extracted_data,
                "extraction_status": "success",
                "error_message": None,
                "fields_extracted": fields_found
            }

        except Exception as e:
            error_type, user_message = _classify_api_error(e)
            return {
                "extracted_data": {},
                "extraction_status": "failed",
                "error_message": user_message,
                "error_type": error_type,
                "fields_extracted": 0
            }

    def _search_again(self, messages: list, reply: Any, results: list, tool: Any,
                      extracted_data: Dict[str, Any]) -> None:
        """Feedback rounds (#118): send each call's result back to the model and run the
        calls it makes next. A new call for a field replaces the old one only when it
        found a passage; new fields are added. Stops when the model makes no calls."""
        for _ in range(self.feedback_rounds):
            messages = (messages + [reply]
                        + [ChatMessage.from_tool(raw, origin=tc) for tc, raw in results]
                        + [ChatMessage.from_user(_SEARCH_AGAIN)])
            reply = self.generator.run(messages=messages, tools=[tool])["replies"][0]
            if not reply.tool_calls:
                return
            results = []
            for name, field in self._collect_tool_calls(reply.tool_calls, tool, results).items():
                if field.get("candidate_source_quote") or name not in extracted_data:
                    extracted_data[name] = field

    def _collect_tool_calls(
        self,
        tool_calls: list,
        find_passage_tool: Any,
        results: Optional[list] = None,
    ) -> Dict[str, Any]:
        """Execute a list of find_passage tool calls and return the extracted data dict.

        results, when given, gets (tool_call, raw tool result) for every call, so a
        feedback round can answer each call the model made (#118)."""
        extracted_data: Dict[str, Any] = {}
        # Process every tool call — never silently drop facts. The model's own
        # per-response output budget bounds how many it can emit; the ceiling below
        # is an observability guard that warns (does not truncate) on abnormal counts.
        if len(tool_calls) > _MAX_TOOL_CALLS_WARN:
            print(f"[DataExtraction] WARNING: {len(tool_calls)} tool calls "
                  f"(> {_MAX_TOOL_CALLS_WARN}) — processing all; unusually high, "
                  f"check for runaway extraction.")
        for tc in tool_calls:
            args = coerce_tool_args(tc)
            if args is None:
                if results is not None:
                    results.append((tc, json.dumps({"found": False, "error": "invalid arguments"})))
                continue
            field_name = (args.get("field_name") or f"field_{len(extracted_data)}").strip()
            # The model can send null (or a number) for these; one such tool call
            # must not fail the whole topic for this source (#37).
            reasoning = str(args.get("reasoning") or "").strip()
            llm_value = str(args.get("value") or "").strip()

            raw = find_passage_tool.invoke(**args)
            if results is not None:
                results.append((tc, raw))
            passage = json.loads(raw)

            if passage.get("found"):
                extracted_data[field_name] = {
                    "reasoning": reasoning,
                    "candidate_source_quote": passage["text"],
                    # Prefer the LLM's concise value (context extraction) over raw passage.
                    # Topic extraction prompts don't set 'value', so passage text is used.
                    "value": llm_value if llm_value else passage["text"],
                    "pdf_page_index": passage["page_index"],
                }
            else:
                # No matching paragraph — mark as unresolved so verification drops it
                extracted_data[field_name] = {
                    "reasoning": reasoning,
                    "candidate_source_quote": "",
                }
        return extracted_data

    def _build_coverage_prompt(
        self,
        markdown_text: str,
        species_name: str,
        research_topic: str,
        already_extracted: List[str],
    ) -> str:
        """Build the second-pass prompt that asks the LLM to find missed facts."""
        field_list = "\n".join(f"- {f}" for f in already_extracted)
        return f"""You are reviewing a research paper for additional facts about **{species_name}** on the topic **{research_topic}**.

The following fields were already extracted in a first pass:
{field_list}

Review the paper text below. Are there any additional facts about **{species_name}** related to **{research_topic}** that are NOT covered by the fields listed above?

Call find_passage ONLY for genuinely new, distinct facts that were missed. If all relevant facts have already been captured, do not make any tool calls.

---

**RESEARCH PAPER TEXT:**

{markdown_text}"""

    def _build_prompt(
        self,
        markdown_text: str,
        species_name: str,
        research_topic: str,
        search_terms: List[str],
        universal_id: str = "",
        session_id: Optional[str] = None,
        synonym_list: Optional[List[str]] = None
    ) -> str:
        """
        Build the extraction prompt for the AI.

        Loads topic-specific prompt from file if available, otherwise uses default.
        Injects species name, synonym list, and wrong-species examples into the template.

        Args:
            markdown_text: The text to extract from
            species_name: Species being researched
            research_topic: Topic to focus on
            search_terms: Search terms used to find this source
            universal_id: Universal species ID for species context cache lookup
            session_id: Explicit session ID for cache path
            synonym_list: All valid name variants for this species (from species_resolver)

        Returns:
            Complete prompt string
        """
        # Load topic-specific prompt. Standard topic prompts mark where the rules
        # shared by all topics go (one file instead of 8 copies, #88 P7); custom
        # and context prompts have no marker and are unchanged.
        prompt_template = self._load_prompt_for_topic(research_topic)
        if "[SHARED_RULES]" in prompt_template:
            prompt_template = prompt_template.replace("[SHARED_RULES]", self._shared_rules())

        # Inject species name and wrong-species examples into the template
        wrong_species = get_wrong_species(species_name, universal_id, session_id=session_id) if universal_id else {}
        prompt_template = prompt_template.replace("[SPECIES_NAME]", species_name)
        prompt_template = prompt_template.replace("[OTHER_SPECIES_1]", wrong_species.get("other_species_1", "[OTHER_SPECIES_1]"))
        prompt_template = prompt_template.replace("[OTHER_SPECIES_2]", wrong_species.get("other_species_2", "[OTHER_SPECIES_2]"))

        # Format search terms
        search_terms_str = ", ".join(f'"{term}"' for term in search_terms)

        # In the shared header (not per-topic prompt files) so every standard and
        # custom topic sees the synonyms.
        synonym_note = format_synonym_note(species_name, synonym_list)
        synonym_block = f"\n{synonym_note}\n" if synonym_note else ""

        # Build complete prompt — no JSON response block needed; the LLM responds
        # via find_passage tool calls rather than a freeform JSON reply.
        # Topic prompts: tool calls only (#88). Context prompts ask for a written
        # `value` per field; this line made the model drop it (#96).
        reply_rule = "" if ContextPromptRegistry.is_context_key(research_topic) else (
            "Reply only with find_passage tool calls, one per fact. "
            "Do not write the calls, JSON or passage text in your reply.\n")
        prompt = f"""You are extracting information about **{species_name}** for the research topic: **{research_topic}**.
{synonym_block}
**Search Terms Used to Find This Source:** {search_terms_str}

{reply_rule}
---

{prompt_template}

---

**RESEARCH PAPER TEXT:**

{markdown_text}"""

        return prompt

    def _shared_rules(self) -> str:
        """Rules every standard topic prompt includes (prompts/topics/shared_rules.md)."""
        if "_shared_rules" not in self._prompt_cache:
            path = Path(self.prompts_directory) / "shared_rules.md"
            self._prompt_cache["_shared_rules"] = path.read_text(encoding="utf-8").strip()
        return self._prompt_cache["_shared_rules"]

    def _load_prompt_for_topic(self, research_topic: str) -> str:
        """
        Load prompt from file for a given topic or context key.

        Uses the consolidated prompt_loader utility for hierarchical loading:
        1. Memory cache (previously loaded prompts)
        2. Session cache (for custom topic prompts)
        3. Predefined topic prompts directory (StandardTopicRegistry)
        4. Context prompts directory (ContextPromptRegistry)

        Args:
            research_topic: Research topic string or context key (e.g., "geographic_context")

        Returns:
            Prompt content from file
        """
        # Use consolidated utility function
        prompt_content, source_type = load_prompt_with_fallback(
            topic_key=research_topic,
            topic_registry=StandardTopicRegistry,
            context_registry=ContextPromptRegistry,
            prompts_directory=self.prompts_directory,
            context_prompts_directory=self.context_prompts_directory,
            cache=self._prompt_cache
        )

        return prompt_content
