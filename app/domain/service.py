"""Only the authenticated UI may call decide. Never expose it as an LLM tool."""

from datetime import datetime, timedelta
from uuid import uuid4
import json, hashlib


class Denied(ValueError):
    pass


def require(condition, reason):
    if not condition:
        raise Denied(reason)


def uid():
    return uuid4().hex


def digest(data):
    return hashlib.sha256(data.encode()).hexdigest()


def eligible(line, kind, unused, policy, now):
    require(line["status"] == "delivered", "NOT_DELIVERED")
    require(line["category"] == "normal" and policy, "MANUAL_REVIEW")
    require(unused is not None, "NEED_INFO")
    require(unused is True, "USED")
    elapsed = now - datetime.fromisoformat(line["delivered_at"])
    require(timedelta() <= elapsed <= timedelta(days=policy["days"]), "EXPIRED")


class Shop:
    def __init__(self, db, user, clock, approval_clock=None):
        self.approval_clock = approval_clock or clock
        self.db, self.user, self.clock = db, user, clock

    def thread(self):
        tid = uid()
        with self.db.tx() as q:
            q("INSERT INTO threads VALUES(?,?)", tid, self.user)
        return tid

    def _thread(self, q, tid):
        require(
            q(
                "SELECT * FROM threads WHERE id=? AND user_id=? FOR UPDATE",
                tid,
                self.user,
            ).fetchone(),
            "NOT_FOUND",
        )

    def _line(self, q, line_id):
        row = q(
            """SELECT l.*,o.placed_at,o.delivered_at,o.status FROM order_lines l
          JOIN orders o ON l.order_id=o.id WHERE l.id=? AND o.user_id=? FOR UPDATE""",
            line_id,
            self.user,
        ).fetchone()
        require(row, "NOT_FOUND")
        return dict(row)

    def _quote(self, q, line, kind, unused, size, reason, now):
        require(kind in ("return", "exchange", "ticket"), "BAD_KIND")
        require(type(reason) is str and len(reason) <= 200, "BAD_REASON")
        pid = target = None
        if kind == "ticket":
            require(reason.strip(), "NEED_REASON")
            require(
                not q(
                    "SELECT id FROM tickets WHERE line_id=? AND status='open'",
                    line["id"],
                ).fetchone(),
                "ALREADY_EXISTS",
            )
        else:
            require(
                not q(
                    "SELECT id FROM requests WHERE line_id=? AND status IN ('pending','approved','processing')",
                    line["id"],
                ).fetchone(),
                "ALREADY_EXISTS",
            )
            policies = q(
                "SELECT * FROM policies WHERE kind=? AND valid_from<=? AND valid_to>?",
                kind,
                line["placed_at"],
                line["placed_at"],
            ).fetchall()
            require(len(policies) == 1, "MANUAL_REVIEW")
            eligible(line, kind, unused, policies[0], now)
            pid = policies[0]["id"]
            if kind == "exchange":
                require(type(size) is int and "-" in line["sku"], "BAD_SIZE")
                target = line["sku"].rsplit("-", 1)[0] + "-" + str(size)
                require(target != line["sku"], "SAME_SIZE")
                require(
                    q(
                        "SELECT sku FROM inventory WHERE sku=? AND available>0", target
                    ).fetchone(),
                    "OUT_OF_STOCK",
                )
        return dict(
            user=self.user,
            line_id=line["id"],
            order_id=line["order_id"],
            version=line["version"],
            kind=kind,
            unused=unused,
            size=size,
            target=target,
            reason=reason,
            policy=pid,
            amount_cents=line["paid_cents"] if kind == "return" else 0,
        )

    def prepare(self, tid, line_id, kind, unused=None, size=None, reason=""):
        now = self.clock()
        with self.db.tx() as q:
            self._thread(q, tid)
            line = self._line(q, line_id)
            data = self._quote(q, line, kind, unused, size, reason, now)
            pid = uid()
            expiry = int(self.approval_clock().timestamp()) + 600
            body = json.dumps(
                dict(data, thread=tid, proposal_id=pid, expires=expiry), sort_keys=True
            )
            q(
                "UPDATE proposals SET state='superseded' WHERE thread_id=? AND state IN ('waiting','approve')",
                tid,
            )
            q(
                "INSERT INTO proposals VALUES(?,?,?,?,?,?,'waiting')",
                pid,
                tid,
                line_id,
                body,
                digest(body),
                expiry,
            )
            return dict(json.loads(body), digest=digest(body))

    def _proposal(self, q, tid, pid):
        self._thread(q, tid)
        row = q(
            "SELECT * FROM proposals WHERE id=? AND thread_id=? FOR UPDATE", pid, tid
        ).fetchone()
        require(row, "NOT_FOUND")
        require(digest(row["payload"]) == row["digest"], "TAMPERED")
        return row

    def decide(self, tid, pid, signature, choice):
        require(choice in ("approve", "reject"), "BAD_DECISION")
        with self.db.tx() as q:
            p = self._proposal(q, tid, pid)
            require(signature == p["digest"], "BAD_DIGEST")
            old = q(
                "SELECT decision FROM approvals WHERE proposal_id=?", pid
            ).fetchone()
            if old:
                require(old["decision"] == choice, "DECIDED")
                return choice
            ts = int(self.approval_clock().timestamp())
            require(p["state"] == "waiting" and ts < p["expires"], "STALE_PROPOSAL")
            q(
                "INSERT INTO approvals VALUES(?,?,?,?,?)",
                pid,
                self.user,
                signature,
                choice,
                ts,
            )
            q("UPDATE proposals SET state=? WHERE id=?", choice, pid)
            q("INSERT INTO events VALUES(?,?,?,?)", uid(), pid, choice, ts)
            return choice

    def _receipt(self, q, pid):
        for table in ("requests", "tickets"):
            r = q(f"SELECT * FROM {table} WHERE proposal_id=?", pid).fetchone()
            if r:
                return dict(r)

    def receipt(self, tid, pid):
        with self.db.tx() as q:
            self._proposal(q, tid, pid)
            return self._receipt(q, pid)

    def commit(self, tid, pid):
        with self.db.tx() as q:
            p = self._proposal(q, tid, pid)
            old = self._receipt(q, pid)
            if old:
                return old
            require(
                p["state"] == "approve"
                and q(
                    """SELECT * FROM approvals
              WHERE proposal_id=? AND user_id=? AND digest=? AND decision='approve'""",
                    pid,
                    self.user,
                    p["digest"],
                ).fetchone(),
                "NOT_APPROVED",
            )
            line = self._line(q, p["line_id"])
            now = self.clock()
            ts = int(self.approval_clock().timestamp())
            require(ts < p["expires"], "STALE_PROPOSAL")
            d = json.loads(p["payload"])
            require(d["version"] == line["version"], "STALE_PROPOSAL")
            fresh = self._quote(
                q, line, d["kind"], d["unused"], d["size"], d["reason"], now
            )
            require(
                dict(fresh, thread=tid, proposal_id=pid, expires=p["expires"]) == d,
                "STALE_PROPOSAL",
            )
            if d["kind"] == "ticket":
                q(
                    "INSERT INTO tickets VALUES(?,?,?,?,'open')",
                    uid(),
                    line["id"],
                    pid,
                    d["reason"],
                )
            else:
                if d["target"]:
                    require(
                        q(
                            "UPDATE inventory SET available=available-1 WHERE sku=? AND available>0",
                            d["target"],
                        ).rowcount
                        == 1,
                        "OUT_OF_STOCK",
                    )
                q(
                    "INSERT INTO requests VALUES(?,?,?,?,?,?,'pending')",
                    uid(),
                    line["id"],
                    pid,
                    d["kind"],
                    d["amount_cents"],
                    d["target"],
                )
                q("UPDATE order_lines SET version=version+1 WHERE id=?", line["id"])
            q("UPDATE proposals SET state='submitted' WHERE id=?", pid)
            q("INSERT INTO events VALUES(?,?,'submitted',?)", uid(), pid, ts)
            return self._receipt(q, pid)
