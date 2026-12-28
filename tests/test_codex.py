"""Codex backend: discover, export, and import without touching ~/.codex."""

import base64
import json
import sqlite3
from pathlib import Path

from commuter.backends.codex import CodexBackend


SESSION_ID = "01a2b681-bc58-7fa1-95b4-549ff845a591"
PROJECT = "/home/ljubomir/Dropbox/ai/peripheral"


def _rollout(cwd: str) -> bytes:
    records = [
        {
            "timestamp": "2026-01-01T00:00:00.000Z",
            "ordinal": 0,
            "type": "session_meta",
            "payload": {"id": SESSION_ID, "session_id": SESSION_ID, "cwd": cwd},
        },
        {
            "timestamp": "2026-01-01T00:00:01.000Z",
            "ordinal": 1,
            "type": "response_item",
            "payload": {"type": "message", "role": "user", "content": "hello"},
        },
        {
            "timestamp": "2026-01-01T00:00:02.000Z",
            "ordinal": 2,
            "type": "response_item",
            "payload": {"type": "message", "role": "assistant", "content": "hi"},
        },
    ]
    return "".join(json.dumps(record) + "\n" for record in records).encode()


def _write_home(root: Path, cwd: str, raw: bytes) -> Path:
    rel = Path("sessions/2026/01/01") / f"rollout-2026-01-01T00-00-00-{SESSION_ID}.jsonl"
    rollout = root / rel
    rollout.parent.mkdir(parents=True)
    rollout.write_bytes(raw)

    state = sqlite3.connect(root / "state_5.sqlite")
    state.execute(
        """
        CREATE TABLE threads (
            id TEXT PRIMARY KEY,
            rollout_path TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            source TEXT NOT NULL,
            model_provider TEXT NOT NULL,
            cwd TEXT NOT NULL,
            title TEXT NOT NULL,
            sandbox_policy TEXT NOT NULL,
            approval_mode TEXT NOT NULL,
            history_mode TEXT NOT NULL DEFAULT 'legacy',
            first_user_message TEXT NOT NULL DEFAULT '',
            name TEXT,
            cli_version TEXT NOT NULL DEFAULT '',
            archived INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    state.execute(
        """
        INSERT INTO threads (
            id, rollout_path, created_at, updated_at, source, model_provider,
            cwd, title, sandbox_policy, approval_mode, history_mode,
            first_user_message, name, cli_version
        ) VALUES (?, ?, 1, 2, 'cli', 'openai', ?, 'title', '{}', 'on-request',
                  'paginated', 'hello', 'M0', '0.180.0')
        """,
        (SESSION_ID, str(rollout), cwd),
    )
    state.commit()
    state.close()

    history = sqlite3.connect(root / "thread_history_1.sqlite")
    history.execute(
        """
        CREATE TABLE thread_turns (
            thread_id TEXT NOT NULL,
            turn_id TEXT NOT NULL,
            rollout_ordinal INTEGER NOT NULL,
            status TEXT NOT NULL,
            rollout_byte_offset INTEGER,
            PRIMARY KEY (thread_id, turn_id)
        )
        """
    )
    history.execute(
        """
        CREATE TABLE thread_items (
            thread_id TEXT NOT NULL,
            turn_id TEXT NOT NULL,
            item_id TEXT NOT NULL,
            rollout_ordinal INTEGER NOT NULL,
            created_at_ms INTEGER NOT NULL,
            item_json TEXT NOT NULL,
            PRIMARY KEY (thread_id, turn_id, item_id)
        )
        """
    )
    history.execute(
        """
        CREATE TABLE thread_history_projection_state (
            thread_id TEXT PRIMARY KEY,
            next_rollout_byte_offset INTEGER NOT NULL,
            next_rollout_ordinal INTEGER NOT NULL
        )
        """
    )
    history.execute(
        "INSERT INTO thread_turns VALUES (?, 'turn-1', 1, 'completed', 0)",
        (SESSION_ID,),
    )
    history.execute(
        "INSERT INTO thread_items VALUES (?, 'turn-1', 'item-1', 1, 10, '{}')",
        (SESSION_ID,),
    )
    history.execute(
        "INSERT INTO thread_history_projection_state VALUES (?, ?, 3)",
        (SESSION_ID, len(raw)),
    )
    history.commit()
    history.close()
    return rollout


def _bundle_from(root: Path) -> dict:
    backend = CodexBackend(root)
    data = backend.export_session(SESSION_ID)
    return {
        "version": "1.0",
        "tool": "commuter",
        "backend": "codex",
        "session": {
            "id": data["session_id"],
            "project_dir": data["project_dir"],
            "conversation": data["conversation"],
            "config": data["config"],
        },
    }


def test_discover_selects_cwd(tmp_path):
    _write_home(tmp_path, PROJECT, _rollout(PROJECT))
    backend = CodexBackend(tmp_path)
    found = backend.session_for_cwd(PROJECT)
    assert found is not None
    assert found.session_id == SESSION_ID
    assert found.message_count == 1
    assert backend.session_for_cwd("/somewhere/else") is None


def test_roundtrip_keeps_rollout_bytes_and_history(tmp_path):
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    raw = _rollout(PROJECT)
    _write_home(src, PROJECT, raw)
    _write_home(dst, PROJECT, raw)
    # Destination already has the same thread; import must replace it in place.
    bundle = _bundle_from(src)

    written = CodexBackend(dst).import_session(bundle, PROJECT)
    assert written == SESSION_ID

    copied = (dst / "sessions/2026/01/01" / f"rollout-2026-01-01T00-00-00-{SESSION_ID}.jsonl").read_bytes()
    assert copied == raw

    state = sqlite3.connect(dst / "state_5.sqlite")
    mode, cwd, path = state.execute(
        "SELECT history_mode, cwd, rollout_path FROM threads WHERE id = ?",
        (SESSION_ID,),
    ).fetchone()
    state.close()
    assert mode == "paginated"
    assert cwd == PROJECT
    assert path.endswith(f"{SESSION_ID}.jsonl")

    history = sqlite3.connect(dst / "thread_history_1.sqlite")
    items = history.execute(
        "SELECT COUNT(*) FROM thread_items WHERE thread_id = ?",
        (SESSION_ID,),
    ).fetchone()[0]
    history.close()
    assert items == 1
    assert (dst / "session_index.jsonl").read_text().count(SESSION_ID) == 1


def test_translated_path_drops_stale_history_offsets(tmp_path):
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    raw = _rollout(PROJECT)
    _write_home(src, PROJECT, raw)
    _write_home(dst, "/tmp/other", b"")
    bundle = _bundle_from(src)
    other = "/tmp/other-project"

    CodexBackend(dst).import_session(bundle, other)

    copied = (dst / "sessions/2026/01/01" / f"rollout-2026-01-01T00-00-00-{SESSION_ID}.jsonl").read_bytes()
    assert copied != raw
    assert other.encode() in copied
    assert PROJECT.encode() not in copied

    state = sqlite3.connect(dst / "state_5.sqlite")
    mode, cwd = state.execute(
        "SELECT history_mode, cwd FROM threads WHERE id = ?",
        (SESSION_ID,),
    ).fetchone()
    state.close()
    assert mode == "legacy"
    assert cwd == other

    history = sqlite3.connect(dst / "thread_history_1.sqlite")
    items = history.execute(
        "SELECT COUNT(*) FROM thread_items WHERE thread_id = ?",
        (SESSION_ID,),
    ).fetchone()[0]
    history.close()
    assert items == 0


def test_export_payload_is_the_original_file(tmp_path):
    raw = _rollout(PROJECT)
    _write_home(tmp_path, PROJECT, raw)
    data = CodexBackend(tmp_path).export_session(SESSION_ID)
    assert base64.b64decode(data["config"]["codex"]["rollout_b64"]) == raw
    assert data["message_count"] == 2
