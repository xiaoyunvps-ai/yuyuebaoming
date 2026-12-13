"""本机 SQLite 持久化：配置 + 执行记录。

修复 V2 的句柄泄漏：用 contextmanager 确保每次操作后连接都被关闭
（sqlite3 的 `with con:` 只管理事务、不关闭连接，V2 因此报 WinError 32）。
"""

import sqlite3
from contextlib import contextmanager
from pathlib import Path

DB_PATH = Path(__file__).resolve().parent.parent / "data" / "assistant.db"


@contextmanager
def connect():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH)
    try:
        con.execute(
            "CREATE TABLE IF NOT EXISTS settings "
            "(key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        con.execute(
            "CREATE TABLE IF NOT EXISTS runs "
            "(id INTEGER PRIMARY KEY AUTOINCREMENT, account_mask TEXT, "
            "status TEXT, detail TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP)"
        )
        con.commit()
        yield con
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def get_setting(key, default=""):
    with connect() as con:
        row = con.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row[0] if row else default


def set_setting(key, value):
    with connect() as con:
        con.execute(
            "INSERT INTO settings(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value)),
        )


def add_run(account_mask, status, detail):
    with connect() as con:
        con.execute(
            "INSERT INTO runs(account_mask,status,detail) VALUES(?,?,?)",
            (account_mask, status, detail),
        )
