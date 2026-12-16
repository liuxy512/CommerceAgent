"""Versioned, additive imports. UCI invoices never enter the shop transaction tables."""

from pathlib import Path
import gzip, json, hashlib, re

ROOT = Path(__file__).resolve().parents[2] / "data"
NAMES = "电热水壶 机械键盘 吸尘器 智能手机 拼图 滑板 挂钟 双肩背包 LED灯泡 宠物床 笔记本 室内摄像头 运动相机 电子阅读器 空气净化器 T恤 笔记本电脑 跑鞋 咖啡机 水瓶 台灯 太阳镜 腕表 电动牙刷 瑜伽垫 蓝牙音箱 游戏鼠标 花园水管 登山靴 平板电脑 充电宝 无线耳机 智能温控器 抓绒外套 哑铃 意式咖啡机 骑行头盔 数码相机 书架 自行车 运动鞋 办公椅 智能手表 茶壶 行李箱 遮阳伞 化妆套装 烤架 头戴耳机 香水".split()
TAU = "https://github.com/sierra-research/tau-bench/blob/main/tau_bench/envs/retail/"


def load():
    return json.loads((ROOT / "tau/retail.json").read_text("utf8"))


def profile(n):
    return f"R{n + 1:04d}"


def sku(y):
    return "S" + y[0]


def rows(data):
    for i, (raw, owner, status, lines) in enumerate(data["orders"]):
        # Demo dates and currency are counterfactual. No original dates in tau.
        old = i % 4 == 3
        placed = "2026-11-27" if old else "2026-12-03"
        day = 3 if old or i % 4 == 2 else 10
        date = f"2026-12-{day:02}T12:00:00+08:00" if status == "delivered" else ""
        order = "W" + raw
        yield (
            (order, profile(owner), placed, date, status),
            [
                (
                    order + "_" + str(k + 1),
                    order,
                    sku(data["variants"][index]),
                    "normal",
                    paid,
                    1,
                )
                for k, (index, paid) in enumerate(lines)
            ],
        )


def many(c, table, items):
    with c.cursor().copy("COPY " + table + " FROM STDIN") as cp:
        for row in items:
            cp.write_row(row)


def install(url, history=True):
    import psycopg
    with psycopg.connect(url) as c:
        c.execute("SELECT pg_advisory_xact_lock(126688)")
        c.execute("""CREATE TABLE IF NOT EXISTS dataset_log(id text primary key,sha text not null);
        CREATE TABLE IF NOT EXISTS catalog(sku text primary key,product_id text,title text,english text,price_cents integer,available boolean,options jsonb);
        CREATE TABLE IF NOT EXISTS knowledge(id text primary key,scope text,title text,body text,source text);
        CREATE TABLE IF NOT EXISTS archive_uci(row_no integer primary key, invoice text,sku text,title text,units integer,invoiced_at timestamp,gbp numeric,customer text,country text);
        CREATE INDEX IF NOT EXISTS order_owner ON orders(user_id,id);
        CREATE INDEX IF NOT EXISTS line_order ON order_lines(order_id);
        CREATE INDEX IF NOT EXISTS uci_invoice ON archive_uci(invoice);
        CREATE INDEX IF NOT EXISTS uci_sku ON archive_uci(sku);""")
        exists = dict(c.execute("SELECT id,sha FROM dataset_log").fetchall())
        if "tau1" not in exists:
            data = load()
            orders = list(rows(data))
            assert len(orders) == 1000 and len(NAMES) == len(data["products"])
            many(c, "orders", (o for o, l in orders))
            many(c, "order_lines", (line for o, ls in orders for line in ls))
            cats = []
            docs = []
            for item in data["variants"]:
                iid, k, price, available, options = item
                pid, name = data["products"][k]
                cats.append(
                    (
                        sku(item),
                        pid,
                        NAMES[k],
                        name,
                        price,
                        bool(available),
                        json.dumps(options),
                    )
                )
                body = "，".join(f"{key}={v}" for key, v in options.items())
                docs.append(
                    (
                        sku(item),
                        "catalog",
                        NAMES[k] + " " + name,
                        body,
                        TAU + "data/products.json",
                    )
                )
            many(c, "catalog", cats)
            wiki = (ROOT / "tau/wiki.md").read_text("utf8")
            blocks = [x.strip() for x in re.split(r"(?m)^#{1,3} ", wiki) if x.strip()]
            for n, b in enumerate(blocks):
                title, _, body = b.partition("\n")
                docs.append(
                    (f"POL{n + 1}", "reference", title, body.strip(), TAU + "wiki.md")
                )
            for n, x in enumerate(
                json.loads((ROOT / "tau/zh.json").read_text("utf8")), 1
            ):
                docs.append((f"ZH{n}", "reference", x[0], x[1], TAU + "wiki.md"))
            many(c, "knowledge", docs)
            c.execute(
                "INSERT INTO dataset_log VALUES ('tau1',%s)",
                (hashlib.sha256((ROOT / "tau/retail.json").read_bytes()).hexdigest(),),
            )
        if history and "uci352" not in exists and (ROOT / "uci.csv.gz").exists():
            meta = json.loads((ROOT / "uci.json").read_text("utf8"))
            archive = ROOT / "uci.csv.gz"
            if hashlib.sha256(archive.read_bytes()).hexdigest() != meta["csv_sha256"]:
                raise ValueError("UCI checksum")
            with (
                c.cursor().copy(
                    "COPY archive_uci FROM STDIN WITH (FORMAT csv, HEADER true)"
                ) as cp,
                gzip.open(archive, "rb") as f,
            ):
                while buf := f.read(256 * 1024):
                    cp.write(buf)
            if (
                c.execute("SELECT count(*) FROM archive_uci").fetchone()[0]
                != meta["kept_rows"]
            ):
                raise ValueError("UCI count")
            c.execute(
                "INSERT INTO dataset_log VALUES('uci352',%s)", (meta["source_sha256"],)
            )
        return {
            t: c.execute("SELECT count(*) FROM " + t).fetchone()[0]
            for t in ["orders", "order_lines", "catalog", "knowledge", "archive_uci"]
        }
