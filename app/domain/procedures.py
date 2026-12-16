"""Learn when to try a compact catalog query first. Never store executable text."""

import re, time
from app.domain import preferences as p
from app.domain.episodes import event_id, DAY


def setup(q):
    q("""CREATE TABLE IF NOT EXISTS search_lessons(
      owner TEXT NOT NULL,eid TEXT NOT NULL,tid TEXT NOT NULL,at BIGINT NOT NULL,
      pattern TEXT NOT NULL,success INTEGER NOT NULL,PRIMARY KEY(owner,eid))""")
    q("CREATE INDEX IF NOT EXISTS lesson_lookup ON search_lessons(owner,pattern,at)")


def pattern(plan):
    title = plan.get("title")
    query = plan["query"]
    if (
        title not in p.NAMES
        or plan.get("follow")
        or p.BLOCK.search(query)
        or p.SKU.search(query)
    ):
        return ""
    keys = [k for k in p.LABELS if plan.get(k)]
    if not keys:
        return ""
    rest = query.replace(title, "")
    for k in keys:
        rest = rest.replace(plan[k], "")
    # Do not drop an unsupported requirement such as price, brand or size.
    if re.sub(
        "帮我|给我|推荐|请|想买|选购|查一下|看看|一款|一副|颜色|续航|防水|的|[ ，。！？?、,]",
        "",
        rest,
    ):
        return ""
    return title + " · " + "、".join(p.LABELS[k] for k in keys)


def lessons(db, user, tid="", now=None):
    now = int(time.time() if now is None else now)
    counts = {}
    blocked = set()
    with db.tx() as q:
        for row in q(
            "SELECT tid,pattern,success FROM search_lessons WHERE owner=? AND at>? AND at<=? ORDER BY at DESC,success ASC",
            user,
            now - 14 * DAY,
            now,
        ):
            key = row["pattern"]
            if not row["success"]:
                blocked.add(key)
            elif key not in blocked and row["tid"] != tid:
                counts.setdefault(key, set()).add(row["tid"])
    return {k: len(v) for k, v in counts.items() if len(v) >= 2}


def plan_search(db, user, tid, plan, now=None):
    key = pattern(plan)
    if not key:
        return
    compact = " ".join([plan["title"]] + [plan[k] for k in p.LABELS if plan.get(k)])
    if compact == plan["query"]:
        return
    plan["lesson_key"] = key
    count = lessons(db, user, tid, now).get(key)
    if count:
        plan["first_query"] = compact
        plan["supports"] = count


def observe(db, user, tid, mid, result, now=None):
    trace = result.get("trace", [])
    if (
        not trace
        or result.get("card")
        or any(t.get("name") != "find_product" or t.get("code") != "OK" for t in trace)
    ):
        return
    first = trace[0]
    key = first.get("lesson_key")
    if not key:
        return
    attempt = (
        first
        if first.get("supports")
        else trace[-1]
        if len(trace) == 2 and first.get("retry") == trace[-1].get("search_query")
        else None
    )
    if not attempt:
        return
    shown = attempt.get("shown", [])
    success = bool(
        shown
        and set(shown) <= set(attempt.get("selected", []))
        and set(shown) <= set(attempt.get("cards", []))
        and all(s in result["answer"].upper() for s in shown)
    )
    if not success and attempt.get("selected"):
        return
    now = int(time.time() if now is None else now)
    with db.tx() as q:
        q("DELETE FROM search_lessons WHERE owner=? AND at<=?", user, now - 14 * DAY)
        q(
            "INSERT INTO search_lessons VALUES(?,?,?,?,?,?) ON CONFLICT DO NOTHING",
            user,
            event_id(tid, mid),
            tid,
            now,
            key,
            int(success),
        )


def clear(db, user):
    with db.tx() as q:
        q("DELETE FROM search_lessons WHERE owner=?", user)
