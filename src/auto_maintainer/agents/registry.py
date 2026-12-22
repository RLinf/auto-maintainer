# Copyright 2026 The RLinf Authors.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Building runtimes from their settings (``domain.settings``)."""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ..domain.agent_options import normalized, options_of
from ..domain.ports import AgentRuntime
from ..domain.settings import (
    DEFAULT_RUNTIMES,
    AdapterName,
    Budget,
    GenericOutput,
    ProviderBinding,
    ResolvedServiceAccount,
    RuntimeConfig,
    ServiceAccountPool,
    effective_service_accounts,
    merge_configs,
    protocol_for,
)
from .adapters.antigravity import AntigravityRuntime
from .adapters.claude_code import ClaudeCodeRuntime
from .adapters.codex import CodexRuntime
from .adapters.dsh import DshRuntime
from .adapters.gemini import GeminiRuntime
from .adapters.generic import GenericRuntime
from .adapters.opencode import OpenCodeRuntime
from .adapters.pi import PiRuntime
from .exec import ExecRuntime
from .sandbox import register_secret

__all__ = [
    "ADAPTERS",
    "DEFAULT_RUNTIMES",
    "AdapterName",
    "Budget",
    "GenericOutput",
    "RuntimeConfig",
    "budgets_of",
    "build_runtime",
    "build_runtimes",
    "merge_configs",
    "pools_of",
]

ADAPTERS: dict[str, type[ExecRuntime]] = {
    "claude-code": ClaudeCodeRuntime,
    "codex": CodexRuntime,
    "antigravity": AntigravityRuntime,
    "opencode": OpenCodeRuntime,
    "dsh": DshRuntime,
    "pi": PiRuntime,
    "gemini": GeminiRuntime,
    "generic": GenericRuntime,
}


def build_runtime(
    name: str,
    config: RuntimeConfig,
    runs_dir: Path | str | None = None,
    provider: ProviderBinding | None = None,
) -> AgentRuntime:
    """Build one runtime from its configuration.

    ``provider`` points the CLI at a model endpoint instead of its own sign-in, over
    the API this adapter talks for the agent's model (``protocol_for``); its key is
    registered for scrubbing, so transcripts and errors never carry it.
    """
    cls = ADAPTERS[config.adapter]
    if provider is not None:
        if provider.api_key:
            register_secret(provider.api_key)
        provider = bind(provider, config.adapter, config.model)
    kwargs: dict[str, Any] = {
        "runs_dir": runs_dir,
        "provider": provider,
        "env_allow": config.env_allow,
        "model": config.model,
        "effort": config.effort,
        "quick_model": config.quick_model,
        "extra_args": config.extra_args,
        "allow_bypass": config.allow_bypass,
        "permissions": config.permissions,
        "command_prefix": config.command_prefix,
        "approve_commands": config.approve_commands,
    }
    # Options the adapter's schema names go to every run (``ExecRuntime.options``);
    # others are the adapter's own keyword arguments, such as Claude Code's
    # ``setting_sources``.
    schema = {o.key for o in options_of(config.adapter)}
    raw = normalized(config.adapter, config.options)
    kwargs["options"] = {k: v for k, v in raw.items() if k in schema}
    kwargs.update({k: v for k, v in raw.items() if k not in schema})
    if config.binary:
        kwargs["binary"] = config.binary
    if cls is GenericRuntime:
        if not config.command:
            raise ValueError(
                f"runtime {name!r} uses the generic adapter but has no command"
            )
        return GenericRuntime(
            name,
            command=config.command,
            output_format=config.output.format,
            final_path=config.output.final_path,
            bypass_args=config.bypass_args,
            **kwargs,
        )
    return cls(name, **kwargs)


def bind(
    provider: ProviderBinding, adapter: str, model: str | None
) -> ProviderBinding | None:
    """``provider`` as ``adapter`` talks to it for ``model`` (its first model when
    unset): with the API they share (``protocol_for``), or ``None`` when none."""
    model = model or (provider.models[0] if provider.models else None)
    protocol = protocol_for(adapter, provider.protocol, provider.spec(model))
    if protocol is None:
        return None
    return dataclasses.replace(provider, protocol=protocol)


def build_runtimes(
    configs: Mapping[str, RuntimeConfig],
    runs_dir: Path | str | None = None,
    providers: Mapping[str, ProviderBinding] | None = None,
) -> dict[str, AgentRuntime]:
    """Build every enabled runtime, keyed by name, each with its provider if it names one."""
    return {
        name: build_runtime(
            name,
            cfg,
            runs_dir,
            (providers or {}).get(cfg.provider) if cfg.provider else None,
        )
        for name, cfg in configs.items()
        if cfg.enabled
    }


def budgets_of(configs: Mapping[str, RuntimeConfig]) -> dict[str, Budget]:
    """The budget of each runtime, for the router."""
    return {name: cfg.budget for name, cfg in configs.items()}


def pools_of(
    configs: Mapping[str, RuntimeConfig],
    providers: Mapping[str, ProviderBinding] | None = None,
) -> dict[str, ServiceAccountPool]:
    """The resolved service account pool for each enabled runtime."""
    out: dict[str, ServiceAccountPool] = {}
    for name, cfg in configs.items():
        if not cfg.enabled:
            continue
        slots: list[ResolvedServiceAccount] = []
        for acct in effective_service_accounts(cfg):
            bound: ProviderBinding | None = None
            if acct.provider:
                raw = (providers or {}).get(acct.provider)
                if raw is not None:
                    if raw.api_key:
                        register_secret(raw.api_key)
                    bound = bind(raw, cfg.adapter, acct.model or cfg.model)
            slots.append(
                ResolvedServiceAccount(
                    id=acct.id,
                    label=acct.label,
                    enabled=acct.enabled,
                    provider=bound,
                    model=acct.model if acct.model is not None else cfg.model,
                    quick_model=acct.quick_model
                    if acct.quick_model is not None
                    else cfg.quick_model,
                    effort=acct.effort if acct.effort is not None else cfg.effort,
                    min_remaining=(
                        acct.min_remaining
                        if acct.min_remaining is not None
                        else cfg.account_min_remaining
                    ),
                )
            )
        out[name] = ServiceAccountPool(
            accounts=tuple(slots),
            strategy=cfg.account_strategy,
            min_remaining=cfg.account_min_remaining,
        )
    return out
