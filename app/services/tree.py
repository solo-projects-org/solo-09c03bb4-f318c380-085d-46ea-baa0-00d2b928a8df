"""组织树 CSV 解析、结构校验与最近共同上级(LCA)计算。"""
from __future__ import annotations

import csv
import hashlib
import io
import re
from decimal import Decimal, InvalidOperation

# 同时兼容英文表头与常见中文表头。归一化时会去掉空格/下划线/括号/标点并小写。
TREE_ALIASES: dict[str, list[str]] = {
    "node_id": [
        "nodeid", "orgid", "id", "orgcode", "nodecode", "companycode",
        "组织编码", "组织id", "公司编码", "节点编码", "机构编码", "单位编码", "部门编码",
    ],
    "node_name": [
        "nodename", "name", "orgname", "org_name", "companyname",
        "组织名称", "公司名称", "节点名称", "机构名称", "单位名称", "部门名称",
    ],
    "parent_id": [
        "parentid", "parent", "parentorgid", "parentcode", "parentnodeid",
        "上级编码", "上级组织编码", "上级组织id", "父节点编码", "上级节点", "上级", "父节点",
    ],
    "node_type": [
        "nodetype", "type", "orgtype",
        "类型", "组织类型", "节点类型",
    ],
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
    "buyer_id": [
        "buyerid", "buyer", "buyercode", "buyercompanyid",
        "买方", "购买方", "采购方", "买方编码", "买方公司编码", "采购方编码",
    ],
    "seller_name": ["sellername", "sellercompanyname", "卖方名称", "销售方名称", "卖方公司名称"],
    "buyer_name": ["buyername", "buyercompanyname", "买方名称", "购买方名称", "买方公司名称"],
    "seller_amount_fen": [
        "selleramountfen", "selleramtfen", "selleramount", "seller_amt_fen",
        "卖方金额分", "卖方入账金额分", "卖方金额", "销售金额分", "卖方价税合计分",
        "卖方入账金额(分)", "卖方金额(分)",
    ],
    "buyer_amount_fen": [
        "buyeramountfen", "buyeramtfen", "buyeramount", "buyer_amt_fen",
        "买方金额分", "买方入账金额分", "买方金额", "采购金额分", "买方价税合计分",
        "买方入账金额(分)", "买方金额(分)",
    ],
    "memo": ["memo", "note", "remark", "description", "备注", "摘要", "说明"],
}

_ROOT_SENTINELS = {"", "0", "root", "null", "none", "无", "顶级", "根"}


class CsvFormatError(ValueError):
    """CSV 缺少必需列或整体无法解析。"""


class AmountParseError(ValueError):
    def __init__(self, raw):
        self.raw = raw
        super().__init__(f"无法解析金额（应为整数分）：{raw!r}")


class TreeCycleError(ValueError):
    pass


def norm_header(h: str) -> str:
    return re.sub(r"[\s_\-/\\()（）\[\]【】:：.。,，]+", "", str(h or "")).lower()


def build_header_map(fieldnames, aliases: dict[str, list[str]]) -> dict[str, str]:
    normalized = {norm_header(h): h for h in (fieldnames or []) if h is not None}
    mapping: dict[str, str] = {}
    for canonical, names in aliases.items():
        for candidate in [canonical, *names]:
            actual = normalized.get(norm_header(candidate))
            if actual is not None:
                mapping[canonical] = actual
                break
    return mapping


def parse_amount(raw):
    """把 CSV 金额解析为整数分；空值 -> None（缺报）。"""
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    s = s.replace(",", "").replace("，", "")
    if re.fullmatch(r"[+-]?\d+", s):
        return int(s)
    try:
        d = Decimal(s)
    except InvalidOperation as exc:
        raise AmountParseError(raw) from exc
    if d != d.to_integral_value():
        raise AmountParseError(raw)
    return int(d)


def decode_csv_bytes(data: bytes) -> str:
    """Excel 导出的中文 CSV 可能是 UTF-8-BOM 或 GBK。"""
    if isinstance(data, str):
        return data
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def parse_tree_csv(text: str):
    """返回 (nodes, row_errors)。整体缺列抛 CsvFormatError；行级问题进 errors。"""
    text = decode_csv_bytes(text)
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        raise CsvFormatError("组织树 CSV 内容为空或缺少表头")
    hmap = build_header_map(reader.fieldnames, TREE_ALIASES)
    missing = [c for c in ("node_id", "node_name") if c not in hmap]
    if missing:
        raise CsvFormatError(
            "组织树 CSV 缺少必需列（至少需要组织编码、组织名称、上级编码三列）；"
            f"未识别列：{', '.join(missing)}"
        )

    nodes: list[dict] = []
    errors: list[str] = []
    seen: set[str] = set()
    for line_no, row in enumerate(reader, start=2):
        if not any((v or "").strip() for v in row.values() if v is not None):
            continue  # 跳过空行
        nid = (row.get(hmap["node_id"]) or "").strip()
        name = (row.get(hmap["node_name"]) or "").strip()
        pid_raw = (row.get(hmap["parent_id"]) or "").strip() if "parent_id" in hmap else ""
        ptype = (row.get(hmap["node_type"]) or "").strip() if "node_type" in hmap else ""
        if not nid:
            errors.append(f"第 {line_no} 行：组织编码为空，已跳过")
            continue
        if nid in seen:
            errors.append(f"第 {line_no} 行：组织编码重复 {nid}，已跳过重复行")
            continue
        seen.add(nid)
        if not name:
            name = nid
            errors.append(f"第 {line_no} 行：节点 {nid} 名称为空，已用编码代替")
        parent_id = None if pid_raw.strip().lower() in _ROOT_SENTINELS else pid_raw
        nodes.append(
            {
                "node_id": nid,
                "node_name": name,
                "parent_id": parent_id,
                "node_type": ptype or "org",
                "sort_order": len(nodes),
            }
        )
    if not nodes and not errors:
        errors.append("CSV 中没有任何组织节点")
    return nodes, errors


