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

"""Service settings (design 8.1): which agents run, which model providers they use,
the default route per task, and a few system values.

They live in one document, ``config/service.yaml`` in the memory repo, which only
the owner of the service's repository changes (design 2.3). API keys never appear in
it: a provider names a secret, and the secret's value stays on the host
(``SecretStore``). Everything here is pure: parsing, merging over the defaults, and
checking that the pieces fit together.
"""

from __future__ import annotations

import difflib
import re
import shlex
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from .agent_options import normalized, option_problems, options_of
from .agents import TaskKind
from .profile import Route

SETTINGS_PATH = "config/service.yaml"
"""The settings document in the memory repo."""
LEGACY_RUNTIMES_PATH = "config/runtimes.yaml"
"""Where agents were declared before ``service.yaml``; still read, and overridden by it."""
SETTINGS_SCHEMA = 1

SECRET_NAME = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
PROVIDER_ID = re.compile(r"^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$")
ACCOUNT_ID = PROVIDER_ID
DEFAULT_SERVICE_ACCOUNT = "default"
SERVICE_ACCOUNT_PREFIX = "service:"
AccountStrategy = Literal["priority", "sticky", "round_robin"]
ACCOUNT_STRATEGIES: tuple[str, ...] = ("priority", "sticky", "round_robin")
DEFAULT_MIN_QUOTA_REMAINING = 0.05
"""Default reserve fraction (5%) left on a service account before switching to the next."""
MACHINE_NAME = PROVIDER_ID
SSH_DESTINATION = re.compile(r"^(?:[A-Za-z0-9._-]+@)?[A-Za-z0-9][A-Za-z0-9._-]*$")
"""``user@host`` or a ``Host`` alias from the service user's SSH config. Never an
option: a destination that starts with ``-`` would be read by ssh as one."""

AdapterName = Literal[
    "claude-code", "codex", "antigravity", "opencode", "gemini", "dsh", "pi", "generic"
]
ProviderProtocol = Literal["anthropic", "openai", "openai-responses", "google"]
"""The wire API a provider speaks: Anthropic Messages, OpenAI Chat Completions,
OpenAI Responses, or Google's Gemini API (``generateContent``)."""
PROTOCOLS: tuple[str, ...] = ("anthropic", "openai", "openai-responses", "google")
REASONING_LEVELS: tuple[str, ...] = ("minimal", "low", "medium", "high", "xhigh", "max")
"""The reasoning levels a model may accept, lowest first; an agent maps them to its
CLI's own names."""

PROVIDER_PROTOCOLS: dict[str, frozenset[str]] = {
    "claude-code": frozenset({"anthropic"}),
    "codex": frozenset({"openai-responses"}),
    "opencode": frozenset({"anthropic", "openai", "openai-responses"}),
    "dsh": frozenset({"openai"}),
    "pi": frozenset({"anthropic", "openai", "openai-responses", "google"}),
    "generic": frozenset({"anthropic", "openai", "openai-responses"}),
    "gemini": frozenset({"google"}),
    "antigravity": frozenset(),
}
"""Which provider protocols each adapter can point its CLI at. Codex has dropped
Chat Completions (``wire_api = "chat"`` no longer loads); Gemini CLI reaches a Gemini
API at another address through ``GOOGLE_GEMINI_BASE_URL``; Antigravity only talks to
its own service."""


