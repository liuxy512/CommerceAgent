"""Opt-in, per-category retail preferences. Never use for order operations."""

import re
import time
import secrets
from app.db.open_data import NAMES
from app.domain.ranking import COLOR, HOURS, SKU, scrub
from app.domain.discovery import ATTR, BLOCK

LIFETIME = 30 * 86400
LABELS = {"color": "颜色", "hours": "续航", "ip": "防水等级"}
STORE = re.compile(r"^(?:请|麻烦)?(?:帮我)?(?:记住|保存偏好|更新偏好|修改偏好)")
DROP = re.compile(r"^(?:请|麻烦)?(?:帮我)?(?:忘记|删除偏好|清除偏好|删掉偏好)")
LOOK = re.compile(r"^(?:查看|查询|看看|列出)(?:我的)?(?:购物|商品|选购)?偏好[。？?]?$")
RECOMMEND = re.compile("推荐|选购|想买|想找|按.*偏好|帮我挑|帮我选|帮我找")
# Recipient cues are shared by preference writes, extraction and recommendation.
OTHER_RECIPIENT = re.compile(
    r"家人|亲戚|父母|爸爸|妈妈|爸妈|哥哥|弟弟|姐姐|妹妹|儿子|女儿|孩子|妻子|丈夫|老婆|老公|对象|朋友|同学|同事|室友|客户|别人|送人|送礼"
    r"|(?:给|替|为|帮|送)(?:我家|我的|我)?(?:他|她|爸|妈|哥|弟|姐|妹|爷爷|奶奶|外婆|外公)"
)
LIMITS = {
    "color": "颜色不限|不限颜色|任何颜色",
    "hours": "续航不限|不限续航",
    "ip": "防水不限|不限防水",
}
DENY = re.compile(
    r"不要|不喜欢|不爱|不选|不想|取消|不用|别记|暂时|这次|这回|仅本次|如果|别人|朋友|同事|家人|不是|不确定|[?？]|吗|无需|或者|还是|除了|不再|不买|别买|不选|别选|不需要|不要|讨厌|不偏好|不考虑|排除|不低于|至多|超过|以下|不超过|小于|少于"
)


def setup(q):
    q("""CREATE TABLE IF NOT EXISTS preference_drafts(
    user_id TEXT NOT NULL,tid TEXT NOT NULL,token TEXT NOT NULL,payload TEXT NOT NULL,
    expires BIGINT NOT NULL,PRIMARY KEY(user_id,tid))""")
    q("""CREATE TABLE IF NOT EXISTS product_preferences(
        user_id TEXT NOT NULL, category TEXT NOT NULL, attr TEXT NOT NULL,
        preference TEXT NOT NULL, origin TEXT NOT NULL, entry_id TEXT NOT NULL, revision INTEGER NOT NULL,
        updated BIGINT NOT NULL, expires BIGINT NOT NULL,
        PRIMARY KEY(user_id,category,attr))""")


def active(db, user, now=None):
    now = int(time.time() if now is None else now)
    with db.tx() as q:
        return [
            dict(x)
            for x in q(
                "SELECT category,attr,preference,entry_id,revision,updated,expires,origin FROM product_preferences WHERE user_id=? AND expires>? ORDER BY category,attr",
                user,
                now,
            )
        ]


def titles(msg):
    # Choose longest catalog match at each position.
    return list(
        dict.fromkeys(
            re.findall(
                "|".join(map(re.escape, sorted(NAMES, key=len, reverse=True))), msg
            )
        )
    )


def describe(rows):
    return "、".join(r["category"] + " · " + r["preference"] for r in rows)


def remove(db, user, category, attr, entry_id, revision):
    with db.tx() as q:
        q("DELETE FROM preference_drafts WHERE user_id=?", user)
        return (
            q(
                "DELETE FROM product_preferences WHERE user_id=? AND category=? AND attr=? AND entry_id=? AND revision=?",
                user,
                category,
                attr,
                entry_id,
                revision,
            ).rowcount
            == 1
        )


