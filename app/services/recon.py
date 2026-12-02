"""逐级核对：交易分类、抵销归属(LCA)、各级底表计算与版本快照。

分类：
- eligible      双方金额齐全且相等 -> 列入抵销，归属 = 双方最近共同上级
- missing       一方（或双方）金额缺报 -> 待核，仍按公司 LCA 归到对应层级
- mismatch       双方金额不符 -> 待核，仍按 LCA 归属
- unknown_org    买卖方公司不在当前树版本中 -> 待核，无法归属层级
"""
from __future__ import annotations

import json
from datetime import datetime

from .. import db
from . import tree as tree_svc

ELIGIBLE = "eligible"
MISSING = "missing"
MISMATCH = "mismatch"
UNKNOWN_ORG = "unknown_org"

STATUS_LABELS: dict[str, str] = {
    ELIGIBLE: "可抵销",
    MISSING: "缺报待核",
    MISMATCH: "金额不符待核",
    UNKNOWN_ORG: "组织缺失待核",
}

PENDING_STATUSES = (MISSING, MISMATCH, UNKNOWN_ORG)


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def zero_node_stats(depth: int = 0) -> dict:
    return {
        "depth": depth,
        "own_eligible_count": 0,
        "own_eligible_fen": 0,
        "own_pending_count": 0,
        "own_pending_fen": 0,
        "subtree_eligible_count": 0,
        "subtree_eligible_fen": 0,
        "subtree_pending_count": 0,
        "subtree_pending_fen": 0,
    }


def get_active_version(conn):
    vid = db.get_meta(conn, "active_tree_version")
    if vid is None:
        return None
    return conn.execute(
        "SELECT * FROM tree_versions WHERE version_id=?", (int(vid),)
    ).fetchone()


def get_version(conn, version_id: int):
    return conn.execute(
        "SELECT * FROM tree_versions WHERE version_id=?", (version_id,)
    ).fetchone()


def get_nodes(conn, version_id: int) -> list[dict]:
    return [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM org_nodes WHERE version_id=? ORDER BY sort_order, rowid",
            (version_id,),
        ).fetchall()
    ]


def voucher_company_ids(conn) -> list[str]:
    rows = conn.execute(
        """
        SELECT seller_id AS c FROM vouchers WHERE seller_id IS NOT NULL AND seller_id <> ''
        UNION
        SELECT buyer_id FROM vouchers WHERE buyer_id IS NOT NULL AND buyer_id <> ''
        """
    ).fetchall()
    return sorted({r["c"] for r in rows})


def load_vouchers(conn) -> list[dict]:
    return [dict(r) for r in conn.execute("SELECT * FROM vouchers ORDER BY txn_no").fetchall()]


def _bump(stats: dict, classify: str, stake_fen, *, own: bool) -> None:
    prefix = "own_" if own else "subtree_"
    if classify == ELIGIBLE:
        stats[f"{prefix}eligible_count"] += 1
        stats[f"{prefix}eligible_fen"] += stake_fen or 0
    else:
        stats[f"{prefix}pending_count"] += 1
        stats[f"{prefix}pending_fen"] += stake_fen or 0


