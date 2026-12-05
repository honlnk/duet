"""对局库（SQLite，T-3：标准库驱动、WAL、进程内单写者锁、新文件名 games.db）。

存：对局（含引擎快照）、事件流、待确认记录、指挥家工作对话。
带序号的事件流是唯一事实来源（计划第十章）；引擎快照用于恢复。
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from ..config import get_config

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_conn: sqlite3.Connection | None = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS games (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    game_id TEXT NOT NULL,
    preset TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    pause_reason TEXT,
    stage_id TEXT,
    actor TEXT,
    winner TEXT,
    ended_reason TEXT,
    rules_json TEXT NOT NULL,
    snapshot_json TEXT NOT NULL,
    current INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    game_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    type TEXT NOT NULL,
    source TEXT NOT NULL,
    visibility TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    ts INTEGER NOT NULL,
    PRIMARY KEY (game_id, seq)
);
CREATE TABLE IF NOT EXISTS pendings (
    id TEXT PRIMARY KEY,
    game_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS conductor_chats (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    game_id TEXT,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    ts INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS directives (
    id TEXT PRIMARY KEY,
    game_id TEXT NOT NULL,
    text TEXT NOT NULL,
    target TEXT NOT NULL,
    expiry_kind TEXT NOT NULL,
    expiry_value TEXT NOT NULL DEFAULT '',
    remaining INTEGER NOT NULL DEFAULT 0,
    created_seq INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS role_memories (
    game_id TEXT NOT NULL,
    role_id TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    summarized_count INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (game_id, role_id)
);
CREATE INDEX IF NOT EXISTS idx_events_game ON events (game_id, seq);
CREATE INDEX IF NOT EXISTS idx_pendings_game ON pendings (game_id, status);
CREATE INDEX IF NOT EXISTS idx_directives_game ON directives (game_id, status);
"""


