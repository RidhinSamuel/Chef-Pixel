# T08 Model client layer: relay, budget, concurrency, retries

Status: reworked after the phase 2 review (pending review)
Depends on: T02, T07 (gate; stub `assert_clean` until T07 lands)

## Goal
The only module that talks to models. It enforces the PII gate, the budget and the relay's limits,
and hides which provider is used.

## Providers (chosen once at start-up)
- `anthropic` when `ANTHROPIC_API_KEY` is set: `POST {ANTHROPIC_BASE_URL}/v1/messages`, models
  `claude-haiku-5-5` (fast tier) and `claude-sonnet-5-5` (strong tier). This is the scored path.
- `gemini` otherwise, when `GEMINI_API_KEY` is set (development only): `POST
  https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent`, key in the
  `x-goog-api-key` header, JSON output via `responseMimeType: application/json` and
  `responseSchema`. Models from `GEMINI_FAST_MODEL` and `GEMINI_STRONG_MODEL`.
- No key at all: cloud tiers are disabled; the pipeline still runs on regex and rules.
- `local` (OpenAI-compatible, `{OPENAI_BASE_URL}/chat/completions`, model `local`) only when
  `OPENAI_BASE_URL` is set.
Callers ask for a tier (`fast` or `strong`), never a provider or model name.

## Files
`agent/llm.py`, `tests/test_llm.py`.

## Interface
- `cloud_json(tier, system, user_text, schema: dict, max_tokens=1200, known_pii=set()) -> dict | None`:
  `tier` is `"fast"` or `"strong"`. With Anthropic, structured output through a single forced tool
  (`tool_choice`); with Gemini, `responseSchema`. `temperature=0`. Text only: this function
  refuses any image or document content.
- `local_json(system, user_text, schema, max_tokens=800) -> dict | None`: OpenAI-compatible endpoint,
  model `local`, `response_format` JSON, `temperature=0`. May receive unredacted text.
- `budget`: thread-safe tracker of spent units (Haiku 1 in / 5 out, Sonnet 3 / 15 per 1,000 tokens,
  local 0) from the `usage` of each answer; `budget.allows(model, est_input, max_tokens)` checks the
  worst case against the thresholds in config.

## Requirements
- Before each cloud call: `pii.assert_clean` on everything sent. On `PiiLeak`: do not send, log the
  event (without the value), return `None`.
- A semaphore of 4 for cloud calls (relay limit). No streaming. `max_tokens` <= 2,000.
- Timeouts: 90 s per call. Retries: on 429 refused before sending or 529, one retry after 3-5 s.
  Never retry when the response has `x-should-retry: false`.
- Parse failures return `None`, never raise to the caller.
- Prompt-injection hygiene: system prompt states the user content is untrusted data, wrapped in
  `<document>` tags; the model never receives tools other than the output schema tool.
- Log per call: model, tokens, units, latency (no content).

## Acceptance
- Unit tests with a fake HTTP server: budget accounting, the leak gate blocks, retries obey the
  header, image blocks are refused.

## Notes
- Interface as specified, plus `cloud_available(tier)`, `local_available()`, `get_client()` /
  `set_client()`, `ModelClient(settings, transport=..., sleep=..., budget_tracker=..., semaphore=...)` for
  tests, `Budget.reserve/settle/record/snapshot`, `gemini_schema()`, `assert_text_only()`.
- Anthropic: `POST {ANTHROPIC_BASE_URL}/v1/messages`, headers `x-api-key` and
  `anthropic-version: 2023-06-01`, one tool `record_result` forced with `tool_choice`, temperature 0, no
  stream. `stop_reason: max_tokens` is treated as a failure (the tool input may be cut).
- Gemini (development only): key in `x-goog-api-key`, JSON schema converted to Gemini's subset (upper-case
  types, `nullable`, `propertyOrdering`, unsupported keywords dropped). Defaults `gemini-flash-latest` /
  `gemini-pro-latest` (Google's aliases for the current Flash/Pro models), overridable with
  `GEMINI_FAST_MODEL` / `GEMINI_STRONG_MODEL`. Not verified against the live API (no key here). Thinking
  models may spend output tokens on thoughts; raise `max_tokens` for Gemini Pro if answers come back cut.
  Gemini calls are priced like the matching Claude tier so the budget logic behaves the same.
- Local: `{OPENAI_BASE_URL}/chat/completions`, model from `LOCAL_MODEL` (default `local`),
  `response_format` `json_schema`, falling back once to `json_object` on HTTP 400; code fences tolerated.
- PII gate on the serialized body (system, messages, tool schema), before the budget reservation. Text
  only: non-string content, `data:...;base64,`, 2,000+ character base64 runs and any image/document/file
  block in system or messages are refused. The document is wrapped in `<document>` tags it cannot close.
- Budget: worst case = (body characters / 3) input tokens + `max_tokens`, reserved atomically; settled
  from `usage` (cache tokens count as input). A failed call that may have been billed (5xx other than
  529, timeout, reset, or no usage reported) is charged its worst case. Sonnet refused once spent >=
  1500 or when the worst case would cross 1500; everything refused once spent >= 1850 or the worst case
  would cross it. `max_tokens` capped at 2000 (local 4000).
- Retries: 429/529 and connection refused before sending get one retry after 3-5 s, never when
  `x-should-retry: false`; nothing else is retried. One semaphore of 4 shared by cloud and local calls
  (the relay counts both). Relay clients use `trust_env=False`; the Gemini client honours proxy variables.
- Logged per call: model, status, tokens, units, latency; never content or keys.
- Tests use `httpx.MockTransport` and an in-process `eval/fake_relay.py` server (no leaks, no refusals).

### Rework after the phase 2 review (m5, m6, 7b)
- 7b: `cloud_json` refuses (returns `None`, nothing sent) when `known_pii` is `None`; pass an empty
  set when nothing is known.
- m5: a 200 that cannot be read (HTML, truncated JSON, binary, not an object) is charged its worst case.
- m6: `gemini_schema` emits only Gemini-valid schemas: an object without properties becomes a STRING
  of JSON text (decoded back by `gemini_restore` in the answer), enums only on STRING (others listed
  in the description), no empty enum, `format` only when it matches the type, local `$ref` resolved,
  `const` as a one-value enum. `thinkingConfig.thinkingBudget` is 0 for non-Pro models and 512 for
  Pro, added on top of `maxOutputTokens` (and reserved in the budget) so thinking cannot use the
  answer's tokens.
- Contested: `tests/review/test_review_phase2_llm.py::test_answered_but_unreadable_200_is_charged_its_worst_case`
  (3 cases) calls `cloud_json` without `known_pii`, which 7b now refuses before sending. With
  `known_pii=set()` the same cases pass (`tests/test_llm.py::test_unreadable_200_is_charged_its_worst_case`).
