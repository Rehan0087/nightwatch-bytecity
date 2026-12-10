"""Per-night state, ordering, idempotency and the decision pipeline (Problem Statement §6, §8, §10)."""
import asyncio
import json
import logging
import time

from . import compiler
from .facts import FactContext, cond_facts, eval_cond, to_json, KNOWN_FACTS
from .validation import MONEY, MONEY_IN, MONEY_OUT, ApiError, parse_ts

log = logging.getLogger("engine")

ACK = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}
SEVERITY = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}
COMPILE_WAIT_S = 6.5  # how long SESSION_START / RULES_UPDATE wait for the compiler before ACKing anyway
COMPILE_DEADLINE_S = 7.0  # after this, events stop waiting and use the previous ruleset (8 s grader timeout)
SESSION_TTL_S = 12 * 3600  # keep finished nights around so late duplicates still get their first answer


def canon(ev: dict) -> str:
    """Payload identity for duplicate detection. received_at is network metadata, not payload."""
    return json.dumps({k: v for k, v in ev.items() if k != "received_at"}, sort_keys=True,
                      separators=(",", ":"), ensure_ascii=False)


class Ruleset:
    """A ruleset whose compilation may still be running. Falls back to `prev` if it fails."""

    def __init__(self, raw: dict, prev: "Ruleset | None"):
        self.raw = raw
        self.prev = prev
        self.default = (raw.get("default") if isinstance(raw, dict) else None) or {
            "decision": "APPROVE", "reason": "NONE"}
        self.created = time.monotonic()
        self.task = asyncio.ensure_future(compiler.compile_ruleset(raw))
        self.task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)

    async def resolve(self) -> dict:
        try:
            left = max(0.05, self.created + COMPILE_DEADLINE_S - time.monotonic())
            return await asyncio.wait_for(asyncio.shield(self.task), left)
        except Exception as e:
            log.error("ruleset failed to compile: %r", e)
            if self.prev is not None:
                return await self.prev.resolve()
            return {"default": self.default, "rules": []}


