"""Replay a Night file (like Night_Watch_Night_0.json) against a running service and diff the answers.

usage: python tools/replay.py <night.json> [base_url] [--fresh]
--fresh rewrites session_id so the same night can be replayed many times.
"""
import asyncio
import json
import sys
import time
import uuid

import httpx


def groups(deliveries):
    out, cur, key = [], [], None
    for d in deliveries:
        k = (d.get("wave"), d.get("block")) if d.get("wave") != "seq" else ("seq", id(d))
        if cur and k != key:
            out.append(cur)
            cur = []
        cur.append(d)
        key = k
    if cur:
        out.append(cur)
    return out


def diff(exp, got, path=""):
    errs = []
    if isinstance(exp, dict) and isinstance(got, dict):
        for k in exp:
            if k == "explanation":
                continue
            if k not in got:
                errs.append(f"{path}.{k}: missing (expected {exp[k]!r})")
            else:
                errs += diff(exp[k], got[k], f"{path}.{k}")
        return errs
    if exp != got or type(exp) is not type(got):
        errs.append(f"{path}: expected {exp!r} got {got!r}")
    return errs


async def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    fresh = "--fresh" in sys.argv
    night = json.load(open(args[0]))
    base = (args[1] if len(args) > 1 else "http://127.0.0.1:8000").rstrip("/")
    sid = f"{night['night']}-{uuid.uuid4().hex[:8]}" if fresh else None
    ok = bad = 0
    async with httpx.AsyncClient(timeout=10) as c:
        async def send(d, delay):
            await asyncio.sleep(delay)
            ev = dict(d["event"])
            if sid:
                ev["session_id"] = sid
            t0 = time.monotonic()
            r = await c.post(f"{base}/decide", json=ev)
            return d, r, time.monotonic() - t0
        for g in groups(night["deliveries"]):
            res = await asyncio.gather(*(send(d, i * 0.05) for i, d in enumerate(g)))
            for d, r, dt in res:
                body = r.json()
                errs = [] if r.status_code == d["status"] else [f"status {d['status']} != {r.status_code}"]
                errs += diff(d["body"], body)
                tag = "OK " if not errs else "BAD"
                ok += not errs
                bad += bool(errs)
                print(f"{tag} seq={d['event'].get('seq')} {d['event'].get('type')} {dt*1000:.0f}ms {body.get('decision', body.get('error'))}")
                for e in errs:
                    print("     ", e)
    print(f"\n{ok} ok, {bad} wrong")


asyncio.run(main())
