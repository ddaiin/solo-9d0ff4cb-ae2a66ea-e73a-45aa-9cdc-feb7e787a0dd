"""SQLite 持久化与表结构。"""

from __future__ import annotations

import os
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from typing import Callable, Iterator, Optional

DEFAULT_DB = os.environ.get("PRINTROOM_DB", "data/printroom.db")

SCHEMA = """
-- 全局状态版本：每次有数据写入提交时 +1，作为长轮询的同步标记。
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS printers (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    position    INTEGER NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS documents (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    title       TEXT NOT NULL,
    status      TEXT NOT NULL CHECK (status IN ('draft', 'ready')),
    page_count  INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL,
    finalized_at TEXT
);

CREATE TABLE IF NOT EXISTS document_pages (
    document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    page_no     INTEGER NOT NULL,
    content     TEXT NOT NULL DEFAULT '',
    added_at    TEXT NOT NULL,
    PRIMARY KEY (document_id, page_no)
);

CREATE TABLE IF NOT EXISTS jobs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    document_id   INTEGER NOT NULL UNIQUE REFERENCES documents(id),
    status        TEXT NOT NULL CHECK (status IN ('queued', 'printing', 'jammed', 'stopped', 'completed')),
    page_count    INTEGER NOT NULL,
    total_sheets  INTEGER NOT NULL,
    next_sheet    INTEGER NOT NULL DEFAULT 1,
    created_at    TEXT NOT NULL,
    started_at    TEXT,
    completed_at  TEXT
);

-- 一段打印任务：初始派单，或一次卡纸停稳后派出的续单。
CREATE TABLE IF NOT EXISTS print_segments (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id           INTEGER NOT NULL REFERENCES jobs(id),
    printer_id       TEXT NOT NULL REFERENCES printers(id),
    kind             TEXT NOT NULL CHECK (kind IN ('initial', 'continuation')),
    start_sheet      INTEGER NOT NULL,
    status           TEXT NOT NULL CHECK (status IN ('active', 'jammed', 'stopped', 'completed')),
    continued_from   INTEGER UNIQUE REFERENCES print_segments(id),
    created_at       TEXT NOT NULL,
    ended_at         TEXT,
    note             TEXT
);

-- 每一张纸的一次打印尝试。半张卡纸会留下 scrapped 记录，续印会新建一条尝试。
CREATE TABLE IF NOT EXISTS sheet_attempts (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id           INTEGER NOT NULL REFERENCES jobs(id),
    segment_id       INTEGER NOT NULL REFERENCES print_segments(id),
    sheet_no         INTEGER NOT NULL,
    printer_id       TEXT NOT NULL REFERENCES printers(id),
    front_page       INTEGER NOT NULL,
    back_page        INTEGER,
    required_back    INTEGER NOT NULL CHECK (required_back IN (0, 1)),
    front_printed    INTEGER NOT NULL DEFAULT 0 CHECK (front_printed IN (0, 1)),
    back_printed     INTEGER NOT NULL DEFAULT 0 CHECK (back_printed IN (0, 1)),
    status           TEXT NOT NULL CHECK (status IN ('in_progress', 'complete', 'scrapped')),
    scrap_reason     TEXT,
    started_at       TEXT NOT NULL,
    front_printed_at TEXT,
    back_printed_at  TEXT,
    ended_at         TEXT
);

-- 每台打印机同时只能有一段活动打印段，或一段待停稳的卡纸段。
CREATE UNIQUE INDEX IF NOT EXISTS ux_active_printer
    ON print_segments(printer_id) WHERE status = 'active';
CREATE UNIQUE INDEX IF NOT EXISTS ux_jammed_printer
    ON print_segments(printer_id) WHERE status = 'jammed';

-- 同一作业的同一张纸只允许有一条“完整出纸”记录，防止重复计数。
CREATE UNIQUE INDEX IF NOT EXISTS ux_complete_sheet
    ON sheet_attempts(job_id, sheet_no) WHERE status = 'complete';

-- 同一作业同时只有一张正在出纸的纸。
CREATE UNIQUE INDEX IF NOT EXISTS ux_in_progress_attempt
    ON sheet_attempts(job_id) WHERE status = 'in_progress';

CREATE INDEX IF NOT EXISTS ix_segments_job ON print_segments(job_id);
CREATE INDEX IF NOT EXISTS ix_attempts_job ON sheet_attempts(job_id);
CREATE INDEX IF NOT EXISTS ix_attempts_segment ON sheet_attempts(segment_id);
"""


def connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=20.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 20000")
    return conn


