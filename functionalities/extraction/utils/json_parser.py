# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""
JSON Parsing and Recovery Utilities

Provides robust JSON parsing with multiple recovery strategies for AI-generated responses.
"""

import json
import re
from typing import Dict, Any, List, Tuple


def recover_json_from_response(response_text: str) -> Tuple[Dict[str, Any], List[str]]:
    """
    Multi-strategy JSON recovery from AI responses.

    Applies these strategies in order:
    1. Direct JSON parse
    2. Extract from markdown code blocks (```json ... ```)
    3. Fix common JSON errors (trailing commas, multiple commas)
    4. Substring extraction (find first { and last })
    5. Partial field-by-field extraction using regex

    Args:
        response_text: Raw text response from AI

    Returns:
        Tuple of (parsed_data, parse_errors)
        - parsed_data: Recovered dictionary or None if all strategies failed
        - parse_errors: List of error messages from each failed strategy

    Raises:
        json.JSONDecodeError: If all recovery strategies fail
    """
    original_response = response_text
    response_text = response_text.strip()
    parse_errors = []

    # Strategy 1: Extract JSON from markdown code blocks
    if response_text.startswith("```json"):
        response_text = response_text[7:]
    elif response_text.startswith("```"):
        response_text = response_text[3:]

    if response_text.endswith("```"):
        response_text = response_text[:-3]

    response_text = response_text.strip()

    # Strategy 2: Fix common JSON errors
    # Fix trailing commas before closing braces/brackets (invalid in strict JSON)
    response_text = re.sub(r',(\s*[}\]])', r'\1', response_text)

    # Fix multiple consecutive commas
    response_text = re.sub(r',\s*,', ',', response_text)

    # Strategy 3: Try parsing with multiple approaches
    parsed_data = None

    # Approach 1: Direct parse
    # Callers expect a dict; a valid JSON array or scalar falls through to the
    # next strategy instead of being returned as-is (#38).
    try:
        parsed_data = json.loads(response_text)
        if isinstance(parsed_data, dict):
            return parsed_data, []  # Success!
        parse_errors.append(f"Direct parse: got {type(parsed_data).__name__}, expected object")
    except json.JSONDecodeError as e:
        parse_errors.append(f"Direct parse: {str(e)}")

    # Approach 2: Try to find JSON object within text
    try:
        # Find first { and last }
        start = response_text.find('{')
        end = response_text.rfind('}')
        if start != -1 and end != -1 and end > start:
            json_substring = response_text[start:end+1]
            # Fix trailing commas again
            json_substring = re.sub(r',(\s*[}\]])', r'\1', json_substring)
            parsed_data = json.loads(json_substring)
            if isinstance(parsed_data, dict):
                return parsed_data, parse_errors  # Success!
    except json.JSONDecodeError as e:
        parse_errors.append(f"Substring extraction: {str(e)}")

    # Approach 3: Try to salvage partial data line by line
    # This is a last resort - try to extract individual field entries
    try:
        parsed_data = {}
        # Look for patterns like "field_name": { "reasoning": "..." }
        field_pattern = (
            r'"([^"]+)":\s*\{'
            r'[^}]*"reasoning":\s*"([^"]*)"'
            r'[^}]*\}'
        )
        matches = re.finditer(field_pattern, response_text, re.DOTALL)
        for match in matches:
            field_name = match.group(1)
            reasoning = match.group(2)
            parsed_data[field_name] = {
                "reasoning": reasoning,
            }
        if parsed_data:
            return parsed_data, parse_errors  # Partial success!
        else:
            raise ValueError("Could not extract any valid fields")
    except Exception as e:
        parse_errors.append(f"Partial extraction: {str(e)}")

    # All parsing failed
    print("=" * 80)
    print("ERROR: Failed to parse AI response after all attempts")
    print("=" * 80)
    print("ORIGINAL RESPONSE:")
    print(original_response[:1000])  # Print first 1000 chars
    print("=" * 80)
    print("PARSE ERRORS:")
    for err in parse_errors:
        print(f"  - {err}")
    print("=" * 80)

    raise json.JSONDecodeError(
        f"Failed to parse JSON after all recovery attempts. Errors: {'; '.join(parse_errors)}",
        original_response,
        0
    )