class SettingsError(ValueError):
    """The settings document cannot be used; ``problems`` says why, one line each."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems


# -- agents -----------------------------------------------------------------------


class Budget(BaseModel):
    model_config = ConfigDict(extra="forbid")

    daily_usd: float | None = None
    daily_runs: int | None = None


class GenericOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    format: Literal["text", "json", "jsonl"] = "text"
    final_path: str | None = None


def service_account_key(account_id: str | None) -> str | None:
    """Encode a service pool account id for login/quota/signed-in keys.

    ``None`` and ``"default"`` map to ``None`` (the host's default CLI account);
    named backup accounts map to ``"service:<id>"`` so they never collide with a
    person's GitHub login (which cannot contain ``:``).
    """
    if not account_id or account_id == DEFAULT_SERVICE_ACCOUNT:
        return None
    return f"{SERVICE_ACCOUNT_PREFIX}{account_id}"


def parse_service_account_key(account: str | None) -> str | None:
    """Decode ``account`` from a login/quota key back to a service account id.

    Returns ``"default"`` for ``None``, ``<id>`` for ``"service:<id>"``, or
    ``None`` when ``account`` belongs to a person rather than the service.
    """
    if account is None:
        return DEFAULT_SERVICE_ACCOUNT
    if account.startswith(SERVICE_ACCOUNT_PREFIX):
        return account[len(SERVICE_ACCOUNT_PREFIX) :] or DEFAULT_SERVICE_ACCOUNT
    return None


def is_service_account_key(account: str | None) -> bool:
    """Whether ``account`` refers to a service account (default or backup pool)."""
    return parse_service_account_key(account) is not None


class ServiceAccount(BaseModel):
    """One account slot in a service agent's priority failover pool.

    Stored in ``config/service.yaml`` without credentials: a CLI sign-in account
    stores its OAuth files on the host only (``<data>/service-accounts/<agent>/<id>/home``),
    while a provider-backed slot points at a provider in ``providers``.
    """

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=48)
    label: str = Field(default="", max_length=80)
    enabled: bool = True
    provider: str | None = None
    """Optional model provider id; unset uses an isolated CLI sign-in (or the
    runtime's own provider for ``default``)."""
    model: str | None = None
    quick_model: str | None = None
    effort: str | None = None
    min_remaining: float | None = Field(default=None, ge=0.0, lt=1.0)
    """Reserve quota fraction override (0..1); unset inherits ``RuntimeConfig.account_min_remaining``."""

    @field_validator("id")
    @classmethod
    def _id(cls, v: str) -> str:
        v = v.strip()
        if v != DEFAULT_SERVICE_ACCOUNT and not ACCOUNT_ID.match(v):
            raise ValueError(
                "account ids are lowercase words joined by hyphens, such as backup-1"
            )
        return v


class RuntimeConfig(BaseModel):
    """One agent CLI as the service runs it."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    adapter: AdapterName
    binary: str | None = None
    model: str | None = None
    """The model when a route names none; with a provider, its first model by default."""
    quick_model: str | None = None
    """A faster model for quick tasks on the service's account (triage, priority
    and quick quality scores, CI classification, comment checks, translation,
    hygiene: ``agents/router.py:QUICK_KINDS``) when the route names none; unset,
    they run on ``model``. With a provider, one of its models."""
    effort: str | None = None
    """The reasoning level when a route names none; unset keeps the CLI's own."""
    provider: str | None = None
    """A provider in ``providers``; without one the CLI uses its own sign-in."""
    env_allow: list[str] = Field(default_factory=list)
    extra_args: list[str] = Field(default_factory=list)
    budget: Budget = Field(default_factory=Budget)
    options: dict[str, Any] = Field(default_factory=dict)
    """The CLI's settings for every run on the service's accounts, by the keys its
    adapter offers (``domain/agent_options.py``, checked by ``check_settings``), and
    the adapter's own keyword arguments, such as ``setting_sources`` for Claude Code."""
    allow_bypass: bool = False
    """Whether routes that ask for bypass mode may run this CLI with every permission
    check skipped. Off by default; without it such routes run in ``auto`` mode."""
    permissions: Literal["auto", "restricted", "bypass"] | None = None
    """The mode this agent runs every task in, instead of the task route's. ``None``
    (the default) follows the route. ``bypass`` is itself the opt-in, so it needs no
    ``allow_bypass``, but it still applies only to input from the repository's team
    unless the route sets ``bypass_untrusted``; other input runs in ``auto``."""
    command_prefix: list[str] = Field(default_factory=list)
    """A wrapper put before the command, such as a sandbox (``bwrap ... --``) or a
    switch to an unprivileged user. ``{workdir}`` and ``{run_dir}`` are filled in."""
    approve_commands: list[str] = Field(default_factory=list)
    """Commands the service approves for this agent without asking a person, in any
    task and on any PR, beyond its own rules for reading (agents the service answers
    for: the ACP CLIs, such as Antigravity). Each is a command's leading words, such
    as ``python3 .agents/skills/docs-check/check_rst_markup.py``; it matches that
    command with any further arguments while the paths among them stay in the run's
    folders. Only for commands that cannot run a PR's code or reach outside its
    checkout, such as a repository's own read-only scripts, which come from its
    default branch; ``approve_command_problems`` refuses an interpreter or a shell
    without a script and the runners that run a project's code."""
    bypass_args: list[str] = Field(default_factory=list)
    """For the generic adapter: arguments that switch the CLI into its bypass mode."""
    command: list[str] = Field(default_factory=list)
    """For the generic adapter: the command template."""
    output: GenericOutput = Field(default_factory=GenericOutput)
    accounts: list[ServiceAccount] = Field(default_factory=list)
    """Ordered priority pool of service accounts for this agent. When ``default`` is
    omitted, the host's primary service account is implicitly first (priority #1)."""
    account_strategy: AccountStrategy = "priority"
    """How the pool chooses accounts: ``priority`` (strictly return to highest
    priority once healthy), ``sticky`` (stay on the active account until exhausted
    then advance), or ``round_robin`` (rotate per task across healthy accounts)."""
    account_min_remaining: float = Field(
        default=DEFAULT_MIN_QUOTA_REMAINING, ge=0.0, lt=1.0
    )
    """Default reserve quota fraction (default 0.05 = 5%) below which an account is
    skipped in favor of the next account in the pool."""


def effective_service_accounts(config: RuntimeConfig) -> list[ServiceAccount]:
    """The complete ordered account pool for ``config``, always including the
    host's ``default`` slot (implicitly #1 unless positioned explicitly)."""
    has_default = any(a.id == DEFAULT_SERVICE_ACCOUNT for a in config.accounts)
    out: list[ServiceAccount] = []
    if not has_default:
        out.append(
            ServiceAccount(
                id=DEFAULT_SERVICE_ACCOUNT,
                label="",
                enabled=True,
                provider=config.provider,
                model=config.model,
                quick_model=config.quick_model,
                effort=config.effort,
            )
        )
    for acct in config.accounts:
        if acct.id == DEFAULT_SERVICE_ACCOUNT:
            out.append(
                acct.model_copy(
                    update={
                        "provider": acct.provider
                        if acct.provider is not None
                        else config.provider,
                        "model": acct.model if acct.model is not None else config.model,
                        "quick_model": acct.quick_model
                        if acct.quick_model is not None
                        else config.quick_model,
                        "effort": acct.effort
                        if acct.effort is not None
                        else config.effort,
                    }
                )
            )
        else:
            out.append(acct)
    return out


DEFAULT_RUNTIMES: dict[str, RuntimeConfig] = {
    "claude-code": RuntimeConfig(adapter="claude-code"),
    "codex": RuntimeConfig(adapter="codex"),
    "antigravity": RuntimeConfig(adapter="antigravity"),
    "opencode": RuntimeConfig(adapter="opencode"),
    "gemini": RuntimeConfig(adapter="gemini"),
    "pi": RuntimeConfig(adapter="pi"),
    "dsh": RuntimeConfig(adapter="dsh"),
}
"""Defaults for every known CLI."""


def merge_configs(
    overrides: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, RuntimeConfig]:
    """Defaults overlaid with overrides, key by key for known runtimes."""
    merged = {name: cfg.model_copy(deep=True) for name, cfg in DEFAULT_RUNTIMES.items()}
    for name, data in (overrides or {}).items():
        base = merged[name].model_dump() if name in merged else {}
        merged[name] = RuntimeConfig.model_validate({**base, **dict(data)})
    return merged


# -- providers ---------------------------------------------------------------------


class ModelSpec(BaseModel):
    """One model a provider serves, and what is known of it: how much it reads and
    writes, and which reasoning levels it accepts (none known: empty)."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=200)
    context_window: int | None = Field(default=None, gt=0)
    """Tokens of input it takes at most."""
    max_output: int | None = Field(default=None, gt=0)
    """Tokens it writes at most in one answer."""
    reasoning: list[Literal["minimal", "low", "medium", "high", "xhigh", "max"]] = (
        Field(default_factory=list)
    )
    interfaces: list[ProviderProtocol] = Field(default_factory=list)
    """The APIs it answered a conversation on at the provider's address, when it was
    tested; empty, untested (the provider's own protocol is assumed)."""
    tools: bool | None = None
    """Whether it calls tools and reads their results; ``None``, untested."""
    images: bool | None = None
    """Whether it reads images."""
    streaming: bool | None = None
    """Whether it streams its answers, as the agents' CLIs read them."""
    tested_at: str | None = None
    """When it was tested (ISO 8601), by ``web/model_apis.examine``."""

    @classmethod
    def of(cls, value: Any) -> Any:
        """A bare model name is a model with nothing else known."""
        return {"id": value} if isinstance(value, str) else value


def model_ids(models: list[ModelSpec]) -> list[str]:
    return [m.id for m in models]


def protocol_for(adapter: str, protocol: str, spec: ModelSpec | None) -> str | None:
    """The API ``adapter`` talks to a provider that speaks ``protocol`` when it runs
    model ``spec``: the provider's own protocol when the adapter talks it, else one
    the model answered a conversation on when it was tested (``interfaces``), so a
    gateway that serves both OpenAI and Anthropic APIs at one address works for
    either kind of CLI. ``None`` when they share no API."""
    allowed = PROVIDER_PROTOCOLS.get(adapter, frozenset())
    if protocol in allowed and (
        not spec or not spec.interfaces or protocol in spec.interfaces
    ):
        return protocol
    return next((p for p in (spec.interfaces if spec else []) if p in allowed), None)


def agents_for(spec: ModelSpec, protocol: str) -> list[str]:
    """The adapters that can run on ``spec`` at a provider speaking ``protocol``
    (``protocol_for``), leaving out the generic adapter, whose command says, and any
    when the model is known not to call tools, since every coding agent reads and
    edits through them."""
    if spec.tools is False:
        return []
    return sorted(
        name
        for name in PROVIDER_PROTOCOLS
        if name != "generic" and protocol_for(name, protocol, spec)
    )


class Provider(BaseModel):
    """A model endpoint the agents' CLIs can use instead of their own sign-in."""

    model_config = ConfigDict(extra="forbid")

    name: str = ""
    protocol: ProviderProtocol
    base_url: str
    api_key: str | None = None
    """The name of the secret that holds the key, such as ``DEEPSEEK_API_KEY``; never
    the key itself."""
    models: list[ModelSpec] = Field(default_factory=list)
    """Its models; a settings file may name each by its id alone."""

    @field_validator("models", mode="before")
    @classmethod
    def _models(cls, v: Any) -> Any:
        return [ModelSpec.of(m) for m in v] if isinstance(v, list) else v

    @property
    def model_ids(self) -> list[str]:
        return model_ids(self.models)

    def model(self, model_id: str | None) -> ModelSpec | None:
        return next((m for m in self.models if m.id == model_id), None)

    @field_validator("base_url")
    @classmethod
    def _url(cls, v: str) -> str:
        v = v.strip().rstrip("/")
        if not re.match(r"^https?://[^\s/@]+(/\S*)?$", v):
            raise ValueError("must be an http(s) URL without credentials in it")
        return v

    @field_validator("api_key")
    @classmethod
    def _secret_name(cls, v: str | None) -> str | None:
        if v is not None and not SECRET_NAME.match(v):
            raise ValueError(
                "must name a secret in capitals, such as DEEPSEEK_API_KEY; "
                "the key itself is set separately and never written here"
            )
        return v


@dataclass(frozen=True)
class ProviderBinding:
    """A provider with its key, handed to one runtime when it is built."""

    id: str
    name: str
    protocol: str
    base_url: str
    models: tuple[str, ...] = ()
    api_key: str | None = field(default=None, repr=False)
    specs: tuple[ModelSpec, ...] = ()
    """What is known of each model, as the provider's settings say."""

    def spec(self, model_id: str | None) -> ModelSpec | None:
        return next((m for m in self.specs if m.id == model_id), None)


@dataclass(frozen=True)
class ResolvedServiceAccount:
    """One slot of a runtime's service account pool, ready for ``AgentRouter``."""

    id: str
    label: str = ""
    enabled: bool = True
    provider: ProviderBinding | None = None
    model: str | None = None
    quick_model: str | None = None
    effort: str | None = None
    min_remaining: float = DEFAULT_MIN_QUOTA_REMAINING

    @property
    def is_default(self) -> bool:
        return self.id == DEFAULT_SERVICE_ACCOUNT

    @property
    def login_account(self) -> str | None:
        """The ``account`` argument passed to ``Service.signed_in`` / ``agent_quota``."""
        return service_account_key(self.id)


@dataclass(frozen=True)
class ServiceAccountPool:
    """Ordered service account pool for one runtime."""

    accounts: tuple[ResolvedServiceAccount, ...] = ()
    strategy: AccountStrategy = "priority"
    min_remaining: float = DEFAULT_MIN_QUOTA_REMAINING


# -- system ------------------------------------------------------------------------


class LabMachine(BaseModel):
    """A machine where the service runs a PR's code to reproduce what it claims
    (design 5.10). Shared by every repository unless ``repos`` names some."""

    model_config = ConfigDict(extra="forbid")

    description: str = ""
    """The machine's environment and rules in plain language: its hardware, the
    environment runs use and how to set it up, where data lives, what runs must not
    do, how long they may take. The reproduction agent reads it as written; the
    settings after ``repos`` are drafted from it (``web/settings.py``, the draft
    endpoint) and are what the service enforces."""
    suited_for: str = ""
    """What the machine is for, in plain language, as its maintainers want reviews
    and reproductions to choose it: the PRs and tests it suits, such as those for
    hardware attached to it ("PRs that change the Franka arm's driver; a Franka arm
    is attached"). When a PR could run on several machines, an agent picks one by
    this text (``playbooks/machine_choice.py``); the agents working there read it."""
    transport: Literal["ssh", "local"] = "ssh"
    host: str | None = None
    """The host to reach (``HostName``: an address, a name, or an alias from the
    service user's SSH config, which may hold the rest); defaults to the machine's
    name. ``user@host`` is accepted too."""
    user: str | None = None
    """The login on the machine (``User``)."""
    port: int | None = Field(default=None, ge=1, le=65535)
    """The SSH port (``Port``)."""
    proxy_jump: str | None = None
    """Hosts to go through first (``ProxyJump``): ``[user@]host[:port]``, several
    separated by commas."""
    identity_file: str | None = None
    """The private key on the service's host (``IdentityFile``), such as
    ``~/.ssh/id_ed25519``; without one, the service user's SSH agent and config."""
    repos: list[str] = Field(default_factory=list)
    """Repositories that may use the machine; empty means all."""
    workdir: str = "am-labs"
    """Where runs go on the machine, relative to the login's home unless absolute.
    Each run gets its own folder there, removed afterwards."""
    setup: str = ""
    """Shell run before every reproduction, such as activating an environment."""
    forbid: list[str] = Field(default_factory=list)
    """Regular expressions a script must not match, besides the built-in ones."""
    timeout_seconds: int = Field(default=1800, ge=60, le=6 * 3600)
    max_gpu_memory_mib: int = 500
    """A GPU with less memory in use counts as idle (and none of its processes)."""
    max_gpu_util_pct: int = 0
    owner: str | None = None
    """A person's own machine: their login. Only the work they ask for runs on it,
    nobody else sees it, and the service reaches it with that person's own key
    (``store/people.py``). Never set in the service settings."""
    ssh_config: str | None = None
    """For a person's machine: the SSH config the service writes for it on its host
    (their key and known hosts, no agent, none of the service's own SSH config).
    Never set by a person or in the service settings."""

    def serves(self, repo: str) -> bool:
        return not self.repos or repo in self.repos


DeployChecks = Literal["ci", "local", "none"]
DEPLOY_CHECKS: dict[str, str] = {
    "ci": "wait for the commit's CI on the forge: passed deploys at once, failed "
    "stops, and none, cancelled, or not done within the wait tests here instead",
    "local": "run the tests in a staging worktree on this host (the default)",
    "none": "deploy without testing; am supervise still rolls back a version that "
    "fails to start",
}
"""How a deploy of the service's own code may check the commit
(``SystemSettings.deploy_checks``)."""


class SystemSettings(BaseModel):
    """Service-wide values; each unset one keeps the host's value."""

    model_config = ConfigDict(extra="forbid")

    poll_seconds: int | None = Field(default=None, ge=30, le=3600)
    """How often the service checks every repository for new activity."""
    max_public_writes_per_hour: int | None = Field(default=None, ge=0, le=2000)
    """Most public writes (comments, labels, reviews) across all repositories per hour."""
    max_repo_public_writes_per_hour: int | None = Field(default=None, ge=0, le=500)
    """Most public writes on one repository per hour."""
    agent_slots: int | None = Field(default=None, ge=1, le=16)
    """Agent jobs (reviews, fixes, diagnoses, ...) that run at once for people's
    requests; the service's own background work takes only slots nobody uses."""
    deploy_checks: DeployChecks | None = None
    """How a deploy of the service's own code checks the commit first
    (``DEPLOY_CHECKS``); unset tests it on this host (``local``)."""
    pypi_mirror: str | None = None
    """PyPI simple index URL (such as ``https://pypi.tuna.tsinghua.edu.cn/simple``)
    used when installing Python dependencies for checks, deploys, and agents; unset
    keeps the host's ``UV_DEFAULT_INDEX`` / ``PIP_INDEX_URL`` or official PyPI."""
    self_improve_lab: str | None = None
    """Optional test machine name (from ``labs``) used to run self-improvement
    checks (pytest, ruff) on CPU instead of the service host's local sandbox."""

    @field_validator("self_improve_lab")
    @classmethod
    def _self_improve_lab(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        return v or None

    @field_validator("pypi_mirror")
    @classmethod
    def _pypi_mirror(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        if not v:
            return None
        if not re.match(r"^https?://[^\s/@]+(/\S*)?$", v):
            raise ValueError("must be an http(s) URL without credentials in it")
        return v


PROXY_ENV_NAMES: tuple[str, ...] = (
    "http_proxy",
    "https_proxy",
    "no_proxy",
    "all_proxy",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "ALL_PROXY",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
)
"""Proxy and CA environment variables forwarded to sandboxed commands."""

PYPI_ENV_NAMES: tuple[str, ...] = (
    "UV_DEFAULT_INDEX",
    "UV_INDEX_URL",
    "UV_EXTRA_INDEX_URL",
    "UV_INDEX",
    "UV_INDEX_STRATEGY",
    "UV_PYTHON_INSTALL_MIRROR",
    "PIP_INDEX_URL",
    "PIP_EXTRA_INDEX_URL",
    "PIP_TRUSTED_HOST",
)
"""Python package index and mirror environment variables forwarded to agents and
sandboxed commands."""

DEFAULT_PYPI_URL = "https://pypi.org/simple"
UV_OFFLINE_SYNC: tuple[str, ...] = ("uv", "sync", "--frozen", "--offline")
UV_MIRROR_REQ = ".venv/.am-requirements.txt"


def effective_pypi_mirror(
    mirror: str | None = None, parent: Mapping[str, str] | None = None
) -> str | None:
    """The configured PyPI mirror URL, else one from ``parent``'s index variables;
    ``None`` when unset or pointing at official PyPI."""
    raw = (
        mirror
        or (parent or {}).get("UV_DEFAULT_INDEX")
        or (parent or {}).get("UV_INDEX_URL")
        or (parent or {}).get("PIP_INDEX_URL")
    )
    if not raw:
        return None
    url = raw.strip()
    if not url or url.rstrip("/") == DEFAULT_PYPI_URL:
        return None
    return url


def pypi_env(
    mirror: str | None = None, parent: Mapping[str, str] | None = None
) -> dict[str, str]:
    """Proxy and Python package index variables from ``parent``, overridden by
    ``mirror`` when set. Clears deprecated ``UV_INDEX_URL`` when ``mirror`` sets
    ``UV_DEFAULT_INDEX`` so they do not conflict."""
    env: dict[str, str] = {}
    if parent is not None:
        for name in (*PROXY_ENV_NAMES, *PYPI_ENV_NAMES):
            if name in parent:
                env[name] = parent[name]
    if mirror:
        url = mirror.strip()
        if url:
            env["UV_DEFAULT_INDEX"] = url
            env["PIP_INDEX_URL"] = url
            env.pop("UV_INDEX_URL", None)
    return env


def uv_mirror_prep() -> list[list[str]]:
    """Commands that create ``.venv`` and export the frozen lockfile with hashes."""
    return [
        ["uv", "venv", "--allow-existing", ".venv"],
        [
            "uv",
            "export",
            "--frozen",
            "--no-emit-project",
            "--no-annotate",
            "-o",
            UV_MIRROR_REQ,
        ],
    ]


def uv_mirror_install(mirror: str) -> list[tuple[list[str], list[str]]]:
    """``(offline_argv, online_argv)`` pairs that sync ``.venv`` from ``UV_MIRROR_REQ``
    and install the project editable through ``mirror`` without touching ``uv.lock``."""
    steps = [
        [
            "uv",
            "pip",
            "sync",
            "--python",
            ".venv/bin/python",
            "--default-index",
            mirror,
            UV_MIRROR_REQ,
        ],
        [
            "uv",
            "pip",
            "install",
            "--python",
            ".venv/bin/python",
            "--default-index",
            mirror,
            "--no-deps",
            "-e",
            ".",
        ],
    ]
    return [([*argv[:3], "--offline", *argv[3:]], argv) for argv in steps]


class TokenLimit(BaseModel):
    """The most tokens one person's requests may use on the service's own agent
    accounts and model APIs in a rolling day, week (7 days), and month (30 days);
    ``None`` is no limit. Their own agent accounts and model APIs never count."""

    model_config = ConfigDict(extra="forbid")

    daily_tokens: int | None = Field(default=None, ge=0)
    weekly_tokens: int | None = Field(default=None, ge=0)
    monthly_tokens: int | None = Field(default=None, ge=0)

    def windows(self) -> list[tuple[str, int]]:
        """The limits set, as ``(window, tokens)``: ``day``, ``week``, ``month``."""
        return [
            (window, cap)
            for window, cap in (
                ("day", self.daily_tokens),
                ("week", self.weekly_tokens),
                ("month", self.monthly_tokens),
            )
            if cap is not None
        ]


class TokenLimits(BaseModel):
    """Per-person token limits: ``default`` for everyone, and ``people`` by login,
    each replacing the default whole (``{}`` is unlimited for that person). With
    nothing set, nobody is limited."""

    model_config = ConfigDict(extra="forbid")

    default: TokenLimit = Field(default_factory=TokenLimit)
    people: dict[str, TokenLimit] = Field(default_factory=dict)

    @field_validator("people")
    @classmethod
    def _logins(cls, people: dict[str, TokenLimit]) -> dict[str, TokenLimit]:
        for login in people:
            if not login.strip() or login.startswith("@") or " " in login:
                raise ValueError(f"{login!r} is not a login")
        return people

    def for_login(self, login: str) -> TokenLimit:
        """``login``'s limit: their own entry (logins compared without case), else
        the default."""
        mine = {k.lower(): v for k, v in self.people.items()}.get(login.lower())
        return mine if mine is not None else self.default


# -- the document ------------------------------------------------------------------


class ServiceConfig(BaseModel):
    """``config/service.yaml``. Every section is optional and only says what differs
    from the defaults."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    schema_version: int = Field(default=SETTINGS_SCHEMA, alias="schema")
    default_agent: str | None = None
    """The agent every task kind tries first; unset keeps the one chosen during
    setup. See ``effective_routing``."""
    agents: dict[str, dict[str, Any]] = Field(default_factory=dict)
    """Per agent, the fields that differ from its defaults (``RuntimeConfig``)."""
    providers: dict[str, Provider] = Field(default_factory=dict)
    routing: dict[str, dict[str, Any]] = Field(default_factory=dict)
    """Per task kind, the route fields that differ from the code's defaults. A
    repository's own profile can still override them for that repository."""
    system: SystemSettings = Field(default_factory=SystemSettings)
    labs: dict[str, LabMachine] = Field(default_factory=dict)
    """Test machines by name (design 5.10)."""
    token_limits: TokenLimits = Field(default_factory=TokenLimits)
    """How many tokens each person's requests may use on the service's agents."""


class SettingsStatus(BaseModel):
    """Whether the settings in the memory repo are what the service runs."""

    applied: bool = True
    problems: list[str] = Field(default_factory=list)
    """Why the newest document was not applied; the previous settings stay in force."""
    loaded_at: datetime | None = None


class SecretInfo(BaseModel):
    """What the dashboard may know about a secret: never its value."""

    name: str
    configured: bool
    source: Literal["dashboard", "host", "missing"] = "missing"
    updated_at: datetime | None = None
    updated_by: str | None = None


def _where(loc: tuple[Any, ...]) -> str:
    return ".".join(str(part) for part in loc) or "settings"


def parse_settings(text: str | None) -> ServiceConfig:
    """Parse ``config/service.yaml``.

    Raises:
        SettingsError: The YAML is malformed or a field has the wrong shape.
    """
    if not text or not text.strip():
        return ServiceConfig()
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise SettingsError([f"not valid YAML: {e}"]) from e
    if data is None:
        return ServiceConfig()
    if not isinstance(data, dict):
        raise SettingsError(["the settings must be a mapping of sections"])
    version = data.get("schema", SETTINGS_SCHEMA)
    if version != SETTINGS_SCHEMA:
        raise SettingsError([f"unknown settings schema {version}"])
    try:
        return ServiceConfig.model_validate(data)
    except ValidationError as e:
        raise SettingsError(
            [f"{_where(err['loc'])}: {err['msg']}" for err in e.errors()]
        ) from e


def parse_legacy_runtimes(text: str | None) -> dict[str, dict[str, Any]]:
    """The ``runtimes`` mapping of the older ``config/runtimes.yaml``."""
    if not text:
        return {}
    data = yaml.safe_load(text) or {}
    runtimes = data.get("runtimes") if isinstance(data, dict) else None
    return dict(runtimes or {})


def effective_agents(
    config: ServiceConfig, legacy: Mapping[str, Mapping[str, Any]] | None = None
) -> dict[str, RuntimeConfig]:
    """Every agent with its defaults, then ``runtimes.yaml``, then ``service.yaml``."""
    names = set(legacy or {}) | set(config.agents)
    overrides = {
        name: {**dict((legacy or {}).get(name, {})), **config.agents.get(name, {})}
        for name in names
    }
    return merge_configs(overrides)


EFFORTS = ("minimal", "low", "medium", "high", "xhigh", "max")
"""Reasoning levels an agent's ``effort`` may name; each adapter maps them to its
CLI's own (the Settings page offers only the levels the CLI reports)."""

KEEPS_OWN_PRIMARY = frozenset({"verify"})
"""Task kinds whose default route ignores the default agent: verification looks for
a second opinion from another agent, and reaches the default agent through its
fallbacks when no other is installed."""


def effective_routing(
    defaults: Mapping[str, Route],
    config: ServiceConfig,
    host_default_agent: str | None = None,
) -> dict[str, Route]:
    """The code's default routes, led by the default agent, with the settings' route
    changes laid over them.

    The default agent is ``config.default_agent``, else ``host_default_agent`` (the
    one chosen during setup). It becomes the primary of every default route except
    those in ``KEEPS_OWN_PRIMARY``, and the route's own primary its first fallback.
    A route in ``config.routing``, and a repository's profile, still win.
    """
    out = {name: route.model_copy(deep=True) for name, route in defaults.items()}
    agent = config.default_agent or host_default_agent
    if agent:
        for task, route in out.items():
            if task in KEEPS_OWN_PRIMARY or route.primary == agent:
                continue
            order = [route.primary, *route.fallback]
            route.fallback = [name for name in order if name != agent]
            route.primary = agent
            route.model = None
    for task, changes in config.routing.items():
        base = out[task].model_dump() if task in out else {}
        out[task] = Route.model_validate({**base, **changes})
    return out


_INTERPRETERS = frozenset(
    {"python", "python3", "bash", "sh", "zsh", "node", "perl", "ruby", "deno", "bun"}
)
_RUNNERS = frozenset(
    {
        "uv", "uvx", "pip", "pip3", "npm", "npx", "yarn", "pnpm", "make", "cargo",
        "go", "pytest", "tox", "nox", "sudo", "env", "xargs", "timeout", "nice",
        "docker", "kubectl", "ssh", "curl", "wget", "git",
    }
)  # fmt: skip
"""Commands that run a project's code, reach the network, or run another command,
whatever follows them: never approved by prefix. Git has its own read rules."""


def approve_command_problems(command: str) -> list[str]:
    """Why ``command`` may not be approved without asking; empty when it may."""
    if any(ch in command for ch in (";", "&", "|", ">", "<", "`", "$(", "\n")):
        return ["it has shell syntax; list a single command"]
    try:
        words = shlex.split(command)
    except ValueError as e:
        return [f"it does not parse: {e}"]
    if not words:
        return ["it is empty"]
    name = words[0].rsplit("/", 1)[-1]
    if name in _RUNNERS:
        return [f"{name} runs other code or reaches outside the checkout"]
    if name in _INTERPRETERS and (len(words) < 2 or words[1].startswith("-")):
        return [f"{name} needs the script it runs, such as {name} path/to/script"]
    return []


def _provider_binding_problems(
    prefix: str,
    adapter: str,
    provider_id: str,
    model: str | None,
    quick_model: str | None,
    providers: Mapping[str, Provider],
) -> list[str]:
    """Validate that ``provider_id``, ``model``, and ``quick_model`` fit ``adapter``."""
    problems: list[str] = []
    provider = providers.get(provider_id)
    if provider is None:
        return [f"{prefix}.provider: there is no provider named {provider_id!r}"]
    allowed = PROVIDER_PROTOCOLS.get(adapter, frozenset())
    effective_model = model or (provider.model_ids[0] if provider.models else None)
    if (
        protocol_for(adapter, provider.protocol, provider.model(effective_model))
        is None
    ):
        can = ", ".join(sorted(allowed)) or "no custom provider"
        problems.append(
            f"{prefix}: {adapter} cannot use a {provider.protocol} "
            f"provider (it supports {can})"
        )
    if model is None and not provider.models:
        problems.append(
            f"{prefix}: name a model, or list models on provider {provider_id!r}"
        )
    if quick_model and provider.models and quick_model not in provider.model_ids:
        problems.append(
            f"{prefix}.quick_model: provider {provider_id!r} has no model {quick_model!r}"
        )
    return problems


def check_settings(
    config: ServiceConfig,
    defaults: Mapping[str, Route],
    legacy: Mapping[str, Mapping[str, Any]] | None = None,
) -> list[str]:
    """Problems that keep ``config`` from running, each as one sentence. Empty when it fits."""
    problems: list[str] = []
    try:
        agents = effective_agents(config, legacy)
    except ValidationError as e:
        return [f"agents.{_where(err['loc'])}: {err['msg']}" for err in e.errors()]
    except ValueError as e:
        return [f"agents: {e}"]
    for pid in config.providers:
        if not PROVIDER_ID.match(pid):
            problems.append(
                f"providers.{pid}: ids are lowercase words joined by hyphens, such as my-gateway"
            )
    for name, agent in agents.items():
        schema = {o.key for o in options_of(agent.adapter)}
        raw = normalized(agent.adapter, agent.options)
        problems += [
            f"agents.{name}.options: {p}"
            for p in option_problems(
                agent.adapter, {k: v for k, v in raw.items() if k in schema}
            )
        ]
        if agent.adapter == "generic" and agent.enabled and not agent.command:
            problems.append(f"agents.{name}: the generic adapter needs a command")
        if agent.permissions == "bypass" and not can_bypass(agent):
            problems.append(
                f"agents.{name}: this CLI has no bypass mode; for the generic "
                "adapter, set bypass_args"
            )
        if agent.provider is not None:
            problems += _provider_binding_problems(
                f"agents.{name}",
                agent.adapter,
                agent.provider,
                agent.model,
                agent.quick_model,
                config.providers,
            )
        seen_accounts: set[str] = set()
        for i, acct in enumerate(agent.accounts):
            prefix = f"agents.{name}.accounts.{i} ({acct.id})"
            if acct.id in seen_accounts:
                problems.append(f"{prefix}: duplicate account id {acct.id!r}")
            seen_accounts.add(acct.id)
            if acct.effort is not None and acct.effort not in EFFORTS:
                problems.append(
                    f"{prefix}.effort: use one of {', '.join(EFFORTS)}, not {acct.effort!r}"
                )
            if acct.provider is not None:
                problems += _provider_binding_problems(
                    prefix,
                    agent.adapter,
                    acct.provider,
                    acct.model or agent.model,
                    acct.quick_model or agent.quick_model,
                    config.providers,
                )
    for name, machine in config.labs.items():
        problems += [f"labs.{name}: {p}" for p in machine_problems(name, machine)]
    if (
        config.system.self_improve_lab
        and config.system.self_improve_lab not in config.labs
    ):
        problems.append(
            "system.self_improve_lab: there is no test machine named "
            f"{config.system.self_improve_lab!r}"
        )
    for name, agent in agents.items():
        for i, command in enumerate(agent.approve_commands):
            problems += [
                f"agents.{name}.approve_commands.{i} ({command!r}): {p}"
                for p in approve_command_problems(command)
            ]
        if agent.effort is not None and agent.effort not in EFFORTS:
            problems.append(
                f"agents.{name}.effort: use one of {', '.join(EFFORTS)}, not {agent.effort!r}"
            )
    if config.default_agent is not None:
        if config.default_agent not in agents:
            problems.append(
                f"default_agent: there is no agent named {config.default_agent!r}"
            )
        elif not agents[config.default_agent].enabled:
            problems.append(
                f"default_agent: agent {config.default_agent!r} is disabled"
            )
    known_tasks = {str(k) for k in TaskKind}
    for task in config.routing:
        if task not in known_tasks:
            problems.append(f"routing.{task}: there is no task kind with that name")
    try:
        routes = effective_routing(defaults, config)
    except ValidationError as e:
        return problems + [
            f"routing.{_where(err['loc'])}: {err['msg']}" for err in e.errors()
        ]
    for task, route in routes.items():
        if task not in config.routing:
            continue
        for role, name in [
            ("primary", route.primary),
            *[("fallback", n) for n in route.fallback],
            *([("verifier", route.verifier)] if route.verifier else []),
        ]:
            if name not in agents:
                problems.append(
                    f"routing.{task}.{role}: there is no agent named {name!r}"
                )
            elif role == "primary" and not agents[name].enabled:
                problems.append(f"routing.{task}.primary: agent {name!r} is disabled")
    return problems


SSH_USER = re.compile(r"^[A-Za-z_][A-Za-z0-9._-]*$")
SSH_JUMP = re.compile(
    r"^(?:[A-Za-z0-9._-]+@)?[A-Za-z0-9][A-Za-z0-9._-]*(?::[0-9]{1,5})?$"
)
SSH_KEY_PATH = re.compile(r"^[~/A-Za-z0-9._][~/A-Za-z0-9._+@-]*$")
SSH_KEYWORDS = {
    "hostname": "host",
    "user": "user",
    "port": "port",
    "proxyjump": "proxy_jump",
    "identityfile": "identity_file",
}
"""The ``~/.ssh/config`` keywords a machine's connection may use, and their fields.
Others are refused: ``ProxyCommand``, ``LocalCommand``, ``KnownHostsCommand``, and
``Match exec`` run commands on the service's host."""
_SSH_LINE = re.compile(r"^(\S+?)(?:\s*=\s*|\s+)(.*)$")


def parse_ssh_config(text: str) -> tuple[dict[str, Any], list[str]]:
    """The connection fields of an ``~/.ssh/config``-style entry for one machine
    (``Host`` names it and is otherwise ignored; ``HostName``, ``User``, ``Port``,
    ``ProxyJump``, ``IdentityFile``), and the problems that keep it from being used."""
    fields: dict[str, Any] = {}
    problems: list[str] = []
    hosts = 0
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        match = _SSH_LINE.match(line)
        if match is None:
            problems.append(f"{line!r}: write a keyword and its value")
            continue
        keyword, value = match.group(1), match.group(2).strip().strip('"')
        if keyword.lower() == "host":
            hosts += 1
            if hosts > 1:
                problems.append("write one Host entry per machine")
            continue
        field_name = SSH_KEYWORDS.get(keyword.lower())
        if field_name is None:
            problems.append(
                f"{keyword} is not supported: a machine uses HostName, User, Port, "
                "ProxyJump, and IdentityFile"
            )
            continue
        if not value:
            problems.append(f"{keyword} needs a value")
            continue
        if field_name == "port":
            if not value.isdigit() or not 0 < int(value) < 65536:
                problems.append(f"Port {value!r} is not a port number")
                continue
            fields["port"] = int(value)
        else:
            fields[field_name] = value
    return fields, problems


def ssh_config_text(name: str, machine: LabMachine) -> str:
    """``machine``'s connection as an ``~/.ssh/config`` entry, for editing."""
    lines = [f"Host {name}"]
    for keyword, value in (
        ("HostName", machine.host),
        ("User", machine.user),
        ("Port", machine.port),
        ("ProxyJump", machine.proxy_jump),
        ("IdentityFile", machine.identity_file),
    ):
        if value:
            lines.append(f"  {keyword} {value}")
    return "\n".join(lines)


def machine_problems(name: str, machine: LabMachine) -> list[str]:
    """Why ``machine`` cannot be used as configured."""
    out = []
    if not MACHINE_NAME.match(name):
        out.append("names are lowercase words joined by hyphens, such as gpu-01")
    if machine.transport == "ssh" and not SSH_DESTINATION.match(machine.host or name):
        out.append(
            "HostName must be an address, a host name, or an alias (user@host also "
            "works), without spaces or a leading '-'"
        )
    if machine.transport == "ssh":
        if machine.user is not None and not SSH_USER.match(machine.user):
            out.append(f"User {machine.user!r} is not a login name")
        jumps = (machine.proxy_jump or "").split(",") if machine.proxy_jump else []
        for jump in jumps:
            if not SSH_JUMP.match(jump.strip()):
                out.append(
                    f"ProxyJump {jump.strip()!r} must be [user@]host[:port], several "
                    "separated by commas"
                )
        if machine.identity_file is not None and not SSH_KEY_PATH.match(
            machine.identity_file
        ):
            out.append(
                f"IdentityFile {machine.identity_file!r} must be a path on the "
                "service's host, without spaces"
            )
    workdir = machine.workdir.strip()
    if not workdir or ".." in workdir.split("/") or "\n" in workdir:
        out.append("workdir must be a plain path without '..'")
    elif workdir.rstrip("/") in ("", "~", "/", "/tmp", "/home", "/root"):
        out.append("workdir must be a folder of its own, not / or a home or /tmp")
    for pattern in machine.forbid:
        try:
            re.compile(pattern)
        except re.error as e:
            out.append(f"forbid pattern {pattern!r} is not a regular expression ({e})")
    for repo in machine.repos:
        if not re.match(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", repo):
            out.append(f"repos: {repo!r} is not owner/name")
    if machine.owner is not None or machine.ssh_config is not None:
        out.append(
            "owner and ssh_config belong to a person's own machine, which they add "
            "under My test machines"
        )
    return out


def personal_machine_problems(name: str, machine: LabMachine) -> list[str]:
    """Why a person's own machine cannot be used as they gave it: as a shared one,
    reached over SSH, through jump hosts or not, with the key the service made for
    them and none of its own."""
    out = [
        p
        for p in machine_problems(
            name, machine.model_copy(update={"owner": None, "ssh_config": None})
        )
        if not p.startswith("owner and ssh_config")
    ]
    if machine.transport != "ssh":
        out.append("a machine of your own is reached over SSH")
    if machine.identity_file:
        out.append(
            "a machine of your own is reached with the key the service made for you: "
            "no IdentityFile"
        )
    if machine.repos:
        out.append("a machine of your own serves every repository you work on")
    return out


def can_bypass(agent: RuntimeConfig) -> bool:
    """Whether the CLI has a mode that skips its permission checks."""
    return agent.adapter != "generic" or bool(agent.bypass_args)


def secret_names(config: ServiceConfig) -> list[str]:
    """Every secret the providers name."""
    return sorted({p.api_key for p in config.providers.values() if p.api_key})


def settings_diff(before: str | None, after: str | None) -> str:
    """A unified diff of two versions of the settings document."""
    return "".join(
        difflib.unified_diff(
            (before or "").splitlines(keepends=True),
            (after or "").splitlines(keepends=True),
            fromfile=f"a/{SETTINGS_PATH}",
            tofile=f"b/{SETTINGS_PATH}",
        )
    )


class UserToken(BaseModel):
    """A maintainer's own GitHub token, kept on the host so the reviews they approve
    can be posted as them. Never shown, logged, or put in a prompt."""

    token: str = Field(repr=False)
    refresh_token: str | None = Field(default=None, repr=False)
    """Only on tokens kept from the removed GitHub App sign-in, which expire."""
    expires_at: datetime | None = None
    source: Literal["oauth", "device", "gh", "token"] = "gh"
    """How the person signed in: ``gh``; the others name removed sign-ins whose
    tokens may still be in ``user-tokens.json``."""
    updated_at: datetime | None = None
