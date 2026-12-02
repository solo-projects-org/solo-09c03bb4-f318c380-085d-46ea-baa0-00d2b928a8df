"""凭证报账：CSV 批量导入（按交易号合并、可补报/更正）与网页单笔保存。"""
from __future__ import annotations

import json

from .. import db
from . import recon


def _touch_company(conn, company_id: str | None, name: str | None, now: str) -> None:
    if not company_id:
        return
    conn.execute(
        """
        INSERT INTO bookkeeping_companies (company_id, company_name, first_seen_at, last_seen_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(company_id) DO UPDATE SET
            company_name = COALESCE(excluded.company_name, bookkeeping_companies.company_name),
            last_seen_at = excluded.last_seen_at
        """,
        (company_id, name, now, now),
    )


def _record_event(conn, txn_no: str, action: str, kind: str, payload: dict,
                  filename: str | None, now: str, period: str | None) -> None:
    conn.execute(
        """
        INSERT INTO voucher_events
            (txn_no, period_month, action, change_kind, payload, source_filename, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (txn_no, period, action, kind, recon.event_payload(payload), filename, now),
    )


def voucher_company_ids(conn) -> list[str]:
    return recon.voucher_company_ids(conn)


def import_csv_rows(conn, rows: list[dict], filename: str | None = None,
                    period_month: str | None = None) -> dict:
    """把解析后的凭证行按交易号合并入库，并重建当前生效树底表。

    CSV 采用“非空字段才覆盖”的合并语义：补报文件可以只带交易号和缺失的那一方金额；
    更正金额时带上新值即可。全新交易按行内字段建记录，空金额即缺报。
    """
    now = recon.now_str()
    period = period_month or db.get_meta(conn, "period_month", "2026-11")
    created = updated = unchanged = 0
    details = []

    for r in rows:
        txn_no = r["txn_no"]
        old = conn.execute(
            "SELECT * FROM vouchers WHERE txn_no=?", (txn_no,)
        ).fetchone()
        incoming = {
            "txn_date": r.get("txn_date"),
            "seller_id": r.get("seller_id"),
            "buyer_id": r.get("buyer_id"),
            "seller_name": r.get("seller_name"),
            "buyer_name": r.get("buyer_name"),
            "seller_amount_fen": r.get("seller_amount_fen"),
            "buyer_amount_fen": r.get("buyer_amount_fen"),
            "memo": r.get("memo"),
        }

        if old is None:
            conn.execute(
                """
                INSERT INTO vouchers (
                    txn_no, period_month, txn_date, seller_id, buyer_id,
                    seller_name, buyer_name, seller_amount_fen, buyer_amount_fen,
                    memo, source, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    txn_no, period, incoming["txn_date"], incoming["seller_id"],
                    incoming["buyer_id"], incoming["seller_name"], incoming["buyer_name"],
                    incoming["seller_amount_fen"], incoming["buyer_amount_fen"],
                    incoming["memo"], filename, now, now,
                ),
            )
            kind = "created"
            created += 1
        else:
            merged = {}
            for key, new_val in incoming.items():
                merged[key] = new_val if new_val is not None else old[key]
            changed = any(merged[k] != old[k] for k in incoming)
            if changed:
                # 判断是补报（原来有空金额被填上）还是更正
                filled_missing = (
                    (old["seller_amount_fen"] is None and merged["seller_amount_fen"] is not None)
                    or (old["buyer_amount_fen"] is None and merged["buyer_amount_fen"] is not None)
                )
                kind = "supplement" if filled_missing else "correct"
                conn.execute(
                    """
                    UPDATE vouchers SET
                        period_month=?, txn_date=?, seller_id=?, buyer_id=?,
                        seller_name=?, buyer_name=?, seller_amount_fen=?, buyer_amount_fen=?,
                        memo=?, source=?, updated_at=?
                    WHERE txn_no=?
                    """,
                    (
                        period, merged["txn_date"], merged["seller_id"], merged["buyer_id"],
                        merged["seller_name"], merged["buyer_name"],
                        merged["seller_amount_fen"], merged["buyer_amount_fen"],
                        merged["memo"], filename or old["source"], now, txn_no,
                    ),
                )
                updated += 1
            else:
                kind = "unchanged"
                unchanged += 1

        _touch_company(conn, incoming["seller_id"], incoming["seller_name"], now)
        _touch_company(conn, incoming["buyer_id"], incoming["buyer_name"], now)
        _record_event(
            conn, txn_no, "csv_import", kind,
            {"filename": filename, "row": r}, filename, now, period,
        )
        details.append({"txn_no": txn_no, "kind": kind})

    rebuild = recon.rebuild_active_recon(conn)
    return {
        "created": created,
        "updated": updated,
        "unchanged": unchanged,
        "details": details,
        "recon": rebuild,
    }


