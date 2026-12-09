# Usage monitoring: what GIAS records

GIAS records what each run uses (AI tokens, external API calls, time, memory) so
the host can see costs and capacity. This note says what is recorded, what is not,
and how long it is kept. It follows the schema in `core/monitoring/store.py`
(migrations 1–4); a new column must be added here in the same change.

## Where it is stored

One SQLite file: `$GIAS_METRICS_DB`, else `metrics/gias_metrics.sqlite`. In the
container deploy it is a host folder of its own (`deploy/compose.yaml` mounts
`../../gias-metrics`), on the host that runs GIAS. No third-party analytics
service receives any of it.

## What is recorded

| Table | One row per | Columns |
|---|---|---|
| `runs` | job (search, research round, extraction, report, …) | `run_id`, `session_id` (workspace id), `user_id` (always empty today), `kind`, `species`, `universal_id`, `host` (app container name), `started_at`, `ended_at`, `status`, `process_cpu_s`, `process_rss_start_mb`, `process_rss_end_mb`, `process_rss_peak_mb` |
| `llm_calls` | Mistral call (chat, OCR, embeddings) | `id`, `run_id`, `session_id`, `ts`, `agent`, `model_requested`, `model_served`, `input_tokens`, `output_tokens`, `cached_tokens`, `pages`, `latency_ms`, `finish_reason`, `error` (exception class name only) |
| `http_calls` | external HTTP request | `id`, `run_id`, `session_id`, `ts`, `source`, `host`, `method`, `endpoint_path`, `status_code`, `latency_ms`, `bytes_in`, `retries`, `credits`, `error` (exception class name only) |
| `process_samples` | app process per minute | `ts`, `host`, `pid`, `rss_mb`, `cpu_s`, `threads`, `active_runs` |

- **Workspace id** (`session_id`): the random token in the workspace URL (`/w/<id>/`).
  It is not derived from anything about the person.
- **`endpoint_path`** is the URL path only. Some APIs put the species name or a
  DOI in the path (WoRMS `/AphiaIDByName/<name>`, OpenAlex `/works/doi:<doi>`).
- Timestamps are UTC.

## What is not recorded

IP addresses, user agents, prompts, model replies, PDF or document content, query
strings, request or response headers, API keys, and any typed text other than the
species name.

## Is it personal data?

- **Today: pseudonymous.** Rows carry a workspace id and no account or person.
- **After sign-in (#28):** the accounts store links a workspace to its owner, so
  these rows become personal data (GDPR Art. 4(1)), even while `user_id` stays
  empty. Lawful basis and retention then sit with the host (LifeWatch).

## Retention

**Proposal, not yet decided:** raw rows are deleted after 12 months; daily totals
without workspace or user ids are kept. Nothing deletes rows yet; a purge command
follows once the period is decided.

## Access

Only the host operator. The admin view (`shiny_app/admin.py`) listens on localhost
and is never served publicly. Exports are the operator's responsibility.

## Outside the metrics database

- **nginx access log.** `deploy/nginx.conf` sets no `access_log`, so nginx writes
  its default log, which includes client IP addresses. The `nginx:alpine` image
  sends that log to the container's output, so it is kept as long as the container
  runtime keeps logs. Decide whether to keep it, shorten it, or turn it off.
- **Application log.** A failed external request is logged with its full URL,
  which can include the species searched and the operator's contact email (the
  OpenAlex `mailto`). It holds no workspace or user id.