class Session:
    def __init__(self, sid: str, start_ev: dict):
        cfg = start_ev["config"]
        self.sid = sid
        self.cfg = cfg
        self.gap_ms = cfg.get("gap_timeout_ms", 1500)
        self.capacity = cfg["hold_capacity_per_hour"]
        self.available = {a["account_id"]: a["balance"] for a in cfg["accounts"]}
        self.frozen: set[str] = set()
        self.next_seq = 1
        self.pending: dict[int, tuple[dict, str, asyncio.Future]] = {}
        self.responses: dict[int, tuple[int, dict, str]] = {}  # seq -> (status, body, canon)
        self.given_up: set[int] = set()
        self.history: list[dict] = []
        self.events_by_seq: dict[int, dict] = {}
        self.holds: dict[int, dict] = {}  # seq -> {account, amount, internal_to, open}
        self.holds_per_hour: dict[str, int] = {}
        self.confirmed_fraud: set[str] = set()
        self.ruleset: Ruleset | None = None
        self.lock = asyncio.Lock()
        self.gap_task: asyncio.Task | None = None
        self.gap_target: int | None = None
        self.touched = time.monotonic()
        self.ended = False

    # ------------------------------------------------------------ intake

    async def submit(self, ev: dict) -> tuple[int, dict]:
        self.touched = time.monotonic()
        seq = ev["seq"]
        c = canon(ev)
        if seq in self.responses:
            status, body, c0 = self.responses[seq]
            if c0 != c:
                return 409, {"error": "PAYLOAD_MISMATCH"}
            return status, body
        if seq in self.pending:
            ev0, c0, fut = self.pending[seq]
            if c0 != c:
                return 409, {"error": "PAYLOAD_MISMATCH"}
            return await asyncio.shield(fut)
        if seq in self.given_up or seq < self.next_seq:
            return 409, {"error": "STALE_SEQ"}
        fut = asyncio.get_running_loop().create_future()
        self.pending[seq] = (ev, c, fut)
        await self._drain()
        return await asyncio.shield(fut)

    async def _drain(self):
        async with self.lock:
            while self.next_seq in self.pending:
                seq = self.next_seq
                ev, c, fut = self.pending[seq]
                try:
                    status, body = await self._process(ev)
                except Exception:  # never let one event kill the night
                    log.exception("processing failed for %s seq %s", self.sid, seq)
                    status, body = 200, dict(ACK)
                self.responses[seq] = (status, body, c)
                del self.pending[seq]
                self.next_seq = seq + 1
                if not fut.done():
                    fut.set_result((status, body))
            self._arm_gap_timer()

    def _arm_gap_timer(self):
        if self.pending and self.next_seq not in self.pending:
            if self.gap_task is None or self.gap_task.done() or self.gap_target != self.next_seq:
                if self.gap_task is not None and not self.gap_task.done():
                    self.gap_task.cancel()
                self.gap_target = self.next_seq
                self.gap_task = asyncio.ensure_future(self._gap_wait(self.next_seq))
        elif self.gap_task is not None and not self.gap_task.done():
            self.gap_task.cancel()
            self.gap_task = None

    async def _gap_wait(self, target: int):
        try:
            await asyncio.sleep(self.gap_ms / 1000)
        except asyncio.CancelledError:
            return
        async with self.lock:
            if self.next_seq != target or target in self.pending or not self.pending:
                pass
            else:
                first = min(self.pending)
                for s in range(self.next_seq, first):
                    self.given_up.add(s)
                log.info("%s gave up seqs %s..%s", self.sid, self.next_seq, first - 1)
                self.next_seq = first
        if self.gap_task is asyncio.current_task():
            self.gap_task = None
        await self._drain()

    # ------------------------------------------------------------ processing

    async def _process(self, ev: dict) -> tuple[int, dict]:
        etype = ev["type"]
        t = parse_ts(ev["ts"])
        if etype == "SESSION_START":
            self.ruleset = Ruleset(self.cfg.get("rules") or {}, None)
            await self._wait_compile()
        elif etype == "RULES_UPDATE":
            self.ruleset = Ruleset(ev["rules"], self.ruleset)
            await self._wait_compile()
        elif etype == "SESSION_END":
            self.ended = True
        elif etype == "ANALYST_VERDICT":
            self._verdict(ev)

        if etype in MONEY:
            status, body = await self._money(ev, t)
        else:
            status, body = 200, dict(ACK)
        self.history.append({"ev": ev, "t": t, "seq": ev["seq"]})
        self.events_by_seq[ev["seq"]] = ev
        return status, body

    async def _wait_compile(self):
        try:
            await asyncio.wait_for(asyncio.shield(self.ruleset.task), COMPILE_WAIT_S)
        except Exception:
            pass

    def _verdict(self, ev: dict):
        ref = ev["ref_seq"]
        verdict = ev["verdict"]
        hold = self.holds.get(ref)
        if hold is not None and hold["open"]:
            hold["open"] = False
            if verdict == "FRAUD":
                self.available[hold["account"]] += hold["amount"]
            else:
                to = hold["internal_to"]
                if to is not None and to in self.available:
                    self.available[to] += hold["amount"]
        ref_ev = self.events_by_seq.get(ref)
        if verdict == "FRAUD" and ref_ev is not None and ref_ev.get("type") == "TRANSFER":
            payee = (ref_ev.get("counterparty") or {}).get("account_id")
            if payee is not None:
                self.confirmed_fraud.add(payee)

    async def _money(self, ev: dict, t: int) -> tuple[int, dict]:
        etype = ev["type"]
        acct = ev["account_id"]
        amount = ev["amount"]
        if etype in MONEY_IN:
            self.available[acct] += amount
            return 200, {"decision": "APPROVE", "reason_codes": ["NONE"], "matched_rules": [],
                         "actions": [], "balance_after": self.available[acct], "facts": {},
                         "explanation": f"Incoming {etype} of {amount} Taka credited; no rules apply to money coming in."}
        if acct in self.frozen:
            return 200, {"decision": "DECLINE", "reason_codes": ["ACCOUNT_FROZEN"], "matched_rules": [],
                         "actions": [], "balance_after": self.available[acct], "facts": {},
                         "explanation": f"Account {acct} is frozen; every outgoing payment is declined."}
        if self.available[acct] < amount:
            return 200, {"decision": "DECLINE", "reason_codes": ["INSUFFICIENT_FUNDS"], "matched_rules": [],
                         "actions": [], "balance_after": self.available[acct], "facts": {},
                         "explanation": f"Available balance {self.available[acct]} is lower than the amount {amount}."}

        # Step 4: rule engine
        rs = await self.ruleset.resolve() if self.ruleset else {"default": {"decision": "APPROVE", "reason": "NONE"}, "rules": []}
        ctx = FactContext(ev, t, self.history, self.available[acct], self.confirmed_fraud)
        fact_names: list[str] = []
        for r in rs["rules"]:
            cond_facts(r["when"], fact_names)
        facts = {n: to_json(ctx.get(n)) for n in fact_names
                 if not n.startswith("event.") and n in KNOWN_FACTS}

        matched = []
        for r in rs["rules"]:
            if eval_cond(r["when"], ctx):
                matched.append(r)
                if r["stop"]:
                    break
        if matched:
            decision = max((r["decision"] for r in matched), key=lambda d: SEVERITY[d])
            reasons = []
            for r in matched:
                if r["reason"] not in reasons:
                    reasons.append(r["reason"])
            if len(reasons) > 1 and "NONE" in reasons:
                reasons.remove("NONE")
        else:
            decision = rs["default"].get("decision", "APPROVE")
            reasons = [rs["default"].get("reason", "NONE")]
        matched_ids = [r["id"] for r in matched]

        # Step 5: hold capacity
        why = ""
        if decision == "HOLD":
            hour = ev["ts"][:13]
            used = self.holds_per_hour.get(hour, 0)
            if used >= self.capacity:
                decision = "APPROVE"
                reasons = ["HOLD_CAPACITY_EXCEEDED"]
                why = f" Hold capacity of {self.capacity} for this hour is used up, so it is approved."
            else:
                self.holds_per_hour[hour] = used + 1

        # Step 6: freeze
        actions = []
        if decision == "DECLINE" and any(r["decision"] == "DECLINE" and r["freeze"] for r in matched):
            actions = [{"type": "FREEZE", "account_id": acct}]
            self.frozen.add(acct)

        # Step 7: apply money
        internal_to = None
        if etype == "TRANSFER" and ev.get("rail") == "INTERNAL":
            internal_to = (ev.get("counterparty") or {}).get("account_id")
        if decision == "APPROVE":
            self.available[acct] -= amount
            if internal_to is not None and internal_to in self.available:
                self.available[internal_to] += amount
        elif decision == "HOLD":
            self.available[acct] -= amount
            self.holds[ev["seq"]] = {"account": acct, "amount": amount, "internal_to": internal_to, "open": True}

        if matched_ids:
            expl = f"{decision} by {', '.join(matched_ids)} ({', '.join(reasons)})"
        else:
            expl = f"{decision} by default rule ({', '.join(reasons)}); no rule matched"
        if facts:
            expl += "; facts: " + ", ".join(f"{k}={json.dumps(v)}" for k, v in facts.items())
        expl += "." + why
        return 200, {"decision": decision, "reason_codes": reasons, "matched_rules": matched_ids,
                     "actions": actions, "balance_after": self.available[acct], "facts": facts,
                     "explanation": expl}


class Registry:
    def __init__(self):
        self.sessions: dict[str, Session] = {}

    async def handle(self, ev: dict) -> tuple[int, dict]:
        sid = ev["session_id"]
        s = self.sessions.get(sid)
        etype = ev["type"]
        if s is None:
            if etype != "SESSION_START":
                raise ApiError(400, "UNKNOWN_SESSION")
            s = Session(sid, ev)
            self.sessions[sid] = s
            self._gc()
        if etype in MONEY:
            if ev["account_id"] not in s.available:
                raise ApiError(400, "UNKNOWN_ACCOUNT")
            if etype == "TRANSFER" and ev.get("rail") == "INTERNAL":
                if ev["counterparty"]["account_id"] not in s.available:
                    raise ApiError(400, "UNKNOWN_ACCOUNT")
        return await s.submit(ev)

    def _gc(self):
        now = time.monotonic()
        dead = [k for k, s in self.sessions.items() if now - s.touched > SESSION_TTL_S]
        for k in dead:
            del self.sessions[k]
