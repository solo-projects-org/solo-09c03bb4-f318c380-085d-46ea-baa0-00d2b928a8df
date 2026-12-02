"""Flask 路由：页面 + 供自动化核对使用的 JSON API。"""
from __future__ import annotations

import json

from flask import (
    Blueprint, abort, flash, jsonify, redirect, render_template, request, url_for,
)

from . import db
from .formatting import format_yuan, yuan_to_fen
from .services import recon, tree as tree_svc, versions as version_svc, vouchers as voucher_svc

bp = Blueprint("main", __name__)


@bp.context_processor
def inject_template_globals():
    return {"STATUS_LABELS": recon.STATUS_LABELS}


# ---------------------------------------------------------------- 健康检查 / 错误页

@bp.get("/healthz")
def healthz():
    return jsonify({"ok": True, "service": "group-internal-recon"})


@bp.app_errorhandler(404)
def not_found(_err):
    return render_template("error.html", code=404, message="页面或组织节点不存在"), 404


@bp.app_errorhandler(500)
def server_error(err):
    return render_template("error.html", code=500, message=f"服务器内部错误：{err}"), 500


# ---------------------------------------------------------------- 看板

@bp.get("/")
def dashboard():
    conn = db.get_conn()
    active = recon.get_active_version(conn)
    period = db.get_meta(conn, "period_month", "2026-11")
    summary = None
    pending_rows = []
    if active is not None:
        vid = active["version_id"]
        summary = conn.execute(
            """
            SELECT COUNT(*) AS total,
                   COALESCE(SUM(CASE WHEN classify='eligible' THEN 1 ELSE 0 END),0) AS elig_count,
                   COALESCE(SUM(CASE WHEN classify='eligible' THEN stake_fen END),0) AS elig_fen,
                   COALESCE(SUM(CASE WHEN classify='missing' THEN 1 ELSE 0 END),0) AS missing_count,
                   COALESCE(SUM(CASE WHEN classify='mismatch' THEN 1 ELSE 0 END),0) AS mismatch_count,
                   COALESCE(SUM(CASE WHEN classify='unknown_org' THEN 1 ELSE 0 END),0) AS unknown_count
            FROM recon_txn WHERE version_id=?
            """,
            (vid,),
        ).fetchone()
        pending_rows = conn.execute(
            """
            SELECT t.*, n.node_name AS lca_name
            FROM recon_txn t
            LEFT JOIN org_nodes n ON n.version_id=t.version_id AND n.node_id=t.lca_id
            WHERE t.version_id=? AND t.classify != 'eligible'
            ORDER BY CASE t.classify WHEN 'missing' THEN 1 WHEN 'mismatch' THEN 2 ELSE 3 END,
                     t.txn_no
            """,
            (vid,),
        ).fetchall()
    versions = conn.execute(
        "SELECT * FROM tree_versions ORDER BY version_id DESC"
    ).fetchall()
    events = voucher_svc.list_events(conn, 10)
    company_count = conn.execute(
        "SELECT COUNT(*) AS c FROM bookkeeping_companies"
    ).fetchone()["c"]
    staged_count = sum(1 for v in versions if v["status"] == "staged")
    return render_template(
        "dashboard.html",
        active=active, period=period, summary=summary,
        pending_rows=pending_rows, versions=versions, events=events,
        company_count=company_count, staged_count=staged_count,
    )


# ---------------------------------------------------------------- 组织树 / 逐级底表

@bp.get("/tree")
def tree_browser():
    conn = db.get_conn()
    active = recon.get_active_version(conn)
    period = db.get_meta(conn, "period_month", "2026-11")
    rows = recon.get_tree_table(conn, active["version_id"]) if active else []
    return render_template("tree.html", active=active, rows=rows, period=period)


@bp.get("/org/<node_id>")
def org_detail(node_id: str):
    conn = db.get_conn()
    active = recon.get_active_version(conn)
    vid_arg = request.args.get("v", type=int)
    vid = vid_arg or (active["version_id"] if active else None)
    if vid is None:
        abort(404)
    view = recon.get_org_view(conn, vid, node_id)
    if view is None:
        abort(404)
    period = db.get_meta(conn, "period_month", "2026-11")
    return render_template(
        "org_detail.html", view=view, active=active, period=period,
        money=format_yuan,
    )


