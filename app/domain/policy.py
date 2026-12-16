"""Rank clauses inside the single policy version selected by the business layer."""

import logging
from collections import Counter
from math import log1p
from functools import lru_cache




def tokenize(text):
    import jieba
    jieba.setLogLevel(logging.ERROR)
    return [
        t.lower()
        for t in jieba.cut_for_search(text, HMM=False)
        if t.strip() and t not in "，。！？的可以"
    ]


@lru_cache(maxsize=32)
def index(body, kind, days):
    docs = {
        "window": f"有效期和申请期限：自签收时间起 {days} 天内可申请，超过期限不能办理。",
        "condition": body + "。商品应保持全新，未穿过、未使用。",
        "exception": "定制商品、破损开裂、质量争议需转人工复核，创建工单。",
        "confirmation": "提交申请前需要本人确认。取消方案不会提交申请。",
        "progress": "已有售后申请时查询进度，不可重复申请。",
    }
    if kind == "return":
        docs["amount"] = (
            "退款金额按该件商品的实际支付金额计算。退货待审核，不代表退款到账。"
        )
        docs["inventory"] = "普通退货不占用库存，无需查询尺码。"
    else:
        docs["inventory"] = (
            "换货限同款同价的其他尺码。缺货或库存不足时不能换码，确认提交时再核验库存。"
        )
        docs["alternative"] = (
            "换货缺货时，用户可选择另外申请退货，需重新核对退货条件及确认。"
        )
    counts = [Counter(tokenize(x)) for x in docs.values()]
    df = Counter(word for doc in counts for word in doc)
    avg = sum(c.total() for c in counts) / len(counts)
    return docs, counts, df, avg


def search(row, query):
    docs, counts, df, avg = index(row["body"], row["kind"], row["days"])
    tokens = tokenize(query[:300])
    # Okapi BM25 with positive IDF. No native extensions loaded on MCP worker threads.
    scores = []
    for doc in counts:
        norm = 1.5 * (0.25 + 0.75 * doc.total() / avg)
        scores.append(
            sum(
                log1p((len(counts) - df[t] + 0.5) / (df[t] + 0.5))
                * 2.5
                * doc[t]
                / (doc[t] + norm)
                for t in tokens
                if t in doc
            )
        )
    pairs = sorted(zip(docs, scores), key=lambda x: (-x[1], x[0]))
    return [
        dict(id=row["id"] + "/" + k, text=docs[k]) for k, score in pairs if score > 0
    ][:3]
