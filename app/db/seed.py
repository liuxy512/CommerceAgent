"""Synthetic orders and versioned policies for the local workbench."""

from .store import DB


def seed(db):
    with db.tx() as q:
        orders = [
            ("A701", "U01", "2026-12-04", "2026-12-09T12:00:00+08:00", "delivered"),
            ("A704", "U01", "2026-11-29", "2026-12-04T12:00:00+08:00", "delivered"),
            ("B702", "U02", "2026-12-06", "2026-12-11T12:00:00+08:00", "delivered"),
        ]
        for order in orders:
            q("INSERT INTO orders VALUES(?,?,?,?,?) ON CONFLICT DO NOTHING", *order)

        lines = [
            ("L701", "A701", "white-41", "normal", 18900),
            ("L704", "A704", "black-40", "normal", 22900),
            ("L702", "B702", "cup", "custom", 5800),
        ]
        for line in lines:
            q("INSERT INTO order_lines VALUES(?,?,?,?,?,1) ON CONFLICT DO NOTHING", *line)

        for size, available in [(42, 2), (43, 0)]:
            q("INSERT INTO inventory VALUES(?,?) ON CONFLICT DO NOTHING", f"white-{size}", available)

        periods = [
            ("nov", "2026-11-01", "2026-12-01", 14),
            ("dec", "2026-12-01", "2027-01-01", 7),
        ]
        for version, start, end, return_days in periods:
            q(
                "INSERT INTO policies VALUES(?,?,?,?,?,?) ON CONFLICT DO NOTHING",
                f"return-{version}", "return", start, end, return_days,
                f"普通商品未使用，签收后 {return_days} 天内可申请退货。",
            )
            q(
                "INSERT INTO policies VALUES(?,?,?,?,?,?) ON CONFLICT DO NOTHING",
                f"exchange-{version}", "exchange", start, end, 15,
                "普通商品未使用，签收后 15 天内可申请同款换码，目标尺码需有库存。",
            )


if __name__ == "__main__":
    db = DB()
    db.migrate()
    seed(db)