def compute_recon(nodes: list[dict], vouchers: list[dict]):
    """纯函数：根据某版树节点 + 当前凭证计算交易级结果与节点汇总。"""
    node_map = {n["node_id"]: n for n in nodes}
    parent_of = tree_svc.build_parent_map(nodes)
    depth_of = {
        nid: max(0, len(tree_svc.node_path(parent_of, nid)) - 1) for nid in node_map
    }
    rollup: dict[str, dict] = {nid: zero_node_stats(depth_of[nid]) for nid in node_map}
    txn_rows: list[dict] = []

    for v in vouchers:
        sid = v.get("seller_id") or None
        bid = v.get("buyer_id") or None
        sa = v.get("seller_amount_fen")
        ba = v.get("buyer_amount_fen")

        lca_id = None
        lca_path = None
        seller_path = None
        buyer_path = None
        classify = None
        missing_side = None
        diff_fen = None
        stake_fen = None
        reason = ""

        party_missing = [
            label
            for label, cid in (("卖方", sid), ("买方", bid))
            if not cid or cid not in node_map
        ]
        if party_missing:
            classify = UNKNOWN_ORG
            reason = "买卖方公司未在当前组织树版本中登记：" + "、".join(party_missing)
            stake_fen = sa if sa is not None else ba
        else:
            seller_path = "/".join(tree_svc.node_path(parent_of, sid))
            buyer_path = "/".join(tree_svc.node_path(parent_of, bid))
            lca_id = tree_svc.find_lca(parent_of, sid, bid)
            if lca_id:
                lca_path = "/".join(tree_svc.node_path(parent_of, lca_id))

            if sa is None and ba is None:
                classify = MISSING
                missing_side = "both"
                reason = "买卖双方均未上报入账金额"
            elif sa is None or ba is None:
                classify = MISSING
                if sa is None:
                    missing_side = "seller"
                    reason = "卖方未报入账金额（一方缺报），待补报"
                    stake_fen = ba
                else:
                    missing_side = "buyer"
                    reason = "买方未报入账金额（一方缺报），待补报"
                    stake_fen = sa
            elif sa != ba:
                classify = MISMATCH
                diff_fen = sa - ba
                stake_fen = sa
                reason = (
                    f"双方入账金额不一致：卖方 {sa} 分 / 买方 {ba} 分，"
                    f"差额 {diff_fen:+d} 分，待核实更正"
                )
            else:
                classify = ELIGIBLE
                stake_fen = sa
                reason = "双方金额一致，列入该层级抵销"

        row = {
            "txn_no": v["txn_no"],
            "period_month": v.get("period_month"),
            "txn_date": v.get("txn_date"),
            "seller_id": sid,
            "buyer_id": bid,
            "seller_name": v.get("seller_name"),
            "buyer_name": v.get("buyer_name"),
            "seller_amount_fen": sa,
            "buyer_amount_fen": ba,
            "diff_fen": diff_fen,
            "stake_fen": stake_fen,
            "lca_id": lca_id,
            "lca_path": lca_path,
            "seller_path": seller_path,
            "buyer_path": buyer_path,
            "classify": classify,
            "missing_side": missing_side,
            "reason": reason,
            "computed_at": now_str(),
        }
        txn_rows.append(row)

        # 归属到 LCA 本级，并沿祖先链累计“含下级”合计。
        if lca_id and lca_id in rollup:
            _bump(rollup[lca_id], classify, stake_fen, own=True)
            cur = lca_id
            while cur:
                if cur in rollup:
                    _bump(rollup[cur], classify, stake_fen, own=False)
                cur = parent_of.get(cur)

    return txn_rows, rollup


def persist_recon(conn, version_id: int, txn_rows: list[dict], rollup: dict) -> None:
    conn.execute("DELETE FROM recon_txn WHERE version_id=?", (version_id,))
    conn.execute("DELETE FROM recon_node WHERE version_id=?", (version_id,))
    conn.executemany(
        """
        INSERT INTO recon_txn (
            version_id, txn_no, period_month, txn_date, seller_id, buyer_id,
            seller_name, buyer_name, seller_amount_fen, buyer_amount_fen,
            diff_fen, stake_fen, lca_id, lca_path, seller_path, buyer_path,
            classify, missing_side, reason, computed_at
        ) VALUES (
            :version_id, :txn_no, :period_month, :txn_date, :seller_id, :buyer_id,
            :seller_name, :buyer_name, :seller_amount_fen, :buyer_amount_fen,
            :diff_fen, :stake_fen, :lca_id, :lca_path, :seller_path, :buyer_path,
            :classify, :missing_side, :reason, :computed_at
        )
        """,
        [{**r, "version_id": version_id} for r in txn_rows],
    )
    conn.executemany(
        """
        INSERT INTO recon_node (
            version_id, node_id, depth,
            own_eligible_count, own_eligible_fen, own_pending_count, own_pending_fen,
            subtree_eligible_count, subtree_eligible_fen,
            subtree_pending_count, subtree_pending_fen
        ) VALUES (
            ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
        )
        """,
        [
            (
                version_id, nid, st["depth"],
                st["own_eligible_count"], st["own_eligible_fen"],
                st["own_pending_count"], st["own_pending_fen"],
                st["subtree_eligible_count"], st["subtree_eligible_fen"],
                st["subtree_pending_count"], st["subtree_pending_fen"],
            )
            for nid, st in rollup.items()
        ],
    )


def summarize(txn_rows: list[dict]) -> dict:
    total = len(txn_rows)
    elig = [r for r in txn_rows if r["classify"] == ELIGIBLE]
    return {
        "total": total,
        "eligible_count": len(elig),
        "eligible_fen": sum(r["stake_fen"] or 0 for r in elig),
        "missing_count": sum(1 for r in txn_rows if r["classify"] == MISSING),
        "mismatch_count": sum(1 for r in txn_rows if r["classify"] == MISMATCH),
        "unknown_count": sum(1 for r in txn_rows if r["classify"] == UNKNOWN_ORG),
        "pending_count": sum(1 for r in txn_rows if r["classify"] in PENDING_STATUSES),
    }


