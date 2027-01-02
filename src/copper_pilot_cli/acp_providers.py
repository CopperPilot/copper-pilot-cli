"""Who can run an ACP chat: discovery, config options and safety of each provider.

``copper_acp`` owns the protocol; this module answers what is installed, which
models and efforts it has, and how far its actions can be held back. Everything
here is for clients that opted in to ``providers``. docs/acp.md is the contract.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field, replace
from typing import Any

from acp.schema import SessionConfigOptionSelect, SessionConfigSelectOption

from copper_pilot_cli._version import __version__
from copper_pilot_cli.agents import (
    ACP_PROVIDERS,
    PROVIDER_HELP,
    PROVIDER_LABELS,
    AgentSelection,
    Provider,
)
from copper_pilot_cli.agents.catalog import CLAUDE_MODELS, AgentModel, effort_label
from copper_pilot_cli.agents.errors import LOGIN_COMMANDS
from copper_pilot_cli.copper_auth import AuthenticationError, load_credential
from copper_pilot_cli.copper_models import cached_chat_model_catalog, model_selector_enabled

logger = logging.getLogger(__name__)

PROVIDERS_FEATURE = "providers"
PROVIDERS_LIST_METHOD = "copperpilot/providers/list"
PROVIDER_CONFIG_ID = "provider"
DEFAULT_VALUE = "default"
CACHE_SECONDS = 300.0
# An agent that could not run: the user may install it, or it may answer, any moment.
UNAVAILABLE_SECONDS = 5.0
DISCOVERY_SECONDS = 30.0


class UnknownChoice(ValueError):
    """A provider, model or effort that is not on offer; ``code`` is the contract's."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class ProviderInfo:
    """One provider as found on this computer."""

    provider: Provider
    installed: bool
    version: str | None = None
    # ok, required or unknown
    auth: str = "unknown"
    auth_label: str = ""
    # Why it cannot run a chat now; a missing login is not one (see ``auth``).
    unavailable: str | None = None
    # False: it did not answer in time, so ``unavailable`` may be over in a moment.
    answered: bool = True
    models: tuple[AgentModel, ...] = field(default=())


# ------------------------------------------------------------------ discovery


def _from_status(provider: Provider, status: Any, models: Any = ()) -> ProviderInfo:
    return ProviderInfo(
        provider=provider,
        installed=status.installed,
        version=status.version,
        auth={True: "ok", False: "required"}.get(status.logged_in, "unknown"),
        auth_label=status.label if status.installed else "",
        unavailable=None if status.installed else status.label,
        models=tuple(models),
    )


def _copperpilot() -> ProviderInfo:
    try:
        signed_in = load_credential() is not None
    except AuthenticationError:
        signed_in = False
    models: tuple[AgentModel, ...] = ()
    if model_selector_enabled():
        catalog = cached_chat_model_catalog()
        default = catalog.balanced_model
        models = tuple(
            AgentModel(id=item.id, label=item.label, is_default=item.id == default)
            for item in catalog.picker_models
        )
    return ProviderInfo(
        provider=Provider.COPPERPILOT,
        installed=True,
        version=__version__,
        auth="ok" if signed_in else "required",
        auth_label="Logged in" if signed_in else "Not logged in",
        models=models,
    )


async def _discover(provider: Provider, *, strict: bool) -> ProviderInfo:
    if provider is Provider.COPPERPILOT:
        return _copperpilot()
    if provider is Provider.CLAUDE:
        from copper_pilot_cli.agents import claude_driver

        info = _from_status(provider, await claude_driver.claude_status(), CLAUDE_MODELS)
        if info.installed and not claude_driver.sdk_available():
            info = replace(info, unavailable=claude_driver.CLAUDE_INSTALL_HINT)
        return info
    if provider is Provider.CODEX:
        from copper_pilot_cli.agents import codex_driver

        # A strict chat leaves the user's own model provider out, so the login must be OpenAI's.
        status = await codex_driver.codex_status(isolated=strict)
        if not status.installed:
            return _from_status(provider, status)
        models = await codex_driver.list_codex_models(isolated=strict)
        info = _from_status(provider, status, models)
        if strict and not codex_driver.can_isolate(status.version):
            needed = ".".join(map(str, codex_driver.MIN_ISOLATED_VERSION))
            info = replace(
                info, unavailable=f"asking before every action needs Codex {needed} or newer"
            )
        return info
    from copper_pilot_cli.agents.acp_driver import acp_models, acp_status

    status = acp_status(provider)
    return _from_status(provider, status, await acp_models(provider) if status.installed else ())


