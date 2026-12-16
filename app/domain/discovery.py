"""Thread-local product constraints and bounded local relevance feedback."""

import math
import re
import time

import httpx

from app.db.open_data import NAMES
from app.domain.ranking import COLOR, HOURS, SKU, doc_text, fits, scrub

from app.model import MODEL_ID
ATTR = re.compile(r"IPX\d+", re.IGNORECASE)
FOLLOW = re.compile(
    r"那|这个|这款|它|上一款|刚才|第[一二三123]|续航|防水|颜色|改成|换成|还有|小时|色的"
)
BLOCK = re.compile(
    r"订单|下单|买过|买的|退货|售后|工单|换货|退钱|退款|赔偿|维修|发票|投诉|包裹|物流|收货|签收|退掉|帮我退|申请退|进度|换码|转人工|退换|实付|上次买|没用过|没穿|未使用|已使用|质量问题|坏了|申请|退一下|想退|要退|换一下|想换货|查一下我|之前买"
)
ASK = re.compile(
    r"店里|店铺有|有没有|有卖|有什么|哪款|哪种|什么产品|推荐|规格|参数|想买|选购|选什么|买什么|商品目录|想找|用什么|快没电|没电了|适合|什么好|哪种好|需要|想要|买一个|找个|有吗"
)


def resolve(text, previous):
    q = scrub(text)
    old = previous if previous and previous.get("expires", 0) > time.time() else {}
    title = next((x for x in sorted(NAMES, key=len, reverse=True) if x in q), "")
    if re.search(r"骑.+保护|用什么保护|给.+充电|没电|用来装|搭配什么", q):
        title = ""
    if (
        not old
        and not title
        and not SKU.search(q)
        and re.fullmatch(
            r"(那|换成|改成)?(这个|这款|它|第[一二三123]款|[黑白红蓝灰绿粉黄]色的?)(呢|有吗|怎么样)?[？?。]?",
            q,
        )
    ):
        return {"clarify": True, "missing": True}
    follow = bool(
        old
        and not title
        and not SKU.search(q)
        and (FOLLOW.search(q) or COLOR.search(q))
    )
    if BLOCK.search(text) or not (follow or title or ASK.search(q) or SKU.search(q)):
        return None
    if follow:
        title = old["title"]
        position = re.search(r"第([一二三123])(?:个|件|款|种|副)?", q)
        if position or (
            re.search("这个|这款|它|刚才那款", q)
            and not COLOR.search(q)
            and not HOURS.search(q)
        ):
            pos = "一二三123".index(position[1]) % 3 if position else 0
            if pos >= len(old["ids"]) or (not position and len(old["ids"]) != 1):
                return {"clarify": True}
            q = old["ids"][pos] + " " + q
    carry = old if follow else {}
    attrs = {}
    for key, pat in (("color", COLOR), ("hours", HOURS), ("ip", ATTR)):
        m = pat.search(q)
        attrs[key] = m[0] if m else carry.get(key, "")
        if re.search(
            {
                "color": "颜色不限|不限颜色|任何颜色",
                "hours": "续航不限|不限续航",
                "ip": "防水不限|不限防水",
            }[key],
            q,
        ):
            attrs[key] = ""
        if key == "hours" and m and re.search("至少|以上|不少于", q):
            attrs[key] = "至少" + m[0]
    query = (
        " ".join(x for x in (title, *attrs.values(), *SKU.findall(q)) if x)
        if title
        else q
    )
    if title and not follow and not SKU.search(q):
        query = q
    return dict(query=query, follow=follow, title=title, **attrs)


def eligible(plan, rows):
    result = []
    for row in rows:
        if plan["title"] and row["title"].split()[0] != plan["title"]:
            continue
        if plan["ip"] and plan["ip"].upper() not in ATTR.findall(row["body"].upper()):
            continue
        if fits(plan["query"], dict(row, scope="catalog")):
            result.append(row)
    return result


def remember(plan, rows):
    return {
        **({"basis": plan["basis"]} if "basis" in plan else {}),
        **{k: plan[k] for k in ("color", "hours", "ip")},
        "title": rows[0]["title"].split()[0] if rows else plan["title"],
        "ids": [r["id"] for r in rows],
        "expires": time.time() + 900,
    }


