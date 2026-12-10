# Code walkthrough (for the team and a judges' review)

Each part of the problem statement (PS) and rule language (RL), and where it lives in the code.

| Spec | What it requires | Code |
|---|---|---|
| PS §5 | `GET /health`, `POST /decide`, JSON only | `app/main.py` (`health`, `decide`) |
| PS §8.4 | 400 MALFORMED_JSON / MISSING_FIELD / INVALID_FIELD / UNKNOWN_TYPE | `app/validation.py` (`validate`, field specs in `TYPE_SPECS`) |
| PS §8.4 | 400 UNKNOWN_SESSION / UNKNOWN_ACCOUNT | `app/engine.py` `Registry.handle` |
| PS §6 | Duplicates → first answer; 409 PAYLOAD_MISMATCH | `Session.submit` (payload compared without `received_at`) |
| PS §6, §8.4 | Out-of-order: buffer until earlier seqs arrive, give up after `gap_timeout_ms`, late copy → 409 STALE_SEQ | `Session.submit`, `_drain`, `_arm_gap_timer`, `_gap_wait` |
| PS §3 concurrency | ~30 simultaneous requests on one account | one `asyncio.Lock` per night in `_drain`: events are processed strictly one by one, in seq order |
| PS §10.2 | Pipeline: money in → frozen → funds → rules → hold capacity → freeze → apply | `Session._money` (comments mark steps 4–7) |
| PS §10.3 | Hold capacity per Dhaka clock hour | `_money` step 5 (`holds_per_hour`, keyed by `ts[:13]`) |
| PS §10.4 | Analyst verdicts: release / capture / confirmed fraud payee | `Session._verdict` |
| PS §10.5 | Freeze is permanent, money in still credited | `_money` (frozen check), step 6 |
| RL §1.2 | Priority order, ties by id, disabled rules skipped, stop | `compiler.compile_ruleset` (sort), `_money` (evaluation loop) |
| RL §1.3–1.4 | all / any / not; operators; strict types; missing facts | `app/facts.py` `eval_cond` |
| RL §1.5–1.6, §2 | Built-in facts and every feature | `app/facts.py` `FEATURES` table + `FactContext._compute` |
| PS §8.2 | `facts`: every fact/feature an enabled rule reads, `null` if missing, no `event.*` | `_money` (`cond_facts` → `facts`) |
| RL §1.7 | Spoken English → exact rule | `app/compiler.py` + `app/prompt.py` |
| RL §1.8 | Ruleset replaced mid-night; failure keeps the previous one | `engine.Ruleset` (`prev`, 7 s deadline) |

## The AI part in one paragraph
`app/prompt.py` gives the model the rule language, the desk's conventions and the keyword table. `compile_text`
sends a rule's text to four OpenAI models at once (`_translate_best`). Each answer is checked by `validate_rule`
(known keywords only, every quoted value and number from the text, feature windows that the text actually says,
"this one included" features), and the model is asked to fix any problem. The answers then vote by meaning
(`canon_when`, `_vote`). The outcome words (decline/hold/approve, reason, freeze, stop) are also read directly
from the text with fixed patterns (`parse_outcome`), which override the model when unambiguous. Results are cached
by exact text, so a rule repeated in many nights is translated once.

## How we tested
* `tests/test_engine.py`: Night 0 in the grader's order, validation errors, gap timeout + STALE_SEQ, out-of-order
  waves, a 30-request rush, hold capacity, verdicts, INTERNAL transfers, freeze, hand-computed feature values,
  operator edge cases.
* `tests/test_compiler_offline.py`: outcome parsing, validators, canonical form, voting, bad LLM replies.
* `tools/eval_compiler.py`: live LLM accuracy, 46/46 on `tests/compiler_cases.json`, 16/16 on
  `tests/compiler_heldout.json`.
* `tools/replay.py`: replays a night file against any URL (local or deployed) and diffs every field.

## Decisions where the spec is silent
* Several matching rules without stop: final decision is the most severe (DECLINE > HOLD > APPROVE); reason codes
  are the matched rules' reasons in evaluation order, without duplicates, and `NONE` dropped when a real reason
  exists. (PS §10.2 step 6 says "any matched DECLINE rule", which implies matches accumulate.)
* Duplicate detection ignores `received_at`, which is network metadata ("no rule and no pipeline step uses it").
* A FRAUD verdict flags the payee only when the referenced transfer was already processed.
