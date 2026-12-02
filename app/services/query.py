"""库存追查：从首笔交易出发还原转售链，按现行凭证底表判定每笔状态，
并按买方公司汇总确认在库件数。

判定规则（基于查询时点的现行凭证底表）：
- 凭证状态为“待核”，或凭证缺失，或与上游衔接不上（上游买方 ≠ 本笔卖方），
  该笔及其全部下游库存单列“待核”，不计入确认合计；
- 其余交易为“有效”，其期末在库件数按买方公司汇总为确认在库。

一致性：调用方在同一读事务（db.read_snapshot）内取库存表与凭证底表后
调用 build_chain_view，明细与合计必然来自同一已提交状态。
"""
from __future__ import annotations

REASON_VOUCHER_MISSING = "凭证缺失"
REASON_VOUCHER_PENDING = "凭证待核"
REASON_LINK_BROKEN = "与上游公司不衔接"
REASON_UPSTREAM_PENDING = "上游待核牵连"


def _children_map(rows: list[dict]) -> dict[str, list[str]]:
    children: dict[str, list[str]] = {}
    for r in rows:
        up = r.get("upstream_txn_no")
        if up:
            children.setdefault(up, []).append(r["txn_no"])
    for lst in children.values():
        lst.sort()
    return children


def subtree_order(rows: list[dict], root_txn: str) -> list[tuple[str, int]]:
    """先序遍历（父在前、子按交易号排序），返回 [(txn_no, depth), ...]。"""
    children = _children_map(rows)
    order: list[tuple[str, int]] = []
    stack: list[tuple[str, int]] = [(root_txn, 0)]
    visited: set[str] = set()
    while stack:
        txn, depth = stack.pop()
        if txn in visited:
            continue
        visited.add(txn)
        order.append((txn, depth))
        for child in reversed(children.get(txn, [])):
            stack.append((child, depth + 1))
    return order


def build_chain_view(rows: list[dict], voucher_map: dict[str, dict],
                     root_txn: str) -> dict | None:
    """由库存行 + 凭证底表计算一条首笔链的明细 / 确认合计 / 待核单列。"""
    row_map = {r["txn_no"]: r for r in rows}
    if root_txn not in row_map:
        return None

    order = subtree_order(rows, root_txn)
    valid_map: dict[str, bool] = {}
    details: list[dict] = []

    for txn_no, depth in order:
        r = row_map[txn_no]
        voucher = voucher_map.get(txn_no)
        upstream = r["upstream_txn_no"]
        up_voucher = voucher_map.get(upstream) if upstream else None

        reasons: list[str] = []
        if voucher is None:
            reasons.append(REASON_VOUCHER_MISSING)
        elif voucher.get("status") != "posted":
            reasons.append(REASON_VOUCHER_PENDING)

        link_note = ""
        if upstream:
            upstream_valid = valid_map.get(upstream, False)
            if up_voucher is None:
                reasons.append(REASON_LINK_BROKEN)
                link_note = f"上游 {upstream} 无凭证"
            elif voucher is not None and (up_voucher["buyer_id"] or "") != (voucher["seller_id"] or ""):
                reasons.append(REASON_LINK_BROKEN)
                link_note = (
                    f"上游买方 {up_voucher['buyer_id'] or '（空）'}"
                    f" ≠ 本笔卖方 {voucher['seller_id'] or '（空）'}"
                )
            if not upstream_valid and REASON_LINK_BROKEN not in reasons:
                reasons.append(REASON_UPSTREAM_PENDING)
                if not link_note:
                    link_note = f"上游 {upstream} 待核"

        valid = not reasons
        valid_map[txn_no] = valid
        details.append({
            "txn_no": txn_no,
            "depth": depth,
            "upstream_txn_no": upstream,
            "qty_in": r["qty_in"],
            "qty_onhand": r["qty_onhand"],
            "seller_id": voucher["seller_id"] if voucher else None,
            "seller_name": voucher.get("seller_name") if voucher else None,
            "buyer_id": voucher["buyer_id"] if voucher else None,
            "buyer_name": voucher.get("buyer_name") if voucher else None,
            "voucher_status": voucher.get("status") if voucher else None,
            "valid": valid,
            "reasons": reasons,
            "link_note": link_note,
        })

    # 确认合计：有效交易按买方公司汇总期末在库件数
    by_company: dict[str, dict] = {}
    confirmed_total = 0
    confirmed_count = 0
    for d in details:
        if not d["valid"]:
            continue
        confirmed_total += d["qty_onhand"]
        confirmed_count += 1
        key = d["buyer_id"] or "（无凭证）"
        slot = by_company.setdefault(key, {
            "buyer_id": d["buyer_id"],
            "buyer_name": d["buyer_name"],
            "onhand": 0,
            "txn_count": 0,
            "txns": [],
        })
        slot["onhand"] += d["qty_onhand"]
        slot["txn_count"] += 1
        slot["txns"].append(d["txn_no"])
    company_rows = sorted(
        by_company.values(),
        key=lambda c: (-c["onhand"], c["buyer_id"] or ""),
    )

    pending_rows = [d for d in details if not d["valid"]]
    return {
        "root": root_txn,
        "details": details,
        "confirmed": {
            "by_company": company_rows,
            "total_onhand": confirmed_total,
            "txn_count": confirmed_count,
        },
        "pending": {
            "rows": pending_rows,
            "total_onhand": sum(d["qty_onhand"] for d in pending_rows),
            "txn_count": len(pending_rows),
        },
    }


def summarize_roots(rows: list[dict], voucher_map: dict[str, dict],
                    roots: list[str]) -> list[dict]:
    """看板用：每个首笔交易的链上笔数 / 确认在库 / 待核在库。"""
    out = []
    for root in roots:
        view = build_chain_view(rows, voucher_map, root)
        if view is None:
            continue
        out.append({
            "root": root,
            "txn_count": len(view["details"]),
            "confirmed_onhand": view["confirmed"]["total_onhand"],
            "pending_onhand": view["pending"]["total_onhand"],
            "pending_count": view["pending"]["txn_count"],
        })
    return out
