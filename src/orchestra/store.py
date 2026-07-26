"""Cross-thread run registry.

A projection, not a source of truth: the LangGraph checkpointer is authoritative for
execution state, and wins any disagreement. This table exists only to answer the
cross-thread questions the checkpointer cannot ("every work item in run X and its status").

Every write is an upsert. LangGraph re-runs a node from the top when resuming from
`interrupt()`, so these functions are called repeatedly with the same primary key during
normal operation. See spec sections 7 and 8.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

DEFAULT_DB = Path.home() / ".orchestra" / "registry.db"

_JSON_RUN_FIELDS = ("gates", "agent_specs", "pipeline")
_JSON_ITEM_FIELDS = ("artifacts", "last_verdict", "pipeline")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id      TEXT PRIMARY KEY,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    goal        TEXT,
    target_repo TEXT,
    base_ref    TEXT,
    status      TEXT,
    gates       TEXT,
    agent_specs TEXT,
    pipeline    TEXT,
    max_parallel INTEGER DEFAULT 2
);
CREATE TABLE IF NOT EXISTS work_items (
    item_id       TEXT NOT NULL,
    run_id        TEXT NOT NULL,
    thread_id     TEXT,
    title         TEXT,
    description   TEXT,
    status        TEXT,
    phase         TEXT,
    stage         TEXT,
    pipeline      TEXT,
    iteration     INTEGER DEFAULT 0,
    worktree_path TEXT,
    branch        TEXT,
    artifacts     TEXT,
    last_verdict  TEXT,
    last_checkpoint_id TEXT,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    PRIMARY KEY (run_id, item_id)
);
CREATE INDEX IF NOT EXISTS idx_items_run ON work_items(run_id);
"""

# Columns added after the first release. `CREATE TABLE IF NOT EXISTS` is a no-op against a
# database that already has the table, so a new column reaches an existing registry only
# through an ALTER — without this, `upsert_run(pipeline=…)` fails with "no such column"
# on every registry created before pipelines existed.
_ADDED_COLUMNS: dict[str, dict[str, str]] = {
    "runs": {"pipeline": "TEXT"},
    "work_items": {"stage": "TEXT", "pipeline": "TEXT"},
}


def _now() -> str:
    return datetime.now(UTC).isoformat()


class Store:
    def __init__(self, db_path: Path | str = DEFAULT_DB):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(_SCHEMA)
            for table, columns in _ADDED_COLUMNS.items():
                have = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
                for column, sql_type in columns.items():
                    if column not in have:
                        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {sql_type}")

    @staticmethod
    def _encode(fields: dict[str, Any], json_fields: tuple[str, ...]) -> dict[str, Any]:
        return {
            k: (json.dumps(v) if k in json_fields and v is not None else v)
            for k, v in fields.items()
        }

    @staticmethod
    def _decode(row: sqlite3.Row, json_fields: tuple[str, ...]) -> dict[str, Any]:
        out = dict(row)
        for key in json_fields:
            if out.get(key) is not None:
                out[key] = json.loads(out[key])
        return out

    def _upsert(self, table: str, keys: list[str], fields: dict[str, Any]) -> None:
        # None means "caller did not supply this column", not "set it to NULL": nodes update
        # a couple of columns at a time and everything else on the row must survive.
        fields = {k: v for k, v in fields.items() if v is not None}
        now = _now()
        fields.setdefault("created_at", now)
        fields["updated_at"] = now
        cols = list(fields)
        placeholders = ", ".join("?" for _ in cols)
        updates = ", ".join(f"{c}=excluded.{c}" for c in cols if c not in {*keys, "created_at"})
        sql = (
            f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({placeholders}) "
            f"ON CONFLICT({', '.join(keys)}) DO UPDATE SET {updates}"
        )
        with self._connect() as conn:
            conn.execute(sql, [fields[c] for c in cols])

    def upsert_run(self, **fields: Any) -> None:
        self._upsert("runs", ["run_id"], self._encode(fields, _JSON_RUN_FIELDS))

    def upsert_item(self, **fields: Any) -> None:
        self._upsert("work_items", ["run_id", "item_id"], self._encode(fields, _JSON_ITEM_FIELDS))

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        return self._decode(row, _JSON_RUN_FIELDS) if row else None

    def list_runs(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM runs ORDER BY created_at DESC").fetchall()
        return [self._decode(r, _JSON_RUN_FIELDS) for r in rows]

    def delete_run(self, run_id: str) -> int:
        """Drop a run and every work item under it, returning how many item rows went.

        The only destructive operation in an otherwise upsert-only module, and it exists
        because the registry is a projection: `orchestra rm` deletes the worktrees, the
        artifacts and the checkpointer threads, and a projection row outliving all three
        would show a run that no longer exists anywhere.

        Both statements share one transaction, so a run row can never survive its items
        or the reverse. Items first: an orphan row keyed on a missing run is invisible to
        `list_runs`, so it would never be cleaned up on a retry.
        """
        with self._connect() as conn:
            items = conn.execute("DELETE FROM work_items WHERE run_id=?", (run_id,)).rowcount
            conn.execute("DELETE FROM runs WHERE run_id=?", (run_id,))
        return items

    def list_items(self, run_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM work_items WHERE run_id=? ORDER BY created_at, item_id", (run_id,)
            ).fetchall()
        return [self._decode(r, _JSON_ITEM_FIELDS) for r in rows]