@bp.get("/tree/versions")
def tree_versions():
    conn = db.get_conn()
    versions = conn.execute(
        """
        SELECT v.*,
               (SELECT COUNT(*) FROM org_nodes n WHERE n.version_id=v.version_id) AS node_count
        FROM tree_versions v ORDER BY v.version_id DESC
        """
    ).fetchall()
    company_count = conn.execute(
        "SELECT COUNT(*) AS c FROM bookkeeping_companies"
    ).fetchone()["c"]
    company_ids = [r["company_id"] for r in conn.execute(
        "SELECT company_id FROM bookkeeping_companies ORDER BY company_id"
    ).fetchall()]
    return render_template(
        "tree_versions.html", versions=versions,
        company_count=company_count, company_ids=company_ids,
    )


@bp.get("/tree/preview/<int:vid>")
def tree_preview(vid: int):
    conn = db.get_conn()
    nodes = recon.get_nodes(conn, vid)
    roots = [n for n in nodes if not n["parent_id"]]
    if not roots:
        abort(404)
    return redirect(url_for("main.org_detail", node_id=roots[0]["node_id"], v=vid))


@bp.post("/tree/upload")
def tree_upload():
    conn = db.get_conn()
    upload = request.files.get("tree_file")
    label = request.form.get("label", "").strip()
    if upload is None or not upload.filename:
        flash("请选择要上传的组织树 CSV 文件。", "error")
        return redirect(url_for("main.tree_versions"))
    try:
        result = version_svc.stage_tree(conn, label, upload.filename, upload.read())
        conn.commit()
    except tree_svc.CsvFormatError as exc:
        conn.rollback()
        flash(f"组织树解析失败，未生成版本：{exc}", "error")
        return redirect(url_for("main.tree_versions"))
    except Exception as exc:  # noqa: BLE001 - 页面需把失败显式化且不影响原树
        conn.rollback()
        flash(f"组织树上传失败：{exc}", "error")
        return redirect(url_for("main.tree_versions"))

    if result["ok"]:
        flash(
            f"新树已暂存为 V#{result['version_id']}（{result['node_count']} 个节点，校验通过）。"
            "当前仍按生效树出数、可继续报账；确认无误后在下方点“生效换版”，各级底表将整版切换。",
            "success",
        )
    else:
        flash(
            f"新树 V#{result['version_id']} 已保存但校验未通过，不能生效；当前仍按原树出数。"
            f"问题：\n" + "\n".join(result["errors"][:12]),
            "error",
        )
    return redirect(url_for("main.tree_versions"))


@bp.post("/tree/activate/<int:vid>")
def tree_activate(vid: int):
    conn = db.get_conn()
    try:
        result = version_svc.activate_version(conn, vid)
        conn.commit()
    except version_svc.TreeSwitchError as exc:
        conn.rollback()
        flash(f"换树失败，事务已回滚，继续按原树出数。\n{exc}", "error")
        return redirect(url_for("main.tree_versions"))
    except Exception as exc:  # noqa: BLE001
        conn.rollback()
        flash(f"换树时发生异常，已回滚并继续按原树出数：{exc}", "error")
        return redirect(url_for("main.tree_versions"))

    s = result["summary"]
    flash(
        f"组织树已切换到 V#{vid}，各级底表已一起换版，并计入截至切换时已入仓的最新凭证。"
        f"当前共 {s['total']} 笔：可抵销 {s['eligible_count']} 笔 / "
        f"{format_yuan(s['eligible_fen'])} 元，待核 {s['pending_count']} 笔。",
        "success",
    )
    return redirect(url_for("main.tree_browser"))


# ---------------------------------------------------------------- 凭证

