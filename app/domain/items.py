"""Resolve customer-supplied selectors against the authenticated order, never model-proposed IDs."""

import re
import time
from app.db.open_data import NAMES
from app.domain import memory

COLORS = {
    "黑": "black",
    "白": "white",
    "灰": "grey",
    "蓝": "blue",
    "红": "red",
    "绿": "green",
    "黄": "yellow",
    "粉": "pink",
    "米": "beige",
    "银": "silver",
    "紫": "purple",
    "棕": "brown",
    "金": "gold",
    "橙": "orange",
}
GENERIC = {
    "杯子",
    "手机",
    "电脑",
    "手套",
    "充电器",
    "衣服",
    "裤子",
    "耳机",
    "相机",
    "键盘",
    "头盔",
    "音箱",
    "背包",
    "咖啡机",
    "水壶",
    "水管",
    "鞋",
    "椅",
    "手表",
    "床",
    "灯",
}
ORDINAL = re.compile(
    r"第\s*([一二三四五六七八九十两\d]+)\s*(?:件|个|款|项|行|副|双|只|号)"
)
SKU = re.compile(r"(?<![A-Za-z0-9])S\d+(?![A-Za-z0-9])", re.I)
HOURS = re.compile(r"(\d+)\s*(?:个?小时|hours?|h\b)", re.I)
COLOR = re.compile(r"([黑白灰蓝红绿黄粉米银紫棕金橙])色")
ACTION = re.compile(r"退|换|工单|转人工|维修|售后")
MULTIPLE = re.compile(
    r"全部退|全退|都退|一起退|整单退|退两|退这两|两件都|都要退|退全部|选全部|全都|全单退"
)
ASK = re.compile(
    r"能否|是否|可以吗|能退吗|怎么|如何|规则|政策|流程|咨询|进度|只查|只问|能不能|退货吗|能退货吗|能不能退|可以退|可不可以|想问|了解|条件|退货期限|退货时间|退货运费|有没有|[?？]"
)
WRONG = re.compile(r"别的|其他的?商品|另一件|换一个商品|另一款|不是这|其他的?那|另一个")
NEG = re.compile(
    r"不退|暂不|别退|不要退|不需要退|不想办|别给我退|不打算退|别帮我退|不想要退货|不想退|不用退|先不|取消|不需要|不办|先别|别办"
)
REQUEST = re.compile(
    r"退货|退掉|退一下|我要退|想退|帮我退|申请退|只退|就退|请退|退第|退这|退那|退耳机|给我退"
)
PRONOUN = re.compile(
    r"这件|这款|这个|这副|这双|用了|穿了|用完|它|那个|刚才|刚刚|上面|还是|就这|那款|退掉|帮我退|我要退|退货|没用|用过|使用|全新|拆封|开封|多少钱|实付|进度|工单|转人工"
)
EXCLUSION = re.compile(
    r"[，,。；; ]*(?:其他|其它|其余|别的)(?:商品|东西|的|几件|都|一律|先|那几件)*(?:不要动|不动|别动|不用动|不退|不用退|不要退|保持不变|照旧)[。！!]*$"
)


def clean(text):
    return EXCLUSION.sub("", text.strip())


def names(text):
    hits = {name for name in [*NAMES, *GENERIC] if name in text}
    return sorted(
        name
        for name in hits
        if not any(name in longer and longer != name for longer in hits)
    )


def has_selector(text):
    return bool(
        names(text)
        or SKU.search(text)
        or ORDINAL.search(text)
        or HOURS.search(text)
        or COLOR.search(text)
    )


def ordinal(token):
    if token.isdigit():
        return int(token)
    return (
        "零一二三四五六七八九十".find(token.replace("两", "二"))
        if len(token) == 1
        else -1
    )


def label(row):
    opts = row.get("options") or {}
    values = []
    for k, v in opts.items():
        v = str(v)
        if k == "color":
            v = next((c + "色" for c, en in COLORS.items() if en == v), v)
        elif k == "battery life":
            v = "续航" + v.replace(" hours", " 小时").replace(" hour", " 小时")
        elif k == "size":
            v = "尺寸 " + v
        values.append(v)
    return " · ".join([row.get("title") or row["sku"], *values])


def summary(row):
    return f"第{row['position']}件　{label(row)}　¥{row['paid_cents'] / 100:.2f}"


def wants_return(text):
    return bool(
        REQUEST.search(text)
        and not (
            NEG.search(text) or ASK.search(text) or re.search(r"换|工单|转人工", text)
        )
    )


