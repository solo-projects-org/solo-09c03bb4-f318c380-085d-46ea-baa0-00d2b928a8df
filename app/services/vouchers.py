"""凭证底表：CSV 导入（按交易号合并）与网页单笔更正入账。

凭证记录每笔交易的现行买卖方公司与状态（正常 / 待核）。库存追查查询
始终读取本表的最新已提交状态，因此凭证更正入账后，新查询立即反映
现行底表的买卖方与状态。
"""
from __future__ import annotations

import json
from datetime import datetime

from . import csvio

POSTED = "posted"
PENDING = "pending"

STATUS_LABELS: dict[str, str] = {
    POSTED: "正常",
    PENDING: "待核",
}

_STATUS_ALIASES = {
    "posted": POSTED, "ok": POSTED, "normal": POSTED, "booked": POSTED,
    "正常": POSTED, "已入账": POSTED, "入账": POSTED, "有效": POSTED,
    "pending": PENDING, "hold": PENDING, "todo": PENDING,
    "待核": PENDING, "待核实": PENDING, "待确认": PENDING, "挂起": PENDING,
}

VOUCHER_ALIASES: dict[str, list[str]] = {
    "txn_no": [
        "txnno", "transactionno", "voucherno", "docno",
        "交易号", "交易编号", "凭证号", "凭证编号", "单据号", "单据编号",
    ],
    "txn_date": [
        "txndate", "date", "transactiondate", "voucherdate",
        "日期", "交易日期", "入账日期", "凭证日期",
    ],
    "seller_id": [
        "sellerid", "seller", "sellercode", "sellercompanyid",
        "卖方", "销售方", "卖方编码", "卖方公司编码", "销售方编码", "销售公司编码",
    ],
    "seller_name": ["sellername", "sellercompanyname", "卖方名称", "销售方名称", "卖方公司名称"],
    "buyer_id": [
        "buyerid", "buyer", "buyercode", "buyercompanyid",
        "买方", "购买方", "采购方", "买方编码", "买方公司编码", "采购方编码",
    ],
    "buyer_name": ["buyername", "buyercompanyname", "买方名称", "购买方名称", "买方公司名称"],
    "status": [
        "status", "voucherstatus", "state",
        "状态", "凭证状态", "入账状态",
    ],
    "memo": ["memo", "note", "remark", "description", "备注", "摘要", "说明"],
}


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def event_payload(obj: dict) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True)


def parse_status(raw):
    """状态单元格 -> posted/pending；空 -> None（导入时表示不改动）。"""
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    key = s.lower()
    if key in _STATUS_ALIASES:
        return _STATUS_ALIASES[key]
    if s in _STATUS_ALIASES:
        return _STATUS_ALIASES[s]
    raise ValueError(f"无法识别凭证状态（应为 正常/待核）：{raw!r}")


def parse_voucher_csv(text):
    """解析凭证 CSV，返回 (rows, errors)。整体缺列抛 CsvFormatError。"""
    reader = csvio.open_dict_reader(text)
    if not reader.fieldnames:
        raise csvio.CsvFormatError("凭证 CSV 内容为空或缺少表头")
    hmap = csvio.build_header_map(reader.fieldnames, VOUCHER_ALIASES)
    missing = [c for c in ("txn_no", "seller_id", "buyer_id") if c not in hmap]
    if missing:
        raise csvio.CsvFormatError(
            "凭证 CSV 缺少必需列（至少需要 交易号、卖方、买方 三列）；"
            f"未识别列：{', '.join(missing)}"
        )

    def val(row, key):
        col = hmap.get(key)
        return (row.get(col) or "").strip() if col else ""

    rows: list[dict] = []
    errors: list[str] = []
    for line_no, row in enumerate(reader, start=2):
        if csvio.row_is_empty(row):
            continue
        txn_no = val(row, "txn_no")
        if not txn_no:
            errors.append(f"第 {line_no} 行：交易号为空，已跳过")
            continue
        seller_id = val(row, "seller_id")
        buyer_id = val(row, "buyer_id")
        if not seller_id or not buyer_id:
            errors.append(f"第 {line_no} 行（交易号 {txn_no}）：卖方 / 买方公司编码不能为空，已跳过")
            continue
        try:
            status = parse_status(val(row, "status"))
        except ValueError as exc:
            errors.append(f"第 {line_no} 行（交易号 {txn_no}）：{exc}，已跳过")
            continue
        rows.append(
            {
                "txn_no": txn_no,
                "txn_date": val(row, "txn_date") or None,
                "seller_id": seller_id,
                "seller_name": val(row, "seller_name") or None,
                "buyer_id": buyer_id,
                "buyer_name": val(row, "buyer_name") or None,
                "status": status,  # None 表示导入时不改动状态
                "memo": val(row, "memo") or None,
            }
        )
    return rows, errors


def load_voucher_map(conn) -> dict[str, dict]:
    rows = conn.execute("SELECT * FROM vouchers ORDER BY txn_no").fetchall()
    return {r["txn_no"]: dict(r) for r in rows}


