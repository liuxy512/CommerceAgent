"""MCP workers query the shared desktop index, without receiving its cloud credentials."""

import os
import httpx
from app.domain.ranking import clauses, Lexical, rank, scrub
from app.domain.policy import search as policy_search


def search(db, query, scope="catalog", limit=5, rule=None):
    if rule is None and scope not in ("catalog", "reference"):
        raise ValueError("invalid collection")
    if rule is not None:
        scope = "policy/" + rule["id"]
    query = scrub(query)
    port = os.getenv("SHOP_WEB_PORT", "")
    if port.isdecimal() and os.getenv("SHOP_RAG_TOKEN"):
        try:
            r = httpx.post(
                f"http://127.0.0.1:{int(port)}/internal/retrieval",
                json={"text": query, "scope": scope, "limit": limit},
                headers={
                    "x-shop": "local",
                    "x-rag-token": os.environ["SHOP_RAG_TOKEN"],
                },
                timeout=9,
                trust_env=False,
            )
            r.raise_for_status()
            response = r.json()
            hits = response["items"]
            if any(h["scope"] != scope for h in hits):
                raise ValueError("scope mismatch")
            if rule is not None:
                verified = {x["id"]: x["body"] for x in clauses(rule)}
                if any(verified.get(h["id"]) != h["body"] for h in hits):
                    raise ValueError("outdated local policy")
                hits = [{"id": h["id"], "text": h["body"]} for h in hits]
            return hits, response["retrieval"]
        except (httpx.HTTPError, KeyError, ValueError, TypeError):
            pass
    meta = dict(mode="bm25", scope=scope, reason="bridge")
    if rule is not None:
        return policy_search(rule, query), meta
    with db.tx() as q:
        rows = [
            dict(r)
            for r in q(
                "SELECT id,scope,title,body,source FROM knowledge WHERE scope=? ORDER BY id",
                scope,
            )
        ]
    return rank(rows, query, Lexical(rows).search(query), [], limit), meta


def retrieve(db, query, scope="catalog", limit=5):
    return search(db, query, scope, limit)[0]
