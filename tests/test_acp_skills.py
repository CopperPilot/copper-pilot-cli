"""Skills for ACP clients: listed without instructions, used for one turn."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from acp.helpers import text_block
from test_acp_providers import LocalAgent, connect, local  # noqa: F401 - a fixture
from test_acp_sessions import Hosted, chat, code_of, hosted, say, until  # noqa: F401 - a fixture

from copper_pilot_cli import acp_skills
from copper_pilot_cli.copper_features import LocalSkill, scan_local_skills
from copper_pilot_cli.copper_protocol import CopperMode

STEPS = "STEP ONE OF THE INSTRUCTIONS"


class Service:
    """Stands in for the hosted skill list, which merges the project's skills."""

    calls = 0
    down = False

    @classmethod
    async def resolve(cls, _credential: Any, local: list[LocalSkill]) -> dict[str, Any]:  # noqa: F811
        cls.calls += 1
        if cls.down:
            raise TimeoutError
        rows = [
            {"id": "review", "label": "Review", "slash": "/review", "description": "Check\n it."},
            {"id": "usage", "label": "Usage", "slash": "/usage", "description": "Taken."},
            {"id": "../evil", "label": "No", "slash": "/evil", "description": ""},
        ]
        rows += [{**skill.manifest_entry(), "is_local": True} for skill in local]
        return {
            "skills": rows,
            "effective_manifest_id": f"manifest-{cls.calls}",
            "diagnostics": [{"skillId": "x", "message": "duplicate local skill id: x"}],
        }


@pytest.fixture(autouse=True)
def service(monkeypatch: pytest.MonkeyPatch) -> type[Service]:
    Service.calls, Service.down = 0, False
    monkeypatch.setattr(acp_skills, "resolve_skill_manifest", Service.resolve)
    return Service


def project_skill(root: Path, name: str = "bring-up") -> Path:
    file = root / ".copperpilot/skills" / name / "SKILL.md"
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(
        "---\nrequired_inputs: A board\nartifact_outputs: Notes\n---\n"
        f"# Skill: Bring Up\n\n## Objective\nPower it on safely.\n\n## Steps\n{STEPS}\n"
    )
    return file


async def listed(agent: Any, session_id: str, **params: Any) -> dict[str, Any]:
    return await agent.ext_method(
        acp_skills.SKILLS_LIST_METHOD, {"sessionId": session_id, **params}
    )


def commands(agent: Any) -> list[list[Any]]:
    return [
        item.available_commands
        for item in agent.conn.updates
        if item.session_update == "available_commands_update"
    ]


async def test_the_list_has_names_but_never_instructions(
    tmp_path: Path, service: type[Service]
) -> None:
    project_skill(tmp_path)
    agent = await connect("skills")
    session = (await agent.new_session(cwd=str(tmp_path))).session_id
    found = await listed(agent, session)
    assert found["skills"] == [
        {
            "id": "review",
            "slash": "/review",
            "title": "Review",
            "description": "Check it.",
            "source": "builtin",
        },
        {
            "id": "usage",
            "slash": None,  # the CLI has a /usage command of its own
            "title": "Usage",
            "description": "Taken.",
            "source": "builtin",
        },
        {
            "id": "bring-up",
            "slash": "/bring-up",
            "title": "Bring Up",
            "description": "Power it on safely.",
            "source": "workspace",
        },
    ]
    assert found["complete"] is True and len(found["diagnostics"]) == 1
    assert STEPS not in json.dumps(found)

    await listed(agent, session)
    assert service.calls == 1, "the list is kept"
    await listed(agent, session, refresh=True)
    project_skill(tmp_path, "second")
    await listed(agent, session)
    assert service.calls == 3, "asked for again on request, and when the project's skills change"


async def test_only_the_projects_skills_are_listed_while_offline(
    tmp_path: Path, service: type[Service]
) -> None:
    project_skill(tmp_path)
    service.down = True
    agent = await connect("skills")
    session = (await agent.new_session(cwd=str(tmp_path))).session_id
    found = await listed(agent, session)
    assert [item["id"] for item in found["skills"]] == ["bring-up"]
    assert found["complete"] is False and found["diagnostics"]
    service.down = False
    assert (await listed(agent, session))["complete"] is True, "a failed answer is not kept"


