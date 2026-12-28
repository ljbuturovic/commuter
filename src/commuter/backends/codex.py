"""Codex CLI backend.

Resume reads ~/.codex/state_*.sqlite (the threads table) and, for paginated
threads, ~/.codex/thread_history_*.sqlite. Those rows point at byte offsets in
the rollout file, so an unchanged path is copied byte-for-byte. A translated
path rewrites the rollout and imports the thread as legacy history, which Codex
reads from the file instead of the stale offsets.
"""

from __future__ import annotations

import base64
import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from . import Backend, SessionInfo

BACKEND_NAME = "codex"


def default_codex_dir() -> Path:
    env = os.environ.get("CODEX_HOME")
    if env:
        return Path(env)
    return Path.home() / ".codex"


class CodexBackend(Backend):
    name = BACKEND_NAME

    def __init__(self, codex_dir: Path | None = None):
        self.codex_dir = Path(codex_dir) if codex_dir is not None else default_codex_dir()

    def discover(self) -> list[SessionInfo]:
        state = _versioned_db(self.codex_dir, "state")
        if state is None:
            return []
        turns = _turn_counts(_versioned_db(self.codex_dir, "thread_history"))
        sessions: list[SessionInfo] = []
        try:
            con = _connect(state)
            rows = con.execute(
                "SELECT * FROM threads WHERE archived = 0 ORDER BY updated_at DESC"
            ).fetchall()
            con.close()
        except sqlite3.Error:
            return []

        for row in rows:
            data = dict(row)
            session_id = data.get("id") or ""
            if not session_id:
                continue
            rollout = data.get("rollout_path") or ""
            sessions.append(
                SessionInfo(
                    session_id=session_id,
                    project_dir=data.get("cwd") or "",
                    last_activity=_updated_at(data),
                    message_count=turns.get(session_id, 0),
                    first_prompt=(data.get("first_user_message") or "")[:120],
                    summary=data.get("name") or "",
                    jsonl_path=Path(rollout) if rollout else None,
                )
            )
        return sessions

    def session_for_cwd(self, cwd: str) -> SessionInfo | None:
        """Most recent thread whose cwd is this directory. discover() is newest first."""
        target = os.path.normpath(cwd)
        for info in self.discover():
            if info.project_dir and os.path.normpath(info.project_dir) == target:
                return info
        return None

    def find_session(self, session_id: str) -> SessionInfo | None:
        for info in self.discover():
            if info.session_id == session_id or info.session_id.startswith(session_id):
                return info
        return None

    def latest_session(self) -> SessionInfo | None:
        sessions = self.discover()
        return sessions[0] if sessions else None

    def export_session(self, session_id: str) -> dict:
        info = self.find_session(session_id)
        if not info:
            raise ValueError(f"Session not found: {session_id}")
        if not info.jsonl_path or not info.jsonl_path.is_file():
            raise ValueError(f"Rollout file missing for session {session_id}")

        raw = info.jsonl_path.read_bytes()
        conversation = _parse_jsonl(raw)
        thread = _thread_row(self.codex_dir, info.session_id)
        if thread is None:
            raise ValueError(f"Session not found in Codex state: {session_id}")
        relpath = _rollout_relpath(info.jsonl_path, self.codex_dir)
        history = _history_rows(self.codex_dir, info.session_id)

        return {
            "session_id": info.session_id,
            "project_dir": info.project_dir,
            "conversation": conversation,
            "config": {
                "codex": {
                    "rollout_relpath": relpath,
                    "rollout_b64": base64.b64encode(raw).decode("ascii"),
                    "thread": thread,
                    "history": history,
                }
            },
            "backend_version": thread.get("cli_version") or None,
            "message_count": _message_count(conversation),
        }

    def import_session(self, bundle: dict, project_dir: str, *, dry_run: bool = False) -> str:
        session = bundle["session"]
        session_id = session["id"]
        if dry_run:
            return session_id

        payload = (session.get("config") or {}).get("codex")
        if not payload:
            raise ValueError("Bundle has no Codex session payload")
        state = _versioned_db(self.codex_dir, "state")
        if state is None:
            raise ValueError(
                f"No Codex state database in {self.codex_dir}. Run codex once on this machine."
            )

        raw = base64.b64decode(payload["rollout_b64"])
        src_cwd = (payload.get("thread") or {}).get("cwd") or session.get("project_dir") or ""
        keep_history = True
        if src_cwd and os.path.normpath(src_cwd) != os.path.normpath(project_dir):
            text = raw.decode("utf-8", "surrogateescape")
            if src_cwd in text:
                raw = text.replace(src_cwd, project_dir).encode("utf-8", "surrogateescape")
                keep_history = False

        dest = self.codex_dir / payload["rollout_relpath"]
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(raw)
        dest.chmod(0o600)

        thread = dict(payload.get("thread") or {})
        thread["id"] = session_id
        thread["cwd"] = project_dir
        thread["rollout_path"] = str(dest)
        if not keep_history:
            thread["history_mode"] = "legacy"
        _upsert(state, "threads", thread)
        _replace_history(
            _versioned_db(self.codex_dir, "thread_history"),
            session_id,
            payload.get("history") or {},
            keep=keep_history,
        )
        _append_session_index(self.codex_dir, session_id, thread)
        return session_id

    def launch(self, session_id: str, project_dir: str) -> None:
        os.execvp("codex", ["codex", "resume", session_id])