def score(client, query, row):
    body = doc_text(dict(row, scope="catalog"))
    prompt = (
        '<|im_start|>system\nJudge whether the Document meets the requirements based on the Query and the Instruct provided. Note that the answer can only be "yes" or "no".<|im_end|>\n<|im_start|>user\n'
        "<Instruct>: Given a shopping request, retrieve a product that directly satisfies the request.\n<Query>: "
        + query.replace("<", "")
        + "\n<Document>: "
        + body
        + "<|im_end|>\n<|im_start|>assistant\n<think>\n\n</think>\n\n"
    )
    response = (
        client.post(
            "http://127.0.0.1:11434/api/generate",
            json={
                "model": MODEL_ID,
                "prompt": prompt,
                "raw": True,
                "stream": False,
                "logprobs": True,
                "top_logprobs": 20,
                "options": {"num_predict": 1, "num_ctx": 8192, "temperature": 0},
            },
        )
        .raise_for_status()
        .json()
    )
    probs = {x["token"]: x["logprob"] for x in response["logprobs"][0]["top_logprobs"]}
    return 1 / (1 + math.exp(probs["no"] - probs["yes"]))


def rerank(query, rows):
    if not rows or SKU.search(query):
        return rows, {}, "exact" if rows else "empty"
    start = time.monotonic()
    try:
        with httpx.Client(timeout=12, trust_env=False) as c:
            scores = {}
            for row in rows[:6]:
                if time.monotonic() - start > 15:
                    raise TimeoutError()
                scores[row["id"]] = score(c, query, row)
        return sorted(rows[:6], key=lambda r: -scores[r["id"]]), scores, "qwen"
    except (
        httpx.HTTPError,
        KeyError,
        TypeError,
        ValueError,
        IndexError,
        ArithmeticError,
        TimeoutError,
    ):
        return rows, {}, "rrf"


def expand(plan):
    # An explicit product or SKU must never be silently replaced.
    if SKU.search(plan["query"]):
        return ""
    if plan["title"]:
        # Keep explicit attributes in the search if there are several constraints.
        # A single restrictive filter may hide relevant variants from the initial top-k.
        compact = " ".join(
            x for x in (plan["title"], plan["color"], plan["hours"], plan["ip"]) if x
        )
        return compact if compact != plan["query"] else plan["title"]
    try:
        response = (
            httpx.post(
                "http://127.0.0.1:11434/api/chat",
                trust_env=False,
                timeout=12,
                json={
                    "model": MODEL_ID,
                    "stream": False,
                    "think": False,
                    "options": {"num_ctx": 8192, "temperature": 0, "num_predict": 32},
                    "format": {"type": "string", "enum": [*NAMES, "无匹配"]},
                    "messages": [
                        {
                            "role": "system",
                            "content": "根据顾客的实际用途选择最合适的一种商品。没有合适商品选无匹配。目录："
                            + "、".join(NAMES),
                        },
                        {"role": "user", "content": plan["query"]},
                    ],
                },
            )
            .raise_for_status()
            .json()
        )
        name = response["message"]["content"].strip().strip('"')
        return name if name in NAMES else ""
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        return ""


async def retrieve(plan, lookup):
    import asyncio

    query = plan.get("first_query", plan["query"])
    for attempt in range(2):
        hits, trace = await lookup(query)
        if not attempt and plan.get("lesson_key"):
            trace.update(
                lesson_key=plan["lesson_key"], supports=plan.get("supports", 0)
            )
        rows = eligible(plan, hits)
        start = time.monotonic()
        ordered, scores, mode = await asyncio.to_thread(rerank, plan["query"], rows)
        trace.update(
            search_query=query,
            follow=plan["follow"],
            attempt=attempt + 1,
            ranker=mode,
            rank_model=MODEL_ID if mode == "qwen" else None,
            scores=scores,
            rank_ms=round((time.monotonic() - start) * 1000),
        )
        specific = bool(plan["title"] or SKU.search(plan["query"]))
        if ordered and (
            specific
            or (scores and max(scores.values()) >= 0.35)
            or (
                not scores
                and mode == "rrf"
                and trace.get("retrieval", {}).get("dense", 0)
            )
        ):
            if not specific:
                ordered = [x for x in ordered if x["title"] == ordered[0]["title"]]
            selected = ordered[:3]
            trace["selected"] = [x["id"] for x in selected]
            return selected
        if attempt or SKU.search(query):
            break
        new = (
            plan["query"]
            if plan.get("first_query")
            else await asyncio.to_thread(expand, plan)
        )
        if not new or new == query:
            break
        query = new
        trace["retry"] = new
    return []
