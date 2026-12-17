# T18 NOTES.md, AI_USAGE.md and submission check

Status: todo
Depends on: T15, T16, T17

## Goal
The documents the graders read, and a final check of the submission rules.

## Files
`NOTES.md` (one page maximum), `AI_USAGE.md`.

## NOTES.md
Design (pipeline, why not an autonomous agent, the PII gate, the cascade), what we measured on the
samples and on our synthetic cases (score table, cost units per email, run time), the score we
expect on the hidden 100 and why, and what we would do with more time.

## AI_USAGE.md
Which AI tools were used and for what (honestly: Claude Code for planning and coding, plugins
used, any other tool).

## Submission checklist
- `Dockerfile` at the root builds on a clean machine for `linux/amd64` in under 15 minutes.
- No API keys anywhere in the repository, its history or the image.
- `.git` included with real history; zip named `firstname-lastname.zip`.
- Full run with the fake relay: no PII leak, under 30 minutes, every email has a line.