def save_web_voucher(conn, data: dict, period_month: str | None = None) -> dict:
    """网页表单按交易号保存（全字段显式覆盖；金额留空即该方缺报）。"""
    now = recon.now_str()
    period = period_month or db.get_meta(conn, "period_month", "2026-11")
    txn_no = data["txn_no"].strip()
    old = conn.execute("SELECT * FROM vouchers WHERE txn_no=?", (txn_no,)).fetchone()

    fields = (
        "txn_date", "seller_id", "buyer_id", "seller_name", "buyer_name",
        "seller_amount_fen", "buyer_amount_fen", "memo",
    )
    values = {k: (data.get(k) or None) if isinstance(data.get(k), str) else data.get(k) for k in fields}
    # 字符串字段统一去空白
    for k in ("txn_date", "seller_id", "buyer_id", "seller_name", "buyer_name", "memo"):
        if values[k] is not None:
            values[k] = str(values[k]).strip() or None

    if old is None:
        conn.execute(
            """
            INSERT INTO vouchers (
                txn_no, period_month, txn_date, seller_id, buyer_id,
                seller_name, buyer_name, seller_amount_fen, buyer_amount_fen,
                memo, source, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'web', ?, ?)
            """,
            (
                txn_no, period, values["txn_date"], values["seller_id"], values["buyer_id"],
                values["seller_name"], values["buyer_name"],
                values["seller_amount_fen"], values["buyer_amount_fen"],
                values["memo"], now, now,
            ),
        )
        kind = "created"
    else:
        filled_missing = (
            (old["seller_amount_fen"] is None and values["seller_amount_fen"] is not None)
            or (old["buyer_amount_fen"] is None and values["buyer_amount_fen"] is not None)
        )
        amount_changed = (
            values["seller_amount_fen"] != old["seller_amount_fen"]
            or values["buyer_amount_fen"] != old["buyer_amount_fen"]
        )
        kind = "supplement" if filled_missing else ("correct" if amount_changed else "web_save")
        conn.execute(
            """
            UPDATE vouchers SET
                period_month=?, txn_date=?, seller_id=?, buyer_id=?,
                seller_name=?, buyer_name=?, seller_amount_fen=?, buyer_amount_fen=?,
                memo=?, source='web', updated_at=?
            WHERE txn_no=?
            """,
            (
                period, values["txn_date"], values["seller_id"], values["buyer_id"],
                values["seller_name"], values["buyer_name"],
                values["seller_amount_fen"], values["buyer_amount_fen"],
                values["memo"], now, txn_no,
            ),
        )

    _touch_company(conn, values["seller_id"], values["seller_name"], now)
    _touch_company(conn, values["buyer_id"], values["buyer_name"], now)
    _record_event(
        conn, txn_no, "web_save", kind, dict(data), None, now, period,
    )
    rebuild = recon.rebuild_active_recon(conn)

    status_info = None
    active = recon.get_active_version(conn)
    if active is not None:
        row = recon.get_txn_recon(conn, active["version_id"], txn_no)
        if row is not None:
            lca_name = None
            if row["lca_id"]:
                node = conn.execute(
                    "SELECT node_name FROM org_nodes WHERE version_id=? AND node_id=?",
                    (active["version_id"], row["lca_id"]),
                ).fetchone()
                lca_name = node["node_name"] if node else row["lca_id"]
            status_info = {
                "classify": row["classify"],
                "status_label": recon.STATUS_LABELS.get(row["classify"], row["classify"]),
                "reason": row["reason"],
                "lca_id": row["lca_id"],
                "lca_name": lca_name,
            }
    return {"kind": kind, "recon": rebuild, "status": status_info}


def list_events(conn, limit: int = 15):
    return [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM voucher_events ORDER BY event_id DESC LIMIT ?", (limit,)
        ).fetchall()
    ]
