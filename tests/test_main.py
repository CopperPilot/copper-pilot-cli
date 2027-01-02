from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage

from copper_pilot_cli.copper_auth import AuthenticationError
from copper_pilot_cli.copper_main import (
    ACP_INSTALL_HINT,
    _headless,
    cli_main,
    command_parser,
    load_acp_runner,
    normalize_argv,
    parser,
)
from copper_pilot_cli.copper_protocol import CopperEffort
from copper_pilot_cli.copper_tools import ApprovalMode


def test_chat_cli_defaults_to_current_directory_and_fresh_thread() -> None:
    args = parser().parse_args([])
    assert args.workspace == "."
    assert args.resume is None
    assert args.mode == "agent"
    assert args.effort is None
    assert args.yolo is False
    assert args.auto_approve is False


def test_headless_flags_are_retained() -> None:
    args = parser().parse_args(
        [
            "board",
            "-n",
            "-m",
            "Review",
            "--json",
            "--no-stream",
            "--effort",
            "intelligence",
        ]
    )
    assert args.workspace == "board"
    assert args.non_interactive
    assert args.message == "Review"
    assert args.json
    assert args.no_stream
    assert args.effort == "intelligence"


@pytest.mark.usefixtures("model_selector_enabled")
def test_model_flag_selects_intelligence() -> None:
    from copper_pilot_cli.copper_main import resolve_effort_and_model

    args = parser().parse_args([])
    assert args.model is None
    assert resolve_effort_and_model(args) == (None, None)
    args = parser().parse_args(["--effort", "balanced"])
    assert resolve_effort_and_model(args) == (CopperEffort.BALANCED, None)
    args = parser().parse_args(["--model", " GPT-6.1-Sol "])
    assert args.model == " GPT-6.1-Sol "
    assert resolve_effort_and_model(args) == (CopperEffort.INTELLIGENCE, "gpt-6.1-sol")
    args = parser().parse_args(["--effort", "intelligence", "--model", "claude-opus-5-5"])
    assert resolve_effort_and_model(args) == (CopperEffort.INTELLIGENCE, "claude-opus-5-5")
    args = parser().parse_args(["--effort", "balanced", "--model", "claude-opus-5-5"])
    with pytest.raises(ValueError, match="--model requires Intelligence"):
        resolve_effort_and_model(args)
    assert "--model" in parser().format_help()


def test_model_flag_is_absent_while_the_selector_is_off() -> None:
    from copper_pilot_cli.copper_main import resolve_effort_and_model

    assert "--model" not in parser().format_help()
    with pytest.raises(SystemExit):
        parser().parse_args(["--model", "claude-opus-5-5"])
    args = parser().parse_args(["--effort", "intelligence"])
    assert resolve_effort_and_model(args) == (CopperEffort.INTELLIGENCE, None)


def test_auth_defaults_to_status() -> None:
    assert command_parser("auth").parse_args([]).action == "status"


def test_thread_delete_requires_explicit_yes_flag() -> None:
    args = command_parser("threads").parse_args(["delete", "thread", "--yes"])
    assert args.thread_id == "thread"
    assert args.yes


def test_mcp_subcommand_has_no_positional_workspace() -> None:
    args = command_parser("mcp").parse_args([])
    assert args.command == "mcp"
    assert args.workspace is None  # resolved from CLAUDE_PROJECT_DIR, else cwd


def test_mcp_help_describes_stdio_server() -> None:
    help_text = command_parser("mcp").format_help()
    assert "stdio MCP server" in help_text


def test_acp_subcommand_has_no_positional_workspace() -> None:
    args = command_parser("acp").parse_args([])
    assert args.command == "acp"
    assert args.workspace == "."


def test_acp_help_describes_stdio_server() -> None:
    help_text = command_parser("acp").format_help()
    assert "stdio ACP" in help_text


def test_load_acp_runner_returns_the_server_entrypoint() -> None:
    from copper_pilot_cli.copper_acp import run_acp

    assert load_acp_runner() is run_acp


def test_load_acp_runner_explains_missing_sdk(monkeypatch) -> None:
    import builtins

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "acp" or name.startswith("acp."):
            raise ModuleNotFoundError(f"No module named {name!r}", name=name)
        return real_import(name, *args, **kwargs)

    monkeypatch.delitem(sys.modules, "copper_pilot_cli.copper_acp", raising=False)
    monkeypatch.setattr(builtins, "__import__", fake_import)
    with pytest.raises(ModuleNotFoundError, match="copper-pilot-cli\\[acp\\]"):
        load_acp_runner()