class ProviderCatalog:
    """Discovery results, kept for a few minutes: finding out starts the agents."""

    def __init__(self, *, strict: bool) -> None:
        self.strict = strict
        self._found: dict[Provider, tuple[float, ProviderInfo]] = {}
        self._locks = {provider: asyncio.Lock() for provider in Provider}

    async def get(self, provider: Provider, *, refresh: bool = False) -> ProviderInfo:
        async with self._locks[provider]:
            at, info = self._found.get(provider, (0.0, None))
            if info is not None and not refresh:
                keep = CACHE_SECONDS if info.unavailable is None else UNAVAILABLE_SECONDS
                # CopperPilot's own entry costs nothing and changes with the login.
                if provider is not Provider.COPPERPILOT and time.monotonic() - at < keep:
                    return info
            try:
                async with asyncio.timeout(DISCOVERY_SECONDS):
                    info = await _discover(provider, strict=self.strict)
            except Exception as exc:  # noqa: BLE001 - one broken agent must not hide the others
                logger.warning("%s could not be checked (%s)", provider.value, type(exc).__name__)
                info = ProviderInfo(
                    provider,
                    installed=True,
                    unavailable="it did not answer; try again",
                    answered=False,
                )
            self._found[provider] = (time.monotonic(), info)
            return info

    async def all(
        self, *, only: list[Provider] | None = None, refresh: bool = False
    ) -> list[ProviderInfo]:
        """Every provider, or ``only`` these: no other agent is started."""
        wanted = [item for item in Provider if only is None or item in only]
        return list(await asyncio.gather(*(self.get(item, refresh=refresh) for item in wanted)))


# --------------------------------------------------------------------- safety


def safety(provider: Provider, *, strict: bool) -> dict[str, Any]:
    """How far this process can hold the provider's actions back. Never rounds up."""
    if provider in ACP_PROVIDERS:
        level, settings = "agent_decides", "applied"
        note = "This agent uses its own tools under its own rules and decides what to ask about."
    elif strict:
        level, settings = "asks", "ignored"
        note = (
            "Every write, command and read outside the project is asked about exactly as it runs."
        )
    elif provider is Provider.COPPERPILOT:
        level, settings = "partly", "ignored"
        note = "Routine writes in the project and ordinary commands run without asking."
    else:
        level, settings = "partly", "applied"
        note = (
            "Your own rules for this agent apply first, and routine writes and ordinary commands "
            "run without asking."
        )
    return {
        "profile": "manual" if strict else "auto",
        "writes": level,
        "commands": level,
        "outsideReads": level,
        "userSettings": settings,
        "exact": level == "asks",
        "note": note,
    }


def describe(info: ProviderInfo, *, strict: bool) -> dict[str, Any]:
    """One entry of ``_copperpilot/providers/list``."""
    login = LOGIN_COMMANDS.get(info.provider)
    if info.provider is Provider.COPPERPILOT:
        login = "copper-pilot auth login"
    elif info.provider is Provider.ACP:
        login = None
    return {
        "id": info.provider.value,
        "name": PROVIDER_LABELS[info.provider],
        "description": PROVIDER_HELP[info.provider],
        "installed": info.installed,
        "version": info.version,
        "auth": {
            "state": info.auth,
            "label": info.auth_label,
            "loginCommand": login.split() if login else None,
        },
        "unavailableReason": info.unavailable,
        "models": [
            {
                "id": model.id,
                "name": model.label,
                "default": model.is_default,
                "efforts": list(model.efforts),
                "defaultEffort": model.default_effort,
            }
            for model in info.models
        ],
        "safety": safety(info.provider, strict=strict),
    }


# ------------------------------------------------------------- config options


