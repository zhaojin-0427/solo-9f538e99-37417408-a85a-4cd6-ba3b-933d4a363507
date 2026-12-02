"""SQLite 持久层：针位与批次的建表、连接与事务工具。"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS frames (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    name          TEXT NOT NULL,
    confirmed_pos INTEGER NOT NULL DEFAULT 0,   -- 已确认绣好的最后一针（全局针号，起绣前为 0）
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS segments (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    frame_id     INTEGER NOT NULL REFERENCES frames(id),
    seq          INTEGER NOT NULL,              -- 缝制顺序，从 1 开始
    color        TEXT NOT NULL,                 -- 线色
    stitch_count INTEGER NOT NULL CHECK (stitch_count > 0),
    UNIQUE (frame_id, seq)
);

CREATE TABLE IF NOT EXISTS batches (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    frame_id        INTEGER NOT NULL REFERENCES frames(id),
    request_id      TEXT NOT NULL UNIQUE,       -- 机台请求号（幂等键）
    machine_id      TEXT,
    max_stitches    INTEGER NOT NULL,           -- 机台报的针数上限（用于重放一致性校验）
    start_stitch    INTEGER NOT NULL,           -- 本批第一针（含）
    end_stitch      INTEGER NOT NULL,           -- 本批最后一针（含）
    status          TEXT NOT NULL
                    CHECK (status IN ('active', 'completed', 'voided', 'verified')),
    verified_stitch INTEGER,                    -- 核针确认的针位
    price_list_id   INTEGER REFERENCES price_lists(id),  -- 领针时锁定的价目表（旧批为 NULL）
    created_at      TEXT NOT NULL,
    completed_at    TEXT,
    voided_at       TEXT,
    verified_at     TEXT
);

-- 价目表：提交后为 draft（校验期，机台仍按旧表领针），校验通过整表生效为 active；
-- 新表生效时旧表整表转为 superseded。
CREATE TABLE IF NOT EXISTS price_lists (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    status       TEXT NOT NULL CHECK (status IN ('draft', 'active', 'superseded')),
    note         TEXT,
    created_at   TEXT NOT NULL,
    validated_at TEXT
);

-- 价目表条目：按线色登记每针工价，单位厘，非负整数
CREATE TABLE IF NOT EXISTS price_entries (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    price_list_id INTEGER NOT NULL REFERENCES price_lists(id),
    color         TEXT NOT NULL,
    price_li      INTEGER NOT NULL CHECK (price_li >= 0),
    UNIQUE (price_list_id, color)
);

-- 批次锁价快照：发新批时按当时生效价目表复制一份，调价不影响已锁批次
CREATE TABLE IF NOT EXISTS batch_prices (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id INTEGER NOT NULL REFERENCES batches(id),
    color    TEXT NOT NULL,
    price_li INTEGER NOT NULL CHECK (price_li >= 0),
    UNIQUE (batch_id, color)
);

-- 同一绣框最多一批在绣、最多一批待核（数据库层兜底）
CREATE UNIQUE INDEX IF NOT EXISTS uq_batches_active_per_frame
    ON batches(frame_id) WHERE status = 'active';
CREATE UNIQUE INDEX IF NOT EXISTS uq_batches_voided_per_frame
    ON batches(frame_id) WHERE status = 'voided';

-- 全局同时只有一张生效价目表（数据库层兜底）
CREATE UNIQUE INDEX IF NOT EXISTS uq_price_list_single_active
    ON price_lists((1)) WHERE status = 'active';
"""

# 旧卷迁移：早期 batches 表没有 price_list_id 列，平滑补列
MIGRATIONS = (
    "ALTER TABLE batches ADD COLUMN price_list_id INTEGER REFERENCES price_lists(id)",
)


def connect(db_path: str) -> sqlite3.Connection:
    if db_path != ":memory:":
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(db_path: str) -> None:
    with connect(db_path) as conn:
        conn.executescript(SCHEMA)
        existing_cols = {r["name"] for r in conn.execute("PRAGMA table_info(batches)")}
        if "price_list_id" not in existing_cols:
            conn.execute(MIGRATIONS[0])
        conn.execute("PRAGMA journal_mode = WAL")


@contextmanager
def transaction(db_path: str):
    """BEGIN IMMEDIATE 事务：写操作串行化，异常自动回滚。"""
    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
