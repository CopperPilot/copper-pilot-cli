"""Saved chats as an ACP client sees them: listing, ownership, project files.

``copper_acp`` owns the protocol; this module reads ``sessions.db`` and the turn
journals for it. docs/acp.md is the contract.
"""

from __future__ import annotations

import base64
import binascii
import json
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from copper_pilot_cli.copper_account import ACCOUNT_KEY
from copper_pilot_cli.copper_workspace import PCB_SUFFIXES, PROJECT_SUFFIXES, SCHEMATIC_SUFFIXES
from copper_pilot_cli.sessions import COPPER_AGENT_NAME, _connect, _table_exists, get_db_path
from copper_pilot_cli.turn_journal import JournalStore, TurnJournal

PAGE_SIZE = 50
TITLE_CHARS = 100
# Flat checkpoint metadata keys: LangGraph copies them into every checkpoint.
_FILE_KEYS = {
    "project": ("copper_project", PROJECT_SUFFIXES),
    "schematic": ("copper_schematic", SCHEMATIC_SUFFIXES),
    "pcb": ("copper_pcb", PCB_SUFFIXES),
}

# Checkpoint metadata: who runs the chat.
PROVIDER_KEY = "copper_chat_provider"

VERIFIED = "verified"
UNKNOWN = "unknown"
OTHER = "other"


class InvalidProjectPath(ValueError):
    """A project file the client named cannot be used."""


class InvalidCursor(ValueError):
    """A ``session/list`` cursor this CLI did not make."""


@dataclass(frozen=True, slots=True)
class SavedChat:
    """One chat in ``sessions.db``, described by its newest checkpoint."""

    thread_id: str
    created_at: str | None
    updated_at: str | None
    metadata: dict[str, Any]

    @property
    def cwd(self) -> str | None:
        value = self.metadata.get("cwd")
        return value if isinstance(value, str) else None


def saved_cwd(cwd: str) -> str:
    """``cwd`` as chats store it. A folder that is gone still has chats, so it need not exist."""
    return str(Path(cwd).expanduser().resolve())


# ---------------------------------------------------------------- project files


def parse_project_files(workspace: Path, value: Any) -> dict[str, str]:
    """Check ``_meta.copperpilot.project``; paths come back relative to the workspace."""
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise InvalidProjectPath("project must be an object")
    files: dict[str, str] = {}
    for name, raw in value.items():
        if raw is None:
            continue
        if name not in _FILE_KEYS:
            raise InvalidProjectPath(f"unknown project file {name!r}")
        if not isinstance(raw, str) or not raw.strip():
            raise InvalidProjectPath(f"{name} must be a path")
        suffixes = _FILE_KEYS[name][1]
        try:
            path = (workspace / raw).resolve()
            usable = path.is_file()
        except (OSError, RuntimeError, ValueError):
            usable = False
        if not usable or not path.is_relative_to(workspace):
            raise InvalidProjectPath(f"{name} {raw!r} is not a file inside the session's cwd")
        if path.suffix.lower() not in suffixes:
            raise InvalidProjectPath(f"{name} {raw!r} must end in {' or '.join(sorted(suffixes))}")
        files[name] = path.relative_to(workspace).as_posix()
    return files


def saved_project_files(workspace: Path, metadata: Mapping[str, Any]) -> dict[str, str]:
    """The files a chat was saved with, without those that are gone."""
    files: dict[str, str] = {}
    for name, (key, _suffixes) in _FILE_KEYS.items():
        try:
            files.update(parse_project_files(workspace, {name: metadata.get(key)}))
        except InvalidProjectPath:
            continue
    return files


def project_metadata(files: Mapping[str, str]) -> dict[str, str]:
    return {_FILE_KEYS[name][0]: path for name, path in files.items()}


# ------------------------------------------------------------------- ownership


def ownership(metadata: Mapping[str, Any], account: str | None) -> str:
    """Whether the chat's last turn ran under ``account``."""
    owner = metadata.get(ACCOUNT_KEY)
    if not isinstance(owner, str) or not owner:
        return UNKNOWN
    return VERIFIED if owner == account else OTHER


# ------------------------------------------------------------------- listing


