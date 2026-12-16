"""Run a temporary SQLite demo without third-party dependencies."""

from pathlib import Path
from tempfile import TemporaryDirectory

from app.db.seed import seed
from app.db.store import DB
from app.domain.service import Denied, Shop
from app.shopclock import demo_now


def main():
    with TemporaryDirectory() as directory:
        db = DB(fixture=Path(directory) / "shop.db")
        db.migrate()
        seed(db)
        shop = Shop(db, "U01", demo_now)
        thread = shop.thread()

        print("模拟订单 A701。顾客想换 43 码，缺货时改办退货。")
        try:
            shop.prepare(thread, "L701", "exchange", True, 43)
        except Denied as exc:
            if str(exc) != "OUT_OF_STOCK":
                raise
        else:
            raise RuntimeError("示例库存配置与预期不一致")

        proposal = shop.prepare(thread, "L701", "return", True)
        proposal_id = proposal["proposal_id"]
        amount = proposal["amount_cents"] / 100
        print(f"43 码缺货。退货草稿预计退款 {amount:.2f} 元。")
        approve = input("提交模拟申请？输入 y 确认，其他输入取消。 ").strip().lower() == "y"
        shop.decide(thread, proposal_id, proposal["digest"], "approve" if approve else "reject")
        if not approve:
            print("已取消。")
            return

        receipt = shop.commit(thread, proposal_id)
        if shop.commit(thread, proposal_id)["id"] != receipt["id"]:
            raise RuntimeError("重复提交未返回原回执")
        print(f"模拟申请已提交。回执 {receipt['id']}")


if __name__ == "__main__":
    main()
