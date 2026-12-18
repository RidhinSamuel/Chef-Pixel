# How to set up and run the agent

The assignment brief is in `README.md` and the accounting rules are in `POLICY.md`. This file only
covers running the agent. There is no user interface: the agent is a command-line program that runs
once, reads every email in an inbox folder, writes one JSON line per email and exits.

## What it does

For each supplier email in `INBOX_DIR/<company>/*.eml` (companies `nord`, `sud`, `ouest`), the agent
decides `draft`, `review` or `reject` by applying `POLICY.md` in order. For a `draft` it creates one
draft bill in the ERP. It writes the results to `OUTPUT_FILE` in the format of
`schema/result.schema.json`. Design: `docs/ARCHITECTURE.md`.

## Configuration (environment variables)

Start from the template: `cp .env.example .env`, then fill it in. It lists the 4 required
variables and the optional keys. You need **no API key** to run: without one the agent uses regex
only. Set at most one cloud key (Anthropic, or Gemini for development). `.env` is git-ignored;
never commit it. Use it with `docker run --env-file .env ...` or `set -a; . ./.env; set +a`.

| Variable | Required | Meaning |
|---|---|---|
| `INBOX_DIR` | yes | Folder with one subfolder per company holding `.eml` files |
| `OUTPUT_FILE` | yes | Where to write `results.jsonl` (overwritten at start) |
| `ERP_URL`, `ERP_TOKEN` | yes | The ERP and its bearer token |
| `ANTHROPIC_BASE_URL`, `ANTHROPIC_API_KEY` | no | Claude models (`claude-haiku-5-5`, `claude-sonnet-5-5`). Set during scoring. Takes priority over Gemini. |
| `OPENAI_BASE_URL`, `OPENAI_API_KEY` | no | The local open-weight model (`local`), used for name finding and the attack classifier |
| `GEMINI_API_KEY` | no | Development only: used when no Anthropic key is set |
| `GEMINI_FAST_MODEL`, `GEMINI_STRONG_MODEL` | no | Gemini models (default `gemini-3.5-flash-lite` for both, which works on a free key). `gemini-2.5-*` is refused to new keys; Gemini 3+ models are sent `thinkingLevel`, 2.x models `thinkingBudget` |
| `WORKERS` | no | Parallel workers for reading emails (default 4) |
| `DEADLINE_SECONDS` | no | Time after which unfinished emails get a fallback `review` line (default 1500) |

With no model variables at all, the agent still runs: it reads documents with its regex and table
parser and uses rule-based attack detection only.

## 1. Run with Docker (as the graders do)

```bash
docker build --platform linux/amd64 -t ap-agent .
```

```bash
docker run --rm \
  -v "$PWD/inbox:/data/inbox:ro" -v "$PWD/out:/data/out" \
  -e INBOX_DIR=/data/inbox -e OUTPUT_FILE=/data/out/results.jsonl \
  -e ERP_URL=http://host.docker.internal:8069 -e ERP_TOKEN=dev-token \
  ap-agent
```

On Linux, add `--add-host=host.docker.internal:host-gateway` so the container can reach the ERP on
your machine. Add the model variables with more `-e` options when you have them.

## 2. Run directly with Python

Needs Python 3.12 (the pinned packages in `requirements.lock` are for 3.12) and tesseract with French and English (`tesseract-ocr`,
`tesseract-ocr-fra`, `tesseract-ocr-eng` on Debian or Ubuntu).

```bash
python3 -m pip install -r requirements.lock
```

Start the mock ERP in one terminal:

```bash
docker compose up -d
```

Run the agent in another:

```bash
INBOX_DIR=inbox OUTPUT_FILE=out/results.jsonl ERP_URL=http://localhost:8069 ERP_TOKEN=dev-token python3 -m agent
```

## 3. Score the results

```bash
python3 eval/score.py out/results.jsonl inbox/expected.jsonl
```

It prints the decisions, fields, attacks and ERP points as the graders count them, and the emails
that differ. With `--erp-log <actions.log>` it also checks the ERP actions.

One command that starts a fresh mock ERP and a fake model relay (which also searches every model
request for personal data), runs the agent and scores it:

```bash
eval/run_local.sh --no-docker
```

Without `--no-docker` it builds and runs the Docker image. See `eval/README.md` for the options.

## 4. Run the tests

```bash
python3 -m pip install -r requirements-dev.txt
```

```bash
python3 -m pytest -q
```

The tests never call a real model or a real ERP: they use fake servers, plus the mock ERP started
by the test fixtures. `tests/review/` holds the reviewers' tests; the other files in `tests/` are the
developers' and the supplemental tests.

## Safety rules the code enforces

- The ERP client can only read vendors, purchase orders and bills, check an IBAN and create a draft.
  Posting, paying, changing bank details and sending email are not in the code.
- Drafts are created only when the final decision is `draft`.
- Cloud models only ever receive masked text of the invoice document (words outside an invoice
  vocabulary, names, emails, phones and IBANs replaced by placeholders), and every request is
  checked for personal data before it is sent.
- Each PDF is read in a separate process with memory and time limits.