def build_version_recon(conn, version_id: int) -> dict:
    """按某版本树 + 当前最新凭证生成整版底表并落库（调用方负责事务提交）。"""
    nodes = get_nodes(conn, version_id)
    vouchers = load_vouchers(conn)
    txn_rows, rollup = compute_recon(nodes, vouchers)
    persist_recon(conn, version_id, txn_rows, rollup)
    return summarize(txn_rows)


def rebuild_active_recon(conn) -> dict | None:
    """凭证变化后，用当前生效树重建其底表（同事务内调用）。"""
    active = get_active_version(conn)
    if active is None:
        return None
    return build_version_recon(conn, active["version_id"])


def _stored_rollup(conn, version_id: int) -> dict[str, dict] | None:
    cnt = conn.execute(
        "SELECT COUNT(*) AS c FROM recon_node WHERE version_id=?", (version_id,)
    ).fetchone()["c"]
    if not cnt:
        return None
    return {
        r["node_id"]: dict(r)
        for r in conn.execute(
            "SELECT * FROM recon_node WHERE version_id=?", (version_id,)
        ).fetchall()
    }


def get_tree_table(conn, version_id: int) -> list[dict]:
    """组织树表格行：节点 + 深度路径 + 各级汇总（优先读已落库底表）。"""
    nodes = get_nodes(conn, version_id)
    rollup = _stored_rollup(conn, version_id)
    if rollup is None:
        _, rollup_computed = compute_recon(nodes, load_vouchers(conn))
        rollup = rollup_computed
    parent_of = tree_svc.build_parent_map(nodes)
    rows = []
    for n in nodes:
        path = tree_svc.node_path(parent_of, n["node_id"])
        st = rollup.get(n["node_id"], zero_node_stats())
        rows.append(
            {
                **n,
                "depth": len(path) - 1,
                "path_ids": path,
                "path_names": [
                    next(x["node_name"] for x in nodes if x["node_id"] == pid)
                    for pid in path
                ],
                "stats": st,
            }
        )
    rows.sort(key=lambda r: r["path_ids"])
    return rows


def get_org_view(conn, version_id: int, node_id: str) -> dict | None:
    """单个组织详情：面包屑、本级明细、含下级全部交易、直接下级底表。"""
    version = get_version(conn, version_id)
    if version is None:
        return None
    nodes = get_nodes(conn, version_id)
    node_map = {n["node_id"]: n for n in nodes}
    if node_id not in node_map:
        return None
    parent_of = tree_svc.build_parent_map(nodes)

    rollup = _stored_rollup(conn, version_id)
    if rollup is not None:
        own_txns = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM recon_txn WHERE version_id=? AND lca_id=? ORDER BY txn_no",
                (version_id, node_id),
            ).fetchall()
        ]
        sub_ids = tree_svc.subtree_ids(nodes, node_id)
        placeholders = ",".join("?" * len(sub_ids))
        sub_txns = [
            dict(r)
            for r in conn.execute(
                f"SELECT * FROM recon_txn WHERE version_id=? AND lca_id IN ({placeholders}) "
                f"ORDER BY txn_no",
                [version_id, *sorted(sub_ids)],
            ).fetchall()
        ]
        preview = False
    else:
        txn_rows, rollup_computed = compute_recon(nodes, load_vouchers(conn))
        rollup = rollup_computed
        own_txns = [r for r in txn_rows if r["lca_id"] == node_id]
        sub_ids = tree_svc.subtree_ids(nodes, node_id)
        sub_txns = [r for r in txn_rows if r["lca_id"] in sub_ids]
        preview = True

    breadcrumb_ids = tree_svc.node_path(parent_of, node_id)
    breadcrumbs = [node_map[pid] for pid in breadcrumb_ids]
    children = [n for n in nodes if n["parent_id"] == node_id]
    children_view = []
    for ch in sorted(children, key=lambda n: n["sort_order"]):
        children_view.append({"node": ch, "stats": rollup.get(ch["node_id"], zero_node_stats())})

    return {
        "version": dict(version),
        "node": node_map[node_id],
        "breadcrumbs": breadcrumbs,
        "stats": rollup.get(node_id, zero_node_stats()),
        "own_txns": own_txns,
        "sub_txns": sub_txns,
        "children": children_view,
        "preview": preview,
    }


def get_txn_recon(conn, version_id: int, txn_no: str) -> dict | None:
    row = conn.execute(
        "SELECT * FROM recon_txn WHERE version_id=? AND txn_no=?",
        (version_id, txn_no),
    ).fetchone()
    return dict(row) if row else None


def event_payload(obj: dict) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True)
