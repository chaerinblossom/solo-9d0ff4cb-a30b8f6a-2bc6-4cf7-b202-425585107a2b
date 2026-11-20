"""SQLite 持久化与表结构。"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from typing import Iterator

DEFAULT_DB = os.environ.get("PRINTROOM_DB", "data/printroom.db")

SCHEMA = """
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

-- 装订时作废成品张的记录：open = 清单缺张待补，filled = 补印纸已填回。
CREATE TABLE IF NOT EXISTS sheet_voids (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id             INTEGER NOT NULL REFERENCES jobs(id),
    sheet_no           INTEGER NOT NULL,
    reason             TEXT NOT NULL DEFAULT '',
    status             TEXT NOT NULL CHECK (status IN ('open', 'filled')),
    filled_reprint_id  INTEGER,
    created_at         TEXT NOT NULL,
    filled_at          TEXT
);

-- 一张缺张对应一份补印单；同一作业同一缺张只允许一份未完成的在途补印。
CREATE TABLE IF NOT EXISTS reprint_orders (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id        INTEGER NOT NULL REFERENCES jobs(id),
    sheet_no      INTEGER NOT NULL,
    void_id       INTEGER NOT NULL REFERENCES sheet_voids(id),
    front_page    INTEGER NOT NULL,
    back_page     INTEGER,
    required_back INTEGER NOT NULL CHECK (required_back IN (0, 1)),
    status        TEXT NOT NULL CHECK (status IN ('queued', 'printing', 'jammed', 'stopped', 'completed')),
    created_at    TEXT NOT NULL,
    dispatched_at TEXT,
    completed_at  TEXT
);

-- 一段打印任务：初始派单、卡纸停稳后派出的续单，或一张缺张的补印单。
CREATE TABLE IF NOT EXISTS print_segments (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id           INTEGER NOT NULL REFERENCES jobs(id),
    printer_id       TEXT NOT NULL REFERENCES printers(id),
    kind             TEXT NOT NULL CHECK (kind IN ('initial', 'continuation', 'reprint')),
    start_sheet      INTEGER NOT NULL,
    status           TEXT NOT NULL CHECK (status IN ('active', 'jammed', 'stopped', 'completed')),
    continued_from   INTEGER UNIQUE REFERENCES print_segments(id),
    reprint_id       INTEGER REFERENCES reprint_orders(id),
    created_at       TEXT NOT NULL,
    ended_at         TEXT,
    note             TEXT
);

-- 每一张纸的一次打印尝试。半张卡纸会留下 scrapped 记录，续印/补印会新建一条尝试；
-- 装订作废的成品张保留为 voided 记录，原纸历史仍可查。
CREATE TABLE IF NOT EXISTS sheet_attempts (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id           INTEGER NOT NULL REFERENCES jobs(id),
    segment_id       INTEGER NOT NULL REFERENCES print_segments(id),
    reprint_id       INTEGER REFERENCES reprint_orders(id),
    sheet_no         INTEGER NOT NULL,
    printer_id       TEXT NOT NULL REFERENCES printers(id),
    front_page       INTEGER NOT NULL,
    back_page        INTEGER,
    required_back    INTEGER NOT NULL CHECK (required_back IN (0, 1)),
    front_printed    INTEGER NOT NULL DEFAULT 0 CHECK (front_printed IN (0, 1)),
    back_printed     INTEGER NOT NULL DEFAULT 0 CHECK (back_printed IN (0, 1)),
    status           TEXT NOT NULL CHECK (status IN ('in_progress', 'complete', 'scrapped', 'voided')),
    scrap_reason     TEXT,
    started_at       TEXT NOT NULL,
    front_printed_at TEXT,
    back_printed_at  TEXT,
    ended_at         TEXT
);

-- 每台打印机同时只能有一段活动打印段，或一段待停稳的卡纸段。
-- 补印段与普通段在同一张表上，因此补印与普通作业也不能同时占用同一台机。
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

-- 同一作业的同一张纸只允许一个未补齐的缺张记录。
CREATE UNIQUE INDEX IF NOT EXISTS ux_open_void
    ON sheet_voids(job_id, sheet_no) WHERE status = 'open';

-- 同一缺张只允许一份在途（未完成）补印单。
CREATE UNIQUE INDEX IF NOT EXISTS ux_open_reprint
    ON reprint_orders(job_id, sheet_no) WHERE status != 'completed';

CREATE INDEX IF NOT EXISTS ix_segments_job ON print_segments(job_id);
CREATE INDEX IF NOT EXISTS ix_segments_reprint ON print_segments(reprint_id);
CREATE INDEX IF NOT EXISTS ix_attempts_job ON sheet_attempts(job_id);
CREATE INDEX IF NOT EXISTS ix_attempts_segment ON sheet_attempts(segment_id);
CREATE INDEX IF NOT EXISTS ix_attempts_reprint ON sheet_attempts(reprint_id);
CREATE INDEX IF NOT EXISTS ix_voids_job ON sheet_voids(job_id);
CREATE INDEX IF NOT EXISTS ix_reprints_job ON reprint_orders(job_id);
"""

# v1 -> v2：引入装订作废与补印单。SQLite 改 CHECK 约束需要重建表，
# 重建期间关闭外键，逐行搬数据并补 NULL 新列。
MIGRATE_V1_TO_V2 = """
PRAGMA foreign_keys = OFF;

CREATE TABLE sheet_voids (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id             INTEGER NOT NULL REFERENCES jobs(id),
    sheet_no           INTEGER NOT NULL,
    reason             TEXT NOT NULL DEFAULT '',
    status             TEXT NOT NULL CHECK (status IN ('open', 'filled')),
    filled_reprint_id  INTEGER,
    created_at         TEXT NOT NULL,
    filled_at          TEXT
);

