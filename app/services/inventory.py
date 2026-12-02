"""库存表：CSV 解析、整表校验（缺凭证/断链/成环/公司不衔接/数量超限）、
校验通过后整表替换（旧表保留为 replaced）。

校验规则（任一不满足即整表拒绝，原库存表不动）：
1. 缺凭证      库存行交易号在凭证底表中不存在；
2. 断链        上游交易号非空但不在本库存表内；
3. 成环        沿上游指针出现环（含自环）；
4. 公司不衔接  上游凭证的买方公司 ≠ 本笔凭证的卖方公司；
5. 数量超限    本笔在库件数 + 各直接下游调入件数之和 > 本笔调入件数。
"""
from __future__ import annotations

from .. import db
from . import csvio
from .vouchers import load_voucher_map, now_str

# ---------------------------------------------------------------- 错误类型

ERR_FORMAT = "format"                 # 行格式（交易号缺失/重复、件数非法）
ERR_MISSING_VOUCHER = "missing_voucher"   # 缺凭证
ERR_BROKEN_CHAIN = "broken_chain"         # 断链
ERR_CYCLE = "cycle"                       # 成环
ERR_COMPANY_MISMATCH = "company_mismatch"  # 公司不衔接
ERR_QTY_OVERFLOW = "qty_overflow"         # 数量超限

ERROR_KIND_LABELS: dict[str, str] = {
    ERR_FORMAT: "行格式错误",
    ERR_MISSING_VOUCHER: "缺凭证",
    ERR_BROKEN_CHAIN: "断链",
    ERR_CYCLE: "成环",
    ERR_COMPANY_MISMATCH: "公司不衔接",
    ERR_QTY_OVERFLOW: "数量超限",
}


class InventoryValidationError(ValueError):
    """库存表校验未通过；errors 为 [{kind, txns, message}, ...]。"""

    def __init__(self, errors: list[dict]):
        self.errors = errors
        super().__init__("\n".join(e["message"] for e in errors))


# ---------------------------------------------------------------- CSV 解析

INVENTORY_ALIASES: dict[str, list[str]] = {
    "txn_no": [
        "txnno", "transactionno", "voucherno", "docno",
        "交易号", "交易编号", "凭证号", "凭证编号", "单据号", "单据编号",
    ],
    "qty_in": [
        "qtyin", "transferin", "inqty", "quantityin", "qty",
        "调入件数", "调入数量", "调入", "本次调入件数", "进货件数",
    ],
    "qty_onhand": [
        "qtyonhand", "onhand", "stock", "onhandqty", "remainingqty",
        "期末在库件数", "在库件数", "期末在库", "在库数量", "结存件数", "期末结存",
    ],
    "upstream_txn_no": [
        "upstreamtxnno", "upstream", "upstreamno", "parenttxnno", "prevtxnno",
        "上游交易号", "上游交易", "上游单号", "上游凭证号", "上游交易编号",
    ],
}


