"""The skills an ACP client can offer: CopperPilot's own and the project's.

A skill is a set of instructions for one kind of work (review, BOM, power budget).
Clients get its name and description only; the instructions stay with the service, or
in the project's ``.copperpilot/skills/<id>/SKILL.md``. See "Skills" in docs/acp.md.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from copper_pilot_cli.copper_auth import DeviceCredential
from copper_pilot_cli.copper_features import (
    MAX_DESCRIPTION,
    SKILL_ID,
    LocalSkill,
    resolve_skill_manifest,
    scan_local_skills,
)

logger = logging.getLogger(__name__)

SKILLS_FEATURE = "skills"
SKILLS_LIST_METHOD = "copperpilot/skills/list"
BUILTIN = "builtin"
WORKSPACE = "workspace"
# The service keeps a merged list for an hour; ask again well before that.
FRESH_SECONDS = 600
TIMEOUT_SECONDS = 10


@dataclass(frozen=True, slots=True)
class Skill:
    id: str
    title: str
    description: str
    source: str
    # Where a project skill's instructions are, relative to the workspace.
    path: str | None = None

    def describe(self, taken: frozenset[str]) -> dict[str, Any]:
        """What a client sees. ``taken`` are the CLI's own commands, which win."""
        return {
            "id": self.id,
            "slash": None if self.id in taken else f"/{self.id}",
            "title": self.title,
            "description": self.description,
            "source": self.source,
        }

    @property
    def request(self) -> str:
        """What a turn asks for when the user typed nothing else."""
        return f"Apply the {self.title} skill."

    @property
    def note(self) -> str:
        """How the user's own agent (Claude, Codex) finds the instructions."""
        if self.path is not None:
            return (
                f"[Use the project's {self.title} skill for this request: read {self.path} "
                "first and follow it.]"
            )
        return (
            f"[Use CopperPilot's {self.title} skill for this request: call load_server_skill "
            f'with skill_id "{self.id}" first and follow it.]'
        )


@dataclass(frozen=True, slots=True)
class SkillList:
    skills: tuple[Skill, ...] = ()
    # False when the service could not be reached: only the project's skills are listed.
    complete: bool = False
    diagnostics: tuple[str, ...] = ()
    # Names the merged list in a request; needed for the project's skills.
    manifest_id: str | None = None

    def find(self, name: str) -> Skill | None:
        return next((skill for skill in self.skills if skill.id == name), None)


@dataclass(slots=True)
class SkillCatalog:
    """One chat's skills, asked for again when the project's change or the list is old."""

    workspace: Path
    _key: str | None = None
    _at: float = 0.0
    _list: SkillList = field(default_factory=SkillList)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def load(self, credential: DeviceCredential, *, refresh: bool = False) -> SkillList:
        async with self._lock:
            local, problems = await asyncio.to_thread(_project_skills, self.workspace)
            entries = json.dumps([skill.manifest_entry() for skill in local], sort_keys=True)
            key = hashlib.sha256(
                f"{credential.base_url}\n{credential.api_key}\n{entries}".encode()
            ).hexdigest()
            fresh = time.monotonic() - self._at < FRESH_SECONDS
            if key == self._key and fresh and self._list.complete and not refresh:
                return self._list
            try:
                answer = await asyncio.wait_for(
                    resolve_skill_manifest(credential, local), TIMEOUT_SECONDS
                )
                merged = _merged(answer, local, problems)
            except (httpx.HTTPError, TimeoutError, ValueError) as exc:
                logger.info("Could not list CopperPilot's skills (%s)", type(exc).__name__)
                merged = SkillList(
                    skills=tuple(_project_skill(skill) for skill in local),
                    diagnostics=(*problems, _unlisted(exc)),
                )
            self._key, self._at, self._list = key, time.monotonic(), merged
            return merged


def _unlisted(exc: Exception) -> str:
    if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in {401, 403}:
        return "CopperPilot's own skills could not be listed: the login is no longer valid."
    return "CopperPilot's own skills could not be listed."


def _project_skills(workspace: Path) -> tuple[list[LocalSkill], list[str]]:
    try:
        return scan_local_skills(workspace, for_client=True)
    except OSError as exc:
        return [], [f"The project's skills could not be read: {exc.strerror or exc}"]


def _project_skill(skill: LocalSkill) -> Skill:
    return Skill(skill.id, skill.label, skill.description, WORKSPACE, skill.path)


def _merged(answer: Any, local: list[LocalSkill], problems: list[str]) -> SkillList:
    """The service's answer without any instructions. It decides which project skills count."""
    rows = answer.get("skills") if isinstance(answer, dict) else None
    if not isinstance(rows, list):
        raise ValueError("The skill list has no skills.")
    project = {skill.id: skill for skill in local}
    skills: list[Skill] = []
    for row in rows:
        if not isinstance(row, dict) or not SKILL_ID.fullmatch(str(row.get("id") or "")):
            continue
        name = str(row["id"])
        if not row.get("is_local"):
            title = str(row.get("label") or name)
            about = " ".join(str(row.get("description") or "").split())[:MAX_DESCRIPTION]
            skills.append(Skill(name, title, about, BUILTIN))
        elif name in project:
            skills.append(_project_skill(project[name]))
    for row in answer.get("diagnostics") or []:
        if isinstance(row, dict) and row.get("message"):
            problems.append(str(row["message"])[:MAX_DESCRIPTION])
    manifest_id = answer.get("effective_manifest_id")
    return SkillList(
        tuple(skills), True, tuple(problems), str(manifest_id) if manifest_id else None
    )


__all__ = [
    "BUILTIN",
    "SKILLS_FEATURE",
    "SKILLS_LIST_METHOD",
    "WORKSPACE",
    "Skill",
    "SkillCatalog",
    "SkillList",
]
