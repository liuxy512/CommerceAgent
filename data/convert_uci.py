"""Convert the original UCI 352 archive to a compact, de-identified CSV."""

from pathlib import Path
import io, zipfile, gzip, csv, sys, hashlib, json, datetime as dt, xml.etree.ElementTree as ET
from decimal import Decimal
from collections import Counter

root = Path(__file__).resolve().parent


def process(path):
    with zipfile.ZipFile(path) as z:
        inner = z.read(next(x for x in z.namelist() if x.lower().endswith(".xlsx")))
    book = zipfile.ZipFile(io.BytesIO(inner))
    ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    strings = [
        "".join(x.itertext()) for x in ET.fromstring(book.read("xl/sharedStrings.xml"))
    ]
    stats = Counter()
    customers = {}
    invoices = set()
    products = set()
    dates = {}
    tmp = root / "uci.tmp"
    with gzip.open(tmp, "wt", encoding="utf8", newline="", compresslevel=5) as f:
        writer = csv.writer(f, lineterminator="\n")
        writer.writerow(
            "row_no invoice sku title units invoiced_at gbp customer country".split()
        )
        for _, r in ET.iterparse(book.open("xl/worksheets/sheet1.xml")):
            if r.tag != ns + "row":
                continue
            no = int(r.get("r"))
            if no == 1:
                continue
            stats["source_rows"] += 1
            cells = {}
            for cell in r:
                v = cell.findtext(ns + "v", "")
                if cell.get("t") == "s" and v:
                    v = strings[int(v)]
                cells[cell.get("r")[0]] = v.strip()
            r.clear()
            inv, sku, title, qty, date, price, cust, country = [
                cells.get(c, "") for c in "ABCDEFGH"
            ]
            if not inv or not sku or not title or not qty or not date or not price:
                stats["missing_fields"] += 1
                continue
            price = Decimal(price)
            if price <= 0 or int(qty) == 0:
                stats["invalid_value"] += 1
                continue
            if date not in dates:
                dates[date] = (
                    dt.datetime(1899, 12, 30)
                    + dt.timedelta(seconds=round(float(date) * 86400))
                ).isoformat()
            who = (
                customers.setdefault(cust, "C" + str(len(customers) + 1))
                if cust
                else ""
            )
            if not who:
                stats["anonymous_rows"] += 1
            if inv.upper().startswith("C"):
                stats["cancellation_rows"] += 1
            invoices.add(inv)
            products.add(sku)
            writer.writerow(
                [no, inv, sku, title, int(qty), dates[date], str(price), who, country]
            )
            stats["kept_rows"] += 1
    assert stats["source_rows"] == 541909 and stats["kept_rows"] > 500000, stats
    stats.update(
        invoices=len(invoices), stock_codes=len(products), customers=len(customers)
    )
    tmp.replace(root / "uci.csv.gz")
    result = dict(
        stats,
        source_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
        csv_sha256=hashlib.sha256((root / "uci.csv.gz").read_bytes()).hexdigest(),
    )
    (root / "uci.json").write_text(json.dumps(result, indent=2), encoding="utf8")
    print(result)


if __name__ == "__main__":
    process(Path(sys.argv[1]))
