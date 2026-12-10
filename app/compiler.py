"""Turns the desk's spoken English rules into exact rules (Rule Language §1).

The condition is translated by an LLM (Gemini, OpenAI or Claude, whichever key is set).
The outcome (decision, reason, freeze, stop) uses a fixed vocabulary, so it is parsed
deterministically and overrides the model when the text is unambiguous.
Every compiled text is cached in memory and on disk, keyed by the exact text.
"""
import asyncio
import hashlib
import json
import logging
import os
import re
from pathlib import Path

import httpx

from .facts import KNOWN_FACTS
from .prompt import SYSTEM_PROMPT

log = logging.getLogger("compiler")

DECISIONS = {"APPROVE", "HOLD", "DECLINE"}
REASONS = {"ACCOUNT_TAKEOVER", "MULE_ACTIVITY", "SOCIAL_ENGINEERING_SCAM", "CARD_TESTING",
           "DORMANT_REACTIVATION", "NONE"}
OPS = {"eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing"}

CACHE_PATH = Path(os.environ.get("NW_CACHE", Path(__file__).resolve().parent.parent / "rule_cache.json"))
_cache: dict[str, dict] = {}
_inflight: dict[str, asyncio.Future] = {}
_http: httpx.AsyncClient | None = None


class CompileError(Exception):
    pass


def _load_cache():
    try:
        if CACHE_PATH.exists():
            _cache.update(json.loads(CACHE_PATH.read_text()))
    except Exception as e:  # pragma: no cover
        log.warning("cache load failed: %s", e)


def _save_cache():
    try:
        tmp = CACHE_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(_cache, ensure_ascii=False, indent=0))
        tmp.replace(CACHE_PATH)
    except Exception as e:  # pragma: no cover
        log.warning("cache save failed: %s", e)


_load_cache()


