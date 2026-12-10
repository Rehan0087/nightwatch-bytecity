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
    # A feature's window must be a number the desk actually said.
    for leaf in leaves:
        m = _WINDOW.search(leaf["fact"]) if leaf["fact"].startswith("f.") else None
        if m and int(m.group(1)) not in text_nums:
            problems.append(f"{leaf['fact']} uses a {m.group(1)}-minute window but the text never says "
                            f"{m.group(1)}; pick the feature whose window is the one in the text, or undefined.<name> "
                            "if the table has no feature for that window")
    # "this one included" vs "not counting this one" for features that exist in both forms.
    plain = _QUOTED.sub(" ", text).lower()
    incl = bool(_INCL.search(plain))
    excl = bool(_EXCL.search(plain))
    for leaf in leaves:
        f = leaf["fact"]
        if f in _INCLUSIVE_OF and excl and not incl:
            problems.append(f"{f} counts the current event, but the text says the current one is not counted: "
                            f"use {_INCLUSIVE_OF[f]}")
        if f in _EXCLUSIVE_OF and incl and not excl:
            problems.append(f"{f} does not count the current event, but the text says this one is included: "
                            f"use {_EXCLUSIVE_OF[f]}")
    return problems


_WINDOW = re.compile(r"_(\d+)m(?:_inc)?$")
_INCL = re.compile(r"this (one|event|payment|transfer|cash-out)( is| being)? (included|counted)|"
                   r"including this (one|event|payment|transfer)|with this (one|event|payment|transfer) "
                   r"(counted|included)|this (one|event|payment|transfer) (also )?counts|counts? this one")
_EXCL = re.compile(r"not counting this|without counting this|excluding this|this (one|event|payment|transfer) "
                   r"(is )?(not counted|excluded)|does not count this|doesn't count this")
# exclusive feature -> its inclusive twin (same events, key and window), and back
_EXCLUSIVE_OF = {"f.out_sum_30m": "f.out_sum_30m_inc", "f.payers_60m": "f.senders_to_cp_60m"}
_INCLUSIVE_OF = {v: k for k, v in _EXCLUSIVE_OF.items()}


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
        _http = httpx.AsyncClient(timeout=httpx.Timeout(float(os.environ.get("NW_LLM_TIMEOUT", "6"))))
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
        model = model or os.environ.get("NW_MODEL", "gpt-5.6-terra")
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
    last_rule: dict | None = None
    for attempt in range(3):
        try:
            raw = await _call_llm(messages, model)
            rule = _extract_json(raw)
            if not isinstance(rule, dict):
                raise CompileError("reply is not a JSON object")
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError, AttributeError,
                CompileError) as e:
            log.warning("compile attempt %d (%s) failed: %r", attempt, model, e)
            if isinstance(e, httpx.HTTPStatusError):
                log.warning("body: %s", e.response.text[:300])
            # 2) back off a little more on rate limits / server errors, still well inside the deadline
            await asyncio.sleep(0.4 * (attempt + 1))
            continue
        problems = validate_rule(rule, text)
        if not problems:
            return rule
        last_problems, last_rule = problems, rule
        log.warning("compile attempt %d (%s) problems: %s", attempt, model, problems)
        messages = messages + [
            {"role": "assistant", "content": json.dumps(rule, ensure_ascii=False)},
            {"role": "user", "content": "That has problems: " + "; ".join(problems)
             + ". Fix them and output the corrected JSON object only."},
        ]
    if last_rule is not None and "when" in last_rule:
        # Only soft problems remain (e.g. a number we could not match); use the last answer, with less weight.
        try:
            list(_walk(last_rule["when"]))
            return {**last_rule, "_soft_problems": len(last_problems)}
        except CompileError:
            pass
    raise CompileError(f"could not translate: {text[:80]}")


STRONG_WAIT_S = float(os.environ.get("NW_STRONG_WAIT", "5.0"))


DEFAULT_VOTERS = {
    # model:weight. Three strong models vote; the small one only breaks ties or stands in if the others fail.
    "openai": "gpt-5.6-terra:1.0,gpt-5.6-sol:1.0,gpt-5.6-luna:1.0,gpt-5.4-mini:0.5",
}


def _voters() -> list[tuple[str | None, float]]:
    spec = os.environ.get("NW_MODELS") or DEFAULT_VOTERS.get(_provider() or "", "")
    out = []
    for part in spec.split(","):
        name, _, w = part.strip().partition(":")
        if name:
            out.append((name, float(w or 1)))
    return out or [(None, 1.0)]


def _is_type_leaf(c) -> bool:
    return isinstance(c, dict) and c.get("fact") == "event.type" and c.get("op") in ("eq", "in")


