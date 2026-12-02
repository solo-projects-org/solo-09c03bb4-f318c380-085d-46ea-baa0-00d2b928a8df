"""服务层：组织树版本暂存与原子生效（换版失败回退原树）。"""
from __future__ import annotations

from .. import db
from . import recon, tree as tree_svc
from . import vouchers as voucher_svc


class TreeSwitchError(RuntimeError):
    """新树校验/生效失败；调用方必须回滚并继续使用原树。"""


def stage_tree(conn, label: str, filename: str, text: str) -> dict:
    """解析并暂存一个新树版本（不影响当前生效树）。"""
    nodes, row_errors = tree_svc.parse_tree_csv(text)
    company_ids = voucher_svc.voucher_company_ids(conn)
    errors = list(row_errors)
    warnings: list[str] = []
    if nodes:
        verrors, warnings = tree_svc.validate_tree(nodes, company_ids)
        errors.extend(verrors)

    ok = not errors
    created_at = recon.now_str()
    cur = conn.execute(
        """
        INSERT INTO tree_versions
            (label, source_filename, row_count, status, validation_ok,
             validation_message, tree_hash, created_at)
        VALUES (?, ?, ?, 'staged', ?, ?, ?, ?)
        """,
        (
            label or f"上传组织树 {created_at}",
            filename,
            len(nodes),
            1 if ok else 0,
            "\n".join(errors + [f"[提示] {w}" for w in warnings]),
            tree_svc.tree_hash(nodes) if nodes else "",
            created_at,
        ),
    )
    version_id = cur.lastrowid
    conn.executemany(
        """
        INSERT INTO org_nodes (version_id, node_id, node_name, parent_id, node_type, sort_order)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        [
            (version_id, n["node_id"], n["node_name"], n["parent_id"],
             n["node_type"], n["sort_order"])
            for n in nodes
        ],
    )
    return {
        "version_id": version_id,
        "node_count": len(nodes),
        "errors": errors,
        "warnings": warnings,
        "ok": ok,
    }


def activate_version(conn, version_id: int) -> dict:
    """把指定版本原子切换为生效版本。

    事务内顺序：
    1. 重新校验新树（结构 + 保留记账公司）；
    2. 用截至当前的最新凭证生成该版本的全套各级底表；
    3. 旧 active 置 archived，新版本置 active，翻转 meta 指针。
    任何一步失败都抛 TreeSwitchError，由调用方 rollback，原树与原底表不动。
    """
    version = recon.get_version(conn, version_id)
    if version is None:
        raise TreeSwitchError(f"组织树版本 #{version_id} 不存在")

    nodes = recon.get_nodes(conn, version_id)
    company_ids = voucher_svc.voucher_company_ids(conn)
    errors, warnings = tree_svc.validate_tree(nodes, company_ids)
    if errors:
        # 同步把校验结果落回版本行（本次事务会随调用方回滚？——这里仅在失败时
        # 由路由 rollback，所以不写库；错误直接返回给用户即可）。
        raise TreeSwitchError("新树校验未通过，未切换，继续按原树出数：\n" + "\n".join(errors))

    # 1) 整版底表一起生成（含截至切换时已入仓的最新凭证/补报/更正）
    summary = recon.build_version_recon(conn, version_id)

    # 2) 原子翻版：所有层级底表已就绪后才动指针
    conn.execute("UPDATE tree_versions SET status='archived' WHERE status='active'")
    conn.execute(
        "UPDATE tree_versions SET status='active', activated_at=? WHERE version_id=?",
        (recon.now_str(), version_id),
    )
    db.set_meta(conn, "active_tree_version", str(version_id))
    return {"summary": summary, "warnings": warnings}