def parse_provider(value: Any) -> Provider:
    try:
        return Provider(value)
    except ValueError as exc:
        known = ", ".join(item.value for item in Provider)
        raise UnknownChoice(
            "unknown_provider", f"Unknown provider {value!r}. Known: {known}."
        ) from exc


def parse_providers(value: Any) -> list[Provider] | None:
    """The providers a client wants to hear about; None (not given) means all."""
    if value is None:
        return None
    if not isinstance(value, list):
        raise UnknownChoice("unknown_provider", "`providers` must be a list of provider ids.")
    return [parse_provider(item) for item in value]


def _model(info: ProviderInfo, model_id: str | None) -> AgentModel | None:
    wanted = (item for item in info.models if item.id == model_id or model_id in item.aliases)
    default = (item for item in info.models if item.is_default)
    return next(wanted if model_id else default, None)


def choose_model(selection: AgentSelection, info: ProviderInfo, value: str) -> AgentSelection:
    if value == DEFAULT_VALUE:
        model, chosen = _model(info, None), None
    else:
        model = _model(info, value)
        if model is None:
            label = PROVIDER_LABELS[info.provider]
            raise UnknownChoice("unknown_model", f"{label} has no model {value!r}.")
        chosen = model.id
    keep = model is not None and selection.effort in model.efforts
    return replace(selection, model=chosen, effort=selection.effort if keep else None)


def choose_effort(selection: AgentSelection, info: ProviderInfo, value: str) -> AgentSelection:
    if value == DEFAULT_VALUE:
        return replace(selection, effort=None)
    model = _model(info, selection.model)
    if model is None or value not in model.efforts:
        raise UnknownChoice("unknown_effort", f"This model has no effort {value!r}.")
    return replace(selection, effort=value)


def _select(
    identifier: str,
    name: str,
    current: str,
    options: list[tuple[str, str, str | None]],
    **extra: Any,
) -> SessionConfigOptionSelect:
    return SessionConfigOptionSelect(
        id=identifier,
        name=name,
        type="select",
        current_value=current,
        options=[
            SessionConfigSelectOption(value=value, name=label, description=help_text)
            for value, label, help_text in options
        ],
        **extra,
    )


def provider_option(provider: Provider) -> SessionConfigOptionSelect:
    options: list[tuple[str, str, str | None]] = [
        (item.value, PROVIDER_LABELS[item], PROVIDER_HELP[item]) for item in Provider
    ]
    return _select(
        PROVIDER_CONFIG_ID, "Agent", provider.value, options, description="Who runs this chat"
    )


def agent_options(
    selection: AgentSelection, info: ProviderInfo, *, model_id: str, effort_id: str
) -> list[SessionConfigOptionSelect]:
    """The ``model`` and ``effort`` options of a local agent; absent when there is no choice."""
    options = []
    if info.models:
        standard = _model(info, None)
        default_name = f"Default ({standard.label})" if standard else "Default"
        rows: list[tuple[str, str, str | None]] = [(DEFAULT_VALUE, default_name, None)]
        rows += [(item.id, item.label, item.description or None) for item in info.models]
        if selection.model and _model(info, selection.model) is None:
            # Saved with the chat, and no longer listed: still what the next turn uses.
            rows.append((selection.model, selection.model, "Not offered any more"))
        current = selection.model or DEFAULT_VALUE
        options.append(_select(model_id, "Model", current, rows, category="model"))
    model = _model(info, selection.model)
    if model is not None and model.efforts:
        rows = [(DEFAULT_VALUE, f"Default ({effort_label(model.default_effort)})", None)]
        rows += [(item, effort_label(item), None) for item in model.efforts]
        current = selection.effort if selection.effort in model.efforts else DEFAULT_VALUE
        options.append(
            _select(effort_id, "Effort", current or DEFAULT_VALUE, rows, category="thought_level")
        )
    return options


__all__ = [
    "PROVIDERS_FEATURE",
    "PROVIDERS_LIST_METHOD",
    "PROVIDER_CONFIG_ID",
    "ProviderCatalog",
    "ProviderInfo",
    "UnknownChoice",
    "agent_options",
    "choose_effort",
    "choose_model",
    "describe",
    "parse_provider",
    "parse_providers",
    "provider_option",
    "safety",
]