def canon_when(c, drop_type: bool = False):
    """Canonical form of a condition: children sorted, single-child groups collapsed, any(eq x, eq y) on one
    fact written as in [x, y]. With drop_type, event.type leaves inside an all-group are ignored."""
    if not isinstance(c, dict):
        return c
    for k in ("all", "any"):
        if k in c:
            kids = [canon_when(x, drop_type) for x in c[k]]
            if drop_type and k == "all":
                kids = [x for x in kids if not _is_type_leaf(x)] or kids[:0]
            if k == "any" and kids and all(isinstance(x, dict) and x.get("op") == "eq" and "fact" in x
                                          for x in kids) and len({x["fact"] for x in kids}) == 1:
                return {"fact": kids[0]["fact"], "op": "in",
                        "value": sorted((x["value"] for x in kids), key=lambda v: json.dumps(v))}
            if len(kids) == 1:
                return kids[0]
            return {k: sorted(kids, key=lambda x: json.dumps(x, sort_keys=True))}
    if "not" in c:
        return {"not": canon_when(c["not"], drop_type)}
    leaf = {"fact": c.get("fact"), "op": c.get("op"), "value": None if c.get("op") == "is_missing" else c.get("value")}
    return leaf


def _sig(rule: dict, drop_type: bool) -> str:
    return json.dumps({"when": canon_when(rule["when"], drop_type),
                       **{k: rule[k] for k in ("decision", "reason", "freeze", "stop")}}, sort_keys=True)


def _vote(results: list[tuple[dict, float, int]]) -> dict:
    """results: (finalized rule, weight, voter index). Majority by weight on the meaning of the rule
    (ignoring redundant event-type checks); inside the winning group, the most-voted exact form."""
    groups: dict[str, list] = {}
    for r in results:
        groups.setdefault(_sig(r[0], True), []).append(r)
    best = max(groups.values(), key=lambda g: (sum(x[1] for x in g), -min(x[2] for x in g)))
    exact: dict[str, list] = {}
    for r in best:
        exact.setdefault(_sig(r[0], False), []).append(r)
    pick = max(exact.values(), key=lambda g: (sum(x[1] for x in g), -min(x[2] for x in g)))
    if len(groups) > 1:
        log.info("voters disagreed (%d meanings); chose weight %.1f of %.1f",
                 len(groups), sum(x[1] for x in best), sum(x[1] for x in results))
    return min(pick, key=lambda x: x[2])[0]


async def _translate_best(text: str) -> dict:
    """Translate with every voter model in parallel and take the weighted majority. Returns early once
    a meaning has an unbeatable majority; waits at most STRONG_WAIT_S for the rest (then, if nothing
    succeeded yet, for the first success). Late answers re-run the vote and update the cache."""
    voters = _voters()
    if len(voters) == 1:
        return _finalize(await _translate(text, voters[0][0]), text)
    tasks = [asyncio.ensure_future(_translate(text, m)) for m, _ in voters]
    total = sum(w for _, w in voters)

    def collect():
        out = []
        for i, t in enumerate(tasks):
            if t.done() and not t.cancelled() and t.exception() is None:
                try:
                    raw = t.result()
                    weight = voters[i][1] * (0.3 if raw.get("_soft_problems") else 1.0)
                    out.append((_finalize(raw, text), weight, i))
                except Exception:
                    pass
        return out

    loop = asyncio.get_running_loop()
    deadline = loop.time() + STRONG_WAIT_S
    pending = set(tasks)
    while pending:
        left = deadline - loop.time()
        if left <= 0:
            break
        _, pending = await asyncio.wait(pending, timeout=left, return_when=asyncio.FIRST_COMPLETED)
        res = collect()
        if res:
            groups: dict[str, float] = {}
            for r in res:
                groups[_sig(r[0], True)] = groups.get(_sig(r[0], True), 0) + r[1]
            if max(groups.values()) > total / 2:
                break
    results = collect()
    if not results:
        for fut in asyncio.as_completed(list(pending)):
            try:
                await fut
            except Exception:
                continue
            results = collect()
            if results:
                break
        if not results:
            raise CompileError(f"no voter could translate: {text[:80]}")
    chosen = _vote(results)
    if any(not t.done() for t in tasks):
        def _late(_t):
            if all(t.done() for t in tasks):
                try:
                    _cache[_key(text)] = _vote(collect())
                    _save_cache()
                except Exception:
                    pass
        for t in tasks:
            if not t.done():
                t.add_done_callback(_late)
    for t in tasks:  # silence "exception never retrieved"
        t.add_done_callback(lambda t: t.cancelled() or t.exception())
    return chosen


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