def parse_voucher_csv(text: str):
    """解析凭证 CSV，返回 (rows, errors)。金额非法的行记入 errors 并跳过。"""
    text = decode_csv_bytes(text)
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        raise CsvFormatError("凭证 CSV 内容为空或缺少表头")
    hmap = build_header_map(reader.fieldnames, VOUCHER_ALIASES)
    if "txn_no" not in hmap:
        raise CsvFormatError("凭证 CSV 缺少交易号列（需要 txn_no / 交易号）")

    def val(row, key):
        col = hmap.get(key)
        return (row.get(col) or "").strip() if col else ""

    rows: list[dict] = []
    errors: list[str] = []
    for line_no, row in enumerate(reader, start=2):
        if not any((v or "").strip() for v in row.values() if v is not None):
            continue
        txn_no = val(row, "txn_no")
        if not txn_no:
            errors.append(f"第 {line_no} 行：交易号为空，已跳过")
            continue
        try:
            sa = parse_amount(val(row, "seller_amount_fen"))
            ba = parse_amount(val(row, "buyer_amount_fen"))
        except AmountParseError as exc:
            errors.append(f"第 {line_no} 行（交易号 {txn_no}）：{exc}，已跳过")
            continue
        rows.append(
            {
                "txn_no": txn_no,
                "txn_date": val(row, "txn_date") or None,
                "seller_id": val(row, "seller_id") or None,
                "buyer_id": val(row, "buyer_id") or None,
                "seller_name": val(row, "seller_name") or None,
                "buyer_name": val(row, "buyer_name") or None,
                "seller_amount_fen": sa,
                "buyer_amount_fen": ba,
                "memo": val(row, "memo") or None,
            }
        )
    return rows, errors


def validate_tree(nodes: list[dict], voucher_company_ids=None) -> tuple[list[str], list[str]]:
    """结构校验 + 记账公司保留校验。返回 (errors, warnings)。"""
    errors: list[str] = []
    warnings: list[str] = []
    ids = {n["node_id"] for n in nodes}

    if not nodes:
        return ["组织树为空，无法生效"], warnings

    roots = [n for n in nodes if not n["parent_id"]]
    if len(roots) == 0:
        errors.append("没有根节点：需要恰好一个 parent_id 为空的顶级组织")
    elif len(roots) > 1:
        errors.append(f"存在 {len(roots)} 个根节点（{'、'.join(n['node_id'] for n in roots)}），组织树只能有一个顶级根")

    for n in nodes:
        p = n["parent_id"]
        if p and p not in ids:
            errors.append(f"节点 {n['node_id']}（{n['node_name']}）的上级编码 {p} 在树中不存在")

    parent_of = {n["node_id"]: n["parent_id"] for n in nodes}
    cycle_reported: set[str] = set()
    for nid in ids:
        seen: set[str] = set()
        cur = nid
        while cur:
            if cur in seen:
                msg = f"组织树存在环路，涉及节点 {cur}"
                if msg not in cycle_reported:
                    cycle_reported.add(msg)
                    errors.append(msg)
                break
            seen.add(cur)
            cur = parent_of.get(cur)

    used = {c for c in (voucher_company_ids or []) if c}
    missing_companies = sorted(used - ids)
    if missing_companies:
        errors.append(
            "新树缺少已记账公司（更换组织树必须保留记账公司及其凭证）："
            + "、".join(missing_companies)
        )

    unused = sorted(ids - used)
    if unused and used:
        warnings.append(f"以下 {len(unused)} 个节点在当前凭证中未出现买卖方记录：{'、'.join(unused[:10])}"
                        + (" …" if len(unused) > 10 else ""))
    return errors, warnings


def tree_hash(nodes: list[dict]) -> str:
    canon = "\n".join(
        f"{n['node_id']}|{n['parent_id'] or ''}|{n['node_name']}|{n['node_type']}"
        for n in sorted(nodes, key=lambda n: n["node_id"])
    )
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()[:16]


def build_parent_map(nodes: list[dict]) -> dict[str, str | None]:
    return {n["node_id"]: n["parent_id"] for n in nodes}


def node_path(parent_of: dict[str, str | None], node_id: str) -> list[str]:
    """返回从根到 node_id 的节点编码路径（含自身）。"""
    path: list[str] = []
    seen: set[str] = set()
    cur: str | None = node_id
    while cur:
        if cur in seen:
            raise TreeCycleError(f"组织树在 {cur} 处存在环路")
        seen.add(cur)
        path.append(cur)
        cur = parent_of.get(cur)
    path.reverse()
    return path


def find_lca(parent_of: dict[str, str | None], a: str, b: str) -> str | None:
    """双方最近的共同上级（最近公共祖先；公司自身也算一级）。"""
    if a == b:
        return a
    path_b = set(node_path(parent_of, b))
    for node in reversed(node_path(parent_of, a)):
        if node in path_b:
            return node
    return None


def subtree_ids(nodes: list[dict], root_id: str) -> set[str]:
    children: dict[str | None, list[str]] = {}
    for n in nodes:
        children.setdefault(n["parent_id"], []).append(n["node_id"])
    result: set[str] = set()
    stack = [root_id]
    while stack:
        cur = stack.pop()
        if cur in result:
            continue
        result.add(cur)
        stack.extend(children.get(cur, []))
    return result