@bp.get("/vouchers")
def vouchers():
    conn = db.get_conn()
    active = recon.get_active_version(conn)
    status = request.args.get("status", "all")
    q = request.args.get("q", "").strip()

    rows = []
    if active is not None:
        vid = active["version_id"]
        sql = """
            SELECT v.*, r.classify AS r_classify, r.reason AS r_reason,
                   r.lca_id, r.lca_path, n.node_name AS lca_name
            FROM vouchers v
            LEFT JOIN recon_txn r ON r.version_id=? AND r.txn_no=v.txn_no
            LEFT JOIN org_nodes n ON n.version_id=? AND n.node_id=r.lca_id
            WHERE 1=1
        """
        params: list = [vid, vid]
        if status in recon.STATUS_LABELS:
            sql += " AND r.classify=?"
            params.append(status)
        if q:
            sql += """ AND (v.txn_no LIKE ? OR COALESCE(v.seller_id,'') LIKE ?
                           OR COALESCE(v.buyer_id,'') LIKE ?
                           OR COALESCE(v.seller_name,'') LIKE ?
                           OR COALESCE(v.buyer_name,'') LIKE ?
                           OR COALESCE(v.memo,'') LIKE ?)"""
            like = f"%{q}%"
            params.extend([like] * 6)
        sql += " ORDER BY v.txn_no"
        rows = conn.execute(sql, params).fetchall()
    else:
        rows = conn.execute("SELECT * FROM vouchers ORDER BY txn_no").fetchall()

    counts = {}
    if active is not None:
        c = conn.execute(
            "SELECT classify, COUNT(*) c FROM recon_txn WHERE version_id=? GROUP BY classify",
            (active["version_id"],),
        ).fetchall()
        counts = {r["classify"]: r["c"] for r in c}

    return render_template(
        "vouchers.html", rows=rows, active=active, status=status, q=q, counts=counts,
    )


@bp.get("/vouchers/new")
def voucher_new():
    conn = db.get_conn()
    active = recon.get_active_version(conn)
    return render_template(
        "voucher_edit.html", voucher=None, recon_row=None, lca_name=None, active=active,
    )


@bp.get("/vouchers/<txn_no>/edit")
def voucher_edit(txn_no: str):
    conn = db.get_conn()
    v = conn.execute("SELECT * FROM vouchers WHERE txn_no=?", (txn_no,)).fetchone()
    if v is None:
        abort(404)
    active = recon.get_active_version(conn)
    recon_row = None
    lca_name = None
    if active is not None:
        recon_row = recon.get_txn_recon(conn, active["version_id"], txn_no)
        if recon_row and recon_row["lca_id"]:
            node = conn.execute(
                "SELECT node_name FROM org_nodes WHERE version_id=? AND node_id=?",
                (active["version_id"], recon_row["lca_id"]),
            ).fetchone()
            lca_name = node["node_name"] if node else recon_row["lca_id"]
    return render_template(
        "voucher_edit.html", voucher=dict(v), recon_row=recon_row,
        lca_name=lca_name, active=active,
    )


@bp.post("/vouchers/save")
def voucher_save():
    conn = db.get_conn()
    form = request.form
    txn_no = form.get("txn_no", "").strip()
    if not txn_no:
        flash("交易号不能为空。", "error")
        return redirect(url_for("main.voucher_new"))
    try:
        seller_fen = yuan_to_fen(form.get("seller_amount_yuan", ""))
        buyer_fen = yuan_to_fen(form.get("buyer_amount_yuan", ""))
    except ValueError as exc:
        flash(f"金额格式错误：{exc}", "error")
        return redirect(url_for("main.voucher_edit", txn_no=txn_no))

    data = {
        "txn_no": txn_no,
        "txn_date": form.get("txn_date", ""),
        "seller_id": form.get("seller_id", ""),
        "buyer_id": form.get("buyer_id", ""),
        "seller_name": form.get("seller_name", ""),
        "buyer_name": form.get("buyer_name", ""),
        "memo": form.get("memo", ""),
        "seller_amount_fen": seller_fen,
        "buyer_amount_fen": buyer_fen,
    }
    try:
        result = voucher_svc.save_web_voucher(conn, data)
        conn.commit()
    except Exception as exc:  # noqa: BLE001
        conn.rollback()
        flash(f"保存失败，原数据未改动：{exc}", "error")
        return redirect(url_for("main.voucher_edit", txn_no=txn_no))

    st = result["status"]
    if st is None:
        flash(f"交易 {txn_no} 已保存，但还没有生效的组织树，暂不能归属抵销层级。", "warning")
    else:
        if st["classify"] == recon.ELIGIBLE:
            flash(
                f"交易 {txn_no} 已保存（{result['kind']}）：双方金额一致，"
                f"列入【{st['lca_name']}】层级抵销。",
                "success",
            )
        else:
            flash(
                f"交易 {txn_no} 已保存（{result['kind']}）：仍为【{st['status_label']}】。{st['reason']}",
                "warning",
            )
    return redirect(url_for("main.vouchers", q=txn_no))


