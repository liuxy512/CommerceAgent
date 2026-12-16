"""Order references are hints. A hint never authorizes an operation."""

import re
import time
from .binding import requested_ids, unused_fact, bind_line, SEALED

WINDOW = 30 * 60
RETENTION = 30 * 86400
SAVED = re.compile(
    r"上次(?:记住|保存|说|提到|查)?的?(?:那|这)?(?:笔|个)?(?:订单|单)|(?:记住|保存|收藏)的(?:那|这)?(?:笔|个)?(?:订单|单)"
)
OTHER = re.compile(
    r"另一|另外|其他|别的|换一单|换个订单|不是这|上一单|下一单|[A-Za-z]\d{2,}|\d{5,}"
)
FOLLOW = re.compile(
    r"这单|这笔|那单|那笔|这件|这双|它|刚才|继续|前面|刚刚|这个订单|那个订单|多少钱|多少元|实付|价格|金额|状态|进度|签收|物流|退|换|工单|售后|转人工|用过|用了|使用|穿过|穿了|试穿|全新|开封|拆封|没穿|没用"
)
UNCERTAIN = re.compile(
    r"不确定|不清楚|不知道|是否|不记得|记不清|用没用|用过没|穿没穿|不一定|并非全新|不是全新|不是没|并非没|如果|假如|假设|没用过吗|未使用吗|已拆封|拆开过|已经开封|记错了|不再全新"
)
ANSWER = re.compile(
    r"(?:商品|东西|我|还|确实|完全|一直|是|的|，|,|。|！|!|\s)*(?:没(?:有)?用过|还没用|没(?:有)?穿过|没穿|未穿|没(?:有)?使用过|未使用过?|全新|没拆封|未开封)(?:的|过|，|,|。|！|!|\s)*"
)
NEGATIVE = re.compile(
    r"不退|不用退|别退|无需退|不要|先不|暂不|算了|取消|只查|不想|先别|别办"
)


def setup(q):
    q("""CREATE TABLE IF NOT EXISTS remembered_orders(
        user_id TEXT PRIMARY KEY, order_id TEXT NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
        expires BIGINT NOT NULL)""")


def pinned(db, user):
    with db.tx() as q:
        now = int(time.time())
        q("DELETE FROM remembered_orders WHERE user_id=? AND expires<=?", user, now)
        row = q(
            """SELECT p.order_id FROM remembered_orders p JOIN orders o
            ON o.id=p.order_id AND o.user_id=p.user_id WHERE p.user_id=? AND p.expires>?""",
            user,
            now,
        ).fetchone()
        return row["order_id"] if row else None


def pin(db, user, oid):
    with db.tx() as q:
        if oid is None:
            q("DELETE FROM remembered_orders WHERE user_id=?", user)
            return
        owned = q(
            "SELECT id FROM orders WHERE user_id=? AND id=?", user, oid
        ).fetchone()
        if not owned:
            raise ValueError("未核实订单归属")
        q(
            """INSERT INTO remembered_orders(user_id,order_id,expires) VALUES(?,?,?)
             ON CONFLICT(user_id) DO UPDATE SET order_id=excluded.order_id,expires=excluded.expires""",
            user,
            oid,
            int(time.time()) + RETENTION,
        )


def active(ctx, now=None):
    now = time.time() if now is None else now
    return ctx if ctx and now < ctx["expires"] else {}


def fact(text, oid, old):
    if UNCERTAIN.search(text) or re.search(
        r"不是.{0,5}(?:没|未)拆|(?:没|未)拆.{0,4}(?:吗|[?？])", text
    ):
        return None
    if re.search(r"没(?:有)?(?:穿|用|使用)过(?:吗|[?？])",text):
        return None
    explicit = unused_fact([text], oid)
    if explicit is not None:
        return explicit
    if re.search(r"使用了|用了一|穿了|已用|用完|试过了|用了|用了一次", text):
        return False
    if re.search(r"没用[，。！,\s]|没用$|没开封|未拆封", text):
        return True
    return old.get("unused")


def resolve(text, ctx, saved=None):
    old = active(ctx)
    ids = requested_ids(text)
    source = "explicit"
    if not ids:
        if SAVED.search(text):
            source = "saved"
            if saved:
                ids = {saved}
        elif OTHER.search(text):
            source = "reset"
        elif old and (FOLLOW.search(text) or SEALED.search(text)):
            ids = {old["order"]}
            source = "thread"
        else:
            source = "none"
    oid = next(iter(ids)) if len(ids) == 1 else None
    same = bool(oid and old.get("order") == oid and source != "saved")
    previous = old if same else {}
    unused = fact(text, oid, previous) if oid else None
    resume = bool(
        previous.get("await_return")
        and unused is True
        and ANSWER.fullmatch(
            re.sub(
                r"全新[，,、\s]*(?:未使用过?|没用过|未开封|没拆封)",
                "全新",
                SEALED.sub("没拆封", text.strip()),
            )
        )
    )
    return dict(
        ids=ids, order=oid, source=source, same=same, unused=unused, resume=resume
    )


def context_message(text, ref):
    if not ref["order"] or not (ref["same"] or ref["source"] == "saved"):
        return text
    status = {
        True: "顾客说明商品未使用",
        False: "顾客说明已使用",
        None: "商品使用情况未知",
    }[ref["unused"]]
    extra = (
        "顾客正在补充退货所需信息，请继续办理退货并生成待确认方案。"
        if ref["resume"]
        else ""
    )
    return f"当前订单 {ref['order']}，{status}。请用 get_order 重新核验。{extra}\n顾客本轮消息：{text}"


def product_conflict(text, row):
    """Disallow carrying an order into a reference to a different product."""
    from app.db.open_data import NAMES

    aliases = {
        "白鞋": "white-41",
        "白色运动鞋": "white-41",
        "黑鞋": "black-40",
        "黑色运动鞋": "black-40",
        "耳机": "audio",
        "杯子": "cup",
        "定制杯": "cup",
    }
    product = row.get("title") or ""
    candidates = [name for name in [*aliases, *NAMES] if name in text]
    for name in candidates:
        if any(name != longer and name in longer for longer in candidates):
            continue
        if name in product or aliases.get(name) == row["sku"]:
            continue
        if name == "运动鞋" and row["sku"] in ("white-41", "black-40"):
            continue
        return True
    return False


def remember(ref, verified, draft, text):
    oid = ref["order"]
    if not oid:
        return {}
    line = bind_line({oid}, verified.get(oid, []))
    if not line:
        return {}
    pending = (
        not draft
        and ref["unused"] is None
        and not NEGATIVE.search(text)
        and bool(re.search("退货|退掉|帮我退|申请退|想退|我要退", text))
        and not re.search("吗|能否|怎么|如何|咨询|规则|条件|政策", text)
    )
    return dict(
        **ref.get("item", {}),
        order=oid,
        line=line,
        unused=ref["unused"],
        await_return=bool(ref.get("returning") and ref["unused"] is None and not draft)
        if ref.get("item")
        else pending,
        expires=int(time.time()) + WINDOW,
        source=ref["source"],
    )


def visible(ctx):
    ctx = active(ctx)
    fields = (
        "order",
        "unused",
        "await_return",
        "source",
        "expires",
        "multi",
        "position",
        "label",
        "await_selection",
    )
    return {k: ctx[k] for k in fields if k in ctx}