def _connect(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    return con


def _versioned_db(directory: Path, prefix: str) -> Path | None:
    best: Path | None = None
    best_n = -1
    if not directory.is_dir():
        return None
    for path in directory.glob(f"{prefix}_*.sqlite"):
        suffix = path.stem[len(prefix) + 1 :]
        if suffix.isdigit() and int(suffix) > best_n:
            best_n = int(suffix)
            best = path
    return best


def _updated_at(row: dict) -> datetime | None:
    ms = row.get("updated_at_ms")
    if isinstance(ms, int) and ms > 0:
        return datetime.fromtimestamp(ms / 1000, timezone.utc)
    seconds = row.get("updated_at")
    if isinstance(seconds, int) and seconds > 0:
        return datetime.fromtimestamp(seconds, timezone.utc)
    return None


def _turn_counts(history_db: Path | None) -> dict[str, int]:
    if history_db is None:
        return {}
    try:
        con = _connect(history_db)
        rows = con.execute(
            "SELECT thread_id, COUNT(*) FROM thread_turns GROUP BY thread_id"
        ).fetchall()
        con.close()
    except sqlite3.Error:
        return {}
    return {row[0]: row[1] for row in rows}


def _thread_row(codex_dir: Path, session_id: str) -> dict | None:
    state = _versioned_db(codex_dir, "state")
    if state is None:
        return None
    con = _connect(state)
    try:
        row = con.execute("SELECT * FROM threads WHERE id = ?", (session_id,)).fetchone()
    except sqlite3.Error:
        row = None
    con.close()
    if row is None:
        return None
    return {key: _json_safe(row[key]) for key in row.keys()}


def _history_rows(codex_dir: Path, session_id: str) -> dict:
    history_db = _versioned_db(codex_dir, "thread_history")
    empty = {"turns": [], "items": [], "projection": None}
    if history_db is None:
        return empty
    try:
        con = _connect(history_db)
        turns = con.execute(
            "SELECT * FROM thread_turns WHERE thread_id = ?", (session_id,)
        ).fetchall()
        items = con.execute(
            "SELECT * FROM thread_items WHERE thread_id = ?", (session_id,)
        ).fetchall()
        projection = con.execute(
            "SELECT * FROM thread_history_projection_state WHERE thread_id = ?",
            (session_id,),
        ).fetchone()
        con.close()
    except sqlite3.Error:
        return empty
    return {
        "turns": [_row_dict(row) for row in turns],
        "items": [_row_dict(row) for row in items],
        "projection": _row_dict(projection) if projection is not None else None,
    }


def _replace_history(history_db: Path | None, session_id: str, history: dict, *, keep: bool) -> None:
    if history_db is None:
        return
    con = _connect(history_db)
    try:
        for table in ("thread_items", "thread_turns", "thread_history_projection_state"):
            if _table_exists(con, table):
                con.execute(f"DELETE FROM {table} WHERE thread_id = ?", (session_id,))
        if keep:
            for row in history.get("turns") or []:
                _insert(con, "thread_turns", row)
            for row in history.get("items") or []:
                _insert(con, "thread_items", row)
            projection = history.get("projection")
            if projection:
                _insert(con, "thread_history_projection_state", projection)
        con.commit()
    finally:
        con.close()


def _upsert(db: Path, table: str, row: dict) -> None:
    con = _connect(db)
    try:
        _insert(con, table, row, replace=True)
        con.commit()
    finally:
        con.close()


def _insert(con: sqlite3.Connection, table: str, row: dict, *, replace: bool = False) -> None:
    if not _table_exists(con, table):
        return
    columns = [info[1] for info in con.execute(f"PRAGMA table_info({table})")]
    data = {key: row[key] for key in columns if key in row}
    if not data:
        return
    verb = "INSERT OR REPLACE" if replace else "INSERT"
    cols = ", ".join(f'"{key}"' for key in data)
    placeholders = ", ".join("?" for _ in data)
    try:
        con.execute(
            f"{verb} INTO {table} ({cols}) VALUES ({placeholders})",
            [_sqlite_value(value) for value in data.values()],
        )
    except sqlite3.Error as exc:
        raise ValueError(f"Could not write Codex {table}: {exc}") from exc


def _table_exists(con: sqlite3.Connection, table: str) -> bool:
    row = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    ).fetchone()
    return row is not None


def _append_session_index(codex_dir: Path, session_id: str, thread: dict) -> None:
    name = thread.get("name") or thread.get("title") or "imported session"
    entry = {
        "id": session_id,
        "thread_name": name,
        "updated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }
    codex_dir.mkdir(parents=True, exist_ok=True)
    index = codex_dir / "session_index.jsonl"
    with index.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


def _rollout_relpath(path: Path, codex_dir: Path) -> str:
    try:
        return str(path.resolve().relative_to(codex_dir.resolve()))
    except ValueError:
        return str(Path("sessions") / path.name)


def _parse_jsonl(raw: bytes) -> list[dict]:
    records = []
    for line in raw.decode("utf-8", "surrogateescape").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return records


def _message_count(records: list[dict]) -> int:
    count = 0
    for record in records:
        if record.get("type") != "response_item":
            continue
        payload = record.get("payload") or {}
        if payload.get("type") == "message" and payload.get("role") in ("user", "assistant"):
            count += 1
    return count


def _row_dict(row: sqlite3.Row) -> dict:
    return {key: _json_safe(row[key]) for key in row.keys()}


def _json_safe(value):
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (str, int, float)) or value is None:
        return value
    if isinstance(value, bytes):
        return None
    return str(value)


def _sqlite_value(value):
    if isinstance(value, bool):
        return int(value)
    return value
