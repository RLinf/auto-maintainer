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

"""The service: application components wired over a set of adapters.

This module never imports an adapter. ``app.py`` builds real adapters and
``testing.harness`` builds fakes; both hand them to ``Service``.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import functools
import logging
import os
import shutil
import stat
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .actuator.context import ExecContext, LabRunner
from .actuator.executor import Actuator
from .actuator.lab_sessions import LabSessions
from .actuator.pipeline import ActionPipeline
from .domain.access import (
    ACCESS_PATH,
    AccessConfig,
    Effective,
    Facts,
    Grant,
    PeopleRole,
    ServiceUse,
    parse_access,
    resolve,
)
from .domain.actions import (
    Action,
    ActionKind,
    ActionStatus,
    MemoryChangePayload,
    make_action,
)
from .domain.agents import AgentInstall, AgentLogin, AgentQuota
from .domain.ci_notify import ci_notify_key
from .domain.clock import Clock
from .domain.events import Event, EventKind
from .domain.feishu_prefs import (
    FEISHU_SELF_IMPROVE_GROUPS_KEY,
    allows_notification,
    feishu_user_prefs_key,
    parse_feishu_user_prefs,
    pref_is_zh,
)
from .domain.labs import owns
from .domain.memory import (
    MemoryChange,
    MemoryChangeState,
    Tier,
    lock_path,
    profile_path,
    repo_dir,
)
from .domain.permissions import Permission
from .domain.ports import (
    AgentInstaller,
    AgentRunner,
    BranchPublisher,
    CiProvider,
    FeishuPort,
    ForgeReader,
    ForgeWriter,
    LabHost,
    MemoryStore,
    Notifier,
    PersonalAgents,
    Sandbox,
    ScopeGrant,
    SecretStore,
    ServiceAccountHomes,
    ServiceUpdater,
    Store,
    UserTokens,
    Workspace,
)
from .domain.profile import Route
from .domain.progress import (
    AGENT_SESSION_PREFIX,
    JOB_WORKDIR_PREFIX,
    RESUMABLE_PLAYBOOKS,
    JobInstruction,
    job_instructions_key,
    job_workdir_key,
)
from .domain.records import (
    AuditEntry,
    ChatMessage,
    ChatThread,
    Job,
    JobStatus,
    RepoRecord,
)
from .domain.run_ci import service_pr_ci, service_pr_merge_blocker
from .domain.secrets import find_secrets, redact_secrets
from .domain.service_watch import (
    SERVICE_WATCH_STATE_KEY,
    build_feishu_service_deploy_card,
    build_feishu_service_pr_card,
    parse_service_watch_state,
    record_notified_pr,
)
from .domain.settings import (
    DEFAULT_SERVICE_ACCOUNT,
    KEEPS_OWN_PRIMARY,
    LEGACY_RUNTIMES_PATH,
    SETTINGS_PATH,
    LabMachine,
    ProviderBinding,
    RuntimeConfig,
    ServiceConfig,
    SettingsError,
    SettingsStatus,
    UserToken,
    check_settings,
    effective_agents,
    effective_routing,
    is_service_account_key,
    parse_legacy_runtimes,
    parse_service_account_key,
    parse_settings,
    service_account_key,
)
from .domain.snapshot import PrSnapshot, PrState, RepoInfo, ReviewEventState
from .engine.bus import EventBus
from .engine.engine import Engine
from .engine.ledger import TokenLedger
from .engine.poller import Poller
from .engine.progress import JobProgress
from .engine.questions import QuestionDesk
from .engine.scheduler import Scheduler
from .playbooks import all_playbooks
from .playbooks.base import (
    CiReader,
    LabStatus,
    MemoryReader,
    Playbook,
    PlaybookContext,
    ServiceInfo,
    author_is_team,
)
from .playbooks.dispatch_plan import load_digest_config
from .playbooks.feishu_notify import resolve_user_feishu_target
from .playbooks.prompts import told_block
from .playbooks.requests import review_request
from .playbooks.review_session import (
    REPRODUCTION_BRIEF_CHARS,
    REVIEW_REPRODUCTION,
    effective_reproduce_mode,
    review_reproduction_event,
)
from .profiles.gate import OWNER_APPROVAL, ConfigGate, GateDecision
from .profiles.governance import GovernanceRecords
from .profiles.knowledge import Knowledge
from .profiles.layers import ProfileError, content_hash
from .profiles.loader import ProfileLoader
from .profiles.lock import parse_lock
from .profiles.packs import PackLibrary
from .profiles.service import ProfileService

log = logging.getLogger(__name__)

INSTALL_LINES = 12
LATEST_MAX_AGE = timedelta(hours=6)
"""How long a lookup of an agent CLI's latest version is reused."""
"""How many of an installer's last lines of output the Settings page shows."""
SIGNED_IN_SECONDS = 60
VIEW_CACHE_SECONDS = 300
"""How long the dashboard's views reuse a repository's settings and CODEOWNERS."""
ACCESS_SECONDS = 60.0
"""How long a person's role and permissions are reused (``Service.access_for``): a
change of ``config/access.yaml`` or the People record drops them at once; one on
the forge shows on the first view after this."""
VIEW_STALE_LIMIT = 1800.0
"""The oldest kept value a page still gets at once while it is read again behind the
page: a view's forge reads (``Service.view_cached``), and agents' sign-in and quota
readings. A page waits on the forge or an agent's CLI only for what it never read, or
read longer ago than this; what the service acts on reads live."""
_CODE_PR_ACTIONS = frozenset(
    {ActionKind.CODE_PR, ActionKind.CODE_UPDATE, ActionKind.CODE_MERGE}
)
"""Actions that open, update, or merge a PR on ``code_repo``: each drops the
``service_prs`` view cache at once so the Service page shows the new state."""
WARM_DELAY_SECONDS = 10.0
"""How long after a start the service reads again what the dashboard's first pages
would wait for (``Service.warm_views``)."""
WARM_INTERVAL_SECONDS = 600.0
"""How often ``_warm_views_loop`` refreshes warm views in the background so pages
never hit the 30-minute cold-cache cliff."""
WARM_PERM_REFRESH = timedelta(minutes=7)
"""How old a cached user/reviewer permission must be before ``warm_views`` refreshes it."""
WARM_USERS_SINCE = timedelta(days=1)
"""Whose views are warmed at a start: people the dashboard served this recently."""
"""How long whether an agent CLI is signed in is shown before it is asked again."""
QUOTA_SECONDS = 300
"""How long an agent's quota reading is shown before its CLI is asked again."""
QUOTA_WAIT_SECONDS = 3.0
"""How long a page waits for an agent's first quota reading; the CLI may take half a
minute or time out, and the reading shows on a later load."""
QUOTA_FRESH_SECONDS = 30
"""The youngest reading a request for a fresh one still gets, so that asking again
and again does not run the CLI every time."""


SCOPE_REQUEST_GAP = timedelta(minutes=30)
"""How long after asking for a scope the service waits before it asks again on its
own; the owner may ask again at any time."""

JOBS_KEPT = timedelta(days=2)
"""How long a finished bookkeeping job (the ``io`` pool: hygiene, scans, drift, the
schedulers' ticks; thousands a day, most ending unchanged) stays in the store
(``Service.clean_disk``). Each such job's key holds its event's id or its day, so
none stops a later run once gone; a slash command's is its comment's, and stays."""

JOBS_KEPT_ALWAYS = frozenset({"commands"})

CONVERSATION_IDLE = timedelta(days=7)
"""A conversation without a message for this long gives up its working folder; its
next message starts a new checkout and a new session (``Service.clean_disk``)."""

SETTLE_SECONDS = (10.0, 30.0, 90.0)
"""Seconds after an action that wrote to a PR at which the service reads it again:
the forge shows some effects only a moment after the write returns (an approval in
the PR's review decision, runs moving from waiting to running)."""


@dataclass
class Adapters:
    forge: ForgeReader
    """Reader for playbooks and the poller (may cache snapshots)."""
    actuator_reader: ForgeReader
    """Uncached reader the actuator uses to refuse stale actions."""
    writer: ForgeWriter
    ci: CiProvider
    memory: MemoryStore
    store: Store
    agents: AgentRunner
    workspace: Workspace
    sandbox: Sandbox
    notifier: Notifier
    clock: Clock
    labs: dict[str, LabHost] = field(default_factory=dict)
    lab_runner: LabRunner | None = None
    publisher: BranchPublisher | None = None
    """Pushes self-improvement branches to the code repo (actuator only)."""
    updater: ServiceUpdater | None = None
    """Moves the service's own checkout to a new commit."""
    secrets: SecretStore | None = None
    """Values of the secrets the service settings name (providers' API keys)."""
    reconfigure: (
        Callable[
            [dict[str, RuntimeConfig], dict[str, ProviderBinding]], Awaitable[None]
        ]
        | None
    ) = None
    """Rebuilds the agent runtimes for new settings; supplied by the composition root."""
    user_tokens: UserTokens | None = None
    """Signed-in maintainers' own GitHub tokens, for posting reviews as them."""
    grant_scopes: Callable[[str | None, list[str]], ScopeGrant] | None = None
    """A request adding scopes to the service's sign-in on ``repo``'s forge."""
    forget_token: Callable[[str | None], None] | None = None
    """Read the service's sign-in on ``repo``'s forge again at its next use."""
    writer_for_user: (
        Callable[[str, UserToken], Awaitable[ForgeWriter | None]] | None
    ) = None
    """A forge writer acting as a person with their token (refreshing it when it
    expired and can be refreshed), or ``None`` when the token no longer works."""
    publisher_for_user: (
        Callable[[str, UserToken], Awaitable[BranchPublisher | None]] | None
    ) = None
    """A branch publisher pushing as a person with their token, for fix PRs."""
    people: PersonalAgents | None = None
    """Each person's own agent accounts (``store/people.py``)."""
    service_accounts: ServiceAccountHomes | None = None
    """Isolated CLI homes for service backup accounts (``store/service_accounts.py``)."""
    installer: AgentInstaller | None = None
    """Installs agent CLIs on this host when the owner of the service asks."""
    background: list[Any] = field(default_factory=list)
    """Pieces that run alongside the service, each with ``start`` and ``stop`` (the
    agents' sandbox and its GitHub read proxy)."""
    agent_sandbox: Any = None
    """The agents' sandbox control (``describe``, ``configure``) for the Settings
    page; ``None`` where the composition root gives none."""
    cleanup: Callable[[frozenset[Path]], Awaitable[None]] | None = None
    """Removes what the service no longer needs on disk (old run folders, the agent
    CLIs' old sessions, checkouts nothing uses), keeping the checkouts it is given."""
    feishu: FeishuPort | None = None
    """Feishu/Lark document reader and card sender (``notify/feishu.py``)."""


@dataclass
class ServiceSettings:
    login: str
    identities: set[str]
    routing: dict[str, Route]
    defaults_profile: dict[str, Any]
    skills_dir: Path
    scratch_dir: Path
    defaults_governance: dict[str, Any] = field(default_factory=dict)
    """The skeleton of a repository's governance record
    (``config/defaults/governance.yaml``)."""
    pack_dirs: list[Path] = field(default_factory=list)
    extra_packs: dict[str, str] = field(default_factory=dict)
    host_overrides: dict[str, dict[str, Any]] = field(default_factory=dict)
    schedules: dict[str, str] = field(default_factory=dict)
    pools: dict[str, int] = field(
        default_factory=lambda: {"io": 8, "agent": 3, "lab": 1, "quality": 2}
    )
    dev_mode: bool = False
    write_caps: tuple[int, int] = (300, 100)
    code_repo: str | None = None
    poll_seconds: int = 120
    default_agent: str | None = None
    """The agent chosen during setup (``local.yaml``); the service settings override it."""
    operators: set[str] = field(default_factory=set)
    base_url: str | None = None
    """Where the dashboard is reached, for links in alerts."""
    code_branch: str = "main"
    owner: str | None = None
    """The one person who owns this deployment (``local.yaml``); see
    ``ConfigGate.check_service``."""
    confirm_deploy_after: float = 60.0
    """Seconds of running before a fresh deploy counts as healthy (no rollback)."""
    settle_seconds: tuple[float, ...] = SETTLE_SECONDS
    """Seconds after an action that wrote to a PR at which the service reads it again."""
    sandbox_repo: str | None = None
    """In dev mode, the only repository the service serves and may act on."""
    standby: bool = False
    """Another host serves the same repositories: forge writes nobody approved are
    recorded, not made (``local.yaml``)."""
    lab_socket: Path | None = None
    """Where reproductions' agents reach their sessions on test machines."""
    pypi_mirror: str | None = None
    """PyPI simple index URL for Python dependencies; host env default, overridden by
    ``system.pypi_mirror`` in ``config/service.yaml``."""


