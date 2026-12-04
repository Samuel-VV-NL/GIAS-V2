# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""
Accounts store (#90, epic #28): which account owns which workspace.

Research data stays in the workspace folders under cache/; this file only maps
a signed-in user to the workspaces they own. Data model A (decided 2026-12-03):
one personal workspace per user, the first one linked. Per-account usage is the
join of this mapping with the metrics store's session_id column.

Path: $GIAS_ACCOUNTS_DB, else <project root>/accounts/gias_accounts.sqlite.
Outside cache/, because cache cleanup deletes whole folders there; a separate
file from the metrics store because losing it loses users' work, so it needs
its own backup.

Unlike metrics writes, errors here raise: an owner check that failed quietly
would open a workspace to anyone.
"""

import os
from pathlib import Path

from core.monitoring.context import utc_now
from core.monitoring.store import connect
from core.utils.config_loader import get_project_root

# One entry per schema version, as in the metrics store: append, never edit.
MIGRATIONS: list[tuple[str, ...]] = [
    (  # 1 (#90)
        """
        CREATE TABLE users (
            user_id    TEXT PRIMARY KEY,  -- as the sign-in proxy names the user
            created_at TEXT NOT NULL      -- UTC, ISO 8601
        )
        """,
        """
        CREATE TABLE workspaces (
            workspace_id TEXT PRIMARY KEY,  -- gias_cid, the cache folder name
            user_id      TEXT NOT NULL REFERENCES users (user_id),
            linked_at    TEXT NOT NULL,
            last_opened  TEXT NOT NULL     -- for a retention rule (#28 D4)
        )
        """,
        "CREATE INDEX workspaces_user ON workspaces (user_id, linked_at)",
    ),
]


def db_path() -> Path:
    return Path(os.environ.get("GIAS_ACCOUNTS_DB") or get_project_root() / "accounts" / "gias_accounts.sqlite")


def owner_of(workspace_id: str) -> str | None:
    """The user who owns this workspace, or None for a guest workspace."""
    row = _read_one("SELECT user_id FROM workspaces WHERE workspace_id = ?", (workspace_id,))
    return row[0] if row else None


def workspace_of(user_id: str) -> str | None:
    """The user's personal workspace (the first one linked), or None."""
    return _personal(_read_one, user_id)


def owned_workspaces() -> set[str]:
    con = connect(db_path(), MIGRATIONS)
    try:
        return {row[0] for row in con.execute("SELECT workspace_id FROM workspaces")}
    finally:
        con.close()


def claim(user_id: str, workspace_id: str) -> str | None:
    """Make `workspace_id` the user's personal workspace if they have none.

    Returns the user's personal workspace afterwards: their existing one if they
    already had one, `workspace_id` if it was free, None if another account owns
    it. One transaction with the write lock taken first, so two tabs or two app
    copies signing in at once cannot give a user two workspaces or two users one.
    """
    con = connect(db_path(), MIGRATIONS)
    con.isolation_level = None  # manual transaction below
    try:
        con.execute("BEGIN IMMEDIATE")
        try:
            existing = _personal(lambda sql, params: con.execute(sql, params).fetchone(), user_id)
            if existing:
                result = existing
            else:
                owner = con.execute("SELECT user_id FROM workspaces WHERE workspace_id = ?",
                                    (workspace_id,)).fetchone()
                if owner:
                    result = None
                else:
                    now = utc_now()
                    con.execute("INSERT OR IGNORE INTO users (user_id, created_at) VALUES (?, ?)", (user_id, now))
                    con.execute("INSERT INTO workspaces (workspace_id, user_id, linked_at, last_opened) "
                                "VALUES (?, ?, ?, ?)", (workspace_id, user_id, now, now))
                    result = workspace_id
            con.execute("COMMIT")
        except BaseException:
            con.execute("ROLLBACK")
            raise
        return result
    finally:
        con.close()


def touch(workspace_id: str) -> None:
    """Record that the owner opened this workspace now."""
    con = connect(db_path(), MIGRATIONS)
    try:
        with con:
            con.execute("UPDATE workspaces SET last_opened = ? WHERE workspace_id = ?", (utc_now(), workspace_id))
    finally:
        con.close()


def _personal(read_one, user_id: str) -> str | None:
    row = read_one("SELECT workspace_id FROM workspaces WHERE user_id = ? ORDER BY linked_at, workspace_id LIMIT 1",
                   (user_id,))
    return row[0] if row else None


def _read_one(sql: str, params: tuple) -> tuple | None:
    con = connect(db_path(), MIGRATIONS)
    try:
        return con.execute(sql, params).fetchone()
    finally:
        con.close()
