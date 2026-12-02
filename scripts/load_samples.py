#!/usr/bin/env python3
"""把 samples/ 下的样例载入 SQLite（供本地跑、Docker 首启、演示前重置）。

用法：
  python scripts/load_samples.py              # 库为空时播种凭证底表 + 转售分支库存表
  python scripts/load_samples.py --reset      # 删除旧库后重新播种
  python scripts/load_samples.py --if-empty   # 已有库存表则跳过（容器入口用）
"""
from __future__ import annotations

import argparse
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app import db  # noqa: E402
from app.services import inventory as inventory_svc  # noqa: E402
from app.services import vouchers as voucher_svc  # noqa: E402

SAMPLES = os.path.join(ROOT, "samples")
DEFAULT_DB = os.path.join(ROOT, "data", "inventory.db")


def read_sample(name: str) -> bytes:
    with open(os.path.join(SAMPLES, name), "rb") as fh:
        return fh.read()


def main() -> int:
    parser = argparse.ArgumentParser(description="载入内部转售库存追查样例数据")
    parser.add_argument("--db", default=os.environ.get("DB_PATH", DEFAULT_DB), help="SQLite 路径")
    parser.add_argument("--reset", action="store_true", help="先删除数据库文件")
    parser.add_argument("--if-empty", action="store_true", help="已有库存表则跳过")
    parser.add_argument("--period", default=os.environ.get("PERIOD_MONTH", "2026-11"))
    args = parser.parse_args()

    if args.reset and os.path.exists(args.db):
        for suffix in ("", "-wal", "-shm"):
            p = args.db + suffix
            if os.path.exists(p):
                os.remove(p)
        print(f"[seed] 已删除旧库 {args.db}")

    conn = db.connect(args.db)
    db.init_schema(conn)
    db.set_meta(conn, "period_month", args.period)
    conn.commit()

    existing_tables = conn.execute("SELECT COUNT(*) AS c FROM inventory_tables").fetchone()["c"]
    existing_vouchers = conn.execute("SELECT COUNT(*) AS c FROM vouchers").fetchone()["c"]
    if (existing_tables or existing_vouchers) and args.if_empty:
        print(f"[seed] 数据库已有 {existing_vouchers} 笔凭证 / {existing_tables} 个库存表版本，"
              "跳过播种（如需重建请加 --reset）")
        conn.close()
        return 0
    if (existing_tables or existing_vouchers) and not args.reset:
        print(f"[seed] 数据库已有 {existing_vouchers} 笔凭证 / {existing_tables} 个库存表版本；"
              "如需重新播种请加 --reset")
        conn.close()
        return 0

    # 1) 凭证底表（含两笔环路演示用凭证 T300/T301）
    vrows, vrow_errors = voucher_svc.parse_voucher_csv(read_sample("vouchers_2026-11.csv"))
    imp = voucher_svc.import_csv_rows(conn, vrows, filename="vouchers_2026-11.csv")
    conn.commit()
    print(f"[seed] 凭证底表导入：新增 {imp['created']}，更正 {imp['updated']}，无变化 {imp['unchanged']}")
    for err in vrow_errors:
        print("  [行错误]", err)

    # 2) 转售分支库存表（两个首笔：T100 杭州链、T200 广州链）
    irows, irow_errors = inventory_svc.parse_inventory_csv(read_sample("inventory_resale_branch.csv"))
    if irow_errors:
        print("[seed] 库存样例行格式错误：")
        for e in irow_errors:
            print("  -", e["message"])
        return 1
    try:
        result = inventory_svc.replace_inventory(
            conn, irows, filename="inventory_resale_branch.csv",
            label="2026-11 月末在库（转售分支样例）",
        )
        conn.commit()
    except inventory_svc.InventoryValidationError as exc:
        conn.rollback()
        print("[seed] 库存样例校验失败：")
        for e in exc.errors:
            print("  -", e["message"])
        return 1
    print(f"[seed] 库存表已生效 V#{result['table_id']}：{result['row_count']} 行"
          "（首笔 T100 / T200 两条转售链）")

    conn.close()
    print(f"[seed] 完成，数据库：{args.db}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
