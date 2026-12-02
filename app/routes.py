"""Flask 路由：页面 + 供自动化核对使用的 JSON API。

读取类页面（看板 / 库存表 / 库存追查）都在 db.read_snapshot 的同一读事务内
取库存表与凭证底表，保证同一次查询的明细与合计来自同一已提交状态。
"""
from __future__ import annotations

from flask import (
    Blueprint, abort, flash, jsonify, redirect, render_template, request, url_for,
)

from . import db
from .services import csvio
from .services import inventory as inventory_svc
from .services import query as query_svc
from .services import vouchers as voucher_svc

bp = Blueprint("main", __name__)


@bp.context_processor
def inject_template_globals():
    return {
        "VOUCHER_STATUS_LABELS": voucher_svc.STATUS_LABELS,
        "ERROR_KIND_LABELS": inventory_svc.ERROR_KIND_LABELS,
    }


def _load_snapshot(conn):
    """同一快照内取：当前库存表、库存行、凭证底表。调用方须在读事务内。"""
    table = inventory_svc.get_active_table(conn)
    rows = inventory_svc.get_table_rows(conn, table["table_id"]) if table else []
    voucher_map = voucher_svc.load_voucher_map(conn)
    return table, rows, voucher_map


# ---------------------------------------------------------------- 健康检查 / 错误页

@bp.get("/healthz")
def healthz():
    return jsonify({"ok": True, "service": "resale-inventory-trace"})


@bp.app_errorhandler(404)
def not_found(_err):
    return render_template("error.html", code=404, message="页面或数据不存在"), 404


@bp.app_errorhandler(500)
def server_error(err):
    return render_template("error.html", code=500, message=f"服务器内部错误：{err}"), 500


# ---------------------------------------------------------------- 看板

@bp.get("/")
def dashboard():
    conn = db.get_conn()
    with db.read_snapshot(conn):
        table, rows, voucher_map = _load_snapshot(conn)
        roots = inventory_svc.root_txns(rows)
        root_summaries = query_svc.summarize_roots(rows, voucher_map, roots)
        events = voucher_svc.list_events(conn, 10)
        tables = inventory_svc.list_tables(conn, 10)
        period = db.get_meta(conn, "period_month", "2026-11")
        voucher_total = len(voucher_map)
        voucher_pending = sum(1 for v in voucher_map.values() if v["status"] == voucher_svc.PENDING)
    return render_template(
        "dashboard.html",
        table=table, rows=rows, roots=roots, root_summaries=root_summaries,
        events=events, tables=tables, period=period,
        voucher_total=voucher_total, voucher_pending=voucher_pending,
    )


# ---------------------------------------------------------------- 库存表

@bp.get("/inventory")
def inventory_page():
    conn = db.get_conn()
    with db.read_snapshot(conn):
        table, rows, voucher_map = _load_snapshot(conn)
        tables = inventory_svc.list_tables(conn, 20)
        period = db.get_meta(conn, "period_month", "2026-11")
    view_rows = []
    for r in rows:
        v = voucher_map.get(r["txn_no"])
        up_v = voucher_map.get(r["upstream_txn_no"]) if r["upstream_txn_no"] else None
        view_rows.append({
            **r,
            "seller_id": v["seller_id"] if v else None,
            "seller_name": v.get("seller_name") if v else None,
            "buyer_id": v["buyer_id"] if v else None,
            "buyer_name": v.get("buyer_name") if v else None,
            "voucher_status": v.get("status") if v else None,
            "upstream_buyer_id": up_v["buyer_id"] if up_v else None,
        })
    return render_template(
        "inventory.html", table=table, rows=view_rows, tables=tables, period=period,
    )


def _do_inventory_upload(upload, label: str):
    """共享的库存上传逻辑，返回 (result_dict, error_response_or_none)。"""
    if upload is None or not upload.filename:
        return None, ("请选择要上传的库存 CSV 文件。", 400)
    try:
        rows, row_errors = inventory_svc.parse_inventory_csv(upload.read())
    except csvio.CsvFormatError as exc:
        return None, (f"库存 CSV 解析失败：{exc}", 400)

    conn = db.get_conn()
    errors = list(row_errors)
    if errors:
        # 任一行格式非法即整表拒绝（跳过问题行会静默丢库存），原表不动。
        return {"validation_errors": errors}, None
    try:
        result = inventory_svc.replace_inventory(conn, rows,
                                                 filename=upload.filename, label=label)
        conn.commit()
        return {"result": result}, None
    except inventory_svc.InventoryValidationError as exc:
        conn.rollback()
        errors.extend(exc.errors)
    except Exception as exc:  # noqa: BLE001
        conn.rollback()
        return None, (f"库存表替换失败，原库存表未改动：{exc}", 500)
    return {"validation_errors": errors}, None


