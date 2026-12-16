"""Compact observations for model calls. A model proposal never commits a request."""

import time
from collections import Counter


def setup(q):
    q("""CREATE TABLE IF NOT EXISTS decision_lessons(
        owner TEXT NOT NULL, tid TEXT NOT NULL, pid TEXT PRIMARY KEY,
        context TEXT NOT NULL, outcome TEXT NOT NULL, at BIGINT NOT NULL)""")
    q(
        "CREATE INDEX IF NOT EXISTS decision_lookup ON decision_lessons(owner,context,at)"
    )


def context(gate, trace):
    if gate.readonly or not gate.exchange or not gate.size:
        return ""
    stock = gate.stock(trace)
    if stock is None:
        return ""
    return ("conditional" if gate.fallback else "exchange") + (
        ":empty" if stock == 0 else ":available"
    )


def learn(db, user, tid, card, trace, choice, receipt, now=None):
    if choice != "approve" or not receipt or not receipt.get("id") or not db:
        return
    if receipt.get("proposal_id") != card.get("proposal_id") or receipt.get(
        "line_id"
    ) != card.get("line_id"):
        return
    kind = card.get("kind")
    if kind not in ("return", "exchange"):
        return
    event = next(
        (
            r
            for r in reversed(trace)
            if r.get("name") == "prepare_request"
            and r.get("code") == "OK"
            and r.get("args", {}).get("line_id") == card.get("line_id")
            and r["args"].get("kind") == kind
        ),
        None,
    )
    if not event or not event.get("decision_context"):
        return
    ctx = event["decision_context"]
    if (ctx, kind) not in {
        ("conditional:empty", "return"),
        ("conditional:available", "exchange"),
        ("exchange:available", "exchange"),
    }:
        return
    at = int(time.time() if now is None else now)
    with db.tx() as q:
        q("DELETE FROM decision_lessons WHERE owner=? AND at<=?", user, at - 14 * 86400)
        q(
            "INSERT INTO decision_lessons VALUES(?,?,?,?,?,?) ON CONFLICT DO NOTHING",
            user,
            tid,
            card["proposal_id"],
            ctx,
            kind,
            at,
        )


def recall(db, user, tid, ctx, now=None):
    if not db or not ctx:
        return None
    at = int(time.time() if now is None else now)
    with db.tx() as q:
        rows = q(
            """SELECT outcome,count(DISTINCT tid) AS n FROM decision_lessons
            WHERE owner=? AND tid<>? AND context=? AND at>? AND at<=? GROUP BY outcome""",
            user,
            tid,
            ctx,
            at - 14 * 86400,
            at,
        ).fetchall()
    if len(rows) == 1 and rows[0]["n"] >= 2:
        return dict(context=ctx, approved=rows[0]["outcome"], sessions=rows[0]["n"])


def clear(db, user):
    with db.tx() as q:
        q("DELETE FROM decision_lessons WHERE owner=?", user)


def tools_for(gate, trace, permitted):
    active = set(permitted)
    if any(t["name"] == "get_order" and t["code"] == "NOT_FOUND" for t in trace):
        return set()
    if gate.exchange and (gate.size is None or gate.stock(trace) is None):
        active.discard("prepare_request")
    for name, count in Counter(
        t["name"] for t in trace if t["code"] in ("TIMEOUT", "UNAVAILABLE")
    ).items():
        if count >= 2:
            if name == "check_stock" and gate.exchange and gate.stock(trace) is None:
                return set()
            active.discard(name)
    return active


def observe(gate, trace, ref, active, experience):
    return dict(
        authorized=sorted(gate.kinds),
        readonly=gate.readonly,
        conditional_return=gate.fallback,
        size=gate.size,
        available=gate.stock(trace),
        unused=ref.get("unused"),
        tools=sorted(active),
        facts=[
            dict(
                tool=t["name"],
                code=t["code"],
                **{k: t[k] for k in ("policy_id", "days", "record_count") if k in t},
            )
            for t in trace[-8:]
        ],
        recoverable=[
            dict(tool=t["name"], status="未核实", read_attempts_left=1)
            for t in trace[-1:]
            if t["code"] in ("TIMEOUT", "UNAVAILABLE")
            and t["name"] in active
            and t["name"] != "prepare_request"
        ],
        history=experience,
    )


def record(run, obs, calls):
    proposed = []
    for c in calls:
        args = c.get("args", {})
        proposed.append(
            dict(
                tool=c["name"],
                **{
                    k: args[k]
                    for k in ("kind", "size", "action")
                    if k in args and isinstance(args[k], (str, int))
                },
            )
        )
    step = proposed[0]["tool"] if proposed else "respond"
    todo = list((run.plan or {}).get("steps", []))
    for f in obs["facts"]:
        if f["code"] == "OK" and f["tool"] in todo:
            todo.remove(f["tool"])
    target = next(
        (
            c.get("kind") or c.get("action")
            for c in proposed
            if c["tool"] in ("prepare_request", "search_policy")
        ),
        None,
    )
    before = next(
        (r["target"] for r in reversed(run.decisions) if r.get("target")), None
    )
    if not before:
        before = {"换货": "exchange", "退货": "return"}.get(
            (run.plan or {}).get("goal")
        )
    run.decisions.append(
        dict(
            observation=obs,
            proposal=proposed or [{"tool": "respond"}],
            target=target,
            remaining=todo,
            changed=bool(target and before and target != before),
            deviation=bool(todo and step != todo[0]),
            blocked=[],
        )
    )


def block(run, reason):
    if run.decisions:
        run.decisions[-1]["blocked"].append(reason)
    run.note(reason)