async def test_commands_list_skills_only_for_clients_that_asked(tmp_path: Path) -> None:
    agent = await connect("skills")
    session = await chat(agent, tmp_path, "hello")
    sent = {item.name: item for item in commands(agent)[0]}
    assert sent["review"].field_meta == {"copperpilot": {"skill": "review"}}
    assert sent["usage"].field_meta is None, "the CLI's own command wins"
    project_skill(tmp_path)
    await say(agent, session, "again")
    await say(agent, session, "and again")
    assert len(commands(agent)) == 2, "sent again only when it changed"
    assert "bring-up" in {item.name for item in commands(agent)[1]}

    plain = await connect("sessions")
    await chat(plain, tmp_path, "/review the board")
    assert "review" not in {item.name for item in commands(plain)[0]}
    assert Hosted.requests[-1].workflow is None
    assert Hosted.requests[-1].query == "/review the board"


@pytest.mark.parametrize(
    ("text", "skill", "query"),
    [
        ("/review the power tree", None, "the power tree"),
        ("/Review", None, "Apply the Review skill."),
        ("look at U1", "review", "look at U1"),
        ("", "review", "Apply the Review skill."),
        ("/usage", "usage", "/usage"),
    ],
)
async def test_a_skill_is_used_for_one_turn(
    tmp_path: Path, text: str, skill: str | None, query: str
) -> None:
    agent = await connect("skills")
    session = (await agent.new_session(cwd=str(tmp_path))).session_id
    meta = {"copperpilot": {"skill": skill}} if skill else {}
    await agent.prompt(session, [text_block(text)], **meta)
    request = Hosted.requests[-1]
    assert (request.query, request.workflow) == (query, skill or "review")
    assert request.skill_manifest_id is None, "the service knows its own skills"
    await say(agent, session, "thanks")
    assert Hosted.requests[-1].workflow is None


async def test_later_blocks_stay_when_the_slash_command_goes(tmp_path: Path) -> None:
    agent = await connect("skills")
    session = (await agent.new_session(cwd=str(tmp_path))).session_id
    await agent.prompt(session, [text_block("/review"), text_block("<context>/review</context>")])
    assert Hosted.requests[-1].query == "Apply the Review skill.\n\n<context>/review</context>"


async def test_a_project_skill_names_a_list_the_service_still_knows(
    tmp_path: Path, service: type[Service]
) -> None:
    project_skill(tmp_path)
    agent = await connect("skills")
    session = await chat(agent, tmp_path, "/bring-up now")
    assert Hosted.requests[-1].workflow == "bring-up"
    assert Hosted.requests[-1].skill_manifest_id == f"manifest-{service.calls}"
    service.down = True
    asked = len(Hosted.requests)
    assert (await code_of(say(agent, session, "/bring-up now")))[1] == "skill_unavailable"
    assert len(Hosted.requests) == asked


async def test_a_prompt_holds_the_chat_while_its_skill_is_looked_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    looking, go_on = asyncio.Event(), asyncio.Event()

    async def slow(*args: Any, **kwargs: Any) -> dict[str, Any]:
        looking.set()
        await go_on.wait()
        return await Service.resolve(*args, **kwargs)

    agent = await connect("skills", "sessions")
    session = (await agent.new_session(cwd=str(tmp_path))).session_id
    monkeypatch.setattr(acp_skills, "resolve_skill_manifest", slow)
    first = asyncio.create_task(say(agent, session, "/review the board"))
    await looking.wait()
    assert (await code_of(say(agent, session, "hi")))[1] == "session_busy"
    assert (await code_of(agent.delete_session(session)))[1] == "session_busy"
    await agent.cancel(session)
    go_on.set()
    assert (await first).stop_reason == "cancelled"
    assert Hosted.requests == [], "a prompt that was cancelled in time never starts"
    await say(agent, session, "/review the board")
    assert len(Hosted.requests) == 1