def init_db(db_path: str) -> None:
    parent = os.path.dirname(os.path.abspath(db_path))
    os.makedirs(parent, exist_ok=True)
    conn = connect(db_path)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)
        conn.executemany(
            "INSERT OR IGNORE INTO printers(id, name, position) VALUES (?, ?, ?)",
            [("P1", "一号机", 1), ("P2", "二号机", 2)],
        )
        conn.execute(
            "INSERT OR IGNORE INTO meta(key, value) VALUES ('change_seq', 0)"
        )
        conn.execute(
            "INSERT OR IGNORE INTO meta(key, value) VALUES ('db_instance', ?)",
            (secrets.token_hex(8),),
        )
        conn.execute("PRAGMA user_version = 2")
    finally:
        conn.close()


def change_seq(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT value FROM meta WHERE key = 'change_seq'").fetchone()
    return int(row["value"]) if row is not None else 0


def db_instance(conn: sqlite3.Connection) -> str:
    row = conn.execute("SELECT value FROM meta WHERE key = 'db_instance'").fetchone()
    return str(row["value"]) if row is not None else ""


def sync_token(db_path: str) -> dict[str, object]:
    """读取当前的同步标记（只读事务，不参与写事务）。"""
    with snapshot(db_path) as conn:
        return {
            "change_seq": change_seq(conn),
            "db_instance": db_instance(conn),
        }


@contextmanager
def transaction(db_path: str) -> Iterator[sqlite3.Connection]:
    """写事务；BEGIN IMMEDIATE 让并发请求串行化。

    只有确实改动了数据的事务才推进 change_seq，并唤醒本地长轮询。
    标记与业务写入同事务提交，因此不存在“数据已写、标记未动”的窗口；
    重复提交等幂等请求不会产生空唤醒。
    """
    conn = connect(db_path)
    changed = False
    try:
        conn.execute("BEGIN IMMEDIATE")
        before = conn.total_changes
        yield conn
        changed = conn.total_changes != before
        if changed:
            conn.execute(
                "UPDATE meta SET value = value + 1 WHERE key = 'change_seq'"
            )
        conn.execute("COMMIT")
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()
    if changed:
        notify_change()


# 进程内唤醒：本进程的每个写事务提交后递增代数并唤醒等待者；
# 等待者只在被唤醒后短暂开连接核对标记，空闲时不查库。
_COND = threading.Condition()
_local_gen = 0
_closing = False


def notify_change() -> None:
    global _local_gen
    with _COND:
        _local_gen += 1
        _COND.notify_all()


def request_close() -> None:
    """服务关闭时唤醒所有等待者，避免它们在长轮询里多等 20 秒。"""
    global _closing
    with _COND:
        _closing = True
        _COND.notify_all()


def reset_close() -> None:
    global _closing
    with _COND:
        _closing = False


def wait_for_change(
    db_path: str,
    after_seq: int,
    after_instance: Optional[str],
    timeout: float,
    abort: Optional[Callable[[], bool]] = None,
) -> bool:
    """等待 change_seq 越过 after_seq，或数据库实例变化，或超时。

    返回 True 表示标记已变（调用方应重新取快照），False 表示超时/关闭。
    等待期间不持有 SQLite 连接，也不定时查库：本地提交会唤醒等待者，
    被唤醒后才短暂开连接核对标记。若在“调用方取到标记”与“开始等待”
    之间已有提交，代数或标记核对会立即发现，不会漏掉这次变化。
    abort 每 0.5 秒检查一次（只读套接字状态，不查库），用于尽快释放已断开的连接。
    """
    with _COND:
        if _closing:
            return False
        gen = _local_gen
    # 进入等待前核对一次：覆盖“取到标记后、开始等待前”发生的提交。
    if _token_changed(db_path, after_seq, after_instance):
        return True
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        with _COND:
            if _local_gen == gen:
                _COND.wait(timeout=min(remaining, 0.5))
            if _closing:
                return False
            new_gen = _local_gen
        if new_gen != gen:
            gen = new_gen
            if _token_changed(db_path, after_seq, after_instance):
                return True
        if abort is not None and abort():
            return False


def _token_changed(
    db_path: str, after_seq: int, after_instance: Optional[str]
) -> bool:
    try:
        current = sync_token(db_path)
    except sqlite3.Error:
        # 数据库被删除/替换或暂时不可读：结束等待，让客户端重新走全量读取。
        return True
    if int(current["change_seq"]) != after_seq:
        return True
    return after_instance is not None and str(current["db_instance"]) != after_instance


@contextmanager
def reading(db_path: str) -> Iterator[sqlite3.Connection]:
    conn = connect(db_path)
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def snapshot(db_path: str) -> Iterator[sqlite3.Connection]:
    """只读事务：所有 SELECT 共享同一个 WAL 快照。

    先读同步标记、再读业务数据，保证返回的标记不会比快照新——
    否则“标记已到 N+1、数据还停在 N”会让长轮询漏掉这次变化。
    """
    conn = connect(db_path)
    try:
        conn.execute("BEGIN DEFERRED")
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()
