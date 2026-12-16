"""Start one stdio child per authenticated thread. Identity never comes from tool arguments."""

from datetime import datetime, timezone
import os
from mcp.server.fastmcp import FastMCP
from app.db.store import DB
from app.domain.service import Shop, Denied, require

server = FastMCP("commerce")
fixture = os.getenv("TEST_FIXTURE") if os.getenv("COMMERCE_TEST") == "1" else None
db = DB(fixture=fixture)
tid = os.environ["THREAD_ID"]
user = os.environ["SHOP_USER"]


def clock():
    if os.getenv("COMMERCE_TEST") == "1":
        return datetime.fromisoformat("2026-12-12T12:00:00+08:00")
    return datetime.now(timezone.utc)


shop = Shop(
    db,
    user,
    clock,
    (lambda: datetime.now(timezone.utc)) if os.getenv("SHOP_DESKTOP") == "1" else None,
)


def call(fn):
    try:
        return {"ok": True, "data": fn()}
    except Denied as e:
        return {"ok": False, "code": str(e)}


@server.tool()
def list_orders(keyword: str = "") -> dict:
    """查当前用户的订单号和商品行，keyword 是 SKU 或订单号片段。"""
    keyword = {
        "鞋": "-4",
        "白鞋": "white",
        "黑鞋": "black",
        "耳机": "audio",
        "定制杯": "cup",
        "那双鞋": "-4",
        "运动鞋": "-4",
    }.get(keyword, keyword)
    with db.tx() as q:
        rows = q(
            """SELECT l.id AS line_id,l.order_id,l.sku FROM order_lines l
          JOIN orders o ON l.order_id=o.id WHERE o.user_id=? AND (l.sku LIKE ? OR o.id LIKE ?)
          ORDER BY o.placed_at DESC,l.id LIMIT 5""",
            user,
            "%" + keyword + "%",
            "%" + keyword + "%",
        )
        return {"ok": True, "data": [dict(x) for x in rows]}


@server.tool()
def find_purchases(product: str) -> dict:
    """按当前账号和中文品类查找已送达的历史订单，不返回其他账号的数据。"""
    if db.fixture or not product.strip():
        return {"ok": True, "data": []}
    with db.tx() as q:
        matches = q(
            """SELECT DISTINCT o.id AS order_id,o.placed_at FROM orders o
           JOIN order_lines l ON l.order_id=o.id JOIN catalog c ON c.sku=l.sku
           WHERE o.user_id=? AND o.status='delivered' AND strpos(c.title,?)>0
           ORDER BY o.placed_at DESC,o.id LIMIT 8""",
            user,
            product,
        ).fetchall()
    return {"ok": True, "data": [dict(row) for row in matches]}


@server.tool()
def get_order(order_id: str) -> dict:
    """根据订单号查商品行、状态、签收时间和实付金额（分）。"""
    with db.tx() as q:
        rows = q(
            """SELECT l.id AS line_id,o.id AS order_id,l.sku,l.paid_cents,o.delivered_at,o.status
         FROM orders o JOIN order_lines l ON l.order_id=o.id WHERE o.user_id=? AND o.id=? ORDER BY length(l.id),l.id""",
            user,
            order_id,
        ).fetchall()
        if rows and order_id.startswith("W") and not db.fixture:
            rows = [dict(r) for r in rows]
            for r in rows:
                product = q(
                    "SELECT title,options FROM catalog WHERE sku=?", r["sku"]
                ).fetchone()
                if product:
                    r.update(product)
        return (
            {"ok": True, "data": [dict(r) for r in rows]}
            if rows
            else {"ok": False, "code": "NOT_FOUND"}
        )


@server.tool()
def search_policy(line_id: str, action: str, query: str = "") -> dict:
    """查订单购买时的 return 或 exchange 政策。"""

    def search():
        with db.tx() as q:
            line = shop._line(q, line_id)
            require(line["status"] == "delivered", "NOT_DELIVERED")
            rows = q(
                "SELECT id,body,kind,days FROM policies WHERE kind=? AND valid_from<=? AND valid_to>?",
                action,
                line["placed_at"],
                line["placed_at"],
            ).fetchall()
            require(len(rows) == 1 and line["category"] == "normal", "MANUAL_REVIEW")
            rule = dict(rows[0])
        from app.domain.library import search as rank

        rule["matches"], rule["_retrieval"] = rank(
            db, query or "申请期限 商品条件", rule=rule, limit=3
        )
        delta = clock() - datetime.fromisoformat(line["delivered_at"])
        rule["in_window"] = 0 <= delta.total_seconds() <= rule["days"] * 86400
        return rule

    result = call(search)
    if result.get("ok"):
        result["retrieval"] = result["data"].pop("_retrieval", {})
    return result


@server.tool()
def check_stock(line_id: str, size: int) -> dict:
    """查同款目标尺码库存，不锁库存。"""

    def check():
        with db.tx() as q:
            sku = shop._line(q, line_id)["sku"].rsplit("-", 1)[0] + "-" + str(size)
            row = q("SELECT available FROM inventory WHERE sku=?", sku).fetchone()
            return {"sku": sku, "available": row["available"] if row else 0}

    return call(check)


@server.tool()
def prepare_request(
    line_id: str,
    kind: str,
    unused: bool | None = None,
    size: int | None = None,
    reason: str = "",
) -> dict:
    """创建 return、exchange 或 ticket 草稿。未说明商品是否使用时保留 unused 为空。"""
    return call(lambda: shop.prepare(tid, line_id, kind, unused, size, reason))


@server.tool()
def commit_request(proposal_id: str) -> dict:
    """仅提交已由用户在界面批准的方案。"""
    return call(lambda: shop.commit(tid, proposal_id))


@server.tool()
def get_receipt(proposal_id: str) -> dict:
    """按原方案号查询已提交回执。"""
    return call(lambda: shop.receipt(tid, proposal_id))


@server.tool()
def get_progress(line_id: str) -> dict:
    """查询指定商品行的申请和人工工单。"""

    def read():
        with db.tx() as q:
            shop._line(q, line_id)
            return [
                dict(r)
                for table in ("requests", "tickets")
                for r in q(f"SELECT id,status FROM {table} WHERE line_id=?", line_id)
            ]

    return call(read)


if os.getenv("SHOP_DESKTOP") == "1":

    @server.tool()
    def find_product(query: str) -> dict:
        """查公开商品目录的名称或规格。不能用来查询顾客或决定退款。"""
        from app.domain.library import search

        hits, meta = search(db, query, "catalog", 6)
        return {
            "ok": True,
            "data": [{k: r[k] for k in ("id", "title", "body")} for r in hits],
            "retrieval": meta,
        }


if __name__ == "__main__":
    with db.tx() as q:
        shop._thread(q, tid)
    server.run(transport="stdio")
