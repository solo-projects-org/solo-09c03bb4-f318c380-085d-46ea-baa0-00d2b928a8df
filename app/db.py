"""SQLite 连接与建表。

设计要点：
- 所有金额以“分”的整数存储，避免浮点误差。
- 组织树按版本保存（tree_versions + org_nodes），换树只新增版本并切换
  meta.active_tree_version 指针，旧版本及其各级底表(recon_*)保留可查。
- 凭证按交易号合并为最新状态(vouchers)，每次报账/更正留事件(voucher_events)。
- 记账公司登记簿(bookkeeping_companies)独立于组织树，换树不删除。
"""
from __future__ import annotations

import os
import sqlite3

from flask import current_app, g

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tree_versions (
    version_id         INTEGER PRIMARY KEY AUTOINCREMENT,
    label              TEXT NOT NULL,
    source_filename    TEXT,
    row_count          INTEGER NOT NULL DEFAULT 0,
    status             TEXT NOT NULL DEFAULT 'staged',  -- staged | active | archived
    validation_ok      INTEGER NOT NULL DEFAULT 0,
    validation_message TEXT NOT NULL DEFAULT '',
    tree_hash          TEXT NOT NULL DEFAULT '',
    created_at         TEXT NOT NULL,
    activated_at       TEXT
);

CREATE TABLE IF NOT EXISTS org_nodes (
    version_id INTEGER NOT NULL,
    node_id    TEXT NOT NULL,
    node_name  TEXT NOT NULL,
    parent_id  TEXT,
    node_type  TEXT NOT NULL DEFAULT 'org',
    sort_order INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (version_id, node_id),
    FOREIGN KEY (version_id) REFERENCES tree_versions(version_id)
);

-- 记账公司登记簿：只要在凭证里出现过的买卖方公司都会累积在此，
-- 更换组织树 / 切换版本都不会清空。
CREATE TABLE IF NOT EXISTS bookkeeping_companies (
    company_id   TEXT PRIMARY KEY,
    company_name TEXT,
    first_seen_at TEXT NOT NULL,
    last_seen_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS vouchers (
    txn_no             TEXT PRIMARY KEY,
    period_month       TEXT NOT NULL,
    txn_date           TEXT,
    seller_id          TEXT,
    buyer_id           TEXT,
    seller_name        TEXT,
    buyer_name         TEXT,
    seller_amount_fen  INTEGER,   -- NULL 表示卖方缺报
    buyer_amount_fen   INTEGER,   -- NULL 表示买方缺报
    memo               TEXT,
    source             TEXT,
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS voucher_events (
    event_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    txn_no          TEXT NOT NULL,
    period_month    TEXT,
    action          TEXT NOT NULL,   -- csv_import | csv_merge | web_save
    change_kind     TEXT NOT NULL,   -- created | supplement | correct | unchanged
    payload         TEXT NOT NULL,   -- 当次提交内容的 JSON
    source_filename TEXT,
    created_at      TEXT NOT NULL
);

-- 每个树版本一份“交易级底表”：换版时在一个事务内整版生成。
CREATE TABLE IF NOT EXISTS recon_txn (
    version_id         INTEGER NOT NULL,
    txn_no             TEXT NOT NULL,
    period_month       TEXT NOT NULL,
    txn_date           TEXT,
    seller_id          TEXT,
    buyer_id           TEXT,
    seller_name        TEXT,
    buyer_name         TEXT,
    seller_amount_fen  INTEGER,
    buyer_amount_fen   INTEGER,
    diff_fen           INTEGER,
    stake_fen          INTEGER,
    lca_id             TEXT,          -- 双方最近共同上级（抵销归属层级）
    lca_path           TEXT,
    seller_path        TEXT,
    buyer_path         TEXT,
    classify           TEXT NOT NULL,-- eligible | missing | mismatch | unknown_org
    missing_side       TEXT,         -- seller | buyer | both
    reason             TEXT NOT NULL DEFAULT '',
    computed_at        TEXT NOT NULL,
    PRIMARY KEY (version_id, txn_no)
);

-- 每个树版本、每个组织节点一行的“各级底表”汇总。
CREATE TABLE IF NOT EXISTS recon_node (
    version_id               INTEGER NOT NULL,
    node_id                  TEXT NOT NULL,
    depth                    INTEGER NOT NULL DEFAULT 0,
    own_eligible_count       INTEGER NOT NULL DEFAULT 0,
    own_eligible_fen         INTEGER NOT NULL DEFAULT 0,
    own_pending_count        INTEGER NOT NULL DEFAULT 0,
    own_pending_fen          INTEGER NOT NULL DEFAULT 0,
    subtree_eligible_count   INTEGER NOT NULL DEFAULT 0,
    subtree_eligible_fen     INTEGER NOT NULL DEFAULT 0,
    subtree_pending_count    INTEGER NOT NULL DEFAULT 0,
    subtree_pending_fen      INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (version_id, node_id)
);

CREATE INDEX IF NOT EXISTS idx_recon_txn_lca ON recon_txn(version_id, lca_id);
CREATE INDEX IF NOT EXISTS idx_voucher_events_txn ON voucher_events(txn_no);
"""


def connect(db_path: str) -> sqlite3.Connection:
    """打开一个独立连接（脚本 / 测试 / 建库用）。"""
    os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.commit()


def get_conn() -> sqlite3.Connection:
    """Flask 请求作用域内的共享连接。"""
    from flask import g

    if "conn" not in g:
        g.conn = connect(current_app.config["DB_PATH"])
    return g.conn


def close_conn(_exc=None) -> None:
    from flask import g

    conn = g.pop("conn", None)
    if conn is not None:
        conn.close()


def get_meta(conn: sqlite3.Connection, key: str, default=None):
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, str(value)),
    )