def _checkpoint_time(checkpoint_id: str | None) -> str | None:
    """When a checkpoint was written: its id is a UUIDv6."""
    try:
        value = uuid.UUID(str(checkpoint_id))
    except ValueError:
        return None
    if value.version != 6:
        return None
    fields = value.int
    ticks = ((fields >> 80) << 12) | ((fields >> 64) & 0xFFF)
    moment = datetime(1582, 10, 15, tzinfo=UTC) + timedelta(microseconds=ticks // 10)
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def encode_cursor(checkpoint_id: str) -> str:
    return base64.urlsafe_b64encode(f"1:{checkpoint_id}".encode()).decode()


def decode_cursor(cursor: str) -> str:
    try:
        version, _, checkpoint_id = (
            base64.urlsafe_b64decode(cursor.encode()).decode().partition(":")
        )
        if version != "1":
            raise ValueError(version)
        return str(uuid.UUID(checkpoint_id))
    except (ValueError, binascii.Error) as exc:
        raise InvalidCursor("This cursor is not valid; list again from the start.") from exc


async def _saved_chats(
    *,
    thread_id: str | None = None,
    cwd: str | None = None,
    before: str | None = None,
    limit: int = PAGE_SIZE,
) -> list[tuple[str, SavedChat]]:
    """Chats by newest checkpoint (ids sort by time), with that checkpoint's metadata."""
    if not get_db_path().exists():
        return []
    # The folder is the newest checkpoint's: a chat that moved is listed where it is now.
    inner, outer = ["json_extract(metadata, '$.agent_name') = ?"], ["1"]
    values: list[Any] = [COPPER_AGENT_NAME]
    for clauses, clause, value in (
        (inner, "thread_id = ?", thread_id),
        (outer, "page.last < ?", before),
        (outer, "json_extract(newest.metadata, '$.cwd') = ?", cwd),
    ):
        if value is not None:
            clauses.append(clause)
            values.append(value)
    query = (
        "SELECT page.thread_id, page.first, page.last, newest.metadata FROM ("  # noqa: S608  # fixed fragments, values use ? placeholders
        "SELECT thread_id, MIN(checkpoint_id) AS first, MAX(checkpoint_id) AS last "
        f"FROM checkpoints WHERE {' AND '.join(inner)} GROUP BY thread_id) AS page "
        "JOIN checkpoints AS newest "
        "ON newest.thread_id = page.thread_id AND newest.checkpoint_id = page.last "
        f"WHERE {' AND '.join(outer)} GROUP BY page.thread_id ORDER BY page.last DESC LIMIT ?"
    )
    async with _connect() as conn:
        if not await _table_exists(conn, "checkpoints"):
            return []
        async with conn.execute(query, (*values, limit)) as cursor:
            rows = list(await cursor.fetchall())
    chats: dict[str, tuple[str, SavedChat]] = {}
    for found, first, last, raw in rows:
        try:
            metadata = json.loads(raw or "{}")
        except ValueError:
            metadata = {}
        chat = SavedChat(
            thread_id=found,
            created_at=_checkpoint_time(first),
            updated_at=_checkpoint_time(last),
            metadata=metadata if isinstance(metadata, dict) else {},
        )
        chats.setdefault(found, (last, chat))
    return list(chats.values())


async def saved_chat(thread_id: str) -> SavedChat | None:
    found = await _saved_chats(thread_id=thread_id, limit=1)
    return found[0][1] if found else None


async def chat_page(
    *, account: str | None, cwd: str | None, cursor: str | None
) -> tuple[list[SavedChat], str | None]:
    """One page of chats, newest first, without those of another account."""
    before = decode_cursor(cursor) if cursor else None
    page: list[SavedChat] = []
    while True:
        rows = await _saved_chats(cwd=cwd, before=before, limit=PAGE_SIZE + 1)
        more = len(rows) > PAGE_SIZE
        for last, chat in rows[:PAGE_SIZE]:
            if len(page) == PAGE_SIZE:
                return page, encode_cursor(str(before))
            before = last
            if ownership(chat.metadata, account) != OTHER:
                page.append(chat)
        if not more:
            return page, None
        if len(page) == PAGE_SIZE:
            return page, encode_cursor(str(before))


def chat_title(prompt: str | None) -> str | None:
    line = next((item.strip() for item in (prompt or "").splitlines() if item.strip()), "")
    return (line if len(line) <= TITLE_CHARS else line[: TITLE_CHARS - 1].rstrip() + "…") or None


# ------------------------------------------------------------ unfinished turns


def unfinished_view(journal: TurnJournal | None) -> dict[str, Any] | None:
    """A turn that stopped early, and how to continue it."""
    if journal is None:
        return None
    error = journal.last_error if isinstance(journal.last_error, dict) else {}
    started = datetime.fromtimestamp(journal.started_at, UTC)
    return {
        "resumable": True,
        "resumeWith": "/resume",
        "reason": journal.reason,
        "errorType": error.get("type"),
        "rootTurnId": journal.root_turn_id,
        "startedAt": started.isoformat(timespec="seconds").replace("+00:00", "Z"),
    }


def journaled_turn(thread_id: str) -> dict[str, Any] | None:
    """Same, from the journal file alone (cheap enough for a list)."""
    return unfinished_view(JournalStore().load(thread_id))


__all__ = [
    "ACCOUNT_KEY",
    "OTHER",
    "PAGE_SIZE",
    "UNKNOWN",
    "VERIFIED",
    "InvalidCursor",
    "InvalidProjectPath",
    "SavedChat",
    "chat_page",
    "chat_title",
    "journaled_turn",
    "ownership",
    "parse_project_files",
    "project_metadata",
    "saved_chat",
    "saved_cwd",
    "saved_project_files",
    "unfinished_view",
]