async def test_what_is_refused(tmp_path: Path) -> None:
    agent = await connect("skills")
    session = (await agent.new_session(cwd=str(tmp_path))).session_id
    for wrong in ("nope", "", 3, ["review"]):
        call = agent.prompt(session, [text_block("hi")], copperpilot={"skill": wrong})
        assert (await code_of(call))[1] == "unknown_skill"
    await agent.set_session_mode(mode_id="plan", session_id=session)
    assert (await code_of(say(agent, session, "/review")))[1] == "skill_in_plan_mode"
    assert Hosted.requests == []
    await say(agent, session, "/not-a-skill is just text")
    assert Hosted.requests[-1].query == "/not-a-skill is just text"


async def test_resuming_an_interrupted_turn_keeps_its_skill(tmp_path: Path) -> None:
    agent = await connect("skills")
    session = await chat(agent, tmp_path, "first")
    Hosted.hold = asyncio.Event()
    turn = asyncio.create_task(say(agent, session, "/review the board"))
    await until(lambda: len(Hosted.requests) == 2)
    await agent.cancel(session)
    await turn
    Hosted.hold = None
    await say(agent, session, "/resume")
    assert Hosted.requests[-1].resume and Hosted.requests[-1].workflow == "review"


@pytest.mark.parametrize("text", ["/resume", "continue", "/review continue"])
async def test_a_prompt_with_a_skill_never_resumes(tmp_path: Path, text: str) -> None:
    agent = await connect("skills")
    session = await chat(agent, tmp_path, "first")
    Hosted.hold = asyncio.Event()
    turn = asyncio.create_task(say(agent, session, "the old request"))
    await until(lambda: len(Hosted.requests) == 2)
    await agent.cancel(session)
    await turn
    Hosted.hold = None
    typed = text.startswith("/review")
    own_meta = {} if typed else {"copperpilot": {"skill": "review"}}
    await agent.prompt(session, [text_block(text)], **own_meta)
    request = Hosted.requests[-1]
    assert (request.query, request.workflow) == (text.removeprefix("/review "), "review")
    assert not request.resume


async def test_a_local_agent_is_told_where_the_instructions_are(tmp_path: Path) -> None:
    project_skill(tmp_path)
    agent = await connect("skills", "providers")
    session = (await agent.new_session(cwd=str(tmp_path))).session_id
    await agent.set_config_option("provider", session, "claude")
    await agent.set_session_mode(mode_id=CopperMode.PLAN.value, session_id=session)
    await say(agent, session, "/review the board")
    await say(agent, session, "/bring-up")
    await say(agent, session, "thanks")
    first, second, third = LocalAgent.made[-1].prompts
    assert 'load_server_skill with skill_id "review"' in first and first.endswith("the board")
    assert ".copperpilot/skills/bring-up/SKILL.md" in second
    assert third == "thanks"
    agent.conn.updates.clear()
    await agent.load_session(cwd=str(tmp_path), session_id=session)
    assert "load_server_skill" not in repr(agent.conn.updates), "the note is not saved"


async def test_an_invalid_login_is_said(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def refuse(*_args: Any) -> Any:
        request = httpx.Request("POST", "https://example.test")
        raise httpx.HTTPStatusError(
            "401", request=request, response=httpx.Response(401, request=request)
        )

    monkeypatch.setattr(acp_skills, "resolve_skill_manifest", refuse)
    agent = await connect("skills")
    session = (await agent.new_session(cwd=str(tmp_path))).session_id
    found = await listed(agent, session)
    assert found["complete"] is False and "login" in found["diagnostics"][0]


def test_skill_files_outside_the_project_or_unreadable_are_skipped(tmp_path: Path) -> None:
    root = tmp_path / "in"
    good = project_skill(root)
    outside = project_skill(tmp_path / "out")
    (good.parent / "SKILL.md").unlink()
    try:
        good.symlink_to(outside)
    except OSError:
        pytest.skip("no symbolic links here")
    project_skill(root, "binary").write_bytes(b"---\n\xff\xfe")
    skills, problems = scan_local_skills(root, for_client=True)
    assert skills == [] and len(problems) == 2
    # The terminal still uses a skill that is shared through a link.
    [shared], [unreadable] = scan_local_skills(root)
    assert shared.id == good.parent.name and "Unreadable" in unreadable