@bp.post("/vouchers/upload")
def voucher_upload():
    conn = db.get_conn()
    upload = request.files.get("voucher_file")
    if upload is None or not upload.filename:
        flash("请选择往来凭证 CSV 文件。", "error")
        return redirect(url_for("main.vouchers"))
    try:
        rows, row_errors = tree_svc.parse_voucher_csv(upload.read())
        result = voucher_svc.import_csv_rows(conn, rows, filename=upload.filename)
        conn.commit()
    except tree_svc.CsvFormatError as exc:
        conn.rollback()
        flash(f"凭证 CSV 解析失败：{exc}", "error")
        return redirect(url_for("main.vouchers"))
    except Exception as exc:  # noqa: BLE001
        conn.rollback()
        flash(f"凭证上传失败：{exc}", "error")
        return redirect(url_for("main.vouchers"))

    r = result["recon"] or {}
    msg = (
        f"凭证导入完成：新增 {result['created']} 笔，补报/更正 {result['updated']} 笔，"
        f"无变化 {result['unchanged']} 笔。"
        f"当前可抵销 {r.get('eligible_count', 0)} 笔 / {format_yuan(r.get('eligible_fen', 0))} 元，"
        f"待核 {r.get('pending_count', 0)} 笔。"
    )
    flash(msg, "success")
    if row_errors:
        flash("部分行被跳过：\n" + "\n".join(row_errors[:20]), "error")
    return redirect(url_for("main.vouchers"))


# ---------------------------------------------------------------- JSON API

def _active_or_404():
    conn = db.get_conn()
    active = recon.get_active_version(conn)
    if active is None:
        return conn, None, (jsonify({"ok": False, "error": "尚未建立生效组织树"}), 409)
    return conn, active, None


@bp.get("/api/overview")
def api_overview():
    conn, active, err = _active_or_404()
    if err:
        return err
    vid = active["version_id"]
    row = conn.execute(
        """
        SELECT COUNT(*) AS total,
               COALESCE(SUM(CASE WHEN classify='eligible' THEN 1 ELSE 0 END),0) AS eligible_count,
               COALESCE(SUM(CASE WHEN classify='eligible' THEN stake_fen END),0) AS eligible_fen,
               COALESCE(SUM(CASE WHEN classify='missing' THEN 1 ELSE 0 END),0) AS missing_count,
               COALESCE(SUM(CASE WHEN classify='mismatch' THEN 1 ELSE 0 END),0) AS mismatch_count,
               COALESCE(SUM(CASE WHEN classify='unknown_org' THEN 1 ELSE 0 END),0) AS unknown_count,
               COALESCE(SUM(CASE WHEN classify <> 'eligible' THEN 1 ELSE 0 END),0) AS pending_count
        FROM recon_txn WHERE version_id=?
        """,
        (vid,),
    ).fetchone()
    return jsonify({
        "ok": True,
        "period_month": db.get_meta(conn, "period_month"),
        "active_version": {
            "version_id": vid, "label": active["label"],
            "status": active["status"], "activated_at": active["activated_at"],
        },
        **{k: row[k] for k in row.keys()},
    })


@bp.get("/api/versions")
def api_versions():
    conn = db.get_conn()
    rows = conn.execute(
        """SELECT v.*, (SELECT COUNT(*) FROM org_nodes n WHERE n.version_id=v.version_id) AS node_count
           FROM tree_versions v ORDER BY v.version_id"""
    ).fetchall()
    return jsonify({"ok": True, "versions": [dict(r) for r in rows]})


