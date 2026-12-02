"""SQLite 连接与建表。

设计要点：
- 件数（调入件数 / 期末在库件数）一律整数存储。
- 凭证底表（vouchers）按交易号保存最新状态（买卖方公司、正常/待核），
  每次更正留审计事件（voucher_events）。
- 库存表整表替换、按版本保存（inventory_tables + inventory_rows）：
  上传校验通过后在一个事务内“旧表置 replaced、新表置 active、翻转指针”，
  旧版本保留可查；校验失败则什么都不写，原库存表不动。
- 查询页在同一个显式读事务（read_snapshot）内取库存表与凭证底表，
  保证同一次查询的明细与合计来自同一已提交状态。
"""
from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager

from flask import current_app, g

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- 凭证底表：每笔交易一行，记录现行买卖方公司与凭证状态。
CREATE TABLE IF NOT EXISTS vouchers (
    txn_no      TEXT PRIMARY KEY,
    txn_date    TEXT,
    seller_id   TEXT NOT NULL,
    seller_name TEXT,
    buyer_id    TEXT NOT NULL,
    buyer_name  TEXT,
    status      TEXT NOT NULL DEFAULT 'posted',  -- posted(正常) | pending(待核)
    memo        TEXT,
    source      TEXT,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

-- 凭证更正 / 导入的审计事件。
CREATE TABLE IF NOT EXISTS voucher_events (
    event_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    txn_no          TEXT NOT NULL,
    action          TEXT NOT NULL,   -- csv_import | web_save
    change_kind     TEXT NOT NULL,   -- created | correct | status_change | unchanged
    payload         TEXT NOT NULL,   -- 当次提交内容的 JSON
    source_filename TEXT,
    created_at      TEXT NOT NULL
);

-- 库存表版本：上传通过即整表替换（旧表 replaced，新表 active）。
CREATE TABLE IF NOT EXISTS inventory_tables (
    table_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    label           TEXT,
    source_filename TEXT,
    row_count       INTEGER NOT NULL DEFAULT 0,
    status          TEXT NOT NULL DEFAULT 'active',  -- active | replaced
    created_at      TEXT NOT NULL,
    replaced_at     TEXT
);

-- 库存表行：每笔交易一行。
CREATE TABLE IF NOT EXISTS inventory_rows (
    table_id        INTEGER NOT NULL,
    txn_no          TEXT NOT NULL,
    qty_in          INTEGER NOT NULL,   -- 调入件数（正整数）
    qty_onhand      INTEGER NOT NULL,   -- 期末在库件数（非负整数）
    upstream_txn_no TEXT,               -- 上游交易号；NULL = 首笔
    row_no          INTEGER NOT NULL,   -- CSV 行号，便于对照原文件
    PRIMARY KEY (table_id, txn_no),
    FOREIGN KEY (table_id) REFERENCES inventory_tables(table_id)
);

CREATE INDEX IF NOT EXISTS idx_inventory_rows_upstream
    ON inventory_rows(table_id, upstream_txn_no);
CREATE INDEX IF NOT EXISTS idx_voucher_events_txn ON voucher_events(txn_no);
"""


def connect(db_path: str) -> sqlite3.Connection:
    """打开一个独立连接（脚本 / 测试 / 建库用）。

    WAL 模式 + 忙等超时：读事务（查询快照）不阻塞凭证更正等写入，
    写入也不影响已开始的读快照——同一查询始终看到同一已提交状态。
    """
    os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=10000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.commit()


def get_conn() -> sqlite3.Connection:
    """Flask 请求作用域内的共享连接。"""
    if "conn" not in g:
        g.conn = connect(current_app.config["DB_PATH"])
    return g.conn


def close_conn(_exc=None) -> None:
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


@contextmanager
def read_snapshot(conn: sqlite3.Connection):
    """显式只读事务：同一快照内读取库存表与凭证底表。

    同一次查询的明细与合计必须来自同一已提交状态。SQLite 读事务持有
    共享锁，事务期间其他连接提交的写入对本快照不可见；结束时 ROLLBACK
    仅释放读锁，不改任何数据。
    """
    conn.execute("BEGIN")
    try:
        yield conn
    finally:
        conn.rollback()