class Service:
    def __init__(
        self,
        adapters: Adapters,
        settings: ServiceSettings,
        playbooks: list[Playbook] | None = None,
    ) -> None:
        self.a = adapters
        self._quotas: dict[str, AgentQuota] = {}
        self._quota_reads: dict[str, asyncio.Future[AgentQuota | None]] = {}
        self._poll_again: set[str] = set()
        """Repositories a poll was asked for while one ran (``poll_now``)."""
        self._quota_tried: dict[str, datetime] = {}
        """Each agent's last quota reading (``agent_quota``)."""
        self.logins: dict[str, Any] = {}
        """Agent sign-ins started from the dashboard, by id (``agents/login.py``)."""
        self._signed_in: dict[tuple[str, str | None], tuple[datetime, bool | None]] = {}
        self._signed_in_reads: dict[
            tuple[str, str | None], asyncio.Future[bool | None]
        ] = {}
        self._code_watch_lock = asyncio.Lock()
        self._views: dict[tuple[str, ...], tuple[datetime, Any]] = {}
        self._views_max = 1024
        self._views_dropped: dict[str, int] = {}
        """Per view kind (``key[0]``), how many times ``forget_views`` dropped kept
        views of that kind: a read of that kind that started before a drop keeps
        nothing, without cancelling or discarding in-flight reads of other kinds."""
        self._view_reads: dict[tuple[str, ...], asyncio.Future[Any]] = {}
        self._view_read_gen: dict[tuple[str, ...], int] = {}
        self._permission_reads: dict[tuple[str, str], asyncio.Future[Any]] = {}
        self.installs: dict[str, AgentInstall] = {}
        self.latest: dict[str, dict[str, Any]] = {}
        """Per agent CLI the dashboard installs: its latest version (or why it could
        not be read) and when that was read (``latest_versions``)."""
        """The latest install of each agent CLI asked for since the service started."""
        self._install_tasks: set[asyncio.Task[None]] = set()
        self._background_tasks: set[asyncio.Task[None]] = set()
        self.settle_seconds: tuple[float, ...] = settings.settle_seconds
        """When to read a PR again after an action wrote to it (an approval, a
        label, a rerun): the forge shows the effect a little after the call returns,
        so the read at once can miss it."""
        self.settings = settings
        self.store = adapters.store
        self.clock = adapters.clock
        self.knowledge = Knowledge(adapters.memory)
        self.governance = GovernanceRecords(
            adapters.memory, settings.defaults_governance
        )
        self.packs = PackLibrary.from_dirs(
            *settings.pack_dirs, extra=settings.extra_packs
        )
        self.loader = ProfileLoader(
            adapters.forge,
            adapters.memory,
            self.packs,
            settings.defaults_profile,
            settings.host_overrides,
        )
        self.gate = ConfigGate(
            adapters.actuator_reader,
            settings.identities | {settings.login},
            maintainers=self.governance.maintainers_of,
        )
        self.profiles = ProfileService(
            self.loader,
            adapters.memory,
            adapters.store,
            adapters.forge,
            self.gate,
            adapters.clock,
        )
        self.bus = EventBus()
        self.default_routing = {
            k: v.model_copy(deep=True) for k, v in settings.routing.items()
        }
        """The code's default routes (``config/defaults/routing.yaml``), before settings."""
        self.host_values = {
            "poll_seconds": settings.poll_seconds,
            "write_caps": settings.write_caps,
            "default_agent": settings.default_agent,
            "agent_slots": settings.pools.get("agent", 3),
            "pypi_mirror": settings.pypi_mirror,
        }
        self.service_config = ServiceConfig()
        """The settings in force, from ``config/service.yaml``."""
        self.settings_status = SettingsStatus(applied=True)
        self.access = AccessConfig()
        """Who may do what, from ``config/access.yaml`` (design 2.7)."""
        self.access_problem: str | None = None
        """Why the stored ``config/access.yaml`` is not in force, when it is not."""
        self.closing = asyncio.Event()
        """Set when shutdown begins; the dashboard's live streams end on it."""
        self.restart_requested = asyncio.Event()
        """Set after a deploy; ``am serve`` then exits for its supervisor to restart it."""
        self._confirming: asyncio.Task[None] | None = None
        self._warming: asyncio.Task[None] | None = None
        self.turn_resumers: list[Callable[[ChatThread], Awaitable[bool]]] = []
        """Who takes up a conversation's turn a restart cut off (the dashboard's
        conversations about a review or a change, ``web/review_talk.py``): each
        returns whether it took the thread; any other gets ``end_cut_off_turns``'s
        note."""
        self._polls: dict[str, asyncio.Task[None]] = {}
        """Polls started because a repository's approved profile changed, by repository."""
        self._scope_grant: ScopeGrant | None = None
        self._scope_record: dict[str, Any] | None = None
        self._checks: dict[str, asyncio.Task[None]] = {}
        """Full reads of every open PR of a repository a person asked for."""
        self._check_progress: dict[str, dict[str, int]] = {}
        """How far each of ``_checks`` got: PRs ``done`` of ``total`` (0 while it
        still lists them)."""
        self.questions = QuestionDesk(
            adapters.store,
            self.bus,
            adapters.notifier,
            adapters.clock,
            channel_for=self._question_channel,
            dashboard_url=settings.base_url,
        )
        adapters.agents.bind_questions(self.questions)
        self.machines: dict[str, LabMachine] = {}
        """Test machines: the service settings' and everyone's own
        (``LabMachine.owner``); playbooks read this same dict."""
        self._shared_machines: dict[str, LabMachine] = {}
        """The service settings' test machines alone."""
        self.progress = JobProgress(adapters.store, self.bus, adapters.clock)
        """What agents do in each job, for the dashboard's live view."""
        adapters.agents.bind_progress(self.progress.observe)
        if hasattr(adapters.agents, "signed_in_check"):
            # An agent its account is not signed in to, without a model provider,
            # is passed over: it would only fail.
            adapters.agents.signed_in_check = self.signed_in
        if hasattr(adapters.agents, "quota_check"):
            adapters.agents.quota_check = self.cached_quota
        if hasattr(adapters.agents, "after_service_run"):
            adapters.agents.after_service_run = self.refresh_quota_later
        self.ledger = TokenLedger(adapters.store, adapters.clock)
        """The tokens each person's requests used on the service's agents."""
        if hasattr(adapters.agents, "person_limit"):
            adapters.agents.person_limit = self.over_limit
        if hasattr(adapters.agents, "service_use"):
            adapters.agents.service_use = self.service_use
        self.exec = ExecContext(
            store=adapters.store,
            reader=adapters.actuator_reader,
            writer=adapters.writer,
            ci=adapters.ci,
            memory=adapters.memory,
            notifier=adapters.notifier,
            knowledge=self.knowledge,
            profiles=self.profiles,
            bus=self.bus,
            clock=adapters.clock,
            service_login=settings.login,
            labs=adapters.lab_runner,
            code_repo=settings.code_repo,
            code_branch=settings.code_branch,
            publisher=adapters.publisher,
            workspace=adapters.workspace,
            updater=adapters.updater,
            deploy_checks=lambda: self.service_config.system.deploy_checks or "local",
            is_owner=self._is_owner,
            request_restart=self.request_restart,
            writer_as=self.user_writer,
            publisher_as=self.user_publisher,
            lab_progress=self.progress.lab,
            lab_refusal=self.lab_refusal,
        )
        if adapters.lab_runner is not None and hasattr(
            adapters.lab_runner, "progress_sink"
        ):
            # A session adopted after a restart still shows its output to its job.
            adapters.lab_runner.progress_sink = self.progress.lab
        self.actuator = Actuator(self.exec)
        self.pipeline = ActionPipeline(
            adapters.store,
            self.profiles,
            self.knowledge,
            self.actuator,
            self.bus,
            adapters.clock,
            dev_mode=settings.dev_mode,
            write_caps=settings.write_caps,
            sandbox_repo=settings.sandbox_repo,
            service_login=settings.login,
            standby=settings.standby,
            signed_in=self.can_post_as,
        )
        self.info = ServiceInfo(
            started_at=adapters.clock.now(),
            login=settings.login,
            identities=settings.identities | {settings.login},
            routing=settings.routing,
            skills_dir=settings.skills_dir,
            dev_mode=settings.dev_mode,
            standby=settings.standby,
            sandbox_repo=settings.sandbox_repo,
            base_url=settings.base_url,
            owner=settings.owner,
            pack_skill_dirs=[],
            scratch_dir=settings.scratch_dir,
            code_repo=settings.code_repo,
            code_branch=settings.code_branch,
            machines=self.machines,
            lab_socket=settings.lab_socket,
            can_post_as=self.can_post_as,
            pypi_mirror=settings.pypi_mirror,
        )
        self.engine = Engine(
            adapters.store,
            playbooks if playbooks is not None else all_playbooks(),
            self.context_for,
            self.pipeline,
            self.profiles,
            self.bus,
            adapters.clock,
            settings.pools,
            serves=self.serves,
            on_job_ended=self._on_job_ended,
            can_start=self._can_start_playbook,
        )
        self.engine.on_change = lambda job: self.progress.changed(
            job.id, job.repo, job.number
        )
        self.bus.subscribe(self.engine.handle_event)
        self.bus.subscribe(self._settings_event)
        self.poller = Poller(
            adapters.forge,
            adapters.store,
            self.bus,
            self.profiles,
            adapters.clock,
            settings.login,
            serves=self.serves,
        )
        self.scheduler = Scheduler(
            settings.schedules,
            self.bus,
            adapters.clock,
            builtins={
                "reconcile": lambda: self.poller.poll_all(reconcile=True),
                "memory_sync": self.memory_sync,
                "disk_cleanup": self.clean_disk,
            },
            every_minute=[self.engine.tick],
            poll=self.poll_tick,
            poll_seconds=settings.poll_seconds,
        )

    async def poll_tick(self) -> int:
        """Periodic poll: refresh managed repositories, then check ``code_repo`` for
        new PRs and deployable commits."""
        count = await self.poller.poll_all()
        try:
            await self.watch_code_repo()
        except Exception:
            log.exception("watching code_repo failed")
        return count

    async def _code_repo_feishu_recipients(self, code_repo: str) -> list[str]:
        """Logins to notify on Feishu about ``code_repo`` PRs and deployable commits."""
        if self.settings.owner:
            return [self.settings.owner]
        recipients: list[str] = []
        seen: set[str] = set()
        try:
            collabs = await self.a.forge.list_collaborators(code_repo)
        except Exception:
            collabs = []
        for login, perm in collabs:
            if perm.at_least(Permission.ADMIN) and login.lower() not in seen:
                seen.add(login.lower())
                recipients.append(login)
        for login in sorted(self.settings.operators):
            if login.lower() not in seen:
                seen.add(login.lower())
                recipients.append(login)
        return recipients

    async def _send_code_watch_dms(
        self,
        recipients: list[str],
        build_card: Callable[[bool], dict[str, Any]],
    ) -> list[str]:
        """Send a localized Feishu DM for a ``code_repo`` update to eligible owners."""
        if self.a.feishu is None:
            return []
        today_iso = self.clock.now().date().isoformat()
        sent_to: list[str] = []
        seen_targets: set[str] = set()
        for login in recipients:
            target, is_ooo = await resolve_user_feishu_target(
                self.store, login, today_iso=today_iso
            )
            if not target or target in seen_targets:
                continue
            prefs = parse_feishu_user_prefs(
                await self.store.get_state(feishu_user_prefs_key(login))
            )
            if not allows_notification(prefs, "self_improve", is_ooo=is_ooo):
                continue
            card = build_card(pref_is_zh(prefs))
            try:
                if await self.a.feishu.send_user_card(target, card):
                    seen_targets.add(target)
                    sent_to.append(login)
            except Exception:
                log.warning(
                    "code_repo Feishu watch DM to %s failed", login, exc_info=True
                )
        return sent_to

    async def watch_code_repo(self) -> dict[str, Any]:
        """Check ``code_repo`` for newly opened PRs and newly available commits on its
        default branch, sending deduplicated Feishu DMs to the service owner."""
        code_repo = self.settings.code_repo
        if not code_repo or self.a.feishu is None or self.settings.standby:
            return {"skipped": "disabled"}
        if self.settings.dev_mode and self.settings.sandbox_repo != code_repo:
            return {"skipped": "dev mode"}
        feishu_status = await self.a.feishu.status()
        if not feishu_status.get("app_configured"):
            return {"skipped": "feishu app not configured"}
        recipients = await self._code_repo_feishu_recipients(code_repo)
        if not recipients:
            return {"skipped": "no recipients"}

        async with self._code_watch_lock:
            state = parse_service_watch_state(
                await self.store.get_state(SERVICE_WATCH_STATE_KEY)
            )
            before = state.model_copy(deep=True)
            base_url = str(self.settings.base_url or "").rstrip("/")
            notified_prs: list[int] = []
            deploy_notified_sha: str | None = None

            # 1. Newly opened PRs on code_repo (catches non-self-improve PRs and any
            # self-improve PR not already alerted via code.pr).
            try:
                open_prs = await self.a.forge.list_open_prs(code_repo)
            except Exception:
                log.warning(
                    "could not list open PRs on %s for Feishu watch",
                    code_repo,
                    exc_info=True,
                )
                open_prs = []
            if open_prs:
                recent_code_pr_cutoff = self.clock.now() - timedelta(minutes=10)
                recent_code_prs: set[int] = set()
                for act in await self.store.list_actions(
                    repo=code_repo,
                    kinds=[ActionKind.CODE_PR],
                    statuses=[ActionStatus.EXECUTED],
                    since=recent_code_pr_cutoff,
                    limit=50,
                ):
                    ext_pr = (
                        act.external_ref.get("pr")
                        if isinstance(act.external_ref, dict)
                        else None
                    )
                    if isinstance(ext_pr, int):
                        recent_code_prs.add(ext_pr)

                sent_burst = 0
                for pr in sorted(open_prs, key=lambda p: p.number):
                    if pr.number in state.notified_prs or pr.number in recent_code_prs:
                        continue
                    if sent_burst >= 5:
                        state = record_notified_pr(state, pr.number)
                        continue
                    ci = service_pr_ci(pr)
                    blocker = service_pr_merge_blocker(pr)
                    sent = await self._send_code_watch_dms(
                        recipients,
                        lambda zh, p=pr, c=ci, b=blocker: build_feishu_service_pr_card(
                            code_repo,
                            p,
                            ci_status=c.status,
                            ci_failed=c.failed,
                            ready_to_merge=b is None,
                            merge_blocker=b,
                            base_url=base_url,
                            zh=zh,
                        ),
                    )
                    if sent:
                        sent_burst += 1
                        notified_prs.append(pr.number)
                        state = record_notified_pr(state, pr.number)
                        await self.store.add_audit(
                            AuditEntry(
                                kind="service_watch",
                                repo=code_repo,
                                number=pr.number,
                                actor="service",
                                summary=(
                                    f"sent Feishu alert for new {code_repo}#{pr.number} "
                                    f"to {', '.join(sent)}"
                                ),
                                data={"kind": "pr", "recipients": sent},
                            )
                        )

            # 2. Newly available commits on code_repo's default branch waiting to deploy.
            if self.a.updater is not None:
                try:
                    upd = await self.a.updater.status(refresh=True)
                except Exception:
                    log.warning(
                        "could not read updater status for Feishu watch", exc_info=True
                    )
                    upd = None
                if upd is not None and not upd.error:
                    upstream = (upd.upstream_sha or "").strip()
                    running = (upd.running_sha or "").strip()
                    if (
                        upd.pending
                        and upstream
                        and upstream != running
                        and upstream != state.notified_deploy_sha
                    ):
                        already_deploying = any(
                            str(a.action.payload.get("sha") or "").strip() == upstream
                            for a in await self.store.list_actions(
                                repo=code_repo,
                                kinds=[ActionKind.SERVICE_DEPLOY],
                                statuses=[
                                    ActionStatus.QUEUED,
                                    ActionStatus.INTENT,
                                    ActionStatus.EXECUTED,
                                ],
                                limit=20,
                            )
                        )
                        if already_deploying:
                            state = state.model_copy(
                                update={"notified_deploy_sha": upstream}
                            )
                        else:
                            sent = await self._send_code_watch_dms(
                                recipients,
                                lambda zh, u=upd: build_feishu_service_deploy_card(
                                    code_repo,
                                    self.settings.code_branch,
                                    u,
                                    base_url=base_url,
                                    zh=zh,
                                ),
                            )
                            if sent:
                                deploy_notified_sha = upstream
                                state = state.model_copy(
                                    update={"notified_deploy_sha": upstream}
                                )
                                await self.store.add_audit(
                                    AuditEntry(
                                        kind="service_watch",
                                        repo=code_repo,
                                        actor="service",
                                        summary=(
                                            f"sent Feishu alert for {len(upd.pending)} deployable commit(s) "
                                            f"on {code_repo} ({upstream[:8]}) to {', '.join(sent)}"
                                        ),
                                        data={
                                            "kind": "deploy",
                                            "sha": upstream,
                                            "count": len(upd.pending),
                                            "recipients": sent,
                                        },
                                    )
                                )
                    elif (
                        not upd.pending
                        and running
                        and state.notified_deploy_sha != running
                    ):
                        state = state.model_copy(
                            update={"notified_deploy_sha": running}
                        )

            if state != before:
                await self.store.set_state(
                    SERVICE_WATCH_STATE_KEY, state.model_dump(mode="json")
                )
            return {
                "notified_prs": notified_prs,
                "deploy_notified_sha": deploy_notified_sha,
            }

    async def _on_job_ended(self, job_id: str, *, keep_resume: bool = False) -> None:
        """Close any lab sessions belonging to ``job_id`` once it reaches a
        terminal state, and release its kept checkout worktree and resume state
        unless ``keep_resume`` preserves them for manual resume."""
        if self.a.lab_runner is not None:
            await self.a.lab_runner.close_job_sessions(job_id)
        if keep_resume:
            return
        key = job_workdir_key(job_id)
        saved = await self.store.get_state(key)
        if isinstance(saved, dict) and saved.get("path"):
            await self.a.workspace.release(saved["path"])
            await self.store.set_state(key, None)
        await self.store.set_state(job_instructions_key(job_id), None)
        for sess_key in await self.store.get_states(
            prefix=f"{AGENT_SESSION_PREFIX}{job_id}:"
        ):
            await self.store.set_state(sess_key, None)

    async def job_instructions(self, job_id: str) -> list[JobInstruction]:
        """Steering instructions reviewers appended to ``job_id``."""
        raw = await self.store.get_state(job_instructions_key(job_id))
        if not isinstance(raw, list):
            return []
        out: list[JobInstruction] = []
        for item in raw:
            with contextlib.suppress(ValueError):
                out.append(JobInstruction.model_validate(item))
        return out

    async def steer_job(
        self,
        job: Job,
        by: str,
        text: str,
        *,
        deliver_live: bool = True,
        note: bool = True,
    ) -> dict[str, Any]:
        """Deliver a steering instruction to ``job``'s running agent when it is
        listening, or queue it for the job's next start or resume; always persisted
        so a later pause/resume or fresh fallback keeps it."""
        clean, removed = redact_secrets(text)
        clean = clean.strip()
        delivered = False
        if deliver_live and self.a.agents.listening(job.id):
            delivered = self.a.agents.tell(job.id, by, told_block(by, clean))
        item = JobInstruction(
            by=by,
            text=clean,
            at=self.clock.now(),
            delivered=delivered,
        )
        existing = await self.job_instructions(job.id)
        existing = [*existing, item][-50:]
        await self.store.set_state(
            job_instructions_key(job.id),
            [i.model_dump(mode="json") for i in existing],
        )
        if note and not delivered:
            await self.progress.note(
                job.id,
                job.repo,
                job.number,
                f"Queued instruction from {by}: {clean[:200]}",
            )
        return {
            "instruction": item,
            "delivered": delivered,
            "removed_secrets": bool(removed),
        }

    def serves(self, repo: str) -> bool:
        """Whether this instance works on ``repo``: a development instance with a
        sandbox repository serves only that one."""
        return not (
            self.settings.dev_mode
            and self.settings.sandbox_repo
            and repo != self.settings.sandbox_repo
        )

    async def _can_start_playbook(self, playbook: Playbook, event: Event) -> bool:
        """Skip creating bookkeeping jobs whose host-level prerequisite is absent."""
        if playbook.name != "ci_notify":
            return True
        if self.a.feishu is None or self.settings.standby:
            return False
        if (
            self.settings.dev_mode
            and event.repo
            and self.settings.sandbox_repo != event.repo
        ):
            return False
        status = await self.a.feishu.status()
        if not status.get("app_configured"):
            return False
        if event.repo:
            cfg = await load_digest_config(self.store, event.repo)
            if not cfg.get("ci_dm_alerts", True):
                return False
        if (
            event.kind == EventKind.PR_RECONCILED
            and event.repo
            and event.number is not None
        ):
            # Reconcile catches PRs already sitting unnotified in the schedulable
            # queue (e.g., after a restart or rule change) without creating jobs
            # for the hundreds of non-candidate or already-notified open PRs.
            if await self.store.get_arm(event.repo, event.number) is not None:
                return False
            raw_state = await self.store.get_state(
                ci_notify_key(event.repo, event.number)
            )
            if isinstance(raw_state, dict) and (
                raw_state.get("schedulable_notified") or raw_state.get("gated_notified")
            ):
                return False
            pr = await self.store.get_snapshot(event.repo, event.number)
            if pr is None or pr.state != PrState.OPEN or pr.is_draft:
                return False
            if pr.review_decision == "REVIEW_REQUIRED":
                return False
            profile = await self.profiles.active(event.repo)
            if profile is None or not profile.merge.enabled:
                return False
            if profile.merge.approvals > 0 and not any(
                r.state == ReviewEventState.APPROVED for r in pr.reviews
            ):
                return False
        return True

    def set_dev_mode(self, on: bool) -> None:
        """Force every repository action into shadow (or stop forcing it)."""
        self.settings.dev_mode = on
        self.pipeline.dev_mode = on
        self.info.dev_mode = on

    async def context_for(self, job: Job, event: Event) -> PlaybookContext:
        profile = await self.profiles.active(job.repo) if job.repo else None
        info = self.info
        if profile is not None:
            info = ServiceInfo(
                **{
                    **self.info.__dict__,
                    "pack_skill_dirs": self.packs.skill_dirs(profile.extends),
                },
            )

        async def refresh_pr(repo: str, number: int) -> PrSnapshot | None:
            return await self.poller.fetch_pr(
                repo,
                number,
                only_existing=True,
                before_publish=lambda events: self.engine.ignore_wake(
                    job.id, [e.id for e in events]
                ),
            )

        async def report_step(text: str) -> None:
            await self.progress.note(job.id, job.repo, job.number, text)

        lab_checks = getattr(self.a.lab_runner, "run_self_checks", None)

        return PlaybookContext(
            job=job,
            repo=job.repo,
            profile=profile,
            forge=self.a.forge,
            ci=CiReader(self.a.ci),
            agents=_JobRunner(self.a.agents, job.id),
            memory=MemoryReader(self.a.memory),
            knowledge=self.knowledge,
            profiles=self.profiles,
            store=self.a.store,
            governance=self.governance,
            access_for=self.access_for,
            lab_sessions=LabSessions(self.a.lab_runner),
            workspace=self.a.workspace,
            sandbox=self.a.sandbox,
            feishu=self.a.feishu,
            labs=LabStatus(self.a.labs),
            clock=self.a.clock,
            service=info,
            own_reviews=await self.posted_as_people(job.repo)
            if job.repo
            else frozenset(),
            drafts=self.pipeline,
            stopping=lambda: self.engine.keeping(job.id),
            refresh_pr=refresh_pr,
            report_step=report_step,
            run_lab_checks=lab_checks if callable(lab_checks) else None,
        )

    async def user_writer(self, login: str) -> ForgeWriter | None:
        """A forge writer acting as ``login`` with their own sign-in, if it still works."""
        if self.a.user_tokens is None or self.a.writer_for_user is None:
            return None
        token = await self.a.user_tokens.get(login)
        if token is None:
            return None
        return await self.a.writer_for_user(login, token)

    async def user_publisher(self, login: str) -> BranchPublisher | None:
        """A branch publisher pushing as ``login`` with their own sign-in, if it works."""
        if self.a.user_tokens is None or self.a.publisher_for_user is None:
            return None
        token = await self.a.user_tokens.get(login)
        if token is None:
            return None
        return await self.a.publisher_for_user(login, token)

    async def can_post_as(self, login: str) -> bool:
        """Whether ``login`` signed in in a way that lets the service post as them."""
        return (
            self.a.user_tokens is not None
            and self.a.writer_for_user is not None
            and await self.a.user_tokens.get(login) is not None
        )

    async def posted_as_people(self, repo: str) -> frozenset[str]:
        """Review actions of this service that a maintainer posted as themselves; their
        markers count as the service's reviews whoever's account posted them."""

        async def _load() -> frozenset[str]:
            return frozenset(
                record.action.id
                for record in await self.store.list_actions(
                    repo=repo,
                    kinds=[ActionKind.REVIEW_POST],
                    statuses=[ActionStatus.EXECUTED],
                    limit=1000,
                    payload=[],
                )
                if record.post_as
            )

        return await self.view_cached(
            ("posted_as_people", repo),
            _load,
            seconds=60,
            stale_seconds=300,
        )

    # -- lifecycle -------------------------------------------------------------------

    def request_restart(self) -> None:
        self.restart_requested.set()

    async def _confirm_deploy(self) -> None:
        """After the service has run a while, mark a fresh deploy healthy and audit it."""
        if self.a.updater is None:
            return
        await asyncio.sleep(self.settings.confirm_deploy_after)
        record = await self.a.updater.confirm()
        if not record:
            return
        rolled_back = bool(record.get("rolled_back"))
        await self.store.add_audit(
            AuditEntry(
                kind="deploy",
                repo=self.settings.code_repo,
                summary=(
                    f"rolled back from {str(record.get('sha'))[:12]} to {str(record.get('previous_sha'))[:12]}"
                    if rolled_back
                    else f"now running {str(record.get('sha'))[:12]} (was {str(record.get('previous_sha'))[:12]})"
                ),
                data=record,
            )
        )
        raw_si = await self.store.get_state(FEISHU_SELF_IMPROVE_GROUPS_KEY)
        if isinstance(raw_si, list) and any(
            isinstance(item, dict)
            and item.get("feishu_chat_id")
            and item.get("merged_at")
            and not item.get("deployed_at")
            for item in raw_si
        ):
            await self.bus.publish(
                Event(
                    kind=EventKind.ACTION_EXECUTED,
                    repo=self.settings.code_repo,
                    payload={
                        "kind": str(ActionKind.SERVICE_DEPLOY),
                        "status": str(ActionStatus.EXECUTED),
                        "ref": record,
                    },
                )
            )

    async def start(self) -> None:
        for piece in self.a.background:
            await piece.start()
        await self.reload_settings()
        await self.reload_access()
        await self.actuator.reconcile_intents()
        await self.questions.cancel_orphans()
        await self.end_cut_off_turns()
        await self.engine.recover()
        recover_labs = getattr(self.a.lab_runner, "recover_sessions", None)
        if recover_labs is not None:
            with contextlib.suppress(Exception):
                cleaned = await recover_labs()
                if cleaned:
                    log.info("cleaned up %d reproduction sessions left open", cleaned)
        self._confirming = asyncio.create_task(
            self._confirm_deploy(), name="confirm-deploy"
        )
        self._warming = asyncio.create_task(self._warm_views_loop(), name="warm-views")
        self.bus.start()
        self.engine.start()
        self.scheduler.start()

    async def _warm_views_loop(self) -> None:
        """Warm views soon after startup, then refresh gently every
        ``WARM_INTERVAL_SECONDS`` so active dashboard views never go cold."""
        await self.warm_views(delay=WARM_DELAY_SECONDS)
        while not self.closing.is_set():
            await asyncio.sleep(WARM_INTERVAL_SECONDS)
            if self.closing.is_set():
                break
            try:
                await self.warm_views(delay=0)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.debug("periodic view warming failed", exc_info=True)

    async def warm_views(self, delay: float = WARM_DELAY_SECONDS) -> None:
        """Read, soon after a start (and periodically thereafter), what the
        dashboard's pages would otherwise wait for: each repository's settings and
        CODEOWNERS on the forge, the roles and permissions of the people it served
        recently, open PR reviewers' permissions, and each agent's sign-in and quota
        readings. It only fills the views' caches; a read that fails is read again by
        the first page that needs it."""
        if delay > 0:
            await asyncio.sleep(delay)
        from .domain.ports import UserRecord

        now = self.clock.now()
        repos = {r.repo for r in await self.store.list_repos() if r.active}
        since = now - WARM_USERS_SINCE
        perm_cutoff = now - WARM_PERM_REFRESH

        async def _warm_repo(repo: str) -> None:
            info = await self.view_repo(repo)
            profile = await self.profiles.active(repo)
            co_path = profile.people.codeowners if profile else None
            await self.view_codeowners(repo, co_path, info.default_branch)

        user_locks: dict[str, asyncio.Lock] = {}

        async def _warm_perm(repo: str, login: str) -> None:
            perm = await self.a.forge.get_permission(repo, login)
            async with user_locks.setdefault(login.lower(), asyncio.Lock()):
                rec = await self.store.get_user(login) or UserRecord(login=login)
                rec.permissions[repo] = perm.value
                rec.permissions_checked[repo] = self.clock.now()
                await self.store.save_user(rec)

        reads: list[Callable[[], Awaitable[Any]]] = [
            functools.partial(_warm_repo, repo) for repo in sorted(repos)
        ]
        users = await self.store.list_users()
        users_by_lower = {u.login.lower(): u for u in users}
        perm_pairs: set[tuple[str, str]] = set()
        for user in users:
            for repo, checked in user.permissions_checked.items():
                if repo in repos and checked >= since:
                    reads.append(functools.partial(self.access_for, user.login, repo))
                    if checked < perm_cutoff:
                        perm_pairs.add((repo, user.login))
        for repo in sorted(repos):
            for pr in await self.store.list_snapshots(repo, open_only=True):
                for rev in pr.reviews:
                    if not rev.author:
                        continue
                    existing = users_by_lower.get(rev.author.lower())
                    checked = (
                        existing.permissions_checked.get(repo) if existing else None
                    )
                    if checked is None or checked < perm_cutoff:
                        perm_pairs.add((repo, rev.author))
        for repo, login in sorted(perm_pairs):
            reads.append(functools.partial(_warm_perm, repo, login))
        for name in sorted(getattr(self.a.agents, "runtimes", None) or {}):
            if self.agent_ready(name):
                reads.append(functools.partial(self.signed_in, name))
                reads.append(functools.partial(self.agent_quota, name))
        # A few at a time, so the forge and the host see no burst after a deploy.
        gate = asyncio.Semaphore(4)

        async def one(read: Callable[[], Awaitable[Any]]) -> None:
            async with gate:
                try:
                    await read()
                except Exception:  # the first view that needs it reads it again
                    log.debug("warming a view failed", exc_info=True)

        await asyncio.gather(*(one(read) for read in reads))
        log.info("warmed %d views", len(reads))

    async def end_cut_off_turns(self) -> None:
        """A conversation's turn (in chat, about a review or a change, with a person)
        runs in the dashboard request that took the message, so none outlives the
        process. A turn about a review or a change is taken up again in the agent's
        session (``turn_resumers``); each other conversation a stopped process left
        answering says the answer was lost and takes a message again, instead of
        showing an agent at work that nothing runs."""
        for thread in await self.store.answering_threads():
            taken = False
            for resume in self.turn_resumers:
                try:
                    taken = await resume(thread)
                except Exception:  # it gets the note instead
                    log.warning("taking up %s failed", thread.id, exc_info=True)
                if taken:
                    break
            if taken:
                log.info(
                    "took up turn %s of %s after a restart", thread.live_run, thread.id
                )
                continue
            run = thread.live_run
            thread.live_run = None
            await self.store.save_thread(thread)
            await self.store.add_message(
                ChatMessage(
                    thread_id=thread.id,
                    role="assistant",
                    text="The service restarted while the agent was answering, so "
                    "this answer was lost. Send your message again.",
                    run_id=run,
                )
            )
            log.info("ended turn %s of %s, cut off by a restart", run, thread.id)

    async def stop(self) -> None:
        """Stop everything the service runs, waiting until each piece has unwound:
        background work may hold a store connection, which must be given back
        before the store closes."""
        self.closing.set()
        loose = [
            t
            for t in [
                self._confirming,
                self._warming,
                *self._polls.values(),
                *self._checks.values(),
                *self._install_tasks,
                *self._background_tasks,
            ]
            if t is not None
        ]
        for task in loose:
            task.cancel()
        if loose:
            await asyncio.gather(*loose, return_exceptions=True)
        from .playbooks.translate import drain_pretranslations

        await drain_pretranslations(cancel=True)
        await self.scheduler.stop()
        await self.engine.stop()
        await self.actuator.stop()
        await self.bus.stop()
        for piece in reversed(self.a.background):
            await piece.stop()

    async def _question_channel(self, repo: str | None) -> str | None:
        """The notification channel for agents' questions about ``repo``."""
        if repo is None:
            return None
        profile = await self.profiles.active(repo)
        if profile is None:
            return None
        return profile.notify.get("agent_question") or profile.notify.get("default")

    async def memory_sync(self) -> None:
        if await self.a.memory.refresh():
            self.profiles.invalidate()
            for record in await self.store.list_repos():
                await self.bus.publish(
                    Event(
                        kind=EventKind.MEMORY_CHANGED,
                        repo=record.repo,
                        payload={"paths": ["remote"]},
                    )
                )
        await self.actuator.sweep_memory()

    async def clean_disk(self) -> None:
        """Keep the data folder's size bounded (design 7.3): a conversation idle for
        ``CONVERSATION_IDLE`` gives up its working folder (released, and its session
        forgotten, since a session resumes only where it ran), then ``cleanup``
        removes what nothing uses, keeping the other conversations' folders;
        finished bookkeeping jobs older than ``JOBS_KEPT`` leave the store; and the
        sign-ins kept for people who may no longer use the service are forgotten
        (``forget_outsiders``)."""
        cutoff = self.clock.now() - CONVERSATION_IDLE
        keep: set[Path] = set()
        keep_threads: set[str] = {t.id for t in await self.store.answering_threads()}
        for thread, active in await self.store.threads_with_workdir():
            workdir = thread.workdir
            if workdir is None:
                continue
            if active < cutoff and not thread.live_run:
                # Read again: a turn that began meanwhile keeps its folder.
                thread = await self.store.get_thread(thread.id) or thread
            if active >= cutoff or thread.live_run or thread.workdir != workdir:
                keep.add(Path(workdir))
                keep_threads.add(thread.id)
                continue
            await self.a.workspace.release(workdir)
            thread.workdir = None
            thread.session = None
            await self.store.save_thread(thread)
        pruned_attachments = await asyncio.to_thread(
            _prune_chat_attachments,
            self.settings.scratch_dir,
            cutoff.timestamp(),
            frozenset(keep_threads),
        )
        if pruned_attachments:
            log.info("removed %d idle chat attachment folders", pruned_attachments)
        for key, saved in (
            await self.store.get_states(prefix=JOB_WORKDIR_PREFIX)
        ).items():
            if not isinstance(saved, dict) or not saved.get("path"):
                await self.store.set_state(key, None)
                continue
            job_id = key.removeprefix(JOB_WORKDIR_PREFIX)
            job = await self.store.get_job(job_id)
            if job is not None and (
                job.status
                in (
                    JobStatus.QUEUED,
                    JobStatus.RUNNING,
                    JobStatus.WAITING,
                )
                or (job.status == JobStatus.PAUSED and job.updated_at >= cutoff)
                or (
                    job.status == JobStatus.FAILED
                    and job.playbook in RESUMABLE_PLAYBOOKS
                    and job.updated_at >= cutoff
                )
            ):
                keep.add(Path(str(saved["path"])))
                continue
            await self.a.workspace.release(saved["path"])
            await self.store.set_state(key, None)
            await self.store.set_state(job_instructions_key(job_id), None)
            for sess_key in await self.store.get_states(
                prefix=f"{AGENT_SESSION_PREFIX}{job_id}:"
            ):
                await self.store.set_state(sess_key, None)
        if self.a.cleanup is not None:
            await self.a.cleanup(frozenset(keep))
        bookkeeping = [
            name
            for name, playbook in self.engine.playbooks.items()
            if playbook.pool == "io" and name not in JOBS_KEPT_ALWAYS
        ]
        pruned = await self.store.prune_jobs(bookkeeping, self.clock.now() - JOBS_KEPT)
        if pruned:
            log.info("removed %d finished bookkeeping jobs", pruned)
        await self.forget_outsiders()

    async def admits(self, login: str) -> bool | None:
        """Whether ``login`` may use this service (design 2.3): its owner, an operator,
        or someone who may see one of its repositories (write access, or a place in
        its People record with read access), as the dashboard's pages decide, unless
        ``config/access.yaml`` blocks them everywhere (design 2.7).
        Sign-in completes only for them, so nobody else's token is ever kept.
        ``None`` when the forge could not say for a repository and no other admits
        them: unknown, not refused."""
        me = login.lower()
        if me in {o.lower() for o in self.settings.operators}:
            return True
        with contextlib.suppress(Exception):
            if (await self.service_gate(login)).allowed:
                return True
        if self.access.blocked(login):
            return False
        unknown = False
        for record in await self.store.list_repos():
            try:
                perm = await self.a.forge.get_permission(record.repo, login)
            except Exception:
                unknown = True
                continue
            if perm.at_least(Permission.WRITE):
                return True
            if perm.at_least(Permission.READ) and me in {
                m.lower() for m in await self.governance.members_of(record.repo)
            }:
                return True
        return None if unknown else False

    async def forget_outsiders(self) -> int:
        """Delete the kept sign-ins of people who may no longer use the service
        (``admits`` says no, not merely unknown). Returns how many."""
        tokens = self.a.user_tokens
        if tokens is None:
            return 0
        forgotten = 0
        for login in await tokens.logins():
            if await self.admits(login) is False:
                await tokens.delete(login)
                forgotten += 1
                log.info(
                    "forgot the GitHub sign-in of %s, who may no longer use it", login
                )
        return forgotten

    # -- service settings (design 8.1) ------------------------------------------------

    def settings_repo(self) -> str | None:
        """The service's repository, whose admin owns this deployment."""
        return self.settings.code_repo

    async def _is_owner(self, login: str) -> bool:
        return (await self.service_gate(login)).allowed

    async def service_gate(self, login: str) -> GateDecision:
        """Whether ``login``, a person signed in to the dashboard, acts as this
        deployment's owner (live, on the forge): changes the service settings, the
        host setup, and the service's own code."""
        return await self.gate.check_service(
            self.settings.code_repo, self.settings.owner, login, person=True
        )

    async def settings_text(self) -> tuple[str, dict[str, Any]]:
        """The settings document as stored, and the older ``runtimes.yaml`` agents."""
        text = await self.a.memory.read_text(SETTINGS_PATH) or ""
        legacy = parse_legacy_runtimes(
            await self.a.memory.read_text(LEGACY_RUNTIMES_PATH)
        )
        return text, legacy

    async def check_settings_text(self, text: str) -> ServiceConfig:
        """Parse and check a settings document without applying it.

        Raises:
            SettingsError: It does not parse, or its pieces do not fit together.
        """
        if found := find_secrets(text):
            raise SettingsError(
                [
                    f"the document contains what looks like a credential ({', '.join(found)}); "
                    "name a secret instead and set its value in the key field"
                ]
            )
        config = parse_settings(text)
        _, legacy = await self.settings_text()
        problems = check_settings(config, self.default_routing, legacy)
        if problems:
            raise SettingsError(problems)
        return config

    async def reload_access(self) -> str | None:
        """Apply ``config/access.yaml`` from the memory repo. A file that does not
        read keeps the previous one in force and says why (``access_problem``)."""
        text = await self.a.memory.read_text(ACCESS_PATH) or ""
        try:
            self.access = parse_access(text)
        except ValueError as e:
            log.warning("access not applied: %s", e)
            self.access_problem = str(e)[:2000]
            return self.access_problem
        self.access_problem = None
        self.forget_views("access")
        return None

    async def access_for(
        self, login: str, repo: str, permission: Permission | None = None
    ) -> Effective:
        """``login``'s role and permissions in ``repo`` (``domain/access.py:resolve``,
        design 2.7): from their permission on the forge (``permission`` when the
        caller read it), the configuration gate, their People record role, and who
        owns and operates the service; kept ``ACCESS_SECONDS`` like the views."""

        async def read() -> Effective:
            perm = permission
            if perm is None:
                perm = await self.a.forge.get_permission(repo, login)
            profile = await self.profiles.active(repo)
            maintains = await self.gate.check(repo, login, profile, person=True)
            owner = await self.service_gate(login)
            return resolve(
                self.access,
                Facts(
                    login=login,
                    repo=repo,
                    permission=perm,
                    maintains=maintains.allowed,
                    people_role=await self._people_role(repo, login),
                    owner=owner.allowed,
                    operator=login.lower()
                    in {o.lower() for o in self.settings.operators},
                ),
            )

        return await self.view_cached(
            ("access", repo, login.lower()), read, seconds=ACCESS_SECONDS
        )

    async def _people_role(self, repo: str, login: str) -> PeopleRole | None:
        loaded = await self.governance.load(repo)
        if not loaded.stored or loaded.error:
            return None
        gov = loaded.governance
        me = login.lower()
        member = next((m for m in gov.members if m.login.lower() == me), None)
        held = next((r for r in gov.roles if member and r.id == member.role), None)
        if held is None:
            return None
        return PeopleRole(
            id=held.id,
            name=held.name,
            maintains=held.maintains,
            github_permission=held.github_permission,
        )

    async def access_anywhere(self, login: str, grant: Grant) -> bool:
        """Whether ``login`` holds ``grant`` in any repository the service serves:
        for what is not about one repository (their own agent accounts, a
        conversation outside a repository, the service's own code)."""
        if (await self.service_gate(login)).allowed:
            return True
        for record in await self.store.list_repos():
            if (await self.access_for(login, record.repo)).can(grant):
                return True
        return False

    async def service_use(self, login: str, repo: str | None) -> ServiceUse:
        """What of the service's agents and model APIs ``login``'s task about
        ``repo`` may run on (``AgentRouter.service_use``): by their role there, or
        for a task about no repository the service serves, by their best one."""
        if (await self.service_gate(login)).allowed:
            return ServiceUse()
        served = [r.repo for r in await self.store.list_repos()]
        here = [r for r in served if repo and r.lower() == repo.lower()] or served
        found = [await self.access_for(login, r) for r in here]
        agents = [e for e in found if e.can(Grant.USE_AGENTS)]
        names: list[str] | None = None
        if agents and all(e.limits.agents is not None for e in agents):
            names = sorted({n for e in agents for n in e.limits.agents or []})
        return ServiceUse(
            agents=bool(agents),
            models=any(e.can(Grant.USE_MODELS) for e in found),
            agent_names=names,
        )

    async def start_review_reproduction(
        self, owner: Mapping[str, Any], brief: str
    ) -> dict[str, Any]:
        """Start the review skill's reproduction agent that a review's agent asks for
        from its session (``lab --reproduce``): a fresh agent with ``brief``, on the
        session's machine, for the person who asked for the review (none for a review
        nobody asked for, so its machine runs only team code, ``lab_refusal``), and
        on the agent chosen for the review when one was picked. One per review; the
        review waits for its record (``review_session``). ``owner`` is the session's
        holder: its job, repository, PR, and machine."""
        job = await self.a.store.get_job(str(owner.get("job") or ""))
        if (
            job is None
            or job.playbook not in ("review", "followup")
            or job.status != JobStatus.RUNNING
        ):
            return {
                "error": "only a review's agent starts a reproduction, while it works"
            }
        key = REVIEW_REPRODUCTION.format(job=job.id)
        kept = await self.a.store.get_state(key)
        if isinstance(kept, dict) and (kept.get("event") or kept.get("pending")):
            if kept.get("pending"):
                if kept.get("mode") == "propose":
                    return {
                        "started": False,
                        "proposed": True,
                        "note": "A reproduction brief is already queued as a proposal "
                        "for this review; a maintainer can approve it once the review "
                        "finishes.",
                    }
                return {
                    "started": False,
                    "deferred": True,
                    "note": "A reproduction brief is already queued for this review; "
                    "the service will decide after the review finishes whether to "
                    "start it automatically.",
                }
            return {
                "note": "A reproduction already runs for this review; once it finishes, "
                "it will automatically update your review."
            }
        if not brief.strip():
            return {"error": "the brief is empty"}
        lab = str(owner.get("lab") or "")
        profile = await self.profiles.active(job.repo) if job.repo else None
        allow_auto = False
        if job.events:
            with contextlib.suppress(Exception):
                req = review_request(Event.model_validate(job.events[0]))
                allow_auto = bool(req and req.reproduce)
        mode = effective_reproduce_mode(profile, allow_auto=allow_auto)
        if mode == "manual":
            return {
                "started": False,
                "disabled": True,
                "note": "Automatic background reproduction is disabled for this review; "
                "finish your review using targeted `lab --` checks. Maintainers can "
                "start a full reproduction manually from the PR page or chat.",
            }
        if mode == "propose":
            await self.a.store.set_state(
                key,
                {
                    "pending": True,
                    "mode": "propose",
                    "lab": lab,
                    "brief": brief.strip()[:REPRODUCTION_BRIEF_CHARS],
                    "at": self.clock.now().isoformat(),
                },
            )
            return {
                "started": False,
                "proposed": True,
                "note": f"The reproduction brief for {lab} is queued as a proposal for "
                "a maintainer to approve once your review finishes. Finish your review "
                "now without claiming the reproduction is underway; if approved and "
                "run, an agent will revise your review with its results.",
            }
        if profile is not None and profile.review.reproduce_min_score is not None:
            await self.a.store.set_state(
                key,
                {
                    "pending": True,
                    "mode": "auto",
                    "lab": lab,
                    "brief": brief.strip()[:REPRODUCTION_BRIEF_CHARS],
                    "at": self.clock.now().isoformat(),
                },
            )
            return {
                "started": False,
                "deferred": True,
                "note": f"The reproduction brief for {lab} is queued; after your review "
                "finishes, the service will start the reproduction automatically "
                "if the repository's quality policy allows it. Finish your review "
                "now without claiming the reproduction is already underway, and "
                "never mention internal quality scores or thresholds; if it runs, "
                "an agent will revise your review as a whole with its results.",
            }
        event = review_reproduction_event(
            repo=job.repo,
            number=job.number,
            job_id=job.id,
            by=job.asked_by,
            lab=lab,
            brief=brief,
            agent=job.chosen_agent,
        )
        await self.a.store.set_state(
            key, {"event": event.id, "lab": lab, "at": self.clock.now().isoformat()}
        )
        await self.bus.publish(event)
        return {
            "started": True,
            "note": f"The reproduction agent starts on {lab} in the background. Finish "
            "your review now (saying the reproduction is underway); once it finishes, "
            "an agent will revise your review as a whole with its results.",
        }

    async def lab_refusal(
        self, action: Action, pr: PrSnapshot | None, lab: str
    ) -> str | None:
        """Why a session for ``action`` may not open on test machine ``lab`` (design
        2.7), or ``None``: a person's own machine runs only their work; the
        service's runs the work of who may use it (``Grant.USE_MACHINES``, within
        ``Limits.machines``), and a PR from outside the team only for who may run
        outside contributors' code there (``MACHINES_OUTSIDE_PRS``), so a session
        nobody asked for runs only team code."""
        machine = self.machines.get(lab)
        if machine is None:
            return None
        whose = action.provenance.requested_by or action.draft_for
        if machine.owner:
            return None if owns(machine, whose) else f"{lab} is {machine.owner}'s own"
        profile = await self.profiles.active(action.repo)
        team = pr is None or (
            profile is not None and await author_is_team(self.a.forge, profile, pr)
        )
        if not whose:
            if team:
                return None
            assert pr is not None
            return (
                f"#{pr.number} comes from outside the team, and nobody whose role "
                "lets them run outside contributors' code on the service's test "
                "machines asked for this session"
            )
        if (await self.service_gate(whose)).allowed:
            return None
        effective = await self.access_for(whose, action.repo)
        if not effective.can(Grant.USE_MACHINES):
            return f"{whose}'s role does not let them use the service's test machines"
        if (
            effective.limits.machines is not None
            and lab not in effective.limits.machines
        ):
            return f"{lab} is not among the test machines {whose} may use"
        if not team and not effective.can(Grant.MACHINES_OUTSIDE_PRS):
            assert pr is not None
            return (
                f"#{pr.number} comes from outside the team, and {whose}'s role does "
                "not let them run outside contributors' code on the service's test "
                "machines"
            )
        return None

    async def access_gate(self, login: str, text: str) -> GateDecision:
        """Whether ``login``, a person signed in, may make ``config/access.yaml`` say
        ``text``: the owner may; a service admin may unless it changes who the
        service admins are."""
        owner = await self.service_gate(login)
        if owner.allowed or not self.access.is_admin(login):
            return owner
        try:
            admins = {a.lower() for a in parse_access(text).admins}
        except ValueError as e:
            return owner.model_copy(update={"allowed": False, "reason": str(e)[:500]})
        if admins != {a.lower() for a in self.access.admins}:
            return owner.model_copy(
                update={
                    "allowed": False,
                    "reason": "only the service's owner names its service admins",
                }
            )
        return owner.model_copy(
            update={"allowed": True, "reason": f"{login} is a service admin"}
        )

    async def change_access(
        self, text: str, login: str, title: str
    ) -> tuple[MemoryChange, GateDecision]:
        """Open a change to ``config/access.yaml`` as ``login``; one they may make
        (``access_gate``) is approved by making it and applies at once, any other
        waits for the owner.

        Raises:
            ValueError: The file does not read, or says what it says already.
        """
        parse_access(text)
        current = await self.a.memory.read_text(ACCESS_PATH) or ""
        if current.strip() == text.strip():
            raise ValueError("the file already says this; there is nothing to change")
        decision = await self.access_gate(login, text)
        change = MemoryChange(
            tier=Tier.T2,
            title=title or "access: update",
            description=f"Who may do what, changed by {login}.",
            files={ACCESS_PATH: text if text.endswith("\n") else text + "\n"},
            service=True,
            author=login,
            requested_by=login,
            from_own_signals=False,
            created_at=self.clock.now(),
        )
        if decision.allowed:
            change.approvals = {decision.repo: [login]}
        await self.store.save_memory_change(change)
        await self.store.add_audit(
            AuditEntry(
                kind="config",
                actor=login,
                summary=f"access change: {change.title}",
                data={"change": change.id, "approved": bool(change.approvals)},
            )
        )
        await self.submit_memory_change(change)
        stored = await self.store.get_memory_change(change.id)
        if stored is not None and stored.state == MemoryChangeState.MERGED:
            await self.reload_access()
        return stored or change, decision

    async def _service_change_gate(
        self, change: MemoryChange, login: str
    ) -> GateDecision:
        """Who approves a change to the service's own files: its owner, and for a
        change only to ``config/access.yaml``, a service admin (``access_gate``)."""
        if set(change.files) == {ACCESS_PATH} and change.files[ACCESS_PATH]:
            return await self.access_gate(login, change.files[ACCESS_PATH] or "")
        return await self.service_gate(login)

    async def reload_settings(self) -> SettingsStatus:
        """Apply ``config/service.yaml`` from the memory repo. A document that does not
        check keeps the previous settings in force and says why in ``settings_status``."""
        text, legacy = await self.settings_text()
        try:
            config = parse_settings(text)
            problems = check_settings(config, self.default_routing, legacy)
            if problems:
                raise SettingsError(problems)
            await self._apply_settings(config, legacy)
        except SettingsError as e:
            log.warning("service settings not applied: %s", e)
            self.settings_status = SettingsStatus(
                applied=False, problems=e.problems, loaded_at=self.clock.now()
            )
            return self.settings_status
        self.service_config = config
        self.settings_status = SettingsStatus(applied=True, loaded_at=self.clock.now())
        return self.settings_status

    async def _apply_settings(
        self, config: ServiceConfig, legacy: dict[str, Any]
    ) -> None:
        routes = effective_routing(
            self.default_routing, config, self.host_values["default_agent"]
        )
        self.settings.routing.clear()
        self.settings.routing.update(routes)
        system = config.system
        poll = system.poll_seconds or self.host_values["poll_seconds"]
        caps = self.host_values["write_caps"]
        caps = (
            system.max_public_writes_per_hour
            if system.max_public_writes_per_hour is not None
            else caps[0],
            system.max_repo_public_writes_per_hour
            if system.max_repo_public_writes_per_hour is not None
            else caps[1],
        )
        self.settings.poll_seconds = poll
        self.scheduler.poll_seconds = poll
        self.engine.resize(
            "agent", system.agent_slots or self.host_values["agent_slots"]
        )
        self.settings.write_caps = caps
        self.pipeline.write_caps = caps
        mirror = system.pypi_mirror or self.host_values["pypi_mirror"]
        self.settings.pypi_mirror = mirror
        self.info.pypi_mirror = mirror
        self.info.self_improve_lab = system.self_improve_lab
        agent_box = getattr(self.a.agent_sandbox, "sandbox", None)
        if agent_box is not None and hasattr(agent_box, "pypi_mirror"):
            agent_box.pypi_mirror = mirror
        set_mirror = getattr(self.a.sandbox, "set_pypi_mirror", None)
        if callable(set_mirror):
            set_mirror(mirror)
        elif hasattr(self.a.sandbox, "pypi_mirror"):
            self.a.sandbox.pypi_mirror = mirror
        if self.a.updater is not None and hasattr(self.a.updater, "pypi_mirror"):
            self.a.updater.pypi_mirror = mirror
        await self.refresh_machines(config.labs)
        if self.a.reconfigure is not None:
            await self.a.reconfigure(
                effective_agents(config, legacy), await self.provider_bindings(config)
            )
        sweep = asyncio.create_task(self.check_sign_ins(), name="check-sign-ins")
        self._background_tasks.add(sweep)
        sweep.add_done_callback(self._background_tasks.discard)

    async def refresh_machines(
        self, shared: dict[str, LabMachine] | None = None
    ) -> None:
        """Use the service settings' test machines (``shared``, or those in force)
        and everyone's own from now on: in ``machines`` and on the lab runner."""
        if shared is not None:
            self._shared_machines = dict(shared)
        personal = (
            await self.a.people.all_machines() if self.a.people is not None else {}
        )
        merged = {**self._shared_machines, **personal}
        self.machines.clear()
        self.machines.update(merged)
        configure = getattr(self.a.lab_runner, "configure", None)
        if configure is not None:
            configure(dict(merged))

    async def provider_bindings(
        self, config: ServiceConfig
    ) -> dict[str, ProviderBinding]:
        """Each provider with its key from the secret store, for building runtimes."""
        out = {}
        for pid, p in config.providers.items():
            key = (
                await self.a.secrets.get(p.api_key)
                if p.api_key and self.a.secrets is not None
                else None
            )
            out[pid] = ProviderBinding(
                id=pid,
                name=p.name or pid,
                protocol=p.protocol,
                base_url=p.base_url,
                models=tuple(p.model_ids),
                api_key=key,
                specs=tuple(p.models),
            )
        return out

    async def propose_settings(
        self, text: str, login: str, title: str, *, approve: bool = True
    ) -> tuple[MemoryChange, GateDecision]:
        """Open a change to ``config/service.yaml``. With ``approve`` and a ``login`` who
        passes the service gate, making the change approves it and it applies at once;
        otherwise it waits on the Settings page for the owner of the service's
        repository.

        Raises:
            SettingsError: The document does not check.
        """
        await self.check_settings_text(text)
        current, _ = await self.settings_text()
        if current.strip() == text.strip():
            raise SettingsError(
                ["the settings already say this; there is nothing to change"]
            )
        decision = await self.service_gate(login)
        change = MemoryChange(
            tier=Tier.T2,
            title=title or "settings: update",
            description=f"Service settings change by {login}.",
            files={SETTINGS_PATH: text if text.endswith("\n") else text + "\n"},
            service=True,
            author=login,
            requested_by=login,
            from_own_signals=False,
            created_at=self.clock.now(),
        )
        if approve and decision.allowed:
            change.approvals = {decision.repo: [login]}
        await self.store.save_memory_change(change)
        await self.store.add_audit(
            AuditEntry(
                kind="config",
                actor=login,
                summary=f"service settings change: {change.title}",
                data={"change": change.id, "approved": bool(change.approvals)},
            )
        )
        await self.submit_memory_change(change)
        stored = await self.store.get_memory_change(change.id)
        if stored is not None and stored.state == MemoryChangeState.MERGED:
            await self.reload_settings()
        return stored or change, decision

    async def submit_memory_change(self, change: MemoryChange) -> None:
        """Hand a memory change to the memory gate through the actuator."""
        await self.pipeline.submit(
            make_action(
                ActionKind.MEMORY_CHANGE,
                self.settings_repo() or "service",
                MemoryChangePayload(change_id=change.id),
                discriminator=change.id,
            )
        )
        await self.actuator.drain()

    def scope_request(self) -> dict[str, Any] | None:
        """The latest request to add scopes to the service's forge sign-in, as the
        dashboard shows it to the owner (``request_scopes``)."""
        if self._scope_record is None:
            return None
        grant = self._scope_grant
        state = grant.state() if grant is not None else self._scope_record["state"]
        return {**self._scope_record, "state": state}

    async def request_scopes(
        self, repo: str | None, scopes: list[str], by: str
    ) -> dict[str, Any]:
        """Ask for ``scopes`` on the service's sign-in on ``repo``'s forge: a device
        flow whose one-time code the dashboard shows the service's owner, who enters
        it on the forge as the service's account. Once they approve, the service reads
        its sign-in again and wakes the PRs a missing scope held back. One request at
        a time; the GitHub CLI takes no other account's credentials."""
        if self.a.grant_scopes is None:
            raise RuntimeError("this forge's sign-in takes no added scopes here")
        if self._scope_grant is not None and self._scope_grant.state() == "pending":
            assert self._scope_record is not None
            return self._scope_record
        grant = self.a.grant_scopes(repo, scopes)
        shown = await grant.start()
        self._scope_grant = grant
        self._scope_record = {
            "scopes": scopes,
            "code": shown["code"],
            "url": shown["url"],
            "login": self.settings.login,
            "repo": repo,
            "by": by,
            "started_at": self.clock.now().isoformat(),
            "state": "pending",
        }
        self.tell_dashboards(EventKind.SERVICE_CHANGED)

        async def granted() -> None:
            ok = await grant.wait()
            if self._scope_record is not None:
                self._scope_record["state"] = "done" if ok else "failed"
            if ok:
                if self.a.forget_token is not None:
                    self.a.forget_token(repo)
                # The sign-in changed: what a missing scope held back tries again.
                self.info.started_at = self.clock.now()
                await self._wake_blocked(repo)
            self.tell_dashboards(EventKind.SERVICE_CHANGED)

        task = asyncio.create_task(granted(), name="scope-grant")
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return self._scope_record

    async def _wake_blocked(self, repo: str | None) -> None:
        """Wake the scheduled PRs a refused merge holds back, so they try again."""
        repos = [repo] if repo else [r.repo for r in await self.store.list_repos()]
        for name in repos:
            for arm in await self.store.list_arms(name):
                raw = await self.store.get_state(f"merge-schedule:{name}#{arm.number}")
                if isinstance(raw, dict) and raw.get("phase") == "blocked":
                    await self.bus.publish(
                        Event(kind=EventKind.MERGE_QUEUE, repo=name, number=arm.number)
                    )

    async def _settings_event(self, event: Event) -> None:
        if event.kind == EventKind.SCOPE_NEEDED:
            scopes = [str(x) for x in event.payload.get("scopes") or []]
            last = self._scope_record
            recent = (
                last is not None
                and (self.clock.now() - datetime.fromisoformat(str(last["started_at"])))
                < SCOPE_REQUEST_GAP
            )
            if scopes and not recent:
                try:
                    await self.request_scopes(event.repo, scopes, "service")
                except Exception:
                    log.exception("asking for the %s scope failed", ", ".join(scopes))
            return
        if (
            event.kind in (EventKind.ACTION_EXECUTED, EventKind.ACTION_FAILED)
            and event.payload.get("kind") in _CODE_PR_ACTIONS
        ):
            self.forget_views("service_prs")
        if (
            event.kind == EventKind.ACTION_EXECUTED
            and event.payload.get("kind") == ActionKind.REVIEW_POST
        ):
            self.forget_views("posted_as_people")
        if (
            event.kind == EventKind.ACTION_EXECUTED
            and event.repo
            and event.number is not None
            and self.serves(event.repo)
        ):
            kind = event.payload.get("kind")
            is_issue = kind in {
                ActionKind.ISSUE_COMMENT,
                ActionKind.ISSUE_EDIT,
                ActionKind.ISSUE_LABEL,
            }
            if is_issue:
                # Issue handlers already update the local snapshot synchronously;
                # only schedule follow-up reads for forge settling if configured.
                if self.settle_seconds:
                    task = asyncio.create_task(
                        self._refresh_issue_after(event.repo, event.number),
                        name=f"settle-issue-{event.repo}#{event.number}",
                    )
                    self._background_tasks.add(task)
                    task.add_done_callback(self._background_tasks.discard)
                return
            # Show what the service just wrote (a label, a review) without waiting
            # for the next poll; beside the bus, as it reads the forge.
            later = getattr(self.bus, "later", None)
            work = self._refresh_pr(event.repo, event.number)
            if callable(later):
                later(work, f"refresh-{event.repo}#{event.number}")
            else:
                await work
            if (
                kind in set(ActionKind)
                and ActionKind(kind).writes_forge
                and self.settle_seconds
            ):
                # The forge shows the write a moment later: read the PR again then,
                # apart from the bus, which never waits for these.
                task = asyncio.create_task(
                    self._refresh_after(event.repo, event.number),
                    name=f"settle-{event.repo}#{event.number}",
                )
                self._background_tasks.add(task)
                task.add_done_callback(self._background_tasks.discard)
            return
        if event.kind != EventKind.MEMORY_CHANGED:
            return
        # A People record or the settings may have changed who maintains or owns,
        # and a profile change what the profile page shows.
        self.forget_views("gate", "maintainer", "service_gate", "profile", "access")
        paths = set(event.payload.get("paths") or [])
        if paths & {SETTINGS_PATH, LEGACY_RUNTIMES_PATH, "remote"}:
            await self.reload_settings()
        if paths & {ACCESS_PATH, "remote"}:
            await self.reload_access()
        if event.repo and lock_path(event.repo) in paths:
            self.poll_now(event.repo)

    async def _refresh_after(self, repo: str, number: int) -> None:
        """Read ``repo#number`` again at each of ``settle_seconds`` after an action
        wrote to it, while the forge catches up with the write."""
        waited = 0.0
        for at in self.settle_seconds:
            await asyncio.sleep(max(0.0, at - waited))
            waited = at
            await self._refresh_pr(repo, number)

    async def _refresh_issue_after(self, repo: str, number: int) -> None:
        """Read issue ``repo#number`` again at each of ``settle_seconds`` after an
        action wrote to it, while the forge catches up with the write."""
        waited = 0.0
        for at in self.settle_seconds:
            await asyncio.sleep(max(0.0, at - waited))
            waited = at
            try:
                await self.poller.poll_issue(repo, number)
            except Exception:
                log.exception("refreshing issue %s#%s failed", repo, number)

    async def _refresh_pr(self, repo: str, number: int) -> None:
        try:
            await self.poller.poll_pr(repo, number)
        except Exception:
            log.exception("refreshing %s#%s failed", repo, number)
        self.tell_dashboards(EventKind.PR_REFRESHED, repo, number)

    def tell_dashboards(
        self, kind: EventKind, repo: str | None = None, number: int | None = None
    ) -> None:
        """Tell open dashboards that something they show changed (``kind`` is one
        only dashboards see, such as ``SERVICE_CHANGED``)."""
        notify = getattr(self.bus, "notify", None)
        if callable(notify):
            notify(Event(kind=kind, repo=repo, number=number))

    def installable(self) -> dict[str, str]:
        """The agent CLIs this host can install from the dashboard, with their source."""
        return self.a.installer.sources() if self.a.installer is not None else {}

    async def over_limit(self, login: str) -> str | None:
        """Why ``login``'s next request may not run on the service's own agents now:
        a token limit of theirs reached (``token_limits`` in the settings)."""
        return await self.ledger.over(
            login, self.service_config.token_limits.for_login(login)
        )

    async def latest_versions(self, refresh: bool = False) -> dict[str, dict[str, Any]]:
        """The latest version of each CLI this host can install, from its publisher,
        read again when ``refresh`` or older than ``LATEST_MAX_AGE``: ``version``,
        or ``error``, and ``checked_at``."""
        installer = self.a.installer
        if installer is None:
            return {}
        now = self.clock.now()
        stale = [
            name
            for name in self.installable()
            if refresh
            or name not in self.latest
            or now - self.latest[name]["at"] > LATEST_MAX_AGE
        ]

        async def look(name: str) -> None:
            try:
                found: dict[str, Any] = {"version": await installer.latest(name)}
            except Exception as exc:  # shown beside the agent as it is
                found = {"error": redact_secrets(str(exc))[0][:300]}
            self.latest[name] = {**found, "at": now}

        await asyncio.gather(*(look(n) for n in stale))
        return {
            name: {
                "version": entry.get("version"),
                "error": entry.get("error"),
                "checked_at": entry["at"].isoformat(),
            }
            for name, entry in self.latest.items()
            if name in self.installable()
        }

    def start_install(self, name: str, by: str) -> AgentInstall:
        """Install agent ``name``'s CLI in the background, unless it is being
        installed already. ``by`` passed ``service_gate`` (maintainers of the
        service's repository install software on its host)."""
        current = self.installs.get(name)
        if current is not None and current.state == "running":
            return current
        sources = self.installable()
        if self.a.installer is None or name not in sources:
            raise ValueError(f"{name} cannot be installed on this host")
        state = AgentInstall(
            name=name, by=by, source=sources[name], started_at=self.clock.now()
        )
        self.installs[name] = state
        task = asyncio.create_task(self._install(state), name=f"install-{name}")
        self._install_tasks.add(task)
        task.add_done_callback(self._install_tasks.discard)
        return state

    async def _install(self, state: AgentInstall) -> None:
        assert self.a.installer is not None

        async def on_line(line: str) -> None:
            text = redact_secrets(line.rstrip())[0]
            if text:
                state.lines = [*state.lines[-(INSTALL_LINES - 1) :], text[:300]]

        try:
            done = await self.a.installer.install(state.name, on_line)
        except Exception as exc:  # shown on the Settings page as it is
            state.state, state.error = "failed", redact_secrets(str(exc))[0]
            log.warning("installing %s failed: %s", state.name, exc)
        else:
            state.state, state.version = "done", done.version
            invalidate = getattr(self.a.agents, "invalidate_probe", None)
            if callable(invalidate):
                invalidate(state.name)
        state.finished_at = self.clock.now()
        await self.store.add_audit(
            AuditEntry(
                kind="service",
                actor=state.by,
                summary=f"installed {state.name} {state.version} from {state.source}"
                if state.state == "done"
                else f"installing {state.name} failed: {state.error}",
            )
        )
        self.tell_dashboards(EventKind.SERVICE_CHANGED)

    def runtime(self, name: str, account: str | None = None) -> Any:
        """Agent ``name``'s runtime, or a copy of it on ``account``'s own home folder
        (a person's login, or ``service:<id>`` for a service backup account); ``None``
        when there is no such agent."""
        runtime = (getattr(self.a.agents, "runtimes", None) or {}).get(name)
        if runtime is None:
            return None
        svc_id = parse_service_account_key(account)
        if svc_id == DEFAULT_SERVICE_ACCOUNT:
            return runtime
        if svc_id is not None:
            if self.a.service_accounts is None or not hasattr(runtime, "account_home"):
                return None
            slot = copy.copy(runtime)
            slot.account = None
            slot.account_home = self.a.service_accounts.home(name, svc_id)
            slot.provider = None
            return slot
        if self.a.people is None or not hasattr(runtime, "account_home"):
            return None
        mine = copy.copy(runtime)
        mine.account = str(account).lower()
        mine.account_home = self.a.people.home(str(account))
        mine.provider = None
        return mine

    def account_home(self, account: str | None, *, agent: str | None = None) -> Path:
        """The home folder agent CLIs sign in to for ``account``: the service user's
        own for the default service account, ``<data>/service-accounts/<agent>/<id>/home``
        for a backup service account, else the person's own (``store/people.py``)."""
        svc_id = parse_service_account_key(account)
        if svc_id == DEFAULT_SERVICE_ACCOUNT:
            return Path.home()
        if svc_id is not None:
            if self.a.service_accounts is None or not agent:
                raise ValueError("this host keeps no service backup account homes")
            return self.a.service_accounts.home(agent, svc_id)
        if self.a.people is None:
            raise ValueError("this host keeps no personal agent accounts")
        return self.a.people.home(str(account))

    def agents_isolated(self, name: str) -> bool:
        """Whether agent ``name``'s runs each get a container of their own, which a
        person's own account needs: on the host, every run could read every
        person's sign-in."""
        runtime = self.runtime(name)
        return getattr(runtime, "container_sandbox", None) is not None

    def start_login(
        self, name: str, account: str | None, by: str, option: str | None = None
    ) -> AgentLogin:
        """Start agent ``name``'s own sign-in for ``account`` (``None``: the service's,
        which ``by`` may change only past ``service_gate``; else ``by``'s own), to the
        account kind ``option`` where the CLI offers several, replacing one still
        waiting for the same account.

        Raises:
            ValueError: The agent cannot sign in here, or offers no ``option``.
        """
        runtime = self.runtime(name)
        can = getattr(runtime, "can_sign_in", None)
        if runtime is None or can is None or not can():
            raise ValueError(f"{name} has no sign-in of its own")
        for key, process in list(self.logins.items()):
            st = process.state
            if (st.agent, st.account) == (name, account) and st.state == "waiting":
                task = asyncio.create_task(process.cancel())
                self._background_tasks.add(task)
                task.add_done_callback(self._background_tasks.discard)
                del self.logins[key]
        state = AgentLogin(
            agent=name, account=account, by=by, started_at=self.clock.now()
        )
        try:
            process = runtime.start_login(  # type: ignore[attr-defined]
                self.account_home(account, agent=name), state, option
            )
        except RuntimeError as e:
            raise ValueError(str(e)) from e
        self.logins[state.id] = process
        self._signed_in.pop((name, account), None)
        task = asyncio.create_task(
            self._after_login(process, name, account), name=f"after-{state.id}"
        )
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return state

    async def _after_login(self, process: Any, name: str, account: str | None) -> None:
        """Once a sign-in ends: ask the CLI again, let routes use an agent the
        service's account now signs, and tell the dashboards."""
        wait = getattr(process, "wait", None)
        if callable(wait):
            with contextlib.suppress(Exception):
                await wait()
        self.forget_signed_in(name, account)
        state = getattr(process, "state", None)
        if state is not None and state.state == "done":
            qkey = name if account is None else f"{name}@{account.lower()}"
            self._quotas.pop(qkey, None)
            self._quota_tried.pop(qkey, None)
            reset = getattr(self.a.agents, "reset_breakers", None)
            if callable(reset):
                reset(name, account=account)
            if is_service_account_key(account):
                await self.check_sign_ins()
                self.refresh_quota_later(name, account)
        self.tell_dashboards(EventKind.SERVICE_CHANGED)

    def forget_signed_in(self, name: str, account: str | None) -> None:
        """Ask the CLI again next time, after a sign-in or sign-out."""
        self._signed_in.pop((name, account), None)

    async def signed_in(self, name: str, account: str | None = None) -> bool | None:
        """Whether agent ``name``'s CLI is signed in for ``account``; ``None`` when it
        cannot tell. Kept for ``SIGNED_IN_SECONDS``; up to ``VIEW_STALE_LIMIT``, the
        kept answer comes at once while the CLI is asked again behind it. A sign-in
        since the answer asks at once."""
        kept = self._signed_in.get((name, account))
        now = self.clock.now()
        signed_since = any(
            p.state.agent == name
            and p.state.account == account
            and p.state.state == "done"
            and kept is not None
            and p.state.started_at >= kept[0]
            for p in self.logins.values()
        )
        age = (now - kept[0]).total_seconds() if kept is not None else None
        if kept is not None and not signed_since and age < SIGNED_IN_SECONDS:
            return kept[1]
        runtime = self.runtime(name)
        check = getattr(runtime, "signed_in", None)
        if check is None or not self.agent_ready(name):
            return None
        key = (name, account)
        asking = self._signed_in_reads.get(key)
        if asking is None:
            asking = asyncio.ensure_future(self._ask_signed_in(name, account, check))
            self._signed_in_reads[key] = asking
            asking.add_done_callback(lambda _: self._signed_in_reads.pop(key, None))
            # A check nobody waits for may fail; the next view asks again.
            asking.add_done_callback(lambda f: f.cancelled() or f.exception())
        if kept is not None and not signed_since and age < VIEW_STALE_LIMIT:
            return kept[1]
        return await asyncio.shield(asking)

    async def _ask_signed_in(
        self, name: str, account: str | None, check: Any
    ) -> bool | None:
        """Ask agent ``name``'s CLI whether ``account`` is signed in, and keep it."""
        now = self.clock.now()
        runtime = self.runtime(name)
        found = await check(self.account_home(account, agent=name))
        self._signed_in[(name, account)] = (now, found)
        signed_out = getattr(self.a.agents, "signed_out", None)
        if account is None and isinstance(signed_out, set):
            pool = (getattr(self.a.agents, "account_pools", None) or {}).get(name)
            has_alt = pool is not None and any(
                slot.enabled and not slot.is_default for slot in pool.accounts
            )
            if (
                found is False
                and getattr(runtime, "provider", None) is None
                and not has_alt
            ):
                signed_out.add(name)
            elif found is not False or getattr(runtime, "provider", None) is not None:
                signed_out.discard(name)
        return found

    def cached_quota(self, name: str, account: str | None = None) -> AgentQuota | None:
        """Non-blocking cached quota reading for ``(name, account)``; schedules a
        background refresh when missing or stale so routing never stalls on ``/usage``."""
        key = name if account is None else f"{name}@{account.lower()}"
        kept = self._quotas.get(key)
        now = self.clock.now()
        age = (now - kept.read_at).total_seconds() if kept else None
        if age is None or age >= QUOTA_SECONDS:
            self.refresh_quota_later(name, account)
        return kept

    def refresh_quota_later(self, name: str, account: str | None = None) -> None:
        """Trigger a throttled background quota refresh for ``(name, account)``."""
        key = name if account is None else f"{name}@{account.lower()}"
        if key in self._quota_reads:
            return
        now = self.clock.now()
        tried = self._quota_tried.get(key)
        if tried is not None and (now - tried).total_seconds() < QUOTA_FRESH_SECONDS:
            return
        if not self.agent_ready(name):
            return
        runtime = self.runtime(name, account)
        if getattr(runtime, "quota", None) is None:
            return

        async def _refresh() -> None:
            with contextlib.suppress(Exception):
                await self.agent_quota(name, fresh=True, account=account)

        task = asyncio.create_task(_refresh(), name=f"quota-{key}")
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    async def agent_quota(
        self, name: str, fresh: bool = False, account: str | None = None
    ) -> AgentQuota | None:
        """What agent ``name``'s CLI says is left of ``account``'s limits (the
        service's own by default); ``None`` when it cannot report them, or has not
        yet. A reading is kept for ``QUOTA_SECONDS``, or ``QUOTA_FRESH_SECONDS`` when
        ``fresh``. Past that, up to ``VIEW_STALE_LIMIT``, a view gets the kept one at
        once while the CLI is asked again in the background; an older or missing one
        waits at most ``QUOTA_WAIT_SECONDS`` for the new reading. The CLI is asked at most
        once per ``QUOTA_SECONDS`` unless ``fresh``, which waits for its answer."""
        read = getattr(self.runtime(name, account), "quota", None)
        if read is None or not self.agent_ready(name):
            return None
        key = name if account is None else f"{name}@{account.lower()}"
        kept = self._quotas.get(key)
        now = self.clock.now()
        age = (now - kept.read_at).total_seconds() if kept else None
        if age is not None and age < (QUOTA_FRESH_SECONDS if fresh else QUOTA_SECONDS):
            return kept
        reading = self._quota_reads.get(key)
        tried = self._quota_tried.get(key)
        if (
            reading is None
            and not fresh
            and tried is not None
            and (now - tried).total_seconds() < QUOTA_SECONDS
        ):
            return kept  # the last read failed: not again before its time
        started = reading is None
        if reading is None:
            self._quota_tried[key] = now

            async def ask() -> AgentQuota | None:
                found = await read()
                last = self._quotas.get(key)
                # A read that failed (no limits in it) does not replace a good one:
                # the page shows that one, with when it was read.
                if found is not None and (
                    found.buckets or last is None or not last.buckets
                ):
                    self._quotas[key] = found.model_copy(
                        update={"read_at": self.clock.now()}
                    )
                return self._quotas.get(key)

            reading = asyncio.ensure_future(ask())
            self._quota_reads[key] = reading
            reading.add_done_callback(lambda _: self._quota_reads.pop(key, None))
            reading.add_done_callback(lambda f: f.cancelled() or f.exception())
        if fresh:
            return await asyncio.shield(reading)
        if kept is not None and age is not None and age < VIEW_STALE_LIMIT:
            return kept
        if not started:
            return kept  # the view that asked the CLI waited for it; others do not
        try:
            return await asyncio.wait_for(asyncio.shield(reading), QUOTA_WAIT_SECONDS)
        except TimeoutError:
            # The page says when the kept reading was taken (``AgentQuota.read_at``).
            return kept

    def agent_ready(self, name: str) -> bool:
        """Whether agent ``name`` is enabled and installed on this host; ``True`` for
        runners that cannot tell (the test fakes)."""
        ready = getattr(self.a.agents, "ready", None)
        return bool(ready(name)) if callable(ready) else True

    async def own_agents(self, login: str) -> list[str]:
        """The agents ``login`` runs on their own accounts here, which the work they
        ask for tries first (``AgentRouter.own_agents``)."""
        own = getattr(self.a.agents, "own_agents", None)
        return list(await own(login)) if callable(own) else []

    def agent_usable(self, name: str) -> bool:
        """Whether agent ``name`` is ready and its account is not known to be signed
        out: what pickers offer and the default falls to."""
        usable = getattr(self.a.agents, "usable", None)
        return bool(usable(name)) if callable(usable) else self.agent_ready(name)

    async def check_sign_ins(self) -> None:
        """Ask each installed agent CLI whether its service account(s) are signed in,
        so routes and pickers pass over those with no signed-in account and no model
        provider (``AgentRouter.signed_out``)."""
        router = self.a.agents
        if not hasattr(router, "signed_out"):
            return
        before = set(router.signed_out)
        pools = getattr(router, "account_pools", None) or {}
        for name, runtime in list(getattr(router, "runtimes", {}).items()):
            if not self.agent_ready(name):
                continue
            pool = pools.get(name)
            if pool is not None and pool.accounts:
                any_usable = False
                for slot in pool.accounts:
                    if not slot.enabled:
                        continue
                    if slot.provider is not None:
                        any_usable = True
                        continue
                    login_acct = service_account_key(slot.id)
                    status = await self.signed_in(name, login_acct)
                    if status is not False:
                        any_usable = True
                        if status is True:
                            self.refresh_quota_later(name, login_acct)
                if any_usable:
                    router.signed_out.discard(name)
                else:
                    router.signed_out.add(name)
            elif getattr(runtime, "provider", None) is not None:
                router.signed_out.discard(name)
            else:
                status = await self.signed_in(name)
                if status is False:
                    router.signed_out.add(name)
                else:
                    router.signed_out.discard(name)
                    if status is True:
                        self.refresh_quota_later(name, None)
        if router.signed_out != before:
            self.tell_dashboards(EventKind.SERVICE_CHANGED)

    async def view_repo(self, repo: str) -> RepoInfo:
        """``repo``'s settings and branch rules for the dashboard's views, read from
        the forge at most once every ``VIEW_CACHE_SECONDS`` (each PR's progress and
        code owners need them, and the PR list shows many PRs at once). What the
        service acts on reads them live."""
        return await self.view_cached(
            ("repo", repo), lambda: self.a.forge.get_repo(repo)
        )

    async def view_behind(self, repo: str, base: str, head: str) -> int | None:
        """How many commits of branch ``base`` the commit ``head`` lacks, for the
        dashboard's views, kept like ``view_repo``."""
        return await self.view_cached(
            ("behind", repo, base, head),
            lambda: self.a.forge.behind_by(repo, base, head),
        )

    async def view_file(self, repo: str, path: str, ref: str | None) -> str | None:
        """A file of ``repo`` at ``ref`` for the dashboard's views (CODEOWNERS), kept
        like ``view_repo``."""
        return await self.view_cached(
            ("file", repo, path, ref or ""),
            lambda: self.a.forge.get_file(repo, path, ref),
        )

    async def view_codeowners(
        self, repo: str, path: str | None, ref: str | None
    ) -> tuple[str | None, list[Any]]:
        """The CODEOWNERS path and parsed rules of ``repo`` at ``ref`` for the
        dashboard's views, kept like ``view_repo`` so a repository without a
        CODEOWNERS file is probed once per cache window instead of four paths per
        view."""
        from .domain.codeowners import codeowners_locations, parse_codeowners

        async def _load() -> tuple[str | None, list[Any]]:
            for location in [path] if path else list(codeowners_locations(repo)):
                text = await self.view_file(repo, location, ref)
                if text:
                    return location, parse_codeowners(text)
            return None, []

        return await self.view_cached(
            ("codeowners", repo, path or "", ref or ""), _load
        )

    def forget_views(self, *kinds: str) -> None:
        """Drop what ``view_cached`` keeps under keys of these ``kinds`` (their first
        part), after a change the next view must show."""
        for kind in kinds:
            self._views_dropped[kind] = self._views_dropped.get(kind, 0) + 1
        for key in [k for k in self._views if k and k[0] in kinds]:
            del self._views[key]

    async def view_cached(
        self,
        key: tuple[str, ...],
        read: Any,
        seconds: float = VIEW_CACHE_SECONDS,
        *,
        stale_seconds: float | None = VIEW_STALE_LIMIT,
    ) -> Any:
        """What ``read`` returns, kept under ``key`` for ``seconds``, for what the
        dashboard's views show; what the service acts on reads live. When
        ``stale_seconds`` is positive, a value older than ``seconds`` but younger than
        ``max(seconds, stale_seconds)`` is shown at once while it is read again, so a
        page does not wait on the forge for what it showed before; an older one,
        none, or ``stale_seconds=0`` / ``None`` is waited for."""
        now = self.clock.now()
        kind = key[0] if key else ""
        hit = self._views.get(key)
        age = (now - hit[0]).total_seconds() if hit is not None else None
        if hit is not None and age is not None and age < seconds:
            return hit[1]
        dropped = self._views_dropped.get(kind, 0)
        reading = self._view_reads.get(key)
        if reading is None or self._view_read_gen.get(key) != dropped:
            # One read for every view that asks at once; never join a read that
            # started before ``forget_views`` retired this view kind.
            reading = asyncio.ensure_future(read())
            self._view_reads[key] = reading
            self._view_read_gen[key] = dropped

            def kept(done: asyncio.Future[Any]) -> None:
                if self._view_reads.get(key) is done:
                    self._view_reads.pop(key, None)
                    self._view_read_gen.pop(key, None)
                if done.cancelled() or done.exception() is not None:
                    return  # the next view reads again
                if self._views_dropped.get(kind, 0) == dropped:
                    done_now = self.clock.now()
                    if len(self._views) >= self._views_max:
                        cutoff = done_now - timedelta(seconds=VIEW_STALE_LIMIT)
                        for stale_key in [
                            k for k, (at, _) in self._views.items() if at < cutoff
                        ]:
                            del self._views[stale_key]
                        if len(self._views) >= self._views_max:
                            oldest = sorted(
                                self._views.items(), key=lambda kv: kv[1][0]
                            )
                            for old_key, _ in oldest[: len(self._views) // 4 + 1]:
                                del self._views[old_key]
                    self._views[key] = (done_now, done.result())

            reading.add_done_callback(kept)
        if (
            hit is not None
            and age is not None
            and stale_seconds is not None
            and stale_seconds > 0
            and age < max(seconds, stale_seconds)
        ):
            return hit[1]
        return await asyncio.shield(reading)

    async def runs_on_for(
        self, route: Route | None, login: str | None, kind: str
    ) -> str | None:
        """The agent a task of ``kind`` that ``login`` asked for runs on now, when
        nobody picked one: their default, or else their own agent first
        (``AgentRouter.firsts``), except for a verification, else ``runs_on``."""
        if login and kind not in KEEPS_OWN_PRIMARY:
            firsts = getattr(self.a.agents, "firsts", None)
            if callable(firsts):
                first, on_service = await firsts(login)
                usable = next(
                    (n for n in first if n not in on_service or self.agent_usable(n)),
                    None,
                )
                if usable:
                    return usable
            else:
                first = await self.own_agents(login)
                if first:
                    return first[0]
        return self.runs_on(route)

    def runs_on(self, route: Route | None) -> str | None:
        """The agent ``route`` runs on now: its first agent that is ready, else its
        primary."""
        if route is None:
            return None
        runs_on = getattr(self.a.agents, "runs_on", None)
        return (runs_on(route) if callable(runs_on) else None) or route.primary

    def poll_now(self, repo: str, again: bool = False) -> bool:
        """Read ``repo``'s PRs now instead of at the next scheduled poll, in the
        background (a first poll reads every open PR): after its approved profile
        changed, which a first approval makes active, when a maintainer asks, or when
        the forge says something changed (a webhook). With ``again``, a poll asked
        for while one runs runs once more after it, so a change that came during it
        is read too.

        Returns whether a poll started; ``False`` when one is already running.
        """
        running = self._polls.get(repo)
        if not self.serves(repo):
            return False
        if running is not None and not running.done():
            if again:
                self._poll_again.add(repo)
            return False

        async def poll() -> None:
            while True:
                self._poll_again.discard(repo)
                record = await self.store.get_repo(repo)
                if record is None or not record.active:
                    return
                try:
                    await self.poller.poll_repo(repo)
                except Exception:
                    log.exception("polling %s on request failed", repo)
                if repo not in self._poll_again:
                    return

        self._polls[repo] = asyncio.create_task(poll(), name=f"poll {repo}")
        return True

    def checking_prs(self, repo: str) -> bool:
        """Whether ``check_prs`` is reading ``repo``'s PRs now."""
        task = self._checks.get(repo)
        return task is not None and not task.done()

    def check_progress(self, repo: str) -> dict[str, int] | None:
        """How far ``check_prs`` got on ``repo``: PRs ``done`` of ``total`` (0 while
        it still lists them); ``None`` when no check runs."""
        if not self.checking_prs(repo):
            return None
        return dict(self._check_progress.get(repo) or {"done": 0, "total": 0})

    def check_prs(self, repo: str) -> bool:
        """Read every open PR of ``repo`` from the forge again now, in full, one at a
        time in the background: a poll reads in full only the PRs whose update time
        changed, and the forge's own verdicts (a review decision) can trail that.
        Scheduled PRs go first, and each one's merge job then looks at its step
        again (``check_scheduled``). Dashboards hear of each PR as it is read.
        Returns whether a check started; ``False`` when one is already running or
        the service does not read ``repo``."""
        if not self.serves(repo) or self.checking_prs(repo):
            return False

        progress = {"done": 0, "total": 0}
        self._check_progress[repo] = progress

        async def check() -> None:
            record = await self.store.get_repo(repo)
            if record is None or not record.active:
                return
            try:
                await self.poller.poll_repo(repo)
            except Exception:
                log.exception("polling %s before checking its PRs failed", repo)
            armed = {a.number for a in await self.store.list_arms(repo)}
            others = [
                pr.number
                for pr in await self.store.list_snapshots(repo)
                if pr.number not in armed
            ]
            progress["total"] = len(armed) + len(others)
            self.tell_dashboards(EventKind.PR_REFRESHED, repo)
            for number in sorted(armed):
                await self.check_scheduled(repo, number)
                progress["done"] += 1
            for number in others:
                await self._refresh_pr(repo, number)
                progress["done"] += 1

        self._checks[repo] = asyncio.create_task(check(), name=f"check {repo}")
        return True

    async def check_scheduled(self, repo: str, number: int) -> None:
        """Read a scheduled PR from the forge again now, and have its merge job look
        at its step again: its CI, its approvals, and whether it may merge."""
        await self._refresh_pr(repo, number)
        await self.bus.publish(
            Event(
                kind=EventKind.MERGE_QUEUE,
                repo=repo,
                number=number,
                payload={"after": "check"},
            )
        )

    # -- operations used by the dashboard and the CLI ----------------------------------

    async def add_repo(self, repo: str, added_by: str) -> RepoRecord:
        """Start onboarding. The repository stays inactive until its maintainers approve a profile.

        Adding it again drafts its profile again while the memory repo has no profile
        layer for it, as when the onboarding agent never ran; the draft is a change
        its maintainers approve like any other.

        Raises:
            ValueError: This is a development instance and ``repo`` is not its sandbox.
        """
        if not self.serves(repo):
            raise ValueError(
                f"this development instance serves only its sandbox repository "
                f"{self.settings.sandbox_repo}, not {repo}"
            )
        repo = await self.canonical_repo(repo)
        for known in await self.store.list_repos():
            if known.repo != repo and known.repo.lower() == repo.lower():
                raise ValueError(
                    f"{repo} is already added as {known.repo}; rename it with "
                    f"`am repo rename {known.repo} {repo}`"
                )
        record = await self.store.get_repo(repo)
        if record is None:
            record = RepoRecord(
                repo=repo, active=False, added_by=added_by, added_at=self.clock.now()
            )
        lock = await self.profiles.lock(repo)
        record.active = lock is not None
        await self.store.save_repo(record)
        await self.store.add_audit(
            AuditEntry(
                kind="config", repo=repo, actor=added_by, summary="repository added"
            )
        )
        drafted = await self.a.memory.read_text(profile_path(repo)) is not None
        if lock is None or not drafted:
            await self.bus.publish(
                Event(kind=EventKind.REPO_ADDED, repo=repo, payload={"by": added_by})
            )
        return record

    async def rename_repo(self, old: str, new: str, login: str) -> int:
        """Rename repository ``old`` to ``new``, its spelling on GitHub, when they
        differ only in letter case: its memory folder (the approved lock is stamped
        with the new name, nothing else in it changes), and every record in the store.
        Only someone who may configure the repository may do it, as for any change to
        its profile. Run it while the service is stopped. Returns the rows changed.

        Raises:
            ValueError: The names differ in more than case, ``new`` is not GitHub's
                spelling, ``old`` is not a repository the service serves, or
                ``login`` may not configure it.
        """
        if old == new or old.lower() != new.lower():
            raise ValueError("a rename may change only the letter case of a name")
        if await self.store.get_repo(old) is None:
            raise ValueError(f"the service has no repository named {old}")
        canonical = await self.canonical_repo(old)
        if canonical != new:
            raise ValueError(f"GitHub spells it {canonical}, not {new}")
        decision = await self.gate.check(
            new, login, await self.profiles.active(old), person=True
        )
        if not decision.allowed:
            raise ValueError(decision.reason)
        files: dict[str, str | None] = {}
        moved: dict[str, str | None] = {}
        for path in await self.a.memory.list_files(repo_dir(old)):
            text = await self.a.memory.read_text(path)
            files[path] = (
                None  # deletions first: on a case-insensitive disk the paths collide
            )
            target = repo_dir(new) + path[len(repo_dir(old)) :]
            if path == lock_path(old) and text:
                lock = parse_lock(text, path)
                if lock is not None:
                    profile = {**lock.profile, "repo": new}
                    text = lock.model_copy(
                        update={
                            "repo": new,
                            "profile": profile,
                            "hash": content_hash(profile),
                        }
                    ).to_yaml()
            moved[target] = text
        if files:
            await self.a.memory.commit_direct(
                {**files, **moved},
                f"memory: rename {old} to {new}, its name on GitHub",
                login,
            )
        changed = await self.store.rename_repo(old, new)
        self.profiles.invalidate(old)
        self.profiles.invalidate(new)
        await self.store.add_audit(
            AuditEntry(
                kind="config",
                repo=new,
                actor=login,
                summary=f"renamed {old} to {new} ({changed} records, {len(files)} memory files)",
            )
        )
        return changed

    async def canonical_repo(self, repo: str) -> str:
        """GitHub's spelling of ``repo`` (names are not case-sensitive there), or
        ``repo`` itself when GitHub cannot say."""
        try:
            return (await self.a.forge.get_repo(repo)).name or repo
        except Exception as e:  # unreachable or unknown: keep what was given
            log.warning("could not read %s's name from GitHub: %s", repo, e)
            return repo

    async def open_lock_change(
        self, repo: str, profile_hash: str
    ) -> MemoryChange | None:
        """The open change that locks ``repo`` at ``profile_hash``, if one waits.

        Approving the same candidate again (after its write to the memory repo
        failed) retries that change instead of staging a second one, which would
        conflict with the first when both merge.
        """
        path = lock_path(repo)
        for change in await self.store.list_memory_changes(MemoryChangeState.OPEN):
            if change.service or change.repos != [repo] or path not in change.files:
                continue
            try:
                lock = parse_lock(change.files[path], path)
            except ProfileError:
                continue
            if lock is not None and lock.hash == profile_hash:
                return change
        return None

    async def approve_memory_change(
        self, change_id: str, login: str
    ) -> tuple[list[GateDecision], str | None]:
        """Record ``login``'s approval for each affected repository they maintain, then try to merge."""
        change = await self.store.get_memory_change(change_id)
        if change is None or change.state != MemoryChangeState.OPEN:
            raise ValueError(f"memory change {change_id} is not open")
        decisions = []
        if change.service:
            decision = await self._service_change_gate(change, login)
            decisions.append(decision)
            if decision.allowed and login not in change.approvals.get(
                decision.repo, []
            ):
                change.approvals.setdefault(decision.repo, []).append(login)
        for repo in change.repos:
            current = await self.profiles.active(repo)
            decision = await self.gate.check(repo, login, current, person=True)
            decisions.append(decision)
            if decision.allowed and login not in change.approvals.get(repo, []):
                change.approvals.setdefault(repo, []).append(login)
        if (
            any(lock_path(r) in change.files for r in change.repos)
            and login not in change.approvals.get(OWNER_APPROVAL, [])
            and await self._is_owner(login)
        ):
            # A change to when reviews start on their own waits for the owner too.
            change.approvals.setdefault(OWNER_APPROVAL, []).append(login)
        await self.store.save_memory_change(change)
        await self.store.add_audit(
            AuditEntry(
                kind="memory",
                actor=login,
                summary=f"approval for {change.title}",
                data={
                    "change": change.id,
                    "decisions": [d.model_dump(mode="json") for d in decisions],
                },
            )
        )
        state = await self.actuator.merge_memory(change_id)
        if change.service and state == MemoryChangeState.MERGED:
            await self.reload_settings()
            if ACCESS_PATH in change.files:
                await self.reload_access()
        return decisions, state

    async def reject_memory_change(
        self, change_id: str, login: str, reason: str = ""
    ) -> MemoryChange:
        clean = reason.strip()
        change = await self.store.get_memory_change(change_id)
        if change is None or change.state != MemoryChangeState.OPEN:
            raise ValueError(f"memory change {change_id} is not open")
        if change.service and login != change.requested_by:
            decision = await self._service_change_gate(change, login)
            if not decision.allowed:
                raise PermissionError(decision.reason)
        for repo in change.repos:
            decision = await self.gate.check(
                repo, login, await self.profiles.active(repo), person=True
            )
            if not decision.allowed:
                raise PermissionError(decision.reason)
        change.state = MemoryChangeState.REJECTED
        change.rejected_reason = (
            f"{login}: {clean}" if clean else f"rejected by {login}"
        )
        await self.store.save_memory_change(change)
        await self.a.memory.drop_change(change)
        await self.store.add_audit(
            AuditEntry(
                kind="memory",
                actor=login,
                summary=f"rejected {change.title}: {clean}"
                if clean
                else f"rejected {change.title}",
            )
        )
        return change


class _JobRunner:
    """Tags each agent task with the job that asked for it."""

    def __init__(self, inner: AgentRunner, job_id: str) -> None:
        self._inner = inner
        self._job = job_id

    async def run(self, task: Any, route: Route, output_model: Any = None) -> Any:
        return await self._inner.run(
            task.model_copy(update={"job_id": self._job}), route, output_model
        )

    async def health(self, fresh: bool = False) -> Any:
        return await self._inner.health(fresh)


def _changed_since(path: Path, cutoff_ts: float) -> bool:
    """Whether ``path`` or any entry inside it was modified after ``cutoff_ts``,
    without following symlinks."""
    try:
        info = path.lstat()
    except OSError:
        return False
    if info.st_mtime >= cutoff_ts:
        return True
    if not stat.S_ISDIR(info.st_mode):
        return False
    for folder, dirs, files in os.walk(path):
        for name in [*dirs, *files]:
            try:
                if os.lstat(os.path.join(folder, name)).st_mtime >= cutoff_ts:
                    return True
            except OSError:
                continue
    return False


def _prune_chat_attachments(
    scratch_dir: Path, cutoff_ts: float, keep_threads: frozenset[str]
) -> int:
    """Remove per-thread chat attachment folders idle past ``cutoff_ts`` (design 7.3),
    skipping active threads and never following symlinks."""
    removed = 0
    for folder_name in ("chat-attachments", "chat-attachments-meta"):
        root = scratch_dir / folder_name
        if root.is_symlink() or not root.is_dir():
            continue
        try:
            entries = sorted(root.iterdir())
        except OSError:
            continue
        for entry in entries:
            if entry.is_symlink() or entry.name in keep_threads:
                continue
            if _changed_since(entry, cutoff_ts):
                continue
            if entry.is_dir():
                shutil.rmtree(entry, ignore_errors=True)
            else:
                entry.unlink(missing_ok=True)
            removed += 1
    return removed