def _record_event(conn, txn_no: str, action: str, kind: str, payload: dict,
                  filename: str | None, now: str) -> None:
    conn.execute(
        """
        INSERT INTO voucher_events (txn_no, action, change_kind, payload, source_filename, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (txn_no, action, kind, event_payload(payload), filename, now),
    )


def _classify_change(old, new_status) -> str:
    if old is None:
        return "created"
    if new_status is not None and new_status != old["status"]:
        return "status_change"
    return "correct"


def import_csv_rows(conn, rows: list[dict], filename: str | None = None) -> dict:
    """把解析后的凭证行按交易号合并入库（非空字段覆盖；状态留空则不改动）。"""
    now = now_str()
    created = updated = unchanged = 0
    details = []

    for r in rows:
        txn_no = r["txn_no"]
        old = conn.execute(
            "SELECT * FROM vouchers WHERE txn_no=?", (txn_no,)
        ).fetchone()
        new_status = r.get("status")

        if old is None:
            conn.execute(
                """
                INSERT INTO vouchers (
                    txn_no, txn_date, seller_id, seller_name, buyer_id, buyer_name,
                    status, memo, source, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    txn_no, r.get("txn_date"), r["seller_id"], r.get("seller_name"),
                    r["buyer_id"], r.get("buyer_name"), new_status or POSTED,
                    r.get("memo"), filename, now, now,
                ),
            )
            kind = "created"
            created += 1
        else:
            merged = {
                "txn_date": r.get("txn_date") or old["txn_date"],
                "seller_id": r["seller_id"],
                "seller_name": r.get("seller_name") or old["seller_name"],
                "buyer_id": r["buyer_id"],
                "buyer_name": r.get("buyer_name") or old["buyer_name"],
                "status": new_status or old["status"],
                "memo": r.get("memo") or old["memo"],
            }
            changed = any(merged[k] != old[k] for k in merged)
            if changed:
                kind = _classify_change(old, new_status)
                conn.execute(
                    """
                    UPDATE vouchers SET
                        txn_date=?, seller_id=?, seller_name=?, buyer_id=?, buyer_name=?,
                        status=?, memo=?, source=?, updated_at=?
                    WHERE txn_no=?
                    """,
                    (
                        merged["txn_date"], merged["seller_id"], merged["seller_name"],
                        merged["buyer_id"], merged["buyer_name"], merged["status"],
                        merged["memo"], filename or old["source"], now, txn_no,
                    ),
                )
                updated += 1
            else:
                kind = "unchanged"
                unchanged += 1

        _record_event(conn, txn_no, "csv_import", kind, {"filename": filename, "row": r},
                      filename, now)
        details.append({"txn_no": txn_no, "kind": kind})

    return {"created": created, "updated": updated, "unchanged": unchanged,
            "details": details}


def save_web_voucher(conn, data: dict) -> dict:
    """网页 / API 单笔更正入账（全字段显式覆盖）。调用方负责提交事务。"""
    now = now_str()
    txn_no = (data.get("txn_no") or "").strip()
    if not txn_no:
        raise ValueError("交易号不能为空")
    seller_id = (data.get("seller_id") or "").strip()
    buyer_id = (data.get("buyer_id") or "").strip()
    if not seller_id or not buyer_id:
        raise ValueError("卖方 / 买方公司编码不能为空")
    status = parse_status(data.get("status")) or POSTED

    values = {
        "txn_date": (data.get("txn_date") or "").strip() or None,
        "seller_id": seller_id,
        "seller_name": (data.get("seller_name") or "").strip() or None,
        "buyer_id": buyer_id,
        "buyer_name": (data.get("buyer_name") or "").strip() or None,
        "status": status,
        "memo": (data.get("memo") or "").strip() or None,
    }

    old = conn.execute("SELECT * FROM vouchers WHERE txn_no=?", (txn_no,)).fetchone()
    if old is None:
        conn.execute(
            """
            INSERT INTO vouchers (
                txn_no, txn_date, seller_id, seller_name, buyer_id, buyer_name,
                status, memo, source, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'web', ?, ?)
            """,
            (
                txn_no, values["txn_date"], values["seller_id"], values["seller_name"],
                values["buyer_id"], values["buyer_name"], values["status"],
                values["memo"], now, now,
            ),
        )
        kind = "created"
    else:
        changed = any(values[k] != old[k] for k in values)
        kind = "unchanged"
        if changed:
            kind = _classify_change(old, status)
        conn.execute(
            """
            UPDATE vouchers SET
                txn_date=?, seller_id=?, seller_name=?, buyer_id=?, buyer_name=?,
                status=?, memo=?, source='web', updated_at=?
            WHERE txn_no=?
            """,
            (
                values["txn_date"], values["seller_id"], values["seller_name"],
                values["buyer_id"], values["buyer_name"], values["status"],
                values["memo"], now, txn_no,
            ),
        )

    _record_event(conn, txn_no, "web_save", kind, {"txn_no": txn_no, **values}, None, now)
    return {"kind": kind, "txn_no": txn_no, "status": status}


def list_events(conn, limit: int = 15):
    return [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM voucher_events ORDER BY event_id DESC LIMIT ?", (limit,)
        ).fetchall()
    ]


def list_txn_events(conn, txn_no: str, limit: int = 10):
    return [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM voucher_events WHERE txn_no=? ORDER BY event_id DESC LIMIT ?",
            (txn_no, limit),
        ).fetchall()
    ]
