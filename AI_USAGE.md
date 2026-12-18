# AI usage

## Tools I used to build this

- **Claude Code (Anthropic)** was my coding assistant for the whole project. I used it to:
  - discuss and choose the architecture (a workflow agent whose code controls each step, rather than a
    free tool-calling loop; regex first, model as fallback);
  - write the plan and tickets in `docs/`;
  - write the code in `agent/` with developer agents, and review and test it with separate tester
    agents that checked it against `POLICY.md`, the guide and the architecture (results in
    `docs/reviews/`);
  - write the tests, `HOW_TO_RUN.md` and these notes.

  I made the decisions (architecture, tech stack, what to fix) and reviewed the results.
- **Google Gemini API** was used for testing only. During development it stood in for Claude to
  run the model extraction path and the full test suite against a real model. It is not used when
  you score the agent: no Gemini key is in the repository or the image.

## LLMs inside the agent

The agent itself calls LLMs only as a fallback to read fields that regex cannot validate. It never
uses them to decide or to call the ERP.

| When | Model | Used for |
|---|---|---|
| Scoring (your relay) | `claude-haiku-5-5`, then `claude-sonnet-5-5` | Field extraction fallback |
| Scoring (your relay) | `local` | Finding names to mask, attack classifier |
| Development only | Gemini Flash | Same as Haiku/Sonnet, when no Anthropic key is set |

All text sent to a cloud model is masked first, so no personal data leaves the container.