def parse_inventory_csv(text):
    """解析库存 CSV，返回 (rows, errors)。

    rows: [{txn_no, qty_in, qty_onhand, upstream_txn_no, row_no}]
    errors: 行级问题（格式类），调用方与整表校验错误一并展示。
    """
    reader = csvio.open_dict_reader(text)
    if not reader.fieldnames:
        raise csvio.CsvFormatError("库存 CSV 内容为空或缺少表头")
    hmap = csvio.build_header_map(reader.fieldnames, INVENTORY_ALIASES)
    missing = [c for c in ("txn_no", "qty_in", "qty_onhand") if c not in hmap]
    if missing:
        raise csvio.CsvFormatError(
            "库存 CSV 缺少必需列（至少需要 交易号、调入件数、期末在库件数、上游交易号 四列）；"
            f"未识别列：{', '.join(missing)}"
        )

    def val(row, key):
        col = hmap.get(key)
        return (row.get(col) or "").strip() if col else ""

    rows: list[dict] = []
    errors: list[dict] = []
    seen: set[str] = set()
    for line_no, row in enumerate(reader, start=2):
        if csvio.row_is_empty(row):
            continue
        txn_no = val(row, "txn_no")
        upstream = val(row, "upstream_txn_no") or None

        def row_error(msg):
            errors.append({
                "kind": ERR_FORMAT,
                "txns": [txn_no] if txn_no else [],
                "message": f"第 {line_no} 行：{msg}",
            })

        if not txn_no:
            row_error("交易号为空，已跳过该行")
            continue
        if txn_no in seen:
            row_error(f"交易号重复：{txn_no}，已跳过重复行")
            continue
        try:
            qty_in = csvio.parse_int(val(row, "qty_in"), "调入件数")
        except csvio.IntParseError as exc:
            row_error(f"交易 {txn_no} 的{exc}，已跳过该行")
            continue
        try:
            qty_onhand = csvio.parse_int(val(row, "qty_onhand"), "期末在库件数")
        except csvio.IntParseError as exc:
            row_error(f"交易 {txn_no} 的{exc}，已跳过该行")
            continue
        if qty_in is None or qty_in <= 0:
            row_error(f"交易 {txn_no} 的调入件数必须为正整数（收到 {qty_in!r}），已跳过该行")
            continue
        if qty_onhand is None or qty_onhand < 0:
            row_error(f"交易 {txn_no} 的期末在库件数必须为非负整数（收到 {qty_onhand!r}），已跳过该行")
            continue
        seen.add(txn_no)
        rows.append({
            "txn_no": txn_no,
            "qty_in": qty_in,
            "qty_onhand": qty_onhand,
            "upstream_txn_no": upstream,
            "row_no": line_no,
        })
    if not rows and not errors:
        errors.append({
            "kind": ERR_FORMAT, "txns": [],
            "message": "CSV 中没有任何有效库存行",
        })
    return rows, errors


# ---------------------------------------------------------------- 整表校验

def _children_map(rows: list[dict]) -> dict[str, list[str]]:
    children: dict[str, list[str]] = {}
    for r in rows:
        up = r.get("upstream_txn_no")
        if up:
            children.setdefault(up, []).append(r["txn_no"])
    return children


def validate_inventory(rows: list[dict], voucher_map: dict[str, dict]) -> list[dict]:
    """整表校验，返回错误列表（空列表 = 通过）。每项 {kind, txns, message}。"""
    errors: list[dict] = []
    txn_set = {r["txn_no"] for r in rows}
    row_map = {r["txn_no"]: r for r in rows}

    # 1) 缺凭证：库存行交易号必须在凭证底表中
    missing_voucher = sorted(t for t in txn_set if t not in voucher_map)
    if missing_voucher:
        errors.append({
            "kind": ERR_MISSING_VOUCHER,
            "txns": missing_voucher,
            "message": "缺凭证：以下交易在凭证底表中不存在，请先在凭证底表登记："
                       + "、".join(missing_voucher),
        })

    # 2) 断链：上游交易号非空但不在本库存表内
    broken = [
        (r["txn_no"], r["upstream_txn_no"])
        for r in rows
        if r["upstream_txn_no"] and r["upstream_txn_no"] not in txn_set
    ]
    if broken:
        errors.append({
            "kind": ERR_BROKEN_CHAIN,
            "txns": sorted(t for t, _ in broken),
            "message": "断链：以下交易的上游交易号不在本库存表内："
                       + "；".join(f"{t} 的上游 {u}" for t, u in sorted(broken)),
        })

    # 3) 成环：沿上游指针（仅统计表内上游）出现环。
    # 每个节点至多一条出边（函数图），用“本次遍历路径”三色法找环。
    upstream_of = {
        r["txn_no"]: r["upstream_txn_no"]
        for r in rows
        if r["upstream_txn_no"] and r["upstream_txn_no"] in txn_set
    }
    cycle_members: set[str] = set()
    done: set[str] = set()
    for start in sorted(txn_set):
        if start in done:
            continue
        walk: dict[str, int] = {}  # txn -> 本次遍历中的序号
        cur: str | None = start
        while cur is not None and cur not in done:
            if cur in walk:
                idx = walk[cur]
                cycle_members.update(t for t, i in walk.items() if i >= idx)
                break
            walk[cur] = len(walk)
            cur = upstream_of.get(cur)
        done.update(walk)
    if cycle_members:
        errors.append({
            "kind": ERR_CYCLE,
            "txns": sorted(cycle_members),
            "message": "成环：以下交易沿上游指针形成环路："
                       + "、".join(sorted(cycle_members)),
        })

    # 4) 公司不衔接：上游凭证买方 ≠ 本笔凭证卖方（仅对双方都有凭证的行判定）
    mismatches = []
    for r in rows:
        up = r["upstream_txn_no"]
        if not up or up not in txn_set:
            continue
        v_up = voucher_map.get(up)
        v_cur = voucher_map.get(r["txn_no"])
        if not v_up or not v_cur:
            continue
        if (v_up["buyer_id"] or "") != (v_cur["seller_id"] or ""):
            mismatches.append((r["txn_no"], up, v_cur["seller_id"], v_up["buyer_id"]))
    if mismatches:
        errors.append({
            "kind": ERR_COMPANY_MISMATCH,
            "txns": sorted(m[0] for m in mismatches),
            "message": "公司不衔接（上游买方须是下游卖方）："
                       + "；".join(
                           f"{t} 的卖方 {s or '（空）'} ≠ 上游 {u} 的买方 {b or '（空）'}"
                           for t, u, s, b in sorted(mismatches)
                       ),
        })

    # 5) 数量超限：在库 + 直接下游调入之和 > 本笔调入
    children = _children_map(rows)
    overflows = []
    for r in rows:
        used = r["qty_onhand"] + sum(row_map[c]["qty_in"] for c in children.get(r["txn_no"], []))
        if used > r["qty_in"]:
            downstream = "＋".join(
                [f"在库 {r['qty_onhand']}"]
                + [f"下游 {c} 调入 {row_map[c]['qty_in']}" for c in sorted(children.get(r["txn_no"], []))]
            )
            overflows.append((r["txn_no"], used, r["qty_in"], downstream))
    if overflows:
        errors.append({
            "kind": ERR_QTY_OVERFLOW,
            "txns": sorted(o[0] for o in overflows),
            "message": "数量超限（在库件数＋直接下游调入件数不得超过本笔调入件数）："
                       + "；".join(
                           f"{t}：{detail}＝{used} ＞ 调入 {qty_in}"
                           for t, used, qty_in, detail in sorted(overflows)
                       ),
        })

    return errors


