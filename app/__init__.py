"""集团内部转售库存追查 —— Flask 应用工厂。"""
from __future__ import annotations

import os

from flask import Flask

from . import db
from .formatting import format_int


def create_app(config: dict | None = None) -> Flask:
    app = Flask(__name__)
    default_db = os.path.join(os.getcwd(), "data", "inventory.db")
    app.config.update(
        DB_PATH=os.environ.get("DB_PATH", default_db),
        PERIOD_MONTH=os.environ.get("PERIOD_MONTH", "2026-11"),
        SECRET_KEY=os.environ.get("SECRET_KEY", "resale-inventory-local-demo-secret"),
        MAX_CONTENT_LENGTH=16 * 1024 * 1024,
    )
    if config:
        app.config.update(config)

    db_path = app.config["DB_PATH"]
    os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
    conn = db.connect(db_path)
    try:
        db.init_schema(conn)
        conn.execute(
            "INSERT OR IGNORE INTO meta(key, value) VALUES('period_month', ?)",
            (app.config["PERIOD_MONTH"],),
        )
        conn.commit()
    finally:
        conn.close()

    app.teardown_appcontext(db.close_conn)
    app.jinja_env.filters["qty"] = format_int

    from .routes import bp

    app.register_blueprint(bp)
    return app