@bp.post("/inventory/upload")
def inventory_upload():
    upload = request.files.get("inventory_file")
    label = request.form.get("label", "").strip()
    payload, err = _do_inventory_upload(upload, label)
    if err:
        msg, _code = err
        flash(f"{msg}\n原库存表保持不变。", "error")
        return redirect(url_for("main.inventory_page"))
    if "validation_errors" in payload:
        errors = payload["validation_errors"]
        lines = []
        for e in errors[:20]:
            kind = inventory_svc.ERROR_KIND_LABELS.get(e["kind"], e["kind"])
            lines.append(f"【{kind}】{e['message']}")
        flash(
            f"库存表校验未通过（{len(errors)} 类问题），已整表拒绝，原库存表保持不变：\n"
            + "\n".join(lines),
            "error",
        )
        return redirect(url_for("main.inventory_page"))
    r = payload["result"]
    flash(
        f"库存表已整表替换为 V#{r['table_id']}（{r['row_count']} 行，校验通过）。"
        "新的库存追查查询将按本表与现行凭证底表出数。",
        "success",
    )
    return redirect(url_for("main.inventory_page"))


# ---------------------------------------------------------------- 库存追查（首笔链）

@bp.get("/query")
def chain_query():
    conn = db.get_conn()
    with db.read_snapshot(conn):
        table, rows, voucher_map = _load_snapshot(conn)
        roots = inventory_svc.root_txns(rows)
        root = request.args.get("root") or (roots[0] if roots else None)
        view = None
        if root:
            view = query_svc.build_chain_view(rows, voucher_map, root)
        period = db.get_meta(conn, "period_month", "2026-11")
    if root and view is None:
        abort(404)
    return render_template(
        "query.html", table=table, roots=roots, root=root, view=view, period=period,
    )


# ---------------------------------------------------------------- 凭证底表

@bp.get("/vouchers")
def vouchers_page():
    conn = db.get_conn()
    status = request.args.get("status", "all")
    q = request.args.get("q", "").strip()
    with db.read_snapshot(conn):
        all_rows = list(voucher_svc.load_voucher_map(conn).values())
        events = voucher_svc.list_events(conn, 10)
    counts = {
        "all": len(all_rows),
        voucher_svc.POSTED: sum(1 for r in all_rows if r["status"] == voucher_svc.POSTED),
        voucher_svc.PENDING: sum(1 for r in all_rows if r["status"] == voucher_svc.PENDING),
    }
    rows = all_rows
    if status in voucher_svc.STATUS_LABELS:
        rows = [r for r in rows if r["status"] == status]
    if q:
        like = q.lower()
        rows = [
            r for r in rows
            if like in (r["txn_no"] or "").lower()
            or like in (r.get("seller_id") or "").lower()
            or like in (r.get("buyer_id") or "").lower()
            or like in (r.get("seller_name") or "").lower()
            or like in (r.get("buyer_name") or "").lower()
            or like in (r.get("memo") or "").lower()
        ]
    return render_template(
        "vouchers.html", rows=rows, status=status, q=q, events=events, counts=counts,
    )


@bp.get("/vouchers/new")
def voucher_new():
    return render_template("voucher_edit.html", voucher=None, events=[])


@bp.get("/vouchers/<txn_no>/edit")
def voucher_edit(txn_no: str):
    conn = db.get_conn()
    v = conn.execute("SELECT * FROM vouchers WHERE txn_no=?", (txn_no,)).fetchone()
    if v is None:
        abort(404)
    events = voucher_svc.list_txn_events(conn, txn_no)
    return render_template("voucher_edit.html", voucher=dict(v), events=events)


@bp.post("/vouchers/save")
def voucher_save():
    conn = db.get_conn()
    form = request.form
    txn_no = form.get("txn_no", "").strip()
    try:
        result = voucher_svc.save_web_voucher(conn, dict(form))
        conn.commit()
    except ValueError as exc:
        conn.rollback()
        flash(f"保存失败，原凭证未改动：{exc}", "error")
        return redirect(url_for("main.voucher_edit", txn_no=txn_no)
                        if txn_no else url_for("main.voucher_new"))
    except Exception as exc:  # noqa: BLE001
        conn.rollback()
        flash(f"保存失败，原凭证未改动：{exc}", "error")
        return redirect(url_for("main.vouchers_page"))

    kind_labels = {"created": "新增", "correct": "更正", "status_change": "状态变更",
                   "unchanged": "无变化"}
    flash(
        f"凭证 {result['txn_no']} 已{kind_labels.get(result['kind'], result['kind'])}入账"
        f"（状态：{voucher_svc.STATUS_LABELS.get(result['status'])}）。"
        "新的库存追查查询将按现行底表出数。",
        "success",
    )
    return redirect(url_for("main.vouchers_page", q=result["txn_no"]))