def command(db, user, tid, text, now=None):
    msg = text.strip()
    if LOOK.fullmatch(msg):
        return describe(active(db, user, now)) or "当前没有已保存的商品偏好。"
    if not STORE.search(msg) and not DROP.search(msg):
        return None
    now = int(time.time() if now is None else now)
    cats = titles(msg)
    if DROP.search(msg):
        if re.fullmatch(
            r"(?:请)?(?:忘记|清除偏好|删除偏好)(?:我的)?(?:全部|所有)(?:购物|商品)?偏好[。！!]?",
            msg,
        ):
            with db.tx() as q:
                q("DELETE FROM preference_drafts WHERE user_id=?", user)
                q("DELETE FROM product_preferences WHERE user_id=?", user)
            return "已清除当前账号的全部商品偏好。历史对话保留。"
        if len(cats) != 1 or DENY.search(msg):
            return "请指定一种商品，例如“忘记无线耳机偏好”。"
        target = cats[0]
        tail = DROP.sub("", msg).replace(target, "").strip(" 的我偏好。！!")
        fields = [k for k, v in LABELS.items() if v == tail]
        if tail and not fields:
            return "请指定要移除的品类或属性，例如“忘记无线耳机颜色”。"
        with db.tx() as q:
            q("DELETE FROM preference_drafts WHERE user_id=?", user)
            count = q(
                "DELETE FROM product_preferences WHERE user_id=? AND category=?"
                + (" AND attr=?" if fields else ""),
                user,
                target,
                *fields,
            ).rowcount
        return (
            ("已移除" + target + tail + "偏好，历史对话保留。")
            if count
            else "未找到对应偏好。"
        )
    if (
        len(cats) != 1
        or DENY.search(msg)
        or OTHER_RECIPIENT.search(msg)
        or BLOCK.search(msg)
        or SKU.search(msg)
        or re.search(r"订单|账号|密码|电话|地址|邮箱|[ABWR]\d{3,}|\d{7,}", msg, re.I)
    ):
        return "未保存。请单独说明一种商品和明确偏好，例如“记住无线耳机喜欢蓝色，续航6小时”。"
    attrs = parse_attrs(msg, cats[0])
    if isinstance(attrs, str):
        return attrs
    with db.tx() as q:
        q("DELETE FROM preference_drafts WHERE user_id=?", user)
        for k, v in sorted(attrs.items()):
            q(
                """INSERT INTO product_preferences(user_id,category,attr,preference,origin,entry_id,revision,updated,expires)
            VALUES(?,?,?,?,?,?,1,?,?) ON CONFLICT(user_id,category,attr) DO UPDATE SET
            preference=excluded.preference,origin=excluded.origin,revision=product_preferences.revision+1,
            updated=excluded.updated,expires=excluded.expires""",
                user,
                cats[0],
                k,
                v,
                tid,
                secrets.token_hex(12),
                now,
                now + LIFETIME,
            )
    return (
        "已记住"
        + cats[0]
        + "偏好："
        + "、".join(attrs.values())
        + "。30 天内推荐同类商品时使用，可随时移除。"
    )


def stamp(rows):
    return {x["attr"]: [x["entry_id"], x["revision"]] for x in rows}


def current(db, user, previous, now=None):
    if not previous or "basis" not in previous:
        return previous
    rows = [x for x in active(db, user, now) if x["category"] == previous["title"]]
    return previous if previous["basis"] == stamp(rows) else {}


def apply(db, user, msg, plan, now=None):
    if (
        not plan
        or plan.get("clarify")
        or plan.get("follow")
        or not plan.get("title")
        or not RECOMMEND.search(msg)
    ):
        return {}
    if (
        SKU.search(msg)
        or OTHER_RECIPIENT.search(msg)
        or BLOCK.search(msg)
        or len(titles(msg)) != 1
        or re.search(
            "不按|别用|不使用|忽略|给别人|给朋友|送人|给家人|不考虑|不参考|别按|不用偏好|不要|不想|不喜欢",
            msg,
        )
    ):
        return {}
    rows = [r for r in active(db, user, now) if r["category"] == plan["title"]]
    used = {}
    for row in rows:
        key = row["attr"]
        if key not in LABELS or plan.get(key) or re.search(LIMITS[key], msg):
            continue
        plan[key] = row["preference"]
        plan["query"] += " " + plan[key]
        used[key] = plan[key]
    if used:
        plan["basis"] = stamp(rows)
    return used


def parse_attrs(msg, category):
    clean = scrub(msg)
    attrs = {}
    for key, pat in [("color", COLOR), ("hours", HOURS), ("ip", ATTR)]:
        values = {m[0].upper() for m in pat.finditer(clean)}
        if len(values) > 1:
            return "同一属性有多个取值，未保存。请明确一个值。"
        if values:
            val = values.pop()
            if key == "hours":
                hours = int(re.search(r"\d+", val)[0])
                if not 1 <= hours <= 999:
                    return "续航数值超出支持范围，未保存。"
                val = (
                    ("至少" if re.search("至少|以上", clean) else "")
                    + str(hours)
                    + "小时"
                )
            attrs[key] = val
    if "hours" in attrs and category not in {
        "无线耳机",
        "头戴耳机",
        "蓝牙音箱",
        "智能手表",
        "智能手机",
        "平板电脑",
        "笔记本电脑",
        "运动相机",
        "电子阅读器",
    }:
        return "该品类不支持续航偏好，未保存。"
    if not attrs:
        return "没有识别到可保存的颜色、续航或 IPX 等级。"
    return attrs