def test_load_acp_runner_reraises_unrelated_import_errors(monkeypatch) -> None:
    import builtins

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "copper_pilot_cli.copper_acp":
            raise ModuleNotFoundError("No module named 'missing_dep'", name="missing_dep")
        return real_import(name, *args, **kwargs)

    monkeypatch.delitem(sys.modules, "copper_pilot_cli.copper_acp", raising=False)
    monkeypatch.setattr(builtins, "__import__", fake_import)
    with pytest.raises(ModuleNotFoundError, match="missing_dep"):
        load_acp_runner()


def test_cli_main_acp_runs_server_in_auto_by_default(monkeypatch) -> None:
    calls: list[ApprovalMode] = []
    monkeypatch.setattr(sys, "argv", ["copper-pilot", "acp"])
    monkeypatch.setattr("copper_pilot_cli.copper_main.load_acp_runner", lambda: calls.append)
    monkeypatch.setattr("copper_pilot_cli.copper_main.configure_diagnostics", lambda: None)
    cli_main()
    assert calls == [ApprovalMode.AUTO]


def test_cli_main_acp_exits_2_when_sdk_missing(monkeypatch, capsys) -> None:
    def missing():
        raise ModuleNotFoundError(ACP_INSTALL_HINT, name="acp")

    monkeypatch.setattr(sys, "argv", ["copper-pilot", "acp"])
    monkeypatch.setattr("copper_pilot_cli.copper_main.load_acp_runner", missing)
    monkeypatch.setattr("copper_pilot_cli.copper_main.configure_diagnostics", lambda: None)
    with pytest.raises(SystemExit) as exc:
        cli_main()
    assert exc.value.code == 2
    assert "copper-pilot-cli[acp]" in capsys.readouterr().err


def test_cli_main_acp_keyboard_interrupt_exits_130(monkeypatch) -> None:
    def interrupted(_approval):
        raise KeyboardInterrupt

    monkeypatch.setattr(sys, "argv", ["copper-pilot", "acp"])
    monkeypatch.setattr("copper_pilot_cli.copper_main.load_acp_runner", lambda: interrupted)
    monkeypatch.setattr("copper_pilot_cli.copper_main.configure_diagnostics", lambda: None)
    with pytest.raises(SystemExit) as exc:
        cli_main()
    assert exc.value.code == 130


def test_parser_help_describes_workspace_and_approval() -> None:
    help_text = parser().format_help()
    assert "Workspace directory" in help_text
    assert "--yolo" in help_text
    assert "--auto-approve" in help_text
    assert "--effort" in help_text
    assert "copper-pilot auth" in help_text
    assert "list|delete" in help_text
    assert "copper-pilot mcp" in help_text


@pytest.mark.asyncio
async def test_headless_returns_failure_for_unsuccessful_final(tmp_path, capsys) -> None:
    class Runtime:
        def config(self, thread_id, workspace):
            return {"thread_id": thread_id, "workspace": workspace}

        async def astream(self, _values, _config):
            yield (
                (),
                "custom",
                {
                    "type": "copper.final",
                    "data": {"success": False, "error": "hosted failure"},
                },
            )

        async def aget_state(self, _config):
            return SimpleNamespace(values={"messages": [AIMessage(content="")]})

    args = parser().parse_args([str(tmp_path), "-n", "-m", "Review", "--json"])
    result = await _headless(Runtime(), tmp_path, "thread", "Review", args)
    assert result == 1
    assert '"success": false' in capsys.readouterr().out


@pytest.mark.asyncio
async def test_no_stream_headless_uses_checkpointed_runtime_state(tmp_path, capsys) -> None:
    class Runtime:
        streamed = False

        def config(self, thread_id, workspace):
            return {"thread_id": thread_id, "workspace": workspace}

        async def astream(self, _values, _config):
            self.streamed = True
            yield (
                (),
                "custom",
                {"type": "copper.final", "data": {"success": True}},
            )

        async def aget_state(self, _config):
            return SimpleNamespace(
                values={"messages": [AIMessage(content="checkpointed response [/ETH_TRD2_N]")]}
            )

    runtime = Runtime()
    args = parser().parse_args([str(tmp_path), "-n", "-m", "Review", "--json", "--no-stream"])
    result = await _headless(runtime, tmp_path, "thread", "Review", args)
    output = capsys.readouterr().out
    assert result == 0
    assert runtime.streamed is True
    assert "checkpointed response" in output
    assert "[/ETH_TRD2_N]" in output
    assert '"thread_id": "thread"' in output
    refused = SimpleNamespace(tool_broker=SimpleNamespace(unanswered=2))
    runtime.agent = refused
    assert await _headless(runtime, tmp_path, "thread", "Review", args) == 0
    printed = capsys.readouterr()
    assert "2 action(s) were not run" in printed.err and "--auto-approve" in printed.err
    assert "not run" not in printed.out


