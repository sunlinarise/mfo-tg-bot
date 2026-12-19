"""SQLite-хранилище пользователей и очереди дожима (botost.ru).

На botost.ru платформа задаёт `DATA_DIR=/app/data` — это постоянный том,
который переживает пересборки и обновления из Git. Локально (если `DATA_DIR`
не задан) база кладётся в `data/bot.db` рядом с проектом.
"""

from __future__ import annotations

import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path


def _data_dir() -> Path:
    # На botost.ru база должна лежать в /app/data (постоянный том).
    # Если DATA_DIR платформа не задала, но контейнер /app есть — всё равно
    # пишем в /app/data; локально на Windows/macOS — в папку data/ проекта.
    env = os.getenv("DATA_DIR")
    if env:
        return Path(env)
    if Path("/app").is_dir():
        return Path("/app/data")
    return Path(__file__).parent / "data"


DB_PATH = Path(os.getenv("DATABASE_PATH") or (_data_dir() / "bot.db"))


def _connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with closing(_connect()) as conn, conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id           INTEGER PRIMARY KEY,
                username          TEXT,
                first_seen        INTEGER NOT NULL,
                last_seen         INTEGER NOT NULL,
                start_count       INTEGER NOT NULL DEFAULT 0,
                last_start_at     INTEGER,
                followup_step     INTEGER NOT NULL DEFAULT 0,
                next_followup_at  INTEGER,
                blocked           INTEGER NOT NULL DEFAULT 0,
                last_broadcast_at INTEGER
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_users_next_followup "
            "ON users(next_followup_at)"
        )


def record_activity(
    user_id: int,
    username: str | None,
    next_followup_at: int | None,
    now: int | None = None,
) -> None:
    """Запоминает пользователя и планирует серию дожима с шага 1.

    Повторный /start в течение 5 минут не сдвигает таймер (защита от
    случайного двойного нажатия), но если дожим уже начался — сбрасывает
    серию на первый шаг: человек вернулся, интерес есть.
    """
    now = int(time.time()) if now is None else now
    with closing(_connect()) as conn, conn:
        row = conn.execute(
            "SELECT last_start_at, followup_step FROM users WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        if row is None:
            conn.execute(
                """
                INSERT INTO users (
                    user_id, username, first_seen, last_seen, start_count,
                    last_start_at, followup_step, next_followup_at, blocked
                ) VALUES (?, ?, ?, ?, 1, ?, 0, ?, 0)
                """,
                (user_id, username, now, now, now, next_followup_at),
            )
            return

        last_start = row["last_start_at"] or 0
        reset = (now - last_start) >= 300 or row["followup_step"] > 0
        if reset:
            conn.execute(
                """
                UPDATE users
                   SET username = ?, last_seen = ?, start_count = start_count + 1,
                       last_start_at = ?, followup_step = 0,
                       next_followup_at = ?, blocked = 0
                 WHERE user_id = ?
                """,
                (username, now, now, next_followup_at, user_id),
            )
        else:
            conn.execute(
                "UPDATE users SET username = ?, last_seen = ?, blocked = 0 "
                "WHERE user_id = ?",
                (username, now, user_id),
            )


def get_due_followups(now: int) -> list[sqlite3.Row]:
    with closing(_connect()) as conn:
        return conn.execute(
            """
            SELECT user_id, followup_step, last_start_at, last_broadcast_at
              FROM users
             WHERE blocked = 0
               AND next_followup_at IS NOT NULL
               AND next_followup_at <= ?
             ORDER BY next_followup_at
            """,
            (now,),
        ).fetchall()


def set_followup(user_id: int, step: int, next_at: int | None) -> None:
    with closing(_connect()) as conn, conn:
        conn.execute(
            "UPDATE users SET followup_step = ?, next_followup_at = ? "
            "WHERE user_id = ?",
            (step, next_at, user_id),
        )


def postpone_followup(user_id: int, next_at: int) -> None:
    with closing(_connect()) as conn, conn:
        conn.execute(
            "UPDATE users SET next_followup_at = ? WHERE user_id = ?",
            (next_at, user_id),
        )


def mark_blocked(user_id: int) -> None:
    with closing(_connect()) as conn, conn:
        conn.execute(
            "UPDATE users SET blocked = 1, next_followup_at = NULL "
            "WHERE user_id = ?",
            (user_id,),
        )


def get_active_user_ids() -> list[int]:
    with closing(_connect()) as conn:
        rows = conn.execute(
            "SELECT user_id FROM users WHERE blocked = 0 ORDER BY first_seen"
        ).fetchall()
    return [row["user_id"] for row in rows]


def mark_broadcast(now: int | None = None) -> None:
    now = int(time.time()) if now is None else now
    with closing(_connect()) as conn, conn:
        conn.execute("UPDATE users SET last_broadcast_at = ?", (now,))


def get_stats() -> dict[str, int]:
    with closing(_connect()) as conn:
        total = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        active = conn.execute(
            "SELECT COUNT(*) FROM users WHERE blocked = 0"
        ).fetchone()[0]
        blocked = total - active
        steps = conn.execute(
            "SELECT followup_step, COUNT(*) FROM users WHERE blocked = 0 "
            "GROUP BY followup_step"
        ).fetchall()
    by_step = {int(row[0]): int(row[1]) for row in steps}
    return {
        "total": total,
        "active": active,
        "blocked": blocked,
        "step0": by_step.get(0, 0),
        "step1": by_step.get(1, 0),
        "step2": by_step.get(2, 0),
        "step3": by_step.get(3, 0),
    }