@bp.post("/vouchers/upload")
def voucher_upload():
    conn = db.get_conn()
    upload = request.files.get("voucher_file")
    if upload is None or not upload.filename:
        flash("请选择凭证 CSV 文件。", "error")
        return redirect(url_for("main.vouchers_page"))
    try:
        rows, row_errors = voucher_svc.parse_voucher_csv(upload.read())
        result = voucher_svc.import_csv_rows(conn, rows, filename=upload.filename)
        conn.commit()
    except csvio.CsvFormatError as exc:
        conn.rollback()
        flash(f"凭证 CSV 解析失败：{exc}", "error")
        return redirect(url_for("main.vouchers_page"))
    except Exception as exc:  # noqa: BLE001
        conn.rollback()
        flash(f"凭证导入失败：{exc}", "error")
        return redirect(url_for("main.vouchers_page"))

    flash(
        f"凭证导入完成：新增 {result['created']} 笔，更正 {result['updated']} 笔，"
        f"无变化 {result['unchanged']} 笔。新的库存追查查询将按现行底表出数。",
        "success",
    )
    if row_errors:
        flash("部分行被跳过：\n" + "\n".join(row_errors[:20]), "error")
    return redirect(url_for("main.vouchers_page"))


# ---------------------------------------------------------------- JSON API

@bp.get("/api/inventory/current")
def api_inventory_current():
    conn = db.get_conn()
    with db.read_snapshot(conn):
        table, rows, voucher_map = _load_snapshot(conn)
        tables = inventory_svc.list_tables(conn, 50)
    if table is None:
        return jsonify({"ok": True, "table": None, "rows": [], "roots": []})
    return jsonify({
        "ok": True,
        "table": table,
        "roots": inventory_svc.root_txns(rows),
        "rows": [
            {
                **r,
                "seller_id": (voucher_map.get(r["txn_no"]) or {}).get("seller_id"),
                "buyer_id": (voucher_map.get(r["txn_no"]) or {}).get("buyer_id"),
                "voucher_status": (voucher_map.get(r["txn_no"]) or {}).get("status"),
            }
            for r in rows
        ],
        "history": tables,
    })


@bp.get("/api/query/<root_txn>")
def api_chain_query(root_txn: str):
    conn = db.get_conn()
    with db.read_snapshot(conn):
        table, rows, voucher_map = _load_snapshot(conn)
        view = query_svc.build_chain_view(rows, voucher_map, root_txn)
    if table is None:
        return jsonify({"ok": False, "error": "尚无生效库存表"}), 409
    if view is None:
        return jsonify({"ok": False, "error": f"交易 {root_txn} 不在当前库存表中"}), 404
    return jsonify({
        "ok": True,
        "table_id": table["table_id"],
        "snapshot": "同一读事务内的库存表与凭证底表",
        **view,
    })


@bp.get("/api/vouchers")
def api_vouchers():
    conn = db.get_conn()
    status = request.args.get("status", "all")
    with db.read_snapshot(conn):
        voucher_map = voucher_svc.load_voucher_map(conn)
    rows = list(voucher_map.values())
    if status in voucher_svc.STATUS_LABELS:
        rows = [r for r in rows if r["status"] == status]
    return jsonify({"ok": True, "vouchers": rows})


@bp.post("/api/inventory/upload")
def api_inventory_upload():
    upload = request.files.get("inventory_file")
    label = request.form.get("label", "").strip()
    payload, err = _do_inventory_upload(upload, label)
    if err:
        msg, code = err
        return jsonify({"ok": False, "error": msg}), code
    if "validation_errors" in payload:
        errors = payload["validation_errors"]
        return jsonify({
            "ok": False,
            "error": "库存表校验未通过，已整表拒绝，原库存表保持不变",
            "validation_errors": errors,
            "error_kinds": sorted({e["kind"] for e in errors}),
        }), 422
    return jsonify({"ok": True, **payload["result"]})


@bp.post("/api/vouchers/upload")
def api_voucher_upload():
    conn = db.get_conn()
    upload = request.files.get("voucher_file")
    if upload is None or not upload.filename:
        return jsonify({"ok": False, "error": "缺少 voucher_file"}), 400
    try:
        rows, row_errors = voucher_svc.parse_voucher_csv(upload.read())
        result = voucher_svc.import_csv_rows(conn, rows, filename=upload.filename)
        conn.commit()
    except csvio.CsvFormatError as exc:
        conn.rollback()
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception as exc:  # noqa: BLE001
        conn.rollback()
        return jsonify({"ok": False, "error": str(exc)}), 500
    return jsonify({"ok": True, "result": result, "row_errors": row_errors})


@bp.post("/api/vouchers/<txn_no>")
def api_voucher_save(txn_no: str):
    """凭证更正入账（JSON）。只传需要修改的字段，其余沿用原值。"""
    conn = db.get_conn()
    old = conn.execute("SELECT * FROM vouchers WHERE txn_no=?", (txn_no,)).fetchone()
    data = dict(old) if old else {"txn_no": txn_no}
    body = request.get_json(silent=True) or request.form.to_dict()
    if not body:
        return jsonify({"ok": False, "error": "缺少 JSON 请求体"}), 400
    data.update({k: v for k, v in body.items() if k in (
        "txn_date", "seller_id", "seller_name", "buyer_id", "buyer_name",
        "status", "memo",
    )})
    data["txn_no"] = txn_no
    try:
        result = voucher_svc.save_web_voucher(conn, data)
        conn.commit()
    except ValueError as exc:
        conn.rollback()
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception as exc:  # noqa: BLE001
        conn.rollback()
        return jsonify({"ok": False, "error": str(exc)}), 500
    return jsonify({"ok": True, **result})