def _db_path() -> Path:
    return get_config().data_root / "games.db"


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(_db_path(), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(SCHEMA)
    return conn


def _get_conn() -> sqlite3.Connection:
    global _conn
    with _lock:
        if _conn is None:
            _conn = _connect()
        return _conn


def reset_for_test() -> None:
    """测试隔离：丢弃连接（配合临时 DATA_DIR）。"""
    global _conn
    with _lock:
        if _conn is not None:
            _conn.close()
            _conn = None


def _now() -> int:
    return int(time.time() * 1000)


# ----------------------------- 对局 -----------------------------


def save_game(
    *,
    game_id: str,
    name: str,
    rules_package_id: str,
    preset: str,
    status: str,
    pause_reason: str | None,
    stage_id: str | None,
    actor: str | None,
    winner: str | None,
    ended_reason: str | None,
    rules_json: str,
    snapshot_json: str,
) -> None:
    now = _now()
    conn = _get_conn()
    with _lock:
        conn.execute(
            """
            INSERT INTO games (id, name, game_id, preset, status, pause_reason, stage_id,
                               actor, winner, ended_reason, rules_json, snapshot_json,
                               current, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                    COALESCE((SELECT current FROM games WHERE id = ?), 0),
                    ?, ?)
            ON CONFLICT (id) DO UPDATE SET
                name=excluded.name, status=excluded.status,
                pause_reason=excluded.pause_reason, stage_id=excluded.stage_id,
                actor=excluded.actor, winner=excluded.winner,
                ended_reason=excluded.ended_reason,
                rules_json=excluded.rules_json, snapshot_json=excluded.snapshot_json,
                updated_at=excluded.updated_at
            """,
            (
                game_id,
                name,
                rules_package_id,
                preset,
                status,
                pause_reason,
                stage_id,
                actor,
                winner,
                ended_reason,
                rules_json,
                snapshot_json,
                game_id,
                now,
                now,
            ),
        )
        conn.commit()


def save_events(game_id: str, events: list[dict[str, Any]]) -> None:
    if not events:
        return
    conn = _get_conn()
    rows = [
        (
            game_id,
            int(e["seq"]),
            e["type"],
            e["source"],
            e["visibility"],
            json.dumps(e["payload"], ensure_ascii=False),
            int(e["ts"]),
        )
        for e in events
    ]
    with _lock:
        conn.executemany(
            "INSERT OR REPLACE INTO events"
            " (game_id, seq, type, source, visibility, payload_json, ts)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        conn.commit()


def load_game(game_id: str) -> dict[str, Any] | None:
    conn = _get_conn()
    row = conn.execute("SELECT * FROM games WHERE id = ?", (game_id,)).fetchone()
    return dict(row) if row else None


def load_events(game_id: str, *, from_seq: int = 0) -> list[dict[str, Any]]:
    conn = _get_conn()
    rows = conn.execute(
        "SELECT * FROM events WHERE game_id = ? AND seq > ? ORDER BY seq",
        (game_id, from_seq),
    ).fetchall()
    out = []
    for r in rows:
        out.append(
            {
                "seq": r["seq"],
                "type": r["type"],
                "source": r["source"],
                "visibility": r["visibility"],
                "payload": json.loads(r["payload_json"]),
                "ts": r["ts"],
            }
        )
    return out


def list_games() -> list[dict[str, Any]]:
    """对局列表（对外只显示游戏名称，计划 12）。"""
    conn = _get_conn()
    rows = conn.execute(
        "SELECT id, name, game_id, status, winner, created_at, updated_at, current"
        " FROM games ORDER BY created_at DESC"
    ).fetchall()
    return [dict(r) for r in rows]


def delete_game(game_id: str) -> tuple[bool, str | None]:
    """删除对局：仅已结束（计划 6.3 工具表 / 11.1）。"""
    game = load_game(game_id)
    if game is None:
        return False, "对局不存在"
    if game["status"] != "ended":
        return False, "只能删除已结束的对局"
    conn = _get_conn()
    with _lock:
        conn.execute("DELETE FROM games WHERE id = ?", (game_id,))
        conn.execute("DELETE FROM events WHERE game_id = ?", (game_id,))
        conn.execute("DELETE FROM pendings WHERE game_id = ?", (game_id,))
        conn.execute("DELETE FROM directives WHERE game_id = ?", (game_id,))
        conn.execute("DELETE FROM role_memories WHERE game_id = ?", (game_id,))
        conn.commit()
    return True, None


def set_current(game_id: str) -> None:
    """设置当前对局指针（5.9：同一时刻只运行一场）。"""
    conn = _get_conn()
    with _lock:
        conn.execute("UPDATE games SET current = 0")
        conn.execute("UPDATE games SET current = 1 WHERE id = ?", (game_id,))
        conn.commit()


def get_current_game_id() -> str | None:
    conn = _get_conn()
    row = conn.execute("SELECT id FROM games WHERE current = 1 ORDER BY updated_at DESC").fetchone()
    return row["id"] if row else None


def recover_running_to_paused() -> list[str]:
    """启动恢复：running 对局 → paused（reason=server_restart）（计划 5.8）。

    行状态与内嵌快照必须同时改：重连恢复走 snapshot_json，
    只改行会让重启后的对局以 running 诈尸（无人推进流水线，直接卡死）。
    """
    conn = _get_conn()
    rows = conn.execute("SELECT id, snapshot_json FROM games WHERE status = 'running'").fetchall()
    ids = [r["id"] for r in rows]
    if ids:
        with _lock:
            for r in rows:
                try:
                    snap = json.loads(r["snapshot_json"])
                except (TypeError, json.JSONDecodeError):
                    snap = {}
                snap["status"] = "paused"
                snap["pause_reason"] = "server_restart"
                conn.execute(
                    "UPDATE games SET status = 'paused', pause_reason = 'server_restart',"
                    " snapshot_json = ?, updated_at = ? WHERE id = ?",
                    (json.dumps(snap, ensure_ascii=False), _now(), r["id"]),
                )
            conn.commit()
    return ids


# ----------------------------- 待确认 -----------------------------


def save_pending(pending_id: str, game_id: str, kind: str, payload: dict[str, Any]) -> None:
    conn = _get_conn()
    with _lock:
        conn.execute(
            "INSERT OR REPLACE INTO pendings (id, game_id, kind, payload_json, status, created_at)"
            " VALUES (?, ?, ?, ?, 'open', ?)",
            (pending_id, game_id, kind, json.dumps(payload, ensure_ascii=False), _now()),
        )
        conn.commit()


def resolve_pending(pending_id: str, status: str, note: str | None = None) -> dict[str, Any] | None:
    """把待确认标记为 resolved/updated；返回原记录。"""
    conn = _get_conn()
    row = conn.execute("SELECT * FROM pendings WHERE id = ?", (pending_id,)).fetchone()
    if row is None:
        return None
    payload = json.loads(row["payload_json"])
    with _lock:
        conn.execute(
            "UPDATE pendings SET status = ?, payload_json = ? WHERE id = ?",
            (
                status,
                json.dumps({**payload, "note": note} if note else payload, ensure_ascii=False),
                pending_id,
            ),
        )
        conn.commit()
    return {
        "id": row["id"],
        "game_id": row["game_id"],
        "kind": row["kind"],
        "payload": payload,
        "status": status,
    }


def load_pending(pending_id: str) -> dict[str, Any] | None:
    """读取待确认记录（不论状态），供执行前判断种类（F-14 忙碌拒绝）。"""
    conn = _get_conn()
    row = conn.execute("SELECT * FROM pendings WHERE id = ?", (pending_id,)).fetchone()
    if row is None:
        return None
    return {
        "id": row["id"],
        "game_id": row["game_id"],
        "kind": row["kind"],
        "payload": json.loads(row["payload_json"]),
        "status": row["status"],
    }


def list_open_pendings(game_id: str | None = None) -> list[dict[str, Any]]:
    conn = _get_conn()
    if game_id:
        rows = conn.execute(
            "SELECT * FROM pendings WHERE status = 'open' AND game_id = ? ORDER BY created_at",
            (game_id,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM pendings WHERE status = 'open' ORDER BY created_at"
        ).fetchall()
    return [
        {
            "id": r["id"],
            "gameId": r["game_id"],
            "kind": r["kind"],
            "payload": json.loads(r["payload_json"]),
        }
        for r in rows
    ]


# ----------------------------- 指挥家工作对话 -----------------------------


def append_conductor_chat(role: str, content: str, game_id: str | None = None) -> None:
    conn = _get_conn()
    with _lock:
        conn.execute(
            "INSERT INTO conductor_chats (game_id, role, content, ts) VALUES (?, ?, ?, ?)",
            (game_id, role, content, _now()),
        )
        conn.commit()


def load_conductor_chats(game_id: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
    conn = _get_conn()
    if game_id:
        rows = conn.execute(
            "SELECT role, content, ts FROM conductor_chats"
            " WHERE (game_id = ? OR game_id IS NULL) AND role != 'summary'"
            " ORDER BY id DESC LIMIT ?",
            (game_id, limit),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT role, content, ts FROM conductor_chats"
            " WHERE role != 'summary' ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [{"role": r["role"], "content": r["content"], "ts": r["ts"]} for r in reversed(rows)]


def save_conductor_summary(content: str) -> None:
    """保存指挥家工作对话的压缩摘要（F-21）：带特殊标记的记录，每次压缩后覆盖。"""
    conn = _get_conn()
    with _lock:
        conn.execute("DELETE FROM conductor_chats WHERE role = 'summary' AND game_id IS NULL")
        conn.execute(
            "INSERT INTO conductor_chats (game_id, role, content, ts)"
            " VALUES (NULL, 'summary', ?, ?)",
            (content, _now()),
        )
        conn.commit()


def load_conductor_summary() -> str:
    conn = _get_conn()
    row = conn.execute(
        "SELECT content FROM conductor_chats WHERE role = 'summary' AND game_id IS NULL"
        " ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return row["content"] if row else ""


# ----------------------------- 角色记忆摘要（阶段 11） -----------------------------


def save_role_memory(game_id: str, role_id: str, *, summary: str, summarized_count: int) -> None:
    """保存单个角色的压缩摘要（消息本身由事件流重建，摘要必须落库）。"""
    conn = _get_conn()
    with _lock:
        conn.execute(
            "INSERT INTO role_memories (game_id, role_id, summary, summarized_count, updated_at)"
            " VALUES (?, ?, ?, ?, ?)"
            " ON CONFLICT (game_id, role_id) DO UPDATE SET"
            " summary=excluded.summary, summarized_count=excluded.summarized_count,"
            " updated_at=excluded.updated_at",
            (game_id, role_id, summary, summarized_count, _now()),
        )
        conn.commit()


def load_role_memories(game_id: str) -> dict[str, dict[str, Any]]:
    conn = _get_conn()
    rows = conn.execute(
        "SELECT role_id, summary, summarized_count FROM role_memories WHERE game_id = ?",
        (game_id,),
    ).fetchall()
    return {
        r["role_id"]: {"summary": r["summary"], "summarizedCount": r["summarized_count"]}
        for r in rows
    }


# ----------------------------- 编排指示（阶段 10） -----------------------------


def save_directive(
    *,
    game_id: str,
    text: str,
    target: str,
    expiry_kind: str,
    expiry_value: str = "",
    remaining: int = 0,
    created_seq: int = 0,
) -> dict[str, Any]:
    """新增一条编排指示（status=active），返回记录。"""
    directive_id = f"dir-{uuid.uuid4().hex[:10]}"
    conn = _get_conn()
    with _lock:
        conn.execute(
            "INSERT INTO directives (id, game_id, text, target, expiry_kind, expiry_value,"
            " remaining, created_seq, status, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', ?)",
            (
                directive_id,
                game_id,
                text,
                target,
                expiry_kind,
                expiry_value,
                remaining,
                created_seq,
                _now(),
            ),
        )
        conn.commit()
    return {
        "id": directive_id,
        "gameId": game_id,
        "text": text,
        "target": target,
        "expiryKind": expiry_kind,
        "expiryValue": expiry_value,
        "remaining": remaining,
        "status": "active",
    }


def list_directives(game_id: str, status: str | None = "active") -> list[dict[str, Any]]:
    conn = _get_conn()
    if status is None:
        rows = conn.execute(
            "SELECT * FROM directives WHERE game_id = ? ORDER BY created_at", (game_id,)
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM directives WHERE game_id = ? AND status = ? ORDER BY created_at",
            (game_id, status),
        ).fetchall()
    return [
        {
            "id": r["id"],
            "gameId": r["game_id"],
            "text": r["text"],
            "target": r["target"],
            "expiryKind": r["expiry_kind"],
            "expiryValue": r["expiry_value"],
            "remaining": r["remaining"],
            "createdSeq": r["created_seq"],
            "status": r["status"],
            "createdAt": r["created_at"],
        }
        for r in rows
    ]


def update_directive(
    directive_id: str, *, remaining: int | None = None, status: str | None = None
) -> None:
    conn = _get_conn()
    sets: list[str] = []
    args: list[Any] = []
    if remaining is not None:
        sets.append("remaining = ?")
        args.append(remaining)
    if status is not None:
        sets.append("status = ?")
        args.append(status)
    if not sets:
        return
    args.append(directive_id)
    with _lock:
        conn.execute(f"UPDATE directives SET {', '.join(sets)} WHERE id = ?", args)
        conn.commit()


def revoke_directive(directive_id: str) -> dict[str, Any] | None:
    """手动撤销：返回原记录（不存在或已非 active 则 None）。"""
    conn = _get_conn()
    row = conn.execute(
        "SELECT * FROM directives WHERE id = ? AND status = 'active'", (directive_id,)
    ).fetchone()
    if row is None:
        return None
    update_directive(directive_id, status="revoked")
    return {
        "id": row["id"],
        "gameId": row["game_id"],
        "text": row["text"],
        "target": row["target"],
        "expiryKind": row["expiry_kind"],
        "remaining": row["remaining"],
    }
