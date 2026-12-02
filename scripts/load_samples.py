#!/usr/bin/env python3
"""把 samples/ 下的样例载入 SQLite（供本地跑、Docker 首启、演示前重置）。

用法：
  python scripts/load_samples.py                # 库为空时播种 V1 树 + 初始凭证
  python scripts/load_samples.py --reset        # 删除旧库后重新播种
  python scripts/load_samples.py --if-empty     # 已有版本则跳过（容器入口用）
  python scripts/load_samples.py --stage-adjust # 额外把 V2 调组树暂存（不生效）
"""
from __future__ import annotations

import argparse
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app import db  # noqa: E402
from app.services import recon, versions as version_svc, vouchers as voucher_svc, tree as tree_svc  # noqa: E402

SAMPLES = os.path.join(ROOT, "samples")
DEFAULT_DB = os.path.join(ROOT, "data", "recon.db")


def read_sample(name: str) -> bytes:
    with open(os.path.join(SAMPLES, name), "rb") as fh:
        return fh.read()


def main() -> int:
    parser = argparse.ArgumentParser(description="载入集团抵销核对样例数据")
    parser.add_argument("--db", default=os.environ.get("DB_PATH", DEFAULT_DB), help="SQLite 路径")
    parser.add_argument("--reset", action="store_true", help="先删除数据库文件")
    parser.add_argument("--if-empty", action="store_true", help="已有树版本则跳过")
    parser.add_argument("--stage-adjust", action="store_true", help="额外暂存 V2 调组树（不生效）")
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

    existing = conn.execute("SELECT COUNT(*) AS c FROM tree_versions").fetchone()["c"]
    if existing and args.if_empty:
        print(f"[seed] 数据库已有 {existing} 个树版本，跳过播种（如需重建请加 --reset）")
        conn.close()
        return 0
    if existing and not args.reset:
        print(f"[seed] 数据库已有 {existing} 个树版本；如需重新播种请加 --reset")
        conn.close()
        return 0

    # 1) 初始组织树 V1 -> 暂存 -> 生效（此时还没有凭证，底表为空也没关系）
    v1 = version_svc.stage_tree(
        conn,
        label="V1-初始组织树（华东/华南大区）",
        filename="org_tree_v1.csv",
        text=read_sample("org_tree_v1.csv"),
    )
    if not v1["ok"]:
        print("[seed] V1 组织树校验失败：")
        for e in v1["errors"]:
            print("  -", e)
        return 1
    version_svc.activate_version(conn, v1["version_id"])
    conn.commit()
    print(f"[seed] 已载入并生效 V1 组织树 V#{v1['version_id']}：{v1['node_count']} 个节点")

    # 2) 初始凭证（含缺报 T6/T8、不符 T7）
    rows, row_errors = tree_svc.parse_voucher_csv(read_sample("vouchers_2026-11.csv"))
    imp = voucher_svc.import_csv_rows(conn, rows, filename="vouchers_2026-11.csv", period_month=args.period)
    conn.commit()
    print(f"[seed] 凭证导入：新增 {imp['created']}，更新 {imp['updated']}，无变化 {imp['unchanged']}")
    for err in row_errors:
        print("  [行错误]", err)
    s = imp["recon"] or {}
    print(
        f"[seed] V1 核对结果：共 {s.get('total')} 笔，可抵销 {s.get('eligible_count')} 笔 / "
        f"{s.get('eligible_fen')} 分，待核 {s.get('pending_count')} 笔"
    )

    # 3) 可选：把调组树 V2 暂存（调组中状态，供演示补报后再生效）
    if args.stage_adjust:
        v2 = version_svc.stage_tree(
            conn,
            label="V2-调组：杭州制造 C1002 由华东制造中心划归华南制造中心",
            filename="org_tree_v2_adjust.csv",
            text=read_sample("org_tree_v2_adjust.csv"),
        )
        conn.commit()
        if v2["ok"]:
            print(f"[seed] 已暂存调组树 V#{v2['version_id']}（待生效），当前仍按 V1 出数")
        else:
            print("[seed] V2 调组树校验失败：")
            for e in v2["errors"]:
                print("  -", e)
            return 1

    conn.close()
    print(f"[seed] 完成，数据库：{args.db}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