CREATE TABLE reprint_orders (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id        INTEGER NOT NULL REFERENCES jobs(id),
    sheet_no      INTEGER NOT NULL,
    void_id       INTEGER NOT NULL REFERENCES sheet_voids(id),
    front_page    INTEGER NOT NULL,
    back_page     INTEGER,
    required_back INTEGER NOT NULL CHECK (required_back IN (0, 1)),
    status        TEXT NOT NULL CHECK (status IN ('queued', 'printing', 'jammed', 'stopped', 'completed')),
    created_at    TEXT NOT NULL,
    dispatched_at TEXT,
    completed_at  TEXT
);

CREATE TABLE print_segments_new (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id           INTEGER NOT NULL REFERENCES jobs(id),
    printer_id       TEXT NOT NULL REFERENCES printers(id),
    kind             TEXT NOT NULL CHECK (kind IN ('initial', 'continuation', 'reprint')),
    start_sheet      INTEGER NOT NULL,
    status           TEXT NOT NULL CHECK (status IN ('active', 'jammed', 'stopped', 'completed')),
    continued_from   INTEGER UNIQUE REFERENCES print_segments_new(id),
    reprint_id       INTEGER REFERENCES reprint_orders(id),
    created_at       TEXT NOT NULL,
    ended_at         TEXT,
    note             TEXT
);
INSERT INTO print_segments_new
    (id, job_id, printer_id, kind, start_sheet, status, continued_from, reprint_id,
     created_at, ended_at, note)
SELECT id, job_id, printer_id, kind, start_sheet, status, continued_from, NULL,
       created_at, ended_at, note
  FROM print_segments;
DROP TABLE print_segments;
ALTER TABLE print_segments_new RENAME TO print_segments;

CREATE TABLE sheet_attempts_new (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id           INTEGER NOT NULL REFERENCES jobs(id),
    segment_id       INTEGER NOT NULL REFERENCES print_segments(id),
    reprint_id       INTEGER REFERENCES reprint_orders(id),
    sheet_no         INTEGER NOT NULL,
    printer_id       TEXT NOT NULL REFERENCES printers(id),
    front_page       INTEGER NOT NULL,
    back_page        INTEGER,
    required_back    INTEGER NOT NULL CHECK (required_back IN (0, 1)),
    front_printed    INTEGER NOT NULL DEFAULT 0 CHECK (front_printed IN (0, 1)),
    back_printed     INTEGER NOT NULL DEFAULT 0 CHECK (back_printed IN (0, 1)),
    status           TEXT NOT NULL CHECK (status IN ('in_progress', 'complete', 'scrapped', 'voided')),
    scrap_reason     TEXT,
    started_at       TEXT NOT NULL,
    front_printed_at TEXT,
    back_printed_at  TEXT,
    ended_at         TEXT
);
INSERT INTO sheet_attempts_new
    (id, job_id, segment_id, reprint_id, sheet_no, printer_id, front_page, back_page,
     required_back, front_printed, back_printed, status, scrap_reason,
     started_at, front_printed_at, back_printed_at, ended_at)
SELECT id, job_id, segment_id, NULL, sheet_no, printer_id, front_page, back_page,
       required_back, front_printed, back_printed, status, scrap_reason,
       started_at, front_printed_at, back_printed_at, ended_at
  FROM sheet_attempts;
DROP TABLE sheet_attempts;
ALTER TABLE sheet_attempts_new RENAME TO sheet_attempts;

CREATE UNIQUE INDEX ux_active_printer
    ON print_segments(printer_id) WHERE status = 'active';
CREATE UNIQUE INDEX ux_jammed_printer
    ON print_segments(printer_id) WHERE status = 'jammed';
CREATE UNIQUE INDEX ux_complete_sheet
    ON sheet_attempts(job_id, sheet_no) WHERE status = 'complete';
CREATE UNIQUE INDEX ux_in_progress_attempt
    ON sheet_attempts(job_id) WHERE status = 'in_progress';
CREATE UNIQUE INDEX ux_open_void
    ON sheet_voids(job_id, sheet_no) WHERE status = 'open';
CREATE UNIQUE INDEX ux_open_reprint
    ON reprint_orders(job_id, sheet_no) WHERE status != 'completed';
CREATE INDEX ix_segments_job ON print_segments(job_id);
CREATE INDEX ix_segments_reprint ON print_segments(reprint_id);
CREATE INDEX ix_attempts_job ON sheet_attempts(job_id);
CREATE INDEX ix_attempts_segment ON sheet_attempts(segment_id);
CREATE INDEX ix_attempts_reprint ON sheet_attempts(reprint_id);
CREATE INDEX ix_voids_job ON sheet_voids(job_id);
CREATE INDEX ix_reprints_job ON reprint_orders(job_id);

PRAGMA foreign_keys = ON;
PRAGMA user_version = 2;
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
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version == 1:
            # 旧库：先迁移到 v2 结构，再由 SCHEMA 补齐 IF NOT EXISTS 对象。
            conn.executescript(MIGRATE_V1_TO_V2)
        conn.executescript(SCHEMA)
        conn.executemany(
            "INSERT OR IGNORE INTO printers(id, name, position) VALUES (?, ?, ?)",
            [("P1", "一号机", 1), ("P2", "二号机", 2)],
        )
        if version < 2:
            conn.execute("PRAGMA user_version = 2")
    finally:
        conn.close()


@contextmanager
def transaction(db_path: str) -> Iterator[sqlite3.Connection]:
    """写事务；BEGIN IMMEDIATE 让并发请求串行化。"""
    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


@contextmanager
def reading(db_path: str) -> Iterator[sqlite3.Connection]:
    conn = connect(db_path)
    try:
        yield conn
    finally:
        conn.close()
