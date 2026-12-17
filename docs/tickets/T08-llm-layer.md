# T08 Model client layer: relay, budget, concurrency, retries

Status: todo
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
