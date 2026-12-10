# Night Watch — Byte City Bank's real-time rule engine

Byte City AI Hackathon (RUET CSE Fest 2K27), Mission 01 online preliminary.

One HTTP service: `GET /health` and `POST /decide`. The grader streams simulated banking nights. For every event the
service puts it in order, keeps the night's ledger, turns the risk desk's **spoken English rules** into exact rules
with an LLM, evaluates them, and returns the one correct decision.

## How it works

```
POST /decide
  │  validate (400 MALFORMED_JSON / MISSING_FIELD / INVALID_FIELD / UNKNOWN_TYPE / UNKNOWN_SESSION / UNKNOWN_ACCOUNT)
  ▼
Session (one per session_id, fully isolated, in memory)
  │  idempotency: same seq + same payload → the stored first answer; different payload → 409 PAYLOAD_MISMATCH
  │  ordering: events wait in a buffer until every earlier seq is processed; a missing seq is given up after
  │            gap_timeout_ms and a late copy gets 409 STALE_SEQ
  │  one asyncio lock per night → a rush of 30 concurrent withdrawals can never overspend
  ▼
Pipeline (PS §10.2): money in → frozen → funds → rule engine → hold capacity → freeze → apply & store
```

### The AI part: compiling spoken rules
`app/compiler.py` sends each rule text to an LLM with the full rule language, the desk's conventions and the
keyword table (`app/prompt.py`). The model returns the exact condition tree (`all` / `any` / `not` / leaves).
Its answer is checked before use:

* every fact must be a keyword of the table, or explicitly `undefined.*` (a rule may mention something the table
  doesn't define, which then reads as missing);
* every quoted value in the text must appear exactly, and every number in the rule must appear in the text;
* on any problem the model gets the list of problems and corrects itself (up to 3 attempts).

**Voting ensemble.** Every new rule is translated by four models in parallel: `gpt-5.6-terra`, `gpt-5.6-sol`
and `gpt-5.6-luna` (weight 1 each) and `gpt-5.4-mini` (weight 0.5, tie-breaker and stand-in). Answers are grouped by
meaning (canonical condition tree, ignoring redundant event-type checks) and the weighted majority wins; the service
returns as soon as a majority can no longer be beaten (typically about 2 s). Extra validators catch the classic slips:
a feature whose time window is not a number the desk said, and "this one included" vs "not counting this one"
features (`f.out_sum_30m` / `f.out_sum_30m_inc`, `f.payers_60m` / `f.senders_to_cp_60m`).

Accuracy on our test sets: 46/46 on `tests/compiler_cases.json` (every feature, every convention) and 16/16 on
`tests/compiler_heldout.json` (new phrasings written before tuning).

The outcome (decision, reason, freeze, stop) is said with a fixed vocabulary, so it is also parsed
deterministically and overrides the model whenever the text is unambiguous. Rules compile in parallel and are cached
by exact text. A ruleset update is ACKed once compiled (or after 6.5 s at most); if the LLM is down or slow, events stop waiting after 7 s and use the previous ruleset, so no request can hit the 8 s timeout. Events after it wait for the
compiler, so a rule is never evaluated half-compiled.

### Facts and features
`app/facts.py` implements every built-in fact and all features of the keyword table from one declarative spec
(event kinds, key, filter, window, current-event inclusion, empty value), with strict JSON typing in the operators
(`true` never equals `1`, a missing fact makes every leaf false except `is_missing`).

## Run locally

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt pytest pytest-asyncio
echo "OPENAI_API_KEY=sk-..." > .env        # or GEMINI_API_KEY / ANTHROPIC_API_KEY
uvicorn app.main:app --port 8000
python -m pytest -q                         # engine + offline compiler tests (no LLM calls)
python tools/replay.py tests/night0.json http://127.0.0.1:8000 --fresh   # replay Night 0
python tools/eval_compiler.py [compiler_heldout.json]   # live LLM compiler accuracy
```

Environment: `OPENAI_API_KEY` | `GEMINI_API_KEY` | `ANTHROPIC_API_KEY` (first one found is used), `NW_MODEL`
`NW_MODELS` (voters as `model:weight,...`), `KEEPALIVE_URL` (defaults to Render's `RENDER_EXTERNAL_URL`).

## Deploy
Render (Docker, `render.yaml`), or Fly.io (`fly.toml`). It must run as **one process**, because all state is in
memory. On Render's free plan the service pings its own `/health` every 4 minutes so it never sleeps.

## Tech stack
Python 3.12, FastAPI, uvicorn, httpx; LLM: OpenAI chat completions (JSON mode), with Gemini or Claude as drop-in alternatives.

## AI tools used
* **Claude Code (Claude Opus 5.5)**: used as a coding assistant to write and test this service.
* **OpenAI GPT-5.6 (terra, sol, luna) and GPT-5.4-mini** (runtime, voting ensemble): translates the desk's English rules into exact rules.

## Credits
Open source: FastAPI, Starlette, Pydantic, uvicorn, httpx, python-dotenv, pytest, pytest-asyncio, and the
`python:3.12-slim` Docker image. Hosted APIs: OpenAI chat completions (rule translation at runtime).
Hosting: Render. The problem statement, rule language and Night 0 file are from the organisers (RUET CSE).

See [WALKTHROUGH.md](WALKTHROUGH.md) for a map from every part of the spec to the code.