def test_normalize_argv_maps_acp_auth_onto_auth() -> None:
    # T3 Code appends the login method's args to the agent command.
    assert normalize_argv(["acp", "auth", "login"]) == ["auth", "login"]
    assert normalize_argv(["acp", "auth"]) == ["auth"]
    # A client appends the sign-in arguments to the command it starts.
    strict = ["acp", "--approval", "manual", "auth", "login", "--json"]
    assert normalize_argv(strict) == ["auth", "login", "--json"]
    assert normalize_argv(["acp", "--approval=manual", "auth", "login"]) == ["auth", "login"]
    assert normalize_argv(["acp", "--approval", "manual"]) == ["acp", "--approval", "manual"]
    assert normalize_argv(["acp", "--approval"]) == ["acp", "--approval"]


def test_normalize_argv_leaves_other_commands_alone() -> None:
    for argv in (["acp"], ["auth", "login"], [], ["mcp"], ["acp", "--help"], ["."]):
        assert normalize_argv(argv) == argv


def test_acp_help_mentions_the_auth_passthrough() -> None:
    assert "copper-pilot acp auth login" in command_parser("acp").format_help()


def test_cli_main_acp_auth_login_runs_the_device_login(monkeypatch) -> None:
    seen: list[str] = []

    async def fake_async_main(args) -> int:
        seen.append(f"{args.command}:{args.action}")
        return 0

    monkeypatch.setattr(sys, "argv", ["copper-pilot", "acp", "auth", "login"])
    monkeypatch.setattr("copper_pilot_cli.copper_main.async_main", fake_async_main)
    with pytest.raises(SystemExit) as excinfo:
        cli_main()
    assert excinfo.value.code == 0
    assert seen == ["auth:login"]


def test_cli_main_acp_auth_login_failure_exits_nonzero(monkeypatch) -> None:
    async def failing(args) -> int:
        raise AuthenticationError("Device login expired or was rejected.")

    monkeypatch.setattr(sys, "argv", ["copper-pilot", "acp", "auth", "login"])
    monkeypatch.setattr("copper_pilot_cli.copper_main.async_main", failing)
    with pytest.raises(SystemExit) as excinfo:
        cli_main()
    assert excinfo.value.code == 2


def test_validate_subcommand_parses_run_flags() -> None:
    args = command_parser("validate").parse_args(["board", "--gate", "full", "--until", "S3"])
    assert args.command == "validate"
    assert args.action == "run"
    assert args.workspace == "board"
    assert args.gate == "full"
    assert args.until == "S3"


def test_validate_help_describes_exit_codes() -> None:
    help_text = command_parser("validate").format_help()
    assert "read-only" in help_text
    assert "3 incomplete" in help_text
    assert "--emit-fix-prompt" in help_text
    assert "validate list|graph" in help_text
    assert "copper-pilot validate" in parser().format_help()


def test_cli_main_validate_dispatches_and_exits_with_run_code(monkeypatch) -> None:
    seen: dict[str, object] = {}

    def fake_run_command(args, **_kwargs):
        seen["action"] = args.action
        seen["workspace"] = args.workspace
        return 3

    monkeypatch.setattr("copper_pilot_cli.validate.cli.run_command", fake_run_command)
    monkeypatch.setattr(sys, "argv", ["copper-pilot", "validate", "board", "--until", "S2"])
    with pytest.raises(SystemExit) as excinfo:
        cli_main()
    assert excinfo.value.code == 3
    assert seen == {"action": "run", "workspace": "board"}


def test_cli_main_validate_list_subcommand(monkeypatch) -> None:
    seen: dict[str, object] = {}

    def fake_run_command(args, **_kwargs):
        seen["action"] = args.action
        return 0

    monkeypatch.setattr("copper_pilot_cli.validate.cli.run_command", fake_run_command)
    monkeypatch.setattr(sys, "argv", ["copper-pilot", "validate", "list"])
    with pytest.raises(SystemExit) as excinfo:
        cli_main()
    assert excinfo.value.code == 0
    assert seen == {"action": "list"}


def test_cli_main_validate_keyboard_interrupt_exits_130(monkeypatch) -> None:
    def fake_run_command(_args, **_kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr("copper_pilot_cli.validate.cli.run_command", fake_run_command)
    monkeypatch.setattr(sys, "argv", ["copper-pilot", "validate"])
    with pytest.raises(SystemExit) as excinfo:
        cli_main()
    assert excinfo.value.code == 130