# ---------------------------------------------------------------- 整表替换

def replace_inventory(conn, rows: list[dict], filename: str | None = None,
                      label: str | None = None) -> dict:
    """校验通过后整表替换（同一事务内：旧表 replaced、新表 active、翻转指针）。

    校验失败抛 InventoryValidationError，不写任何数据，原库存表保持不动。
    调用方负责 commit / rollback。
    """
    voucher_map = load_voucher_map(conn)
    errors = validate_inventory(rows, voucher_map)
    if errors:
        raise InventoryValidationError(errors)

    now = now_str()
    conn.execute(
        "UPDATE inventory_tables SET status='replaced', replaced_at=? WHERE status='active'",
        (now,),
    )
    cur = conn.execute(
        """
        INSERT INTO inventory_tables (label, source_filename, row_count, status, created_at)
        VALUES (?, ?, ?, 'active', ?)
        """,
        (label or f"库存表 {now}", filename, len(rows), now),
    )
    table_id = cur.lastrowid
    conn.executemany(
        """
        INSERT INTO inventory_rows
            (table_id, txn_no, qty_in, qty_onhand, upstream_txn_no, row_no)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        [
            (table_id, r["txn_no"], r["qty_in"], r["qty_onhand"],
             r["upstream_txn_no"], r["row_no"])
            for r in rows
        ],
    )
    db.set_meta(conn, "active_inventory_table", str(table_id))
    return {"table_id": table_id, "row_count": len(rows), "created_at": now}


# ---------------------------------------------------------------- 查询辅助

def get_active_table(conn):
    tid = db.get_meta(conn, "active_inventory_table")
    if tid is None:
        return None
    row = conn.execute(
        "SELECT * FROM inventory_tables WHERE table_id=?", (int(tid),)
    ).fetchone()
    return dict(row) if row else None


def get_table_rows(conn, table_id: int) -> list[dict]:
    return [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM inventory_rows WHERE table_id=? ORDER BY row_no",
            (table_id,),
        ).fetchall()
    ]


def list_tables(conn, limit: int = 20) -> list[dict]:
    return [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM inventory_tables ORDER BY table_id DESC LIMIT ?", (limit,)
        ).fetchall()
    ]


def root_txns(rows: list[dict]) -> list[str]:
    """库存表中的首笔交易（上游为空），按 CSV 行序。"""
    return [r["txn_no"] for r in rows if not r["upstream_txn_no"]]