@bp.get("/api/org/<node_id>")
def api_org(node_id: str):
    conn = db.get_conn()
    vid = request.args.get("v", type=int)
    active = recon.get_active_version(conn)
    vid = vid or (active["version_id"] if active else None)
    if vid is None:
        return jsonify({"ok": False, "error": "无可用树版本"}), 409
    view = recon.get_org_view(conn, vid, node_id)
    if view is None:
        return jsonify({"ok": False, "error": f"节点 {node_id} 不在版本 {vid} 中"}), 404
    return jsonify({
        "ok": True,
        "version_id": vid,
        "preview": view["preview"],
        "node": view["node"],
        "breadcrumbs": view["breadcrumbs"],
        "stats": view["stats"],
        "own_txns": view["own_txns"],
        "subtree_txn_count": len(view["sub_txns"]),
        "children": [{"node": c["node"], "stats": c["stats"]} for c in view["children"]],
    })


@bp.get("/api/vouchers")
def api_vouchers():
    conn = db.get_conn()
    active = recon.get_active_version(conn)
    status = request.args.get("status", "all")
    if active is None:
        return jsonify({"ok": True, "active_version_id": None, "vouchers": []})
    sql = """
        SELECT v.txn_no, v.txn_date, v.seller_id, v.buyer_id,
               v.seller_amount_fen, v.buyer_amount_fen, v.memo,
               r.classify, r.reason, r.lca_id, r.lca_path, n.node_name AS lca_name
        FROM vouchers v
        LEFT JOIN recon_txn r ON r.version_id=? AND r.txn_no=v.txn_no
        LEFT JOIN org_nodes n ON n.version_id=? AND n.node_id=r.lca_id
    """
    params = [active["version_id"], active["version_id"]]
    if status in recon.STATUS_LABELS:
        sql += " WHERE r.classify=?"
        params.append(status)
    sql += " ORDER BY v.txn_no"
    rows = conn.execute(sql, params).fetchall()
    return jsonify({"ok": True, "active_version_id": active["version_id"],
                    "vouchers": [dict(r) for r in rows]})


@bp.post("/api/tree/upload")
def api_tree_upload():
    conn = db.get_conn()
    upload = request.files.get("tree_file")
    label = request.form.get("label", "").strip()
    if upload is None or not upload.filename:
        return jsonify({"ok": False, "error": "缺少 tree_file"}), 400
    try:
        result = version_svc.stage_tree(conn, label, upload.filename, upload.read())
        conn.commit()
    except tree_svc.CsvFormatError as exc:
        conn.rollback()
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception as exc:  # noqa: BLE001
        conn.rollback()
        return jsonify({"ok": False, "error": str(exc)}), 500
    payload = dict(result)
    payload["error"] = "\n".join(result.get("errors") or [])
    return jsonify(payload), (200 if result["ok"] else 422)


@bp.post("/api/tree/activate/<int:vid>")
def api_tree_activate(vid: int):
    conn = db.get_conn()
    try:
        result = version_svc.activate_version(conn, vid)
        conn.commit()
    except version_svc.TreeSwitchError as exc:
        conn.rollback()
        return jsonify({"ok": False, "error": str(exc)}), 422
    except Exception as exc:  # noqa: BLE001
        conn.rollback()
        return jsonify({"ok": False, "error": f"换树异常，已继续按原树出数：{exc}"}), 500
    return jsonify({"ok": True, "active_version_id": vid, "result": result})


@bp.post("/api/vouchers/upload")
def api_voucher_upload():
    conn = db.get_conn()
    upload = request.files.get("voucher_file")
    if upload is None or not upload.filename:
        return jsonify({"ok": False, "error": "缺少 voucher_file"}), 400
    try:
        rows, row_errors = tree_svc.parse_voucher_csv(upload.read())
        result = voucher_svc.import_csv_rows(conn, rows, filename=upload.filename)
        conn.commit()
    except tree_svc.CsvFormatError as exc:
        conn.rollback()
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception as exc:  # noqa: BLE001
        conn.rollback()
        return jsonify({"ok": False, "error": str(exc)}), 500
    return jsonify({"ok": True, "result": result, "row_errors": row_errors})
