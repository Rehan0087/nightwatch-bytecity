"""Compile the cases in tests/compiler_cases.json with the live LLM and compare with the expected rules.

usage: python tools/eval_compiler.py      (needs a key in .env; ignores the on-disk cache)
"""
import asyncio
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ["NW_CACHE"] = str(ROOT / "tests" / ".eval_cache.json")
from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")
from app import compiler  # noqa: E402


def norm(c):
    if isinstance(c, dict):
        if "all" in c or "any" in c:
            k = "all" if "all" in c else "any"
            if len(c[k]) == 1:
                return norm(c[k][0])
            return {k: sorted((norm(x) for x in c[k]), key=lambda x: json.dumps(x, sort_keys=True))}
        if "not" in c:
            return {"not": norm(c["not"])}
        return {"fact": c.get("fact"), "op": c.get("op"),
                "value": None if c.get("op") == "is_missing" else c.get("value")}
    return c


async def main():
    compiler._cache.clear()
    cases = json.loads((ROOT / "tests" / (sys.argv[1] if len(sys.argv) > 1 else "compiler_cases.json")).read_text())
    t0 = time.monotonic()

    async def one(i, case):
        s = time.monotonic()
        try:
            got = await compiler.compile_text(case["text"])
        except Exception as e:
            return i, case, None, repr(e), time.monotonic() - s
        return i, case, got, None, time.monotonic() - s

    res = await asyncio.gather(*(one(i, c) for i, c in enumerate(cases)))
    good = 0
    for i, case, got, err, dt in res:
        exp = case.get("expect")
        if err:
            print(f"[{i}] ERROR {err} ({dt:.1f}s)")
            continue
        if exp is None:
            print(f"[{i}] (no expectation) {dt:.1f}s -> {json.dumps(got)}")
            continue
        same = compiler.canon_when(got["when"], True) == compiler.canon_when(exp["when"], True) and all(
            got[k] == exp[k] for k in ("decision", "reason", "freeze", "stop"))
        good += same
        print(f"[{i}] {'OK ' if same else 'BAD'} {dt:.1f}s")
        if not same:
            print("   got:", json.dumps(got))
            print("   exp:", json.dumps(exp))
    print(f"{good}/{sum(1 for c in cases if c.get('expect'))} correct, total {time.monotonic() - t0:.1f}s")


asyncio.run(main())
