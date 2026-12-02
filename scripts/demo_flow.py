#!/usr/bin/env python3
"""转售分支追查 + 凭证更正 端到端试跑（仅用 Python 标准库）。

前置：服务已启动（本地 `python run.py` 或 `docker compose up`），且已执行
  python scripts/load_samples.py --reset
用法：
  python scripts/demo_flow.py [--base http://127.0.0.1:8000] [--samples samples]

脚本会真实走 HTTP：
  A. 初始状态：转售分支链确认合计（T100 链 480 件 / T200 链 380 件）
  B. 五类坏库存表上传：缺凭证 / 断链 / 成环 / 公司不衔接 / 数量超限
     -> 全部 422 且指出问题交易，原库存表保持不变
  C. 整表替换：上传盘点调整表 -> 生效版本 +1，新查询按新表出数
  D. 凭证更正入账：T110 转待核（下游连带待核）、T121 改卖方（与上游接不上）
     -> 新查询立即反映现行底表；随后恢复
  E. CSV 批量更正：vouchers_supplement.csv 把 T210 转待核 -> T200 链待核单列；随后恢复
  F. 快照一致性：同一响应内 明细合计 == 公司汇总 == 确认总计
  G. 页面冒烟：看板 / 库存表 / 追查 / 凭证页均 200
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
import uuid
from http.cookiejar import CookieJar

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

FAILURES: list[str] = []
CHECKS = 0


def check(cond: bool, msg: str) -> None:
    global CHECKS
    CHECKS += 1
    mark = "PASS" if cond else "FAIL"
    print(f"  [{mark}] {msg}")
    if not cond:
        FAILURES.append(msg)


class Client:
    def __init__(self, base: str):
        self.base = base.rstrip("/")
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(CookieJar()))

    def request(self, path: str, data: bytes | None = None, headers: dict | None = None,
                method: str | None = None):
        url = self.base + path
        req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
        try:
            resp = self.opener.open(req, timeout=30)
            body = resp.read()
            return resp.status, body
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()

    def get_json(self, path: str):
        status, body = self.request(path)
        return status, json.loads(body.decode("utf-8"))

    def post_json(self, path: str, payload: dict | None = None):
        data = json.dumps(payload or {}).encode("utf-8")
        status, body = self.request(
            path, data=data, headers={"Content-Type": "application/json"}, method="POST")
        return status, json.loads(body.decode("utf-8"))

    def post_multipart(self, path: str, fields: dict[str, str], file_field: str,
                       filename: str, content: bytes, ctype: str = "text/csv"):
        boundary = "----demoboundary" + uuid.uuid4().hex
        buf = bytearray()
        for name, value in fields.items():
            buf += f"--{boundary}\r\n".encode()
            buf += f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode()
            buf += f"{value}\r\n".encode()
        buf += f"--{boundary}\r\n".encode()
        buf += (f'Content-Disposition: form-data; name="{file_field}"; filename="{filename}"\r\n'
                f"Content-Type: {ctype}\r\n\r\n").encode()
        buf += content
        buf += f"\r\n--{boundary}--\r\n".encode()
        status, body = self.request(
            path, data=bytes(buf),
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            method="POST")
        try:
            return status, json.loads(body.decode("utf-8"))
        except json.JSONDecodeError:
            return status, {"_raw": body.decode("utf-8", errors="replace")}


def company_totals(view: dict) -> dict[str, int]:
    return {c["buyer_id"]: c["onhand"] for c in view["confirmed"]["by_company"]}


def pending_txns(view: dict) -> set[str]:
    return {d["txn_no"] for d in view["pending"]["rows"]}


def main() -> int:
    parser = argparse.ArgumentParser(description="转售分支追查 + 凭证更正 端到端试跑")
    parser.add_argument("--base", default=os.environ.get("BASE_URL", "http://127.0.0.1:8000"))
    parser.add_argument("--samples", default=os.path.join(ROOT, "samples"))
    args = parser.parse_args()
    c = Client(args.base)

    def sample(name: str) -> bytes:
        with open(os.path.join(args.samples, name), "rb") as fh:
            return fh.read()

    print(f"== 目标服务：{args.base}；样例目录：{args.samples}")

    # ---------------------------------------------------------------- A. 初始状态
    print("\n[A] 初始状态：转售分支链确认合计")
    status, health = c.get_json("/healthz")
    check(status == 200 and health.get("ok"), "A1 健康检查 /healthz 返回 ok")

    status, cur = c.get_json("/api/inventory/current")
    check(status == 200 and cur.get("ok"), "A2 查询当前库存表成功")
    table0 = cur.get("table") or {}
    check(table0.get("row_count") == 8, f"A3 当前库存表 8 行（实际 {table0.get('row_count')}）")
    check(cur.get("roots") == ["T100", "T200"], f"A4 首笔交易为 T100/T200（实际 {cur.get('roots')}）")
    tid0 = table0.get("table_id")

    status, q1 = c.get_json("/api/query/T100")
    check(status == 200 and q1.get("ok"), "A5 追查 T100 链成功")
    check(q1["confirmed"]["total_onhand"] == 480,
          f"A6 T100 链确认在库合计 480 件（实际 {q1['confirmed']['total_onhand']}）")
    totals = company_totals(q1)
    expect = {"C01": 100, "C02": 50, "C03": 200, "C04": 0, "C05": 100, "C06": 30}
    check(totals == expect, f"A7 T100 链按买方公司汇总 {expect}（实际 {totals}）")
    check(q1["pending"]["txn_count"] == 0, "A8 初始无待核库存")
    check(len(q1["details"]) == 6, f"A9 T100 链共 6 笔（实际 {len(q1['details'])}）")
    upstream_of = {d["txn_no"]: d["upstream_txn_no"] for d in q1["details"]}
    check(upstream_of.get("T111") == "T110" and upstream_of.get("T121") == "T120",
          "A10 明细含每笔转售的上游交易号（T111←T110，T121←T120）")

    status, q2 = c.get_json("/api/query/T200")
    check(status == 200 and q2["confirmed"]["total_onhand"] == 380,
          f"A11 T200 链确认在库合计 380 件（实际 {q2['confirmed']['total_onhand']}）")

    # ---------------------------------------------------------------- B. 坏表上传 -> 原表不动
    print("\n[B] 五类坏库存表上传：整表拒绝并保留原表")
    bad_cases = [
        ("inventory_bad_missing_voucher.csv", "missing_voucher", "T999", "缺凭证"),
        ("inventory_bad_broken_chain.csv", "broken_chain", "T110", "断链"),
        ("inventory_bad_cycle.csv", "cycle", "T300", "成环"),
        ("inventory_bad_company_mismatch.csv", "company_mismatch", "T120", "公司不衔接"),
        ("inventory_bad_qty_overflow.csv", "qty_overflow", "T100", "数量超限"),
    ]
    for idx, (fname, kind, txn, label) in enumerate(bad_cases, start=1):
        status, resp = c.post_multipart("/api/inventory/upload", {}, "inventory_file",
                                        fname, sample(fname))
        kinds = resp.get("error_kinds") or []
        check(status == 422 and kind in kinds,
              f"B{idx}.1 {label}样例被拒（HTTP {status}，错误类型 {kinds}）")
        msgs = "\n".join(e.get("message", "") for e in resp.get("validation_errors", []))
        check(txn in msgs, f"B{idx}.2 {label}错误指出了问题交易 {txn}")
        status, cur2 = c.get_json("/api/inventory/current")
        check(cur2["table"]["table_id"] == tid0 and cur2["table"]["row_count"] == 8,
              f"B{idx}.3 原库存表保持 V#{tid0} / 8 行不变")

    # ---------------------------------------------------------------- C. 整表替换
    print("\n[C] 整表替换：盘点调整表生效")
    status, resp = c.post_multipart("/api/inventory/upload", {"label": "盘点调整"},
                                    "inventory_file", "inventory_resale_adjust.csv",
                                    sample("inventory_resale_adjust.csv"))
    tid1 = resp.get("table_id")
    check(status == 200 and resp.get("ok") and tid1 and tid1 > tid0,
          f"C1 调整表整表替换成功，新版本 V#{tid1}（旧 V#{tid0}）")
    status, cur3 = c.get_json("/api/inventory/current")
    check(cur3["table"]["table_id"] == tid1 and cur3["table"]["row_count"] == 8,
          "C2 当前库存表已切换到新版本")
    check(any(t["table_id"] == tid0 and t["status"] == "replaced" for t in cur3.get("history", [])),
          "C3 旧版本保留为已替换（replaced）备查")
    status, q3 = c.get_json("/api/query/T100")
    check(q3["confirmed"]["total_onhand"] == 530,
          f"C4 新查询按新表出数：T100 链确认合计 530 件（实际 {q3['confirmed']['total_onhand']}）")
    totals3 = company_totals(q3)
    check(totals3.get("C03") == 160 and totals3.get("C04") == 40 and totals3.get("C06") == 80,
          f"C5 新表公司汇总 C03=160 / C04=40 / C06=80（实际 {totals3}）")

    # ---------------------------------------------------------------- D. 凭证更正入账
    print("\n[D] 凭证更正入账 -> 新查询反映现行底表")
    status, resp = c.post_json("/api/vouchers/T110", {"status": "pending"})
    check(status == 200 and resp.get("ok") and resp.get("kind") == "status_change",
          "D1 T110 凭证更正为待核（status_change）")
    status, q4 = c.get_json("/api/query/T100")
    check(pending_txns(q4) == {"T110", "T111", "T112"},
          f"D2 T110 待核后其下游连带待核：{sorted(pending_txns(q4))}")
    check(q4["pending"]["total_onhand"] == 250,
          f"D3 待核在库单列 250 件（实际 {q4['pending']['total_onhand']}）")
    check(q4["confirmed"]["total_onhand"] == 280,
          f"D4 确认合计降至 280 件（实际 {q4['confirmed']['total_onhand']}）")
    totals4 = company_totals(q4)
    check("C02" not in totals4 and "C03" not in totals4 and "C04" not in totals4,
          "D5 待核公司 C02/C03/C04 不再计入确认汇总")

    status, resp = c.post_json("/api/vouchers/T121",
                               {"seller_id": "C09", "seller_name": "外部贸易公司"})
    check(status == 200 and resp.get("ok") and resp.get("kind") == "correct",
          "D6 T121 凭证卖方更正为 C09（correct）")
    status, q5 = c.get_json("/api/query/T100")
    check("T121" in pending_txns(q5),
          "D7 T121 与上游 T120（买方 C05）接不上 -> 单列待核")
    check(q5["confirmed"]["total_onhand"] == 200,
          f"D8 确认合计降至 200 件（实际 {q5['confirmed']['total_onhand']}）")
    t121 = next(d for d in q5["details"] if d["txn_no"] == "T121")
    check(any("不衔接" in r for r in t121["reasons"]),
          f"D9 T121 待核原因含“与上游公司不衔接”（实际 {t121['reasons']}）")

    status, _ = c.post_json("/api/vouchers/T121",
                            {"seller_id": "C05", "seller_name": "北京销售有限公司"})
    status2, _ = c.post_json("/api/vouchers/T110", {"status": "posted"})
    check(status == 200 and status2 == 200, "D10 恢复 T121 卖方 / T110 状态")
    status, q6 = c.get_json("/api/query/T100")
    check(q6["confirmed"]["total_onhand"] == 530 and q6["pending"]["txn_count"] == 0,
          "D11 恢复后确认合计回到 530 件、无待核")

    # ---------------------------------------------------------------- E. CSV 批量更正
    print("\n[E] CSV 批量更正：T210 转待核")
    status, resp = c.post_multipart("/api/vouchers/upload", {}, "voucher_file",
                                    "vouchers_supplement.csv", sample("vouchers_supplement.csv"))
    check(status == 200 and resp.get("ok") and resp["result"]["updated"] == 1,
          "E1 vouchers_supplement.csv 导入，更正 1 笔")
    status, q7 = c.get_json("/api/query/T200")
    check(pending_txns(q7) == {"T210"} and q7["pending"]["total_onhand"] == 300,
          f"E2 T210 及其在库 300 件单列待核（实际 {sorted(pending_txns(q7))}）")
    check(q7["confirmed"]["total_onhand"] == 80 and company_totals(q7) == {"C07": 80},
          "E3 T200 链其余有效库存 80 件照常计入确认（C07）")
    status, _ = c.post_json("/api/vouchers/T210", {"status": "posted"})
    status, q8 = c.get_json("/api/query/T200")
    check(q8["confirmed"]["total_onhand"] == 380 and q8["pending"]["txn_count"] == 0,
          "E4 T210 恢复正常后确认合计回到 380 件")

    # ---------------------------------------------------------------- F. 快照一致性
    print("\n[F] 同一查询内明细与合计一致（同一已提交快照）")
    status, q9 = c.get_json("/api/query/T100")
    valid_onhand = sum(d["qty_onhand"] for d in q9["details"] if d["valid"])
    pending_onhand = sum(d["qty_onhand"] for d in q9["details"] if not d["valid"])
    check(valid_onhand == q9["confirmed"]["total_onhand"],
          f"F1 有效明细在库之和 {valid_onhand} == 确认合计 {q9['confirmed']['total_onhand']}")
    check(sum(company_totals(q9).values()) == q9["confirmed"]["total_onhand"],
          "F2 公司汇总之和 == 确认合计")
    check(pending_onhand == q9["pending"]["total_onhand"],
          f"F3 待核明细之和 {pending_onhand} == 待核小计 {q9['pending']['total_onhand']}")
    check(len(q9["details"]) == q9["confirmed"]["txn_count"] + q9["pending"]["txn_count"],
          "F4 明细笔数 == 确认笔数 + 待核笔数（同一库存表/底表切分）")
    check(q9.get("table_id") == tid1, "F5 查询响应标注所用库存表版本")

    # ---------------------------------------------------------------- G. 页面冒烟
    print("\n[G] 页面冒烟")
    for path, kw in [("/", "核对看板"), ("/inventory", "库存表"),
                     ("/query?root=T100", "按买方公司汇总"), ("/vouchers", "凭证底表")]:
        status, body = c.request(path)
        text = body.decode("utf-8", errors="replace")
        check(status == 200 and kw in text, f"G {path} 页面 200 且含“{kw}”")

    # ---------------------------------------------------------------- H. 恢复初始库存表（脚本可重复执行）
    print("\n[H] 恢复初始转售分支库存表（保证脚本可重复跑）")
    status, resp = c.post_multipart("/api/inventory/upload", {"label": "恢复初始样例"},
                                    "inventory_file", "inventory_resale_branch.csv",
                                    sample("inventory_resale_branch.csv"))
    check(status == 200 and resp.get("ok"), "H1 重新上传转售分支样例成功")
    status, q10 = c.get_json("/api/query/T100")
    check(q10["confirmed"]["total_onhand"] == 480 and q10["pending"]["txn_count"] == 0,
          "H2 T100 链恢复为 480 件、无待核")
    status, q11 = c.get_json("/api/query/T200")
    check(q11["confirmed"]["total_onhand"] == 380, "H3 T200 链恢复为 380 件")

    # ---------------------------------------------------------------- 汇总
    print(f"\n== 共 {CHECKS} 项检查，失败 {len(FAILURES)} 项")
    if FAILURES:
        print("失败明细：")
        for f in FAILURES:
            print("  -", f)
        return 1
    print("全部通过 ✅")
    return 0


if __name__ == "__main__":
    sys.exit(main())