def _key(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


# ------------------------------------------------------------ outcome parsing

_QUOTED = re.compile(r'"[^"]*"|“[^”]*”')


def parse_outcome(text: str) -> dict:
    """Best-effort deterministic parse of the outcome. Fields that are ambiguous are absent."""
    t = _QUOTED.sub(" ", text).lower().replace("’", "'")
    out = {}
    dec = set()
    if re.search(r"\bdeclin", t):
        dec.add("DECLINE")
    if re.search(r"\b(hold|held|holding)\b", t):
        dec.add("HOLD")
    if re.search(r"\bapprov", t):
        dec.add("APPROVE")
    if len(dec) == 1:
        out["decision"] = dec.pop()
    reasons = set()
    for phrase, code in (("account takeover", "ACCOUNT_TAKEOVER"), ("mule activity", "MULE_ACTIVITY"),
                         ("social engineering scam", "SOCIAL_ENGINEERING_SCAM"),
                         ("card testing", "CARD_TESTING"), ("dormant reactivation", "DORMANT_REACTIVATION"),
                         ("no fraud reason", "NONE")):
        if phrase in t:
            reasons.add(code)
    if len(reasons) == 1:
        out["reason"] = reasons.pop()
    out["freeze"] = bool(re.search(r"\bfreez", t))
    stop = "further rules" in t or "any further" in t
    cont = "keep checking" in t or "checking the rest" in t
    if stop != cont:
        out["stop"] = stop
    return out


# ------------------------------------------------------------ validation

_NUM = re.compile(r"(?<![\w.])-?\d+(?!\w)(?!\.\d)")


def _walk(cond, depth=0):
    if depth > 12 or not isinstance(cond, dict):
        raise CompileError("bad condition node")
    keys = set(cond)
    if keys == {"all"} or keys == {"any"}:
        lst = cond[next(iter(keys))]
        if not isinstance(lst, list):
            raise CompileError("all/any must be a list")
        for c in lst:
            yield from _walk(c, depth + 1)
    elif keys == {"not"}:
        yield from _walk(cond["not"], depth + 1)
    else:
        if not isinstance(cond.get("fact"), str) or cond.get("op") not in OPS:
            raise CompileError(f"bad leaf {cond}")
        if cond["op"] in ("in", "not_in", "contains_any") and not isinstance(cond.get("value"), list):
            raise CompileError("list op needs array")
        yield cond


def validate_rule(rule: dict, text: str) -> list[str]:
    """Return a list of problems (empty when it looks right)."""
    problems = []
    if not isinstance(rule, dict) or "when" not in rule:
        return ["missing when"]
    try:
        leaves = list(_walk(rule["when"]))
    except CompileError as e:
        return [str(e)]
    if rule.get("decision") not in DECISIONS:
        problems.append("bad decision")
    if rule.get("reason") not in REASONS:
        problems.append("bad reason")
    for leaf in leaves:
        if leaf["op"] in ("gt", "gte", "lt", "lte") and not (
                isinstance(leaf.get("value"), int) and not isinstance(leaf.get("value"), bool)):
            problems.append(f"{leaf['op']} needs a whole-number value, got {leaf.get('value')!r}; if the text "
                            "compares with something the table does not define, use an undefined.<name> fact")
        f = leaf["fact"]
        if f not in KNOWN_FACTS and not f.startswith("undefined."):
            problems.append(f"unknown fact {f!r}: use a keyword of the table or undefined.<name>")
    # Every quoted string in the text must appear as a value.
    values = []
    for leaf in leaves:
        v = leaf.get("value")
        values.extend(v if isinstance(v, list) else [v])
    str_vals = {v for v in values if isinstance(v, str)}
    for q in re.findall(r'"([^"]*)"', text):
        if q not in str_vals:
            problems.append(f'quoted value "{q}" from the text is not used exactly')
    # Every number in a leaf value must appear in the text.
    text_nums = {int(n) for n in _NUM.findall(_QUOTED.sub(" ", text))}
    for v in values:
        if isinstance(v, int) and not isinstance(v, bool) and v not in text_nums:
            problems.append(f"number {v} does not appear in the text")
    return problems


# ------------------------------------------------------------ providers

def _provider():
    if os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY"):
        return "gemini"
    if os.environ.get("OPENAI_API_KEY"):
        return "openai"
    if os.environ.get("ANTHROPIC_API_KEY"):
        return "anthropic"
    return None


def _client() -> httpx.AsyncClient:
    global _http
    if _http is None:
        _http = httpx.AsyncClient(timeout=httpx.Timeout(float(os.environ.get("NW_LLM_TIMEOUT", "12"))))
    return _http


async def _call_llm(messages: list[dict], model: str | None = None) -> str:
    """messages: [{"role": "user"|"assistant", "content": str}]"""
    prov = _provider()
    if prov == "gemini":
        key = os.environ.get("GEMINI_API_KEY") or os.environ["GOOGLE_API_KEY"]
        model = model or os.environ.get("NW_MODEL", "gemini-2.5-flash")
        body = {
            "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
            "contents": [{"role": "model" if m["role"] == "assistant" else "user",
                          "parts": [{"text": m["content"]}]} for m in messages],
            "generationConfig": {"temperature": 0, "responseMimeType": "application/json"},
        }
        thinking = os.environ.get("NW_THINKING_BUDGET")
        if thinking is not None:
            body["generationConfig"]["thinkingConfig"] = {"thinkingBudget": int(thinking)}
        r = await _client().post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
            headers={"x-goog-api-key": key}, json=body)
        r.raise_for_status()
        data = r.json()
        parts = data["candidates"][0]["content"]["parts"]
        return "".join(p.get("text", "") for p in parts if not p.get("thought"))
    if prov == "openai":
        model = model or os.environ.get("NW_MODEL", "gpt-5.5")
        body = {"model": model, "response_format": {"type": "json_object"},
                "messages": [{"role": "system", "content": SYSTEM_PROMPT}] + messages}
        reasoning = os.environ.get("NW_REASONING", "low") if model.startswith(("gpt-5", "o")) else None
        if reasoning:
            body["reasoning_effort"] = reasoning
        else:
            body["temperature"] = 0
        r = await _client().post("https://api.openai.com/v1/chat/completions",
                                 headers={"Authorization": f"Bearer {os.environ['OPENAI_API_KEY']}"},
                                 json=body)
        r.raise_for_status()
        return r.json()["choices"][0]["message"]["content"]
    if prov == "anthropic":
        import anthropic  # optional dependency
        client = anthropic.AsyncAnthropic(max_retries=1)
        resp = await client.messages.create(
            model=model or os.environ.get("NW_MODEL", "claude-opus-5-5"),
            max_tokens=8000,
            system=[{"type": "text", "text": SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}}],
            messages=messages,
            output_config={"effort": os.environ.get("NW_EFFORT", "low")},
        )
        return "".join(b.text for b in resp.content if b.type == "text")
    raise CompileError("no LLM API key configured")


def _extract_json(s: str) -> dict:
    s = s.strip()
    if s.startswith("```"):
        s = re.sub(r"^```\w*\n?|```$", "", s).strip()
    i, j = s.find("{"), s.rfind("}")
    if i < 0 or j < 0:
        raise CompileError("no JSON in reply")
    return json.loads(s[i:j + 1])