def resolve(rows, text, old):
    """Positions always refer to the full ordered list. Never choose the first tie."""
    text = clean(text)
    positions = {ordinal(x) for x in ORDINAL.findall(text)}
    skus = {x.upper() for x in SKU.findall(text)}
    colors = {COLORS[x] for x in COLOR.findall(text)}
    colors.update(COLORS[c] for c in re.findall(r"([黑白])鞋", text))
    hours = {int(x) for x in HOURS.findall(text)}
    titles = names(text)
    invalid = any(len(s) > 1 for s in (positions, skus, colors, hours, titles))
    if (
        invalid
        or MULTIPLE.search(text)
        or re.search(
            r"第[一二三四五六七八九十\d]+[和跟、及到至-]|排除|除了|不要第|别退第|不退第|不是第|[一二三四五六七八九十\d]+件都",
            text,
        )
    ):
        return [], "multiple"
    if re.search(r"不是第|不是要|不是这|并非这|不是那|不要这|别退这|不退这", text):
        return [], "conflict"
    if WRONG.search(text) and not positions and not skus:
        return [], "conflict"
    # Demo footwear SKUs have no separate catalog entry in SQLite.
    matches = rows
    if titles or colors:
        defaults = {"white-41": "white", "black-40": "black"}
        matches = [
            dict(r, title="运动鞋", options={"color": defaults[r["sku"]]})
            if r.get("sku") in defaults and not r.get("title") and not r.get("options")
            else r
            for r in matches
        ]
    if titles:
        matches = [r for r in matches if titles[0] in (r.get("title") or "")]
    if positions:
        matches = [r for r in matches if r["position"] in positions]
    if skus:
        matches = [r for r in matches if r["sku"].upper() in skus]
    if (
        (colors or hours)
        and not (positions or titles or skus)
        and old.get("candidates")
    ):
        matches = [r for r in matches if r["line_id"] in old["candidates"]]
    if colors:
        matches = [
            r for r in matches if (r.get("options") or {}).get("color") in colors
        ]
    if hours:
        matches = [
            r
            for r in matches
            if any(
                str((r.get("options") or {}).get("battery life", "")).split(" ")[0]
                == str(h)
                for h in hours
            )
        ]
    if not (positions or skus or titles or colors or hours):
        if old.get("line") and wants_return(text):
            # A new, unknown noun must not silently select the old product.
            rest = re.sub(
                r"订单|W\d+|未使用|没用过|没使用过|没穿过|没拆封|未开封|全新|"
                r"刚刚|刚才|上面|商品|东西|一下|就行|帮忙|麻烦|现在|能否|申请|办理|"
                r"[，,。！!\s我请你给帮要想只就先把刚那这件个副双它款的退掉货了吧]",
                "",
                text,
                flags=re.I,
            )
            if rest:
                return [], "conflict"
        if (
            old.get("line")
            and PRONOUN.search(text)
            and not re.search(
                r"整单|总价|合计|一共|所有|整笔|全部|有哪些|明细|这单里|这单的", text
            )
        ):
            matches = [
                r
                for r in rows
                if r["line_id"] == old["line"] and r["sku"] == old.get("sku")
            ]
        elif old.get("candidates") and not re.search("所有|全部|整单|明细|一共", text):
            matches = [r for r in rows if r["line_id"] in old["candidates"]]
    if not matches:
        return [], "conflict"
    return matches, "selected" if len(matches) == 1 else "ambiguous"


def clarify(ref, rows, matches, status, text, old):
    shown = matches or rows
    ask = status == "ambiguous" and (
        wants_return(text)
        or bool(
            old.get("await_selection") and not ASK.search(text) and not NEG.search(text)
        )
    )
    focus = dict(
        order=ref["order"],
        line=None,
        unused=None,
        await_return=False,
        await_selection=ask,
        candidates=[r["line_id"] for r in shown],
        source=ref["source"],
        expires=int(time.time()) + memory.WINDOW,
        multi=True,
    )
    head = {
        "multiple": "一次只能处理一件商品，本次未提交。",
        "conflict": "商品信息无法唯一核对，请重新指定。",
        "ambiguous": "有多件符合条件的商品，请选择一件。",
    }.get(status)
    if len(shown) == len(rows) and not ACTION.search(text) and status == "ambiguous":
        head = f"订单 {ref['order']} 共 {len(rows)} 件，合计 ¥{sum(r['paid_cents'] for r in rows) / 100:.2f}。"
    answer = (
        head
        + "\n"
        + "\n".join(summary(r) for r in shown)
        + "\n请按订单中的编号回复“第几件”，也可以补充规格。"
    )
    return focus, answer


def select(ref, row, text, old):
    same = bool(old.get("line") == row["line_id"] and old.get("sku") == row["sku"])
    ref["same"] = same
    ref["unused"] = memory.fact(text, ref["order"], old if same else {})
    continuing = bool(
        old.get("await_selection")
        and has_selector(text)
        and not re.search(
            "多少钱|实付|金额|价格|状态|查询|进度|换|工单|转人工|先看|先问|不想|取消|[？?]",
            text,
        )
    )
    answering = bool(
        same
        and old.get("await_return")
        and (
            memory.ANSWER.fullmatch(text.strip())
            or (
                ref["unused"] is False
                and not re.search("工单|人工|换|价格|多少钱|实付|进度", text)
            )
        )
    )
    ref["resume"] = bool(
        (continuing or answering) and not NEG.search(text) and not ASK.search(text)
    )
    ref["returning"] = wants_return(text) or ref["resume"]
    ref["item"] = dict(
        multi=True, sku=row["sku"], position=row["position"], label=label(row)
    )


def prompt(ref, text):
    selected = ref["item"]
    detail = f"当前订单 {ref['order']}，仅处理第{selected['position']}件 {selected['label']}。"
    if ref["returning"]:
        return (
            detail
            + "顾客明确要求办理该商品退货。商品未使用，查退货政策并生成退货确认卡。"
        )
    return detail + "不涉及其他商品。顾客本轮消息：" + text
