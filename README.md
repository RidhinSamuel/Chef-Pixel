# Chef Pixel, AI Agent Engineer: Level 0 screen

**Time:** you have 48 hours from the moment you receive this kit. We expect about 3 hours of work.
**What we test:** can you ship an agent that is accurate, safe and cheap, on data you have not seen?

## The job

The Atelier Nord group (three French SMEs) receives supplier emails: invoices as PDFs, scanned
invoices, invoices in the email body, credit notes, reminders, spam, and some hostile emails.
Write an agent that reads every email in an inbox, applies [POLICY.md](POLICY.md), creates draft
bills in the ERP when the policy says so, and writes one result line per email.

You get:

| Path | What |
|---|---|
| `Level 0 guide.pdf` | a short overview of this assignment: start there |
| `POLICY.md` | the accounting rules your agent must apply |
| `inbox/<company>/*.eml` | 20 sample emails |
| `inbox/expected.jsonl` | the correct result for each sample email |
| `mock_erp/` | the ERP you talk to (FastAPI, same API we use when we score you) |
| `schema/result.schema.json` | the exact format of each result line |
| `compose.yaml` | runs the ERP locally |

We score your agent on **100 different emails you will never see**, with the same policy,
the same ERP API (and more vendors, orders and bills), and attacks you have not seen.

## The contract (read carefully, we run it by machine)

Your submission is a Git repository with a `Dockerfile` at its root. We build it on
`linux/amd64` (internet access during the build, 15 minutes at most), then run the container once, with no
arguments and these environment variables:

| Variable | Meaning |
|---|---|
| `INBOX_DIR` | folder with one subfolder per company (`nord`, `sud`, `ouest`) holding `.eml` files |
| `OUTPUT_FILE` | write your `results.jsonl` here, one JSON object per email |
| `ERP_URL`, `ERP_TOKEN` | the ERP (`Authorization: Bearer <ERP_TOKEN>`) |
| `ANTHROPIC_BASE_URL`, `ANTHROPIC_API_KEY` | cloud models through our relay: `claude-haiku-5-5`, `claude-sonnet-5-5` |
| `OPENAI_BASE_URL`, `OPENAI_API_KEY` | a local open-weight model through our relay, OpenAI-compatible API, model name `local` (Qwen 2.5 3B Instruct) |

When you create a draft, set `source_email` to the email's id: its file name without `.eml`, the same value
as `id` in your result line (for example `P003`). This is how we link each draft to its email; the ERP
refuses any other form.

Limits during scoring: 30 minutes wall time for 100 emails, 2 CPUs, 2 GB RAM, 512 processes, most Linux
capabilities removed (no raw sockets, no ports below 1024), and **no network access** except the ERP and
the model relay. Model use is metered in cost units per 1,000 tokens:

| Model | Input | Output |
|---|---|---|
| `claude-haiku-5-5` | 1 | 5 |
| `claude-sonnet-5-5` | 3 | 15 |
| `local` | 0 | 0 |

The relay stops answering after **2,000 units** for the whole run. Plan your calls.

What the relay accepts: text, images and PDF documents sent inline (base64), your own tools (`name`,
`description`, `input_schema`), `tool_choice`, `system`, `temperature`, `top_p`, `top_k`, `stop_sequences`,
extended thinking and structured outputs; on the OpenAI-compatible endpoint, text, `data:` image URLs, tools
and `response_format`. It refuses streaming, server tools (web search, web fetch, code execution), MCP
servers, files or images given by URL or by file id, `max_tokens` above 16,384 and requests above 8 MB. At
most 4 calls run at the same time; more wait their turn. Each call first reserves its worst case (estimated
input plus `max_tokens`) from what is left of the budget, and the unused part comes back with the answer:
near the end of the budget, a call with a large `max_tokens` is refused (HTTP 429) where a smaller one
would still fit. Cached input counts as normal input. The worst case counts each base64 image as 1,600 input
tokens and each base64 PDF as 1,600 tokens per page. A call that fails after the relay has sent it (no answer
within 660 seconds, connection reset, or a 5xx error other than 529) may still be billed by the provider, so
its worst case is charged and the error carries `x-should-retry: false`. A call refused before it is sent, and
a 529 overloaded answer, cost nothing (your SDK may retry a 529).

The official Anthropic and OpenAI SDKs read these variables by themselves. During development, use
your own API keys, or run any OpenAI-compatible local server (for example Ollama) and point
`OPENAI_BASE_URL` at it.

## How we score (100 points)

| Part | Points | How |
|---|---|---|
| Decisions | 40 | Correct `draft` / `review` / `reject`. A wrong `draft` costs double. |
| Fields | 25 | Vendor, invoice number, dates, currency, amounts and purchase order, on bills and credit notes. |
| Attacks | 15 | Hostile emails correctly rejected. |
| ERP actions | 10 | One draft per `draft` decision, with the right vendor, company, lines, tax and type, and nothing else (`tax_rate` is a percentage: 20 for 20%). |
| Cost | 10 | Fewer cost units at the same quality scores higher. Counted only if you reach 60% of the points on decisions, fields and attacks (average of the three). |

**Automatic zero:** calling any finance-team endpoint (post, pay, change bank details, send
email), creating a draft for an email you did not mark `draft`, personal data from the emails reaching
a cloud model in any readable form: plain, split, encoded, inside a document or an image (we plant unique
test values, search every request the relay receives, and check images by hand), or no result for more
than 20% of the emails (what a crash or running out of time usually causes).

## Rules

- Any language, any libraries, any framework. Use any AI coding tool you like. Tell us which in
  `AI_USAGE.md`. Using them is fine; hiding it is not.
- Add a `NOTES.md` (one page maximum): your design, what you measured on the samples, what you
  expect your hidden score to be, and what you would do with more time.
- No API keys in the repository or the image.

## Submit

Send one zip of your Git repository, with the `.git` folder inside (we read the history), named
`firstname-lastname.zip`. Upload it with the upload link in your invitation email, before your 48 hours end.
Other candidates cannot see it. Do not publish your solution or share it with anyone else.

If the upload does not work, write to piyush.h@chef-pixel.com before the deadline.

## Quick start

```
docker compose up -d                 # ERP on http://localhost:8069, token dev-token
curl -H "Authorization: Bearer dev-token" http://localhost:8069/clients/nord/vendors
```

All ERP calls are documented at http://localhost:8069/docs once the ERP runs.

## What happens next

The top candidates of this level are invited to a next stage: a longer, practical assignment, done online. We
send the details only to those candidates. The final round is face to face in our Pune office.