async def _translate(text: str, model: str | None = None) -> dict:
    messages = [{"role": "user", "content": f"Text: {json.dumps(text, ensure_ascii=False)}\nOutput:"}]
    last_problems: list[str] = []
    for attempt in range(3):
        try:
            raw = await _call_llm(messages, model)
            rule = _extract_json(raw)
        except (httpx.HTTPError, json.JSONDecodeError, KeyError, IndexError, CompileError) as e:
            log.warning("compile attempt %d failed: %r", attempt, e)
            if isinstance(e, httpx.HTTPStatusError):
                log.warning("body: %s", e.response.text[:500])
            await asyncio.sleep(0.3)
            continue
        problems = validate_rule(rule, text)
        if not problems:
            return rule
        last_problems = problems
        log.warning("compile attempt %d problems: %s", attempt, problems)
        messages = messages + [
            {"role": "assistant", "content": json.dumps(rule, ensure_ascii=False)},
            {"role": "user", "content": "That has problems: " + "; ".join(problems)
             + ". Fix them and output the corrected JSON object only."},
        ]
    if last_problems and isinstance(rule, dict) and "when" in rule:
        # Only soft problems remain (e.g. a number we could not match); use the last answer.
        try:
            list(_walk(rule["when"]))
            return rule
        except CompileError:
            pass
    raise CompileError(f"could not translate: {text[:80]}")


STRONG_WAIT_S = float(os.environ.get("NW_STRONG_WAIT", "5.0"))


async def _translate_best(text: str) -> dict:
    """Run the strong and the fast model in parallel. Prefer the strong model's answer; if it is not
    back within STRONG_WAIT_S (or fails), use the fast one. A late strong answer still updates the cache."""
    fast_model = os.environ.get("NW_FAST_MODEL", "gpt-5.4-mini" if _provider() == "openai" else "")
    if not fast_model:
        return await _translate(text)
    strong = asyncio.ensure_future(_translate(text))
    fast = asyncio.ensure_future(_translate(text, fast_model))
    try:
        return await asyncio.wait_for(asyncio.shield(strong), STRONG_WAIT_S)
    except Exception as e:
        log.warning("strong model not used for this rule (%r); falling back to %s", e, fast_model)
    try:
        rule = await fast
    except Exception:
        return await strong  # last resort: wait for the strong one to finish

    def _late(t: asyncio.Task):
        if t.cancelled() or t.exception() is not None:
            return
        try:
            _cache[_key(text)] = _finalize(t.result(), text)
            _save_cache()
        except Exception:
            pass
    strong.add_done_callback(_late)
    return rule


def _finalize(rule: dict, text: str) -> dict:
    out = parse_outcome(text)
    decision = out.get("decision", rule.get("decision"))
    reason = out.get("reason", rule.get("reason"))
    stop = out.get("stop", rule.get("stop"))
    freeze = out["freeze"] if "freeze" in out else bool(rule.get("freeze"))
    if decision not in DECISIONS or reason not in REASONS:
        raise CompileError("no outcome")
    return {"when": rule["when"], "decision": decision, "reason": reason,
            "freeze": bool(freeze) and decision == "DECLINE", "stop": bool(stop)}


async def compile_text(text: str) -> dict:
    """Compile one rule text into {when, decision, reason, freeze, stop}. Cached."""
    k = _key(text)
    if k in _cache:
        return _cache[k]
    if k in _inflight:
        return await asyncio.shield(_inflight[k])
    fut = asyncio.get_running_loop().create_future()
    _inflight[k] = fut
    try:
        rule = _finalize(await _translate_best(text), text)
        _cache[k] = rule
        _save_cache()
        fut.set_result(rule)
        return rule
    except BaseException as e:
        fut.set_exception(e if isinstance(e, Exception) else CompileError("cancelled"))
        fut.exception()  # mark retrieved
        raise
    finally:
        _inflight.pop(k, None)


async def compile_ruleset(ruleset: dict) -> dict:
    """Return {"default": {...}, "rules": [compiled rule with id/priority/enabled, sorted]}.

    A rule whose text cannot be compiled is kept but never matches and reads no facts.
    Raises CompileError only when the ruleset itself is unusable.
    """
    if not isinstance(ruleset, dict):
        raise CompileError("ruleset not an object")
    default = ruleset.get("default") or {"decision": "APPROVE", "reason": "NONE"}
    rules = [r for r in (ruleset.get("rules") or []) if isinstance(r, dict)]
    enabled = [r for r in rules if r.get("enabled") is True and isinstance(r.get("text"), str)]
    results = await asyncio.gather(*(compile_text(r["text"]) for r in enabled), return_exceptions=True)
    compiled = []
    for r, res in zip(enabled, results):
        if isinstance(res, BaseException):
            log.error("rule %s failed to compile: %r", r.get("id"), res)
            continue
        compiled.append({"id": str(r.get("id")), "priority": r.get("priority", 0), **res})
    compiled.sort(key=lambda c: (c["priority"], c["id"]))
    return {"version": ruleset.get("version"), "default": default, "rules": compiled}
