"""Deterministic preprocessing, BM25 and reciprocal rank fusion."""

import re
from collections import Counter
from math import log1p
from app.domain.policy import tokenize, index
from app.domain.items import COLORS

FIELDS = {
    "color": "颜色",
    "battery life": "续航",
    "water resistance": "防水等级",
    "connectivity": "连接方式",
    "waterproof": "防水",
    "size": "尺寸",
    "material": "材质",
    "resolution": "分辨率",
    "storage": "存储容量",
    "capacity": "容量",
    "length": "长度",
    "power": "功率",
    "type": "类型",
}
VALUES = {v: k + "色" for k, v in COLORS.items()}
VALUES.update(
    {
        "gray": "灰色",
        "wireless": "无线",
        "wired": "有线",
        "yes": "支持",
        "no": "不支持",
        "not resistant": "不防水",
        "glass": "玻璃",
        "wood": "木质",
        "leather": "皮革",
        "plastic": "塑料",
        "cotton": "棉",
        "metal": "金属",
    }
)
HEADINGS = dict(
    window="有效期限",
    condition="使用条件",
    exception="质量问题",
    confirmation="确认与取消",
    progress="申请进度",
    amount="退款金额",
    inventory="库存要求",
    alternative="缺货处理",
)
SKU = re.compile(r"(?<![a-z0-9])s\d{5,}(?![a-z0-9])", re.I)
COLOR = re.compile("([" + "".join(COLORS) + "])色")
HOURS = re.compile(r"(\d+)\s*(?:个?小时|hours?|h\b)", re.I)


def scrub(text):
    # Remove order/user identifiers and contact strings before embedding.
    text = re.sub(r"[\w.+-]+@[\w.-]+\.[a-z]{2,}", " ", text, flags=re.I)
    text = re.sub(
        r"(?<![a-z0-9])(?:[abwru]\d{2,}(?:_\d+)?|l\d+|\d{7,})(?![a-z0-9])",
        " ",
        text,
        flags=re.I,
    )

    def duration(m):
        digits = "零一二三四五六七八九"
        value = m[1].replace("两", "二")
        if "十" not in value:
            return str(digits.index(value))
        tens, ones = value.split("十")
        return str(10 * digits.index(tens or "一") + digits.index(ones or "零"))

    text = re.sub(
        r"([一二三四五六七八九两]?十[一二三四五六七八九]?|[一二三四五六七八九两])(?=\s*个?小时)",
        duration,
        text,
    )
    return " ".join(text.split())[:300]


def translate(body):
    result = []
    for pair in body.split("，"):
        if "=" not in pair:
            continue
        field, value = pair.split("=", 1)
        field = FIELDS.get(field, field)
        val = VALUES.get(value.lower(), value)
        val = re.sub(r"\s*hours?\b", "小时", val)
        result.append(field + " " + val)
    return "，".join(result)


def doc_text(row):
    extra = translate(row["body"]) if row["scope"] == "catalog" else ""
    return " ".join([row["title"], extra, row["body"]]).strip()


def clauses(rule):
    docs = index(rule["body"], rule["kind"], rule["days"])[0]
    return [
        dict(
            id=rule["id"] + "/" + k,
            scope="policy/" + rule["id"],
            title=HEADINGS[k],
            body=v,
            source=rule["id"],
        )
        for k, v in docs.items()
    ]


def read_docs(db):
    with db.tx() as q:
        docs = [
            dict(r)
            for r in q(
                "SELECT id,scope,title,body,source FROM knowledge WHERE scope IN ('catalog','reference') ORDER BY id"
            )
        ]
        for r in q("SELECT id,body,kind,days FROM policies ORDER BY id").fetchall():
            docs.extend(clauses(r))
    return docs


def tokens(text):
    return [
        w
        for w in tokenize(text.lower())
        if re.search(r"[\w]", w)
        and w
        not in {
            "的",
            "我",
            "吗",
            "了",
            "是",
            "有",
            "要",
            "想",
            "能",
            "会",
            "哪里",
            "这个",
            "什么",
            "怎么",
            "一下",
            "那个",
            "请问",
            "商品",
            "订单",
        }
    ]


class Lexical:
    def __init__(self, docs):
        self.docs = docs
        self.bags = {
            r["id"]: Counter(tokens(r["id"] + " " + doc_text(r))) for r in docs
        }
        self.df = Counter(t for b in self.bags.values() for t in b)
        self.avg = sum(b.total() for b in self.bags.values()) / max(1, len(docs)) or 1

    def search(self, text, limit=32):
        terms = set(tokens(text))
        scores = {}
        for key, b in self.bags.items():
            norm = 1.5 * (0.25 + 0.75 * b.total() / self.avg)
            s = sum(
                log1p((len(self.bags) - self.df[t] + 0.5) / (self.df[t] + 0.5))
                * 2.5
                * b[t]
                / (b[t] + norm)
                for t in sorted(terms)
                if t in b
            )
            if s > 0:
                scores[key] = s
        return sorted(scores, key=lambda k: (-scores[k], k))[:limit]


def fuse(sparse, dense, k=60):
    ranks = {}
    for field, ids in (("bm25_rank", sparse), ("vector_rank", dense)):
        for pos, doc_id in enumerate(dict.fromkeys(ids), 1):
            hit = ranks.setdefault(
                doc_id, dict(rrf=0.0, bm25_rank=None, vector_rank=None)
            )
            hit[field] = pos
            hit["rrf"] += 1 / (k + pos)
    return ranks


def fits(query, row):
    if row["scope"] != "catalog":
        return True
    ids = SKU.findall(query)
    if ids and row["id"].upper() not in {v.upper() for v in ids}:
        return False
    colors = {COLORS[c] for c in COLOR.findall(query)}
    attrs = dict(x.split("=", 1) for x in row["body"].split("，") if "=" in x)
    if colors and attrs.get("color", "").replace("gray", "grey") not in colors:
        return False
    hours = HOURS.findall(query)
    if hours:
        life = re.match(r"\d+", attrs.get("battery life", ""))
        if not life:
            return False
        actual = int(life[0])
        if re.search("至少|以上|不少于", query):
            return actual >= int(hours[0])
        if actual not in {int(x) for x in hours}:
            return False
    return True


def rank(rows, text, sparse, dense, limit):
    ranks = fuse(sparse, dense)
    out = []
    for row in rows:
        doc_id = row["id"]
        if doc_id not in ranks or not fits(text, row):
            continue
        info = ranks[doc_id]
        exact = bool(row["scope"] == "catalog" and row["title"].split()[0] in text)
        out.append(
            dict(
                row,
                **info,
                score=round(info["rrf"] + (0.01 if exact else 0), 6),
                exact_title=exact,
            )
        )
    out.sort(key=lambda x: (-x["score"], x["id"]))
    # For open-ended discovery, avoid filling the entire shortlist with variants.
    if (
        out
        and out[0]["scope"] == "catalog"
        and not SKU.search(text)
        and not COLOR.search(text)
        and not HOURS.search(text)
        and not re.search(r"[a-z0-9]|规格|型号|款式|有哪些|颜色", text, re.I)
        and not any(text.strip("？? ") == r["title"].split()[0] for r in out)
    ):
        seen = set()
        first, rest = [], []
        for row in out:
            (rest if row["title"] in seen else first).append(row)
            seen.add(row["title"])
        out = first + rest
    return out[:limit]
