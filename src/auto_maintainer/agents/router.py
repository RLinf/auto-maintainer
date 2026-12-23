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

"""The agent router: routes, fallback, circuit breakers, budgets, structured output.

A route names a primary runtime and fallbacks. The router tries them in order and
skips a runtime that is unknown, disabled, not installed (its ``installed()`` says
so), over its daily budget, or whose circuit breaker is open. A missing CLI opens
no breaker, so installing it makes it usable at once. A breaker opens for the whole
runtime after an ``auth``, ``quota``, or ``crash`` failure, and for one task kind on
that runtime after two invalid structured answers in a row (evaluated after any
fresh-session retry) or after a ``timeout``, only when another runtime in the route
is usable (a long reproduction that runs out of time or a bad structured answer
leaves the other task kinds running, never locks out the sole usable runtime, and
skips unusable fallbacks). A timed-out task holding a test-machine session stops
without trying fallbacks on the expired session. Breakers close on the next success
or after the cool-down. ``route.model`` applies to the primary runtime only, since
model names differ between CLIs; ``route.effort`` (unless the agent has its own
``effort``) and ``route.timeout_seconds`` apply to every attempt.

A task a person asked for tries first the agents they run on their own accounts
(``own_agents``), then its route, unless they chose its agent, it resumes a session,
or it is a verification (``KEEPS_OWN_PRIMARY``: a second opinion from another agent).
A run on a person's own account has breakers of its own and counts against no
budget of the service's: it says nothing about the service's accounts.
"""

from __future__ import annotations

import asyncio
import copy
import inspect
import logging
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from ..domain.access import ServiceUse
from ..domain.agents import (
    QUICK_TIMEOUT_SECONDS,
    AgentEvent,
    AgentEventType,
    AgentQuota,
    AgentResult,
    AgentTask,
    RuntimeHealth,
    quota_below_reserve,
)
from ..domain.clock import Clock, SystemClock
from ..domain.ids import new_id
from ..domain.ports import (
    AgentQuestions,
    AgentRuntime,
    PersonalAgents,
    ProgressObserver,
    ServiceAccountHomes,
)
from ..domain.profile import Route
from ..domain.records import AgentRunRecord
from ..domain.settings import (
    DEFAULT_MIN_QUOTA_REMAINING,
    DEFAULT_SERVICE_ACCOUNT,
    KEEPS_OWN_PRIMARY,
    Budget,
    ProviderBinding,
    ResolvedServiceAccount,
    ServiceAccountPool,
    protocol_for,
    service_account_key,
)
from .exec import Inbox, Told, parse_retry_after
from .sandbox import scrub
from .structured import extract_json, repair_prompt, schema_instructions, validate

UsageToday = Callable[[str], Awaitable[tuple[int, float]]]
"""Runs and US dollars a runtime has used today."""
RecordRun = Callable[[AgentRunRecord], Awaitable[None]]

log = logging.getLogger(__name__)


def _scrubbed(value: Any) -> Any:
    """``value`` with every string in it scrubbed of credentials."""
    if isinstance(value, str):
        return scrub(value)
    if isinstance(value, dict):
        return {k: _scrubbed(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_scrubbed(v) for v in value]
    return value


QUICK_KINDS = frozenset(
    {
        "triage",
        "evaluate",
        "ci_diagnose",
        "comment_check",
        "translate",
        "form",
        "hygiene",
        "issue_comment_triage",
    }
)
"""Task kinds that run on an agent's ``quick_model`` (the service settings), when it
has one: short answers from what the prompt holds, where a faster model costs less
and answers as well."""


def is_quick(task: AgentTask) -> bool:
    """Whether ``task`` runs on an agent's quick model (``QUICK_KINDS``, or any task
    with a ``quick`` budget)."""
    return task.budget == "quick" or str(task.kind) in QUICK_KINDS


SERVICE_CODE_KINDS = frozenset({"chat", "governance", "onboard"})
"""Task kinds about the service itself, which read its own code to see how it does
something: conversations and configuring it. Work on a target repository (reviews,
CI diagnosis, scores) never needs it, and an agent offered it reads it anyway."""


def reads_service_code(task: AgentTask) -> bool:
    """Whether ``task`` is offered the service's own code: a kind in
    ``SERVICE_CODE_KINDS``, or a conversation about a review or a change
    (``activity`` ``*_talk``), where people ask why the service did something."""
    return str(task.kind) in SERVICE_CODE_KINDS or (task.activity or "").endswith(
        "_talk"
    )


_BREAKING_KINDS = frozenset({"auth", "quota", "crash"})
"""Failures that say the runtime itself is unusable: its breaker opens for every task.
A timeout says the task took too long, so it pauses only that kind of task there; a
``transient`` error (per-session executor glitch or upstream 404/500/503) retries or
falls back without opening a breaker."""

SOLE_CRASH_COOLDOWN = timedelta(seconds=60)
"""Short cool-down when a ``crash`` hits the sole usable runtime in a route, so one
bad process never locks out the entire service for half an hour."""


@dataclass
class BreakerState:
    open_until: datetime | None = None
    reason: str = ""
    invalid_streak: int = 0


def effective_permissions(route: Route, runtime: AgentRuntime, task: AgentTask) -> str:
    """``bypass`` for a runtime that runs each task in its own container (it holds
    nothing worth taking; design 5.7). Otherwise the agent's own mode when the service
    settings give it one, else the route's; ``bypass`` falls back to ``auto`` unless it
    is allowed on this runtime (by ``allow_bypass`` or by the agent's own ``bypass``),
    the CLI has a bypass mode, and the input is trusted or the route sets
    ``bypass_untrusted``."""
    if (
        getattr(runtime, "container_sandbox", None) is not None
        and runtime.capabilities().bypass
    ):
        return "bypass"  # in its own container everything is permitted
    own = getattr(runtime, "own_permissions", None)
    mode = own or route.permissions
    if mode != "bypass":
        return mode
    allowed = own == "bypass" or getattr(runtime, "allow_bypass", False)
    if not (allowed and runtime.capabilities().bypass):
        return "auto"
    if task.untrusted_input and not route.bypass_untrusted:
        return "auto"
    return "bypass"


PROBE_SECONDS = 300.0
"""How long a runtime's answering ``--version`` probe is shown before it runs again."""


class AgentRouter:
    """Implements ``AgentRunner`` over a set of runtimes.

    Args:
        runtimes: Runtimes by name.
        clock: Time source for breaker cool-downs.
        budgets: Daily limits by runtime name.
        usage_today: Returns ``(runs, usd)`` a runtime used today; required for budgets.
        record_run: Called with a record of every attempt.
        cooldown_seconds: How long an open breaker stays open.
        disabled: Runtime names to skip.
    """

    def __init__(
        self,
        runtimes: Mapping[str, AgentRuntime],
        *,
        clock: Clock | None = None,
        budgets: Mapping[str, Budget] | None = None,
        account_pools: Mapping[str, ServiceAccountPool] | None = None,
        usage_today: UsageToday | None = None,
        record_run: RecordRun | None = None,
        cooldown_seconds: float = 1800,
        disabled: Iterable[str] = (),
        service_code: Path | None = None,
    ) -> None:
        self.runtimes = dict(runtimes)
        self._probes: dict[str, tuple[Any, float, RuntimeHealth]] = {}
        """Each runtime's last answering probe, with the runtime and when."""
        self._probes_dropped: dict[str, int] = {}
        """How many times each runtime's kept probe was dropped (``invalidate_probe``):
        a probe that started before a drop keeps nothing, so it cannot put back an old
        version."""
        self.service_code = service_code
        """The service's own code at the commit it runs, which every run may read
        (mounted read-only, and named in the prompt), so an agent can see how the
        service works."""
        self.people: PersonalAgents | None = None
        """Each person's own agent accounts; a task someone asked for runs on theirs
        when they turned it on for that agent (``_account``)."""
        self.service_accounts: ServiceAccountHomes | None = None
        """Isolated host home directories for service backup CLI accounts."""
        self.account_pools: dict[str, ServiceAccountPool] = dict(account_pools or {})
        """Per-runtime ordered service account pools and selection strategies."""
        self.clock = clock or SystemClock()
        self.budgets = dict(budgets or {})
        self.usage_today = usage_today
        self.record_run = record_run
        self.cooldown = timedelta(seconds=cooldown_seconds)
        self.disabled = set(disabled)
        self.signed_in_check: Callable[..., Awaitable[bool | None]] | None = None
        """Whether a service account of an agent is signed in (``Service.signed_in``).
        An account found not signed in that has no model provider is passed over."""
        self.quota_check: Callable[[str, str | None], AgentQuota | None] | None = None
        """Non-blocking cached quota reader (``Service.cached_quota``) for proactive
        reserve-threshold checks."""
        self.after_service_run: Callable[[str, str | None], None] | None = None
        """Called after a service CLI account finishes a run so its quota cache
        refreshes asynchronously."""
        self.person_limit: Callable[[str], Awaitable[str | None]] | None = None
        self.service_use: Callable[[str, str | None], Awaitable[ServiceUse]] | None = (
            None
        )
        """What of the service's agents and model APIs a person's task may run on
        (``Service.service_use``, design 2.7); their own they may always use."""
        """Why the person who asked for a task may not run it on the service's own
        agent accounts and model APIs now, such as a token limit they reached
        (``Service.over_limit``); ``None`` when they may. Their own accounts are
        never limited."""
        self.signed_out: set[str] = set()
        """Agents last found not signed in and without a model provider: ``usable``
        and ``runs_on`` pass over them."""
        self.breakers: dict[str, BreakerState] = {}
        self.output_breakers: dict[tuple[str, str], BreakerState] = {}
        """Breakers opened by invalid answers or timeouts, per runtime/account and task kind."""
        self._sticky_account: dict[str, str] = {}
        """Last succeeding service account id per runtime, for ``sticky`` strategy."""
        self._rr_cursor: dict[str, int] = {}
        """Next starting index per runtime, for ``round_robin`` strategy."""
        self._session_accounts: dict[tuple[str, str], str] = {}
        """Which service account id created each ``(runtime, session_id)``."""
        self.questions: AgentQuestions | None = None
        self.progress: ProgressObserver | None = None
        self.inbox = Inbox()
        """Reviewers' messages for the agents running now, by job."""
        self._bind_inbox()

    def _bind_inbox(self) -> None:
        for runtime in self.runtimes.values():
            if hasattr(runtime, "inbox"):
                runtime.inbox = self.inbox  # type: ignore[attr-defined]

    def tell(self, job_id: str, by: str, text: str) -> bool:
        """Bring a reviewer's message to the agent running for ``job_id`` (``AgentRunner``)."""
        return self.inbox.put(job_id, Told(by=by, text=text))

    def listening(self, job_id: str) -> bool:
        """Whether an agent running for ``job_id`` takes messages (``AgentRunner``)."""
        return self.inbox.listening(job_id)

    def bind_progress(self, observer: ProgressObserver) -> None:
        """Report every attempt's events to ``observer`` (``AgentRunner``)."""
        self.progress = observer

    async def _report(self, task: AgentTask, runtime: str, event: AgentEvent) -> None:
        if self.progress is None:
            return
        cleaned = event.model_copy(
            update={
                "text": scrub(event.text),
                "data": _scrubbed(event.data),
            }
        )
        try:
            await self.progress(task, runtime, cleaned)
        except Exception:  # progress is for people watching; it never stops a run
            log.exception("progress observer failed")

    def bind_questions(self, questions: AgentQuestions) -> None:
        """Send every runtime's permission prompts and questions to ``questions``."""
        self.questions = questions
        for runtime in self.runtimes.values():
            if hasattr(runtime, "questions"):
                runtime.questions = questions  # type: ignore[attr-defined]

    def service_breaker_key(self, name: str, account_id: str | None = None) -> str:
        """Breaker key for a service account slot (``default`` stays ``name``)."""
        login_acct = service_account_key(account_id)
        return f"{name}@{login_acct}" if login_acct else name

    def breaker_info(
        self, name: str, account_id: str | None = None
    ) -> BreakerState | None:
        """Live open breaker for ``(name, account_id)``, or ``None`` if closed/expired."""
        key = self.service_breaker_key(name, account_id)
        breaker = self.breakers.get(key)
        if breaker is None or breaker.open_until is None:
            return None
        if breaker.open_until <= self.clock.now():
            breaker.open_until = None
            breaker.invalid_streak = 0
            return None
        return breaker

    def active_service_account(self, name: str) -> str | None:
        """Last service account id that succeeded on ``name``, when known."""
        return self._sticky_account.get(name)

    def reset_breakers(
        self, name: str | None = None, *, account: str | None = None
    ) -> None:
        """Clear open circuit breakers (both runtime and per-task output/timeout
        breakers) after a fresh sign-in or credential/provider update so the new
        account is usable immediately instead of waiting out the cool-down."""
        if name is not None:
            key = f"{name}@{account.lower()}" if account else name
            self.breakers.pop(key, None)
            for ob_key in [k for k in self.output_breakers if k[0] == key]:
                self.output_breakers.pop(ob_key, None)
            if account is None or account.lower().startswith("service:"):
                self.signed_out.discard(name)
            return
        if account is not None:
            suffix = f"@{account.lower()}"
            for b_key in [k for k in self.breakers if k.endswith(suffix)]:
                self.breakers.pop(b_key, None)
            for ob_key in [k for k in self.output_breakers if k[0].endswith(suffix)]:
                self.output_breakers.pop(ob_key, None)
            return
        for b_key in [k for k in self.breakers if "@" not in k or "@service:" in k]:
            self.breakers.pop(b_key, None)
        for ob_key in [
            k for k in self.output_breakers if "@" not in k[0] or "@service:" in k[0]
        ]:
            self.output_breakers.pop(ob_key, None)
        self.signed_out.clear()

    def reconfigure(
        self,
        runtimes: Mapping[str, AgentRuntime],
        budgets: Mapping[str, Budget] | None = None,
        account_pools: Mapping[str, ServiceAccountPool] | None = None,
    ) -> None:
        """Run on these runtimes from now on (new settings). Runs in progress finish on
        the runtime they started with; breakers of runtimes that changed are reset."""
        changed = {n for n in runtimes if self.runtimes.get(n) is not runtimes[n]}
        self.runtimes = dict(runtimes)
        self.signed_out -= changed
        self.budgets = dict(budgets or {})
        if account_pools is not None:
            old_pools = self.account_pools
            self.account_pools = dict(account_pools)
            for name, pool in self.account_pools.items():
                if old_pools.get(name) != pool:
                    changed.add(name)
                    valid_ids = {s.id for s in pool.accounts}
                    if self._sticky_account.get(name) not in valid_ids:
                        self._sticky_account.pop(name, None)
        stale_keys = {
            k
            for k in self.breakers
            if (
                ("@" not in k and (k in changed or k not in runtimes))
                or (
                    "@service:" in k
                    and (
                        k.split("@", 1)[0] in changed
                        or k.split("@", 1)[0] not in runtimes
                    )
                )
            )
        }
        for key in stale_keys:
            self.breakers.pop(key, None)
        for ob_key in [
            k
            for k in self.output_breakers
            if (
                ("@" not in k[0] and (k[0] in changed or k[0] not in runtimes))
                or (
                    "@service:" in k[0]
                    and (
                        k[0].split("@", 1)[0] in changed
                        or k[0].split("@", 1)[0] not in runtimes
                    )
                )
            )
        ]:
            self.output_breakers.pop(ob_key, None)
        self._bind_inbox()
        if self.questions is not None:
            self.bind_questions(self.questions)

    # -- AgentRunner -----------------------------------------------------------------

    async def run(
        self, task: AgentTask, route: Route, output_model: type[BaseModel] | None = None
    ) -> AgentResult:
        """Run ``task`` on the first usable runtime of ``route``.

        Returns:
            The first ok result, with ``structured`` validated against
            ``output_model`` when one is given, or the last failure. When no runtime
            could even be tried, a failed result explains why each was skipped.
        """
        schema = (
            output_model.model_json_schema()
            if output_model is not None
            else task.output_schema
        )
        route_names = list(dict.fromkeys([route.primary, *route.fallback]))
        names = route_names
        if (
            task.requested_by
            and not task.agent_chosen
            and not task.resume_session
            and str(task.kind) not in KEEPS_OWN_PRIMARY
        ):
            first, on_service = await self.firsts(task.requested_by)
            names = list(dict.fromkeys([*first, *route_names]))
        else:
            on_service = set()
        skipped: list[str] = []
        last: AgentResult | None = None
        whole = task
        for name in names:
            # The person's default may name the service's account of an agent they
            # also run on their own.
            task = (
                whole.model_copy(update={"service_account": True})
                if name in on_service
                else whole
            )
            base_reason = self._runtime_unusable(name)
            if base_reason:
                skipped.append(f"{name}: {base_reason}")
                continue
            runtime = self.runtimes[name]
            own = await self._on_own_account(runtime, task)
            if own:
                reason = await self._own_unusable(name, runtime, str(task.kind), task)
                if reason:
                    skipped.append(f"{name}: {reason}")
                    continue
                model = (route.model or task.model) if name == route.primary else None
                if (
                    model is None
                    and is_quick(task)
                    and getattr(runtime, "provider", None) is None
                ):
                    model = getattr(runtime, "quick_model", None)
                attempt = self._build_attempt(
                    runtime,
                    task,
                    route,
                    model=model,
                    resume_session=task.resume_session
                    if name == route.primary
                    else None,
                    effort=getattr(runtime, "effort", None),
                )
                bkey = f"{runtime.name}@{str(task.requested_by).lower()}"
                result = await self._run_attempt_with_fresh_retry(
                    runtime, attempt, schema, output_model, bkey, None
                )
                if result.ok:
                    return result
                last = result
                if await self._handle_post_failure(
                    result,
                    bkey,
                    name,
                    names,
                    route_names,
                    whole,
                    on_service,
                    attempt,
                    output_model,
                    own=True,
                ):
                    return result
                continue

            # Service account pool execution (ordered by priority / sticky / round_robin).
            limit_reason = await self._service_common_unusable(name, task)
            if limit_reason:
                skipped.append(f"{name}: {limit_reason}")
                continue
            pool = self._pool_for(name, runtime)
            ordered = self._ordered_slots(name, pool, task.resume_session)
            if not ordered:
                skipped.append(f"{name}: no enabled service accounts")
                continue
            multi = len(pool.accounts) > 1 or any(
                not s.is_default for s in pool.accounts
            )
            session_owner = (
                self._session_accounts.get((name, task.resume_session))
                if task.resume_session
                else None
            )
            tried_any_slot = False
            for idx, slot in enumerate(ordered):
                model = (route.model or task.model) if name == route.primary else None
                if (
                    model is None
                    and is_quick(task)
                    and getattr(runtime, "provider", None) is None
                ):
                    model = getattr(runtime, "quick_model", None)
                if model is None and is_quick(task):
                    model = slot.quick_model or getattr(runtime, "quick_model", None)
                slot_reason = await self._slot_unusable(
                    name, runtime, slot, str(task.kind), task, model=model
                )
                if slot_reason:
                    label = f"{name}/{slot.id}" if multi else name
                    skipped.append(f"{label}: {slot_reason}")
                    continue
                slot_rt = self._apply_service_slot(runtime, slot)
                can_resume = (
                    name == route.primary
                    and bool(task.resume_session)
                    and not tried_any_slot
                    and (session_owner is None or session_owner == slot.id)
                )
                slot_task = task
                if task.resume_session and not can_resume and task.fresh_prompt:
                    slot_task = task.model_copy(
                        update={"prompt": task.fresh_prompt, "resume_session": None}
                    )
                attempt = self._build_attempt(
                    slot_rt,
                    slot_task,
                    route,
                    model=model,
                    resume_session=task.resume_session if can_resume else None,
                    effort=slot.effort or getattr(slot_rt, "effort", None),
                )
                bkey = self.service_breaker_key(name, slot.id)
                tried_any_slot = True
                result = await self._run_attempt_with_fresh_retry(
                    slot_rt, attempt, schema, output_model, bkey, slot
                )
                if self.after_service_run is not None and slot.provider is None:
                    self.after_service_run(name, slot.login_account)
                if result.ok:
                    self._record_slot_success(name, pool, slot, result.session)
                    return result
                last = result
                if result.error_kind == "limit":
                    return result
                remaining_slots = ordered[idx + 1 :]
                has_other_slot = await self._has_other_usable_slot(
                    name, runtime, remaining_slots, str(task.kind), task, route
                )
                if await self._handle_post_failure(
                    result,
                    bkey,
                    name,
                    names,
                    route_names,
                    whole,
                    on_service,
                    attempt,
                    output_model,
                    own=False,
                    has_other_slot=has_other_slot,
                ):
                    return result
        if last is not None:
            return last
        limits = {s.split(": ", 1)[1] for s in skipped if ": token limit: " in s}
        if limits and len(limits) == len({s.split(": ", 1)[1] for s in skipped}):
            # Every agent was passed over for the same reason: say it once.
            return AgentResult(
                runtime=route.primary,
                ok=False,
                error=next(iter(limits)),
                error_kind="limit",
            )
        return AgentResult(
            runtime=route.primary,
            ok=False,
            error="no runtime available: " + "; ".join(skipped),
            error_kind="other",
        )

    def _with_service_code(self, task: AgentTask) -> dict[str, Any]:
        """``task``'s folders and prompt with the service's own code among what it
        may read, for a task about the service (``reads_service_code``); nothing for
        any other, when there is none, or when the task works in it already."""
        code = self.service_code
        if (
            code is None
            or not reads_service_code(task)
            or code in task.reference_dirs
            or task.workdir == code
        ):
            return {}
        return {
            "reference_dirs": [*task.reference_dirs, code],
            "prompt": f"{task.prompt}\n\nThe service's own code (auto-maintainer, at "
            f"the commit it runs) is at {code}, read-only: read it to see how the "
            "service does something.",
        }

    def ready(self, name: str) -> bool:
        """Whether ``name`` is configured, enabled, and installed on this host
        (breakers and budgets aside)."""
        runtime = self.runtimes.get(name)
        if runtime is None or name in self.disabled:
            return False
        installed = getattr(runtime, "installed", None)
        return not callable(installed) or bool(installed())

    def usable(self, name: str) -> bool:
        """Whether ``name`` is ready and not known to be signed out (for the
        service's own account, without a model provider)."""
        return self.ready(name) and name not in self.signed_out

    def runs_on(self, route: Route) -> str | None:
        """The agent ``route`` runs on now: its first usable runtime."""
        return next(
            (
                n
                for n in dict.fromkeys([route.primary, *route.fallback])
                if self.usable(n)
            ),
            None,
        )

    def invalidate_probe(self, name: str | None = None) -> None:
        """Drop the kept health probe for ``name`` (or every runtime when ``None``),
        so the next ``health()`` probes the CLI again."""
        if name is None:
            for runtime_name in (
                set(self.runtimes) | set(self._probes) | set(self._probes_dropped)
            ):
                self._probes_dropped[runtime_name] = (
                    self._probes_dropped.get(runtime_name, 0) + 1
                )
            self._probes.clear()
        else:
            self._probes_dropped[name] = self._probes_dropped.get(name, 0) + 1
            self._probes.pop(name, None)

    async def health(self, fresh: bool = False) -> list[RuntimeHealth]:
        """Probe every runtime and report its breaker state. A runtime that answered
        is not probed again for ``PROBE_SECONDS`` unless ``fresh`` or dropped by
        ``invalidate_probe``: each probe starts its CLI in a container, seconds per
        page load. A new runtime (new settings) is probed at once, and one that did
        not answer on every call."""
        names = list(self.runtimes)

        async def probe(name: str) -> RuntimeHealth:
            runtime = self.runtimes[name]
            kept = self._probes.get(name)
            if (
                not fresh
                and kept is not None
                and kept[0] is runtime
                and time.monotonic() - kept[1] < PROBE_SECONDS
            ):
                return kept[2]
            dropped = self._probes_dropped.get(name, 0)
            found = await runtime.probe()
            if self._probes_dropped.get(name, 0) == dropped:
                if found.available:
                    self._probes[name] = (runtime, time.monotonic(), found)
                else:
                    self._probes.pop(name, None)
            return found

        probes = await asyncio.gather(
            *(probe(n) for n in names), return_exceptions=True
        )
        out = []
        for name, probe in zip(names, probes, strict=True):
            if isinstance(probe, BaseException):
                probe = RuntimeHealth(
                    name=name, available=False, detail=f"probe failed: {probe!r}"
                )
            notes = []
            if name in self.disabled:
                notes.append("disabled")
            pool = self.account_pools.get(name)
            enabled_slots = (
                [s for s in pool.accounts if s.enabled]
                if pool is not None and pool.accounts
                else []
            )
            if len(enabled_slots) > 1 or (
                enabled_slots and not enabled_slots[0].is_default
            ):
                open_slots = [
                    (s, b)
                    for s in enabled_slots
                    if (b := self.breaker_info(name, s.id)) is not None
                ]
                if open_slots and len(open_slots) == len(enabled_slots):
                    soonest = min(
                        (b.open_until for _, b in open_slots if b.open_until),
                        default=None,
                    )
                    reasons = sorted({b.reason for _, b in open_slots if b.reason})
                    if soonest is not None:
                        notes.append(
                            f"circuit open until {soonest.isoformat()} ({', '.join(reasons) or 'pool exhausted'})"
                        )
                elif open_slots:
                    notes.append(
                        f"{len(open_slots)}/{len(enabled_slots)} service accounts cooling down"
                    )
            else:
                breaker = self.breakers.get(name)
                if (
                    breaker
                    and breaker.open_until
                    and breaker.open_until > self.clock.now()
                ):
                    notes.append(
                        f"circuit open until {breaker.open_until.isoformat()} ({breaker.reason})"
                    )
            for (runtime_key, kind), held in self.output_breakers.items():
                if (
                    runtime_key == name
                    and held.open_until
                    and held.open_until > self.clock.now()
                ):
                    notes.append(
                        f"{kind} paused until {held.open_until.isoformat()} ({held.reason})"
                    )
            if notes:
                probe = probe.model_copy(
                    update={"detail": "; ".join([probe.detail, *notes]).strip("; ")}
                )
            out.append(probe)
        return out

    # -- internals -------------------------------------------------------------------

    async def firsts(self, login: str) -> tuple[list[str], set[str]]:
        """The agents what ``login`` asks for tries first, and which of them run on
        the service's account: their default (``PersonalDefault``) when they chose
        one and it is ready, else every agent they run on their own accounts."""
        if self.people is None:
            return [], set()
        try:
            chosen = await self.people.default(login)
        except ValueError:
            chosen = None
        if chosen is not None and self.ready(chosen.agent):
            if not chosen.own:
                return [chosen.agent], {chosen.agent}
            if chosen.agent in await self.own_agents(login):
                return [chosen.agent], set()
        return await self.own_agents(login), set()

    async def own_agents(self, login: str) -> list[str]:
        """The agents ``login`` runs on their own accounts (``_account``) that are
        ready here, in the order they are configured."""
        if self.people is None:
            return []
        try:
            setups = await self.people.get(login)
        except ValueError:
            return []
        return [
            name
            for name, runtime in self.runtimes.items()
            if (setup := setups.get(name)) is not None
            and setup.use_own
            and getattr(runtime, "container_sandbox", None) is not None
            and hasattr(runtime, "account_home")
            and self.ready(name)
        ]

    async def _breaker_key(self, runtime: AgentRuntime, task: AgentTask | None) -> str:
        """Whose breakers an attempt of ``task`` on ``runtime`` answers to: the
        runtime's, or for a run on a person's own account, theirs for that runtime."""
        if task is not None and await self._on_own_account(runtime, task):
            return f"{runtime.name}@{str(task.requested_by).lower()}"
        return runtime.name

    def _pool_for(self, name: str, runtime: AgentRuntime) -> ServiceAccountPool:
        pool = self.account_pools.get(name)
        if pool is not None and pool.accounts:
            return pool
        return ServiceAccountPool(
            accounts=(
                ResolvedServiceAccount(
                    id=DEFAULT_SERVICE_ACCOUNT,
                    enabled=True,
                    provider=getattr(runtime, "provider", None),
                    model=getattr(runtime, "model", None),
                    quick_model=getattr(runtime, "quick_model", None),
                    effort=getattr(runtime, "effort", None),
                    min_remaining=DEFAULT_MIN_QUOTA_REMAINING,
                ),
            ),
            strategy="priority",
            min_remaining=DEFAULT_MIN_QUOTA_REMAINING,
        )

    def _ordered_slots(
        self,
        name: str,
        pool: ServiceAccountPool,
        resume_session: str | None = None,
    ) -> list[ResolvedServiceAccount]:
        """Order enabled pool slots according to ``pool.strategy`` and session affinity."""
        slots = [s for s in pool.accounts if s.enabled]
        if len(slots) <= 1:
            return slots
        ordered = list(slots)
        if pool.strategy == "sticky":
            active = self._sticky_account.get(name)
            if active is not None:
                ids = [s.id for s in ordered]
                if active in ids:
                    idx = ids.index(active)
                    ordered = ordered[idx:] + ordered[:idx]
        elif pool.strategy == "round_robin":
            start = self._rr_cursor.get(name, 0) % len(ordered)
            ordered = ordered[start:] + ordered[:start]
        if resume_session:
            owner = self._session_accounts.get((name, resume_session))
            if owner is not None:
                ids = [s.id for s in ordered]
                if owner in ids:
                    idx = ids.index(owner)
                    if idx != 0:
                        ordered.insert(0, ordered.pop(idx))
        return ordered

    def _record_slot_success(
        self,
        name: str,
        pool: ServiceAccountPool,
        slot: ResolvedServiceAccount,
        session: str | None,
    ) -> None:
        self._sticky_account[name] = slot.id
        enabled = [s.id for s in pool.accounts if s.enabled]
        if slot.id in enabled and enabled:
            self._rr_cursor[name] = (enabled.index(slot.id) + 1) % len(enabled)
        if session:
            if len(self._session_accounts) >= 2000:
                self._session_accounts.pop(next(iter(self._session_accounts)))
            self._session_accounts[(name, session)] = slot.id

    def _apply_service_slot(
        self, runtime: AgentRuntime, slot: ResolvedServiceAccount
    ) -> AgentRuntime:
        """Return a runtime copy configured for service account ``slot``."""
        if (
            slot.is_default
            and getattr(runtime, "provider", None) == slot.provider
            and getattr(runtime, "model", None) == slot.model
            and getattr(runtime, "quick_model", None) == slot.quick_model
            and getattr(runtime, "effort", None) == slot.effort
            and not hasattr(runtime, "service_account")
        ):
            return runtime
        slot_rt = copy.copy(runtime)
        if hasattr(slot_rt, "account"):
            slot_rt.account = None  # type: ignore[attr-defined]
        if hasattr(slot_rt, "service_account"):
            slot_rt.service_account = slot.id  # type: ignore[attr-defined]
        if hasattr(slot_rt, "provider"):
            slot_rt.provider = slot.provider  # type: ignore[attr-defined]
        if hasattr(slot_rt, "account_home"):
            if slot.is_default:
                slot_rt.account_home = None  # type: ignore[attr-defined]
            elif self.service_accounts is not None:
                slot_rt.account_home = self.service_accounts.home(  # type: ignore[attr-defined]
                    runtime.name, slot.id
                )
        if hasattr(slot_rt, "model"):
            slot_rt.model = slot.model  # type: ignore[attr-defined]
        if hasattr(slot_rt, "quick_model"):
            slot_rt.quick_model = slot.quick_model  # type: ignore[attr-defined]
        if hasattr(slot_rt, "effort"):
            slot_rt.effort = slot.effort  # type: ignore[attr-defined]
        return slot_rt

    def _build_attempt(
        self,
        runtime: AgentRuntime,
        task: AgentTask,
        route: Route,
        *,
        model: str | None,
        resume_session: str | None,
        effort: str | None,
    ) -> AgentTask:
        return task.model_copy(
            update={
                **self._with_service_code(task),
                "model": model,
                "resume_session": resume_session,
                # An agent's own reasoning level wins over the route's, as its
                # own permission mode does.
                "effort": "low"
                if task.budget == "quick"
                else effort or route.effort or task.effort,
                "timeout_seconds": min(route.timeout_seconds, QUICK_TIMEOUT_SECONDS)
                if task.budget == "quick"
                else max(route.timeout_seconds, task.min_timeout_seconds or 0),
                "question_timeout_seconds": route.question_timeout_seconds,
                "permissions": effective_permissions(route, runtime, task),
            }
        )

    async def _run_attempt_with_fresh_retry(
        self,
        runtime: AgentRuntime,
        attempt: AgentTask,
        schema: dict | None,
        output_model: type[BaseModel] | None,
        bkey: str,
        slot: ResolvedServiceAccount | None,
    ) -> AgentResult:
        result = await self._run_structured(
            runtime, attempt, schema, output_model, breaker_key=bkey, service_slot=slot
        )
        if result.ok:
            return result
        if (
            attempt.resume_session
            and attempt.fresh_prompt
            and result.error_kind not in ("timeout", "quota", "limit", "auth")
        ):
            # The CLI could not take the session up: the same agent/account, afresh.
            fresh = attempt.model_copy(
                update={
                    "prompt": attempt.fresh_prompt,
                    "resume_session": None,
                    "id": f"{attempt.id}-fresh",
                }
            )
            result = await self._run_structured(
                runtime,
                fresh,
                schema,
                output_model,
                breaker_key=bkey,
                service_slot=slot,
            )
        return result

    async def _handle_post_failure(
        self,
        result: AgentResult,
        bkey: str,
        name: str,
        names: list[str],
        route_names: list[str],
        whole: AgentTask,
        on_service: set[str],
        attempt: AgentTask,
        output_model: type[BaseModel] | None,
        *,
        own: bool,
        has_other_slot: bool = False,
    ) -> bool:
        """Apply post-failure breaker policies and return ``True`` when the router
        should stop immediately with ``result`` instead of trying more options."""
        if result.error_kind not in ("crash", "invalid_output", "timeout"):
            return False
        has_other = has_other_slot or await self._has_other_usable(
            name, names, whole, on_service
        )
        # A service-wide breaker must not open (or skip the short crash
        # cool-down) solely because this requester has a personal fallback:
        # other users and scheduled jobs only have the service's runtimes.
        can_open = (
            has_other
            if own or not whole.requested_by
            else (
                has_other_slot
                or await self._has_other_usable(
                    name, route_names, whole, on_service, service_only=True
                )
            )
        )
        if result.error_kind == "crash" and not can_open:
            breaker = self.breakers.get(bkey)
            if breaker is not None and breaker.reason == "crash":
                breaker.open_until = self.clock.now() + min(
                    self.cooldown, SOLE_CRASH_COOLDOWN
                )
        elif result.error_kind == "invalid_output":
            if can_open:
                self._record_invalid_output(
                    bkey,
                    str(attempt.kind),
                    streak=2 if output_model is not None else 1,
                )
            if not has_other:
                return True
        elif result.error_kind == "timeout":
            if can_open:
                self._open_timeout_breaker(bkey, str(attempt.kind))
            if not has_other or attempt.lab_session:
                return True
        return False

    async def _check_signed_in(
        self, name: str, login_account: str | None
    ) -> bool | None:
        if self.signed_in_check is None:
            return None
        if login_account is None:
            return await self.signed_in_check(name)
        try:
            params = inspect.signature(self.signed_in_check).parameters
        except (TypeError, ValueError):
            params = {}
        if len(params) >= 2 or any(
            p.kind == inspect.Parameter.VAR_POSITIONAL for p in params.values()
        ):
            return await self.signed_in_check(name, login_account)
        return None

    def _runtime_unusable(self, name: str) -> str | None:
        if name not in self.runtimes:
            return "not configured"
        if name in self.disabled:
            return "disabled"
        runtime = self.runtimes[name]
        installed = getattr(runtime, "installed", None)
        if callable(installed) and not installed():
            return "not installed on this host"
        return None

    async def _own_unusable(
        self, name: str, runtime: AgentRuntime, kind: str, task: AgentTask
    ) -> str | None:
        key = f"{runtime.name}@{str(task.requested_by).lower()}"
        for breaker in (
            self.breakers.get(key),
            self.output_breakers.get((key, kind)),
        ):
            if breaker and breaker.open_until:
                if breaker.open_until > self.clock.now():
                    return f"circuit open ({breaker.reason})"
                breaker.open_until = None
                breaker.invalid_streak = 0
        return None

    async def _service_common_unusable(
        self, name: str, task: AgentTask | None
    ) -> str | None:
        if task is not None and task.requested_by and self.person_limit:
            reason = await self.person_limit(str(task.requested_by))
            if reason:
                return reason
        budget = self.budgets.get(name)
        if (
            budget
            and (budget.daily_runs is not None or budget.daily_usd is not None)
            and self.usage_today
        ):
            runs, usd = await self.usage_today(name)
            if budget.daily_runs is not None and runs >= budget.daily_runs:
                return f"daily run budget of {budget.daily_runs} used"
            if budget.daily_usd is not None and usd >= budget.daily_usd:
                return f"daily budget of ${budget.daily_usd:.2f} used"
        return None

    async def _slot_unusable(
        self,
        name: str,
        runtime: AgentRuntime,
        slot: ResolvedServiceAccount,
        kind: str,
        task: AgentTask | None,
        *,
        model: str | None = None,
    ) -> str | None:
        if not slot.enabled:
            return "disabled"
        if (
            not slot.is_default
            and slot.provider is None
            and self.service_accounts is None
            and hasattr(runtime, "account_home")
        ):
            return "backup account storage unavailable"
        if slot.provider is None and self.signed_in_check is not None:
            signed = await self._check_signed_in(name, slot.login_account)
            if signed is False:
                if slot.is_default and not any(
                    s.enabled and not s.is_default
                    for s in self._pool_for(name, runtime).accounts
                ):
                    self.signed_out.add(name)
                return "not signed in, and it has no model provider"
            if signed is not False and slot.is_default:
                self.signed_out.discard(name)
        bkey = self.service_breaker_key(name, slot.id)
        for breaker in (
            self.breakers.get(bkey),
            self.output_breakers.get((bkey, kind)),
        ):
            if breaker and breaker.open_until:
                if breaker.open_until > self.clock.now():
                    return f"circuit open ({breaker.reason})"
                breaker.open_until = None
                breaker.invalid_streak = 0
        if slot.provider is None and self.quota_check is not None:
            quota = self.quota_check(name, slot.login_account)
            effective_model = model or slot.model
            low = quota_below_reserve(
                quota, slot.min_remaining, self.clock.now(), model=effective_model
            )
            if low is not None:
                return low
        if task is not None and task.requested_by and self.service_use:
            reason = await self._not_theirs_slot(name, slot, task)
            if reason:
                return reason
        return None

    async def _not_theirs_slot(
        self, name: str, slot: ResolvedServiceAccount, task: AgentTask
    ) -> str | None:
        assert self.service_use is not None and task.requested_by
        who = str(task.requested_by)
        try:
            use = await self.service_use(who, task.repo)
        except Exception as exc:  # unknown is not allowed: the forge may be down
            return f"whether {who} may use the service's agents is unknown ({exc})"
        if slot.provider is not None:
            if not use.models:
                return (
                    f"it runs on the service's model API, which {who} may not use: "
                    "add your own under My agents"
                )
        elif not use.agents:
            return (
                f"it runs on the service's agent account, which {who} may not use: "
                "sign your own in under My agents"
            )
        if use.agent_names is not None and name not in use.agent_names:
            return f"not among the service's agents {who} may use"
        return None

    async def _has_other_usable_slot(
        self,
        name: str,
        runtime: AgentRuntime,
        remaining: list[ResolvedServiceAccount],
        kind: str,
        task: AgentTask,
        route: Route,
    ) -> bool:
        for slot in remaining:
            model = (route.model or task.model) if name == route.primary else None
            if model is None and is_quick(task):
                model = slot.quick_model or getattr(runtime, "quick_model", None)
            if (
                await self._slot_unusable(name, runtime, slot, kind, task, model=model)
                is None
            ):
                return True
        return False

    async def _unusable(
        self, name: str, kind: str = "", task: AgentTask | None = None
    ) -> str | None:
        base = self._runtime_unusable(name)
        if base:
            return base
        runtime = self.runtimes[name]
        if task is not None and await self._on_own_account(runtime, task):
            return await self._own_unusable(name, runtime, kind, task)
        common = await self._service_common_unusable(name, task)
        if common:
            return common
        pool = self._pool_for(name, runtime)
        enabled = [s for s in pool.accounts if s.enabled]
        if not enabled:
            return "no enabled service accounts"
        reasons: list[str] = []
        for slot in enabled:
            reason = await self._slot_unusable(name, runtime, slot, kind, task)
            if reason is None:
                return None
            reasons.append(reason)
        return reasons[0] if reasons else "no usable service accounts"

    async def _run_structured(
        self,
        runtime: AgentRuntime,
        task: AgentTask,
        schema: dict | None,
        output_model: type[BaseModel] | None,
        *,
        breaker_key: str | None = None,
        service_slot: ResolvedServiceAccount | None = None,
    ) -> AgentResult:
        caps = runtime.capabilities()
        base_prompt = task.prompt
        base_fresh = task.fresh_prompt
        if schema is not None and not caps.schema_flag:
            updates: dict[str, Any] = {
                "prompt": task.prompt + schema_instructions(schema, task.prompt)
            }
            if task.fresh_prompt:
                updates["fresh_prompt"] = task.fresh_prompt + schema_instructions(
                    schema, task.fresh_prompt
                )
            task = task.model_copy(update=updates)
        task = task.model_copy(update={"output_schema": schema})
        key = breaker_key or await self._breaker_key(runtime, task)
        result = await self._attempt(runtime, task, service_slot=service_slot)
        if not result.ok and result.error_kind != "invalid_output":
            self._failed(key, result)
            return result
        if output_model is None:
            if result.ok:
                self._succeeded(key, str(task.kind))
            return result

        checked, error = self._check(result, output_model)
        if checked is not None:
            self._succeeded(key, str(task.kind))
            return checked

        # One repair turn: resume the session when the runtime can, else start fresh.
        # Carry ``fresh_prompt`` on a resumed repair too so an ACP CLI that cannot
        # load the session starts a fresh one with the full task and repair prompt.
        assert schema is not None
        fix = repair_prompt(error or "invalid output", result.text, schema)
        fresh_fix = f"{base_fresh or base_prompt}\n\n{fix}"
        if caps.sessions and result.session:
            repair = task.model_copy(
                update={
                    "prompt": fix,
                    "resume_session": result.session,
                    "fresh_prompt": fresh_fix,
                }
            )
        else:
            repair = task.model_copy(
                update={
                    "prompt": fresh_fix,
                    "resume_session": None,
                    "fresh_prompt": None,
                }
            )
        repair = repair.model_copy(update={"id": f"{task.id}-repair"})
        second = await self._attempt(runtime, repair, service_slot=service_slot)
        if not second.ok and second.error_kind != "invalid_output":
            self._failed(key, second)
            return second
        checked, error = self._check(second, output_model)
        if checked is not None:
            self._succeeded(key, str(task.kind))
            return checked
        failure = second.model_copy(
            update={
                "ok": False,
                "error": error or "invalid output",
                "error_kind": "invalid_output",
            }
        )
        return failure

    def _check(
        self, result: AgentResult, model: type[BaseModel]
    ) -> tuple[AgentResult | None, str | None]:
        data = (
            result.structured
            if result.structured is not None
            else extract_json(result.text)
        )
        obj, error = validate(data, model)
        if obj is None:
            return None, error
        return result.model_copy(
            update={
                "ok": True,
                "structured": obj.model_dump(mode="json"),
                "error": None,
                "error_kind": None,
            }
        ), None

    async def _on_own_account(self, runtime: AgentRuntime, task: AgentTask) -> bool:
        """Whether ``task`` runs on its requester's own account of ``runtime``."""
        if (
            self.people is None
            or task.service_account
            or not task.requested_by
            or getattr(runtime, "container_sandbox", None) is None
        ):
            return False
        try:
            setup = (await self.people.get(task.requested_by)).get(runtime.name)
        except ValueError:
            return False
        return setup is not None and setup.use_own

    async def _account(
        self, runtime: AgentRuntime, task: AgentTask
    ) -> tuple[AgentRuntime, AgentTask]:
        """``runtime`` and ``task``, adjusted for the person who asked for ``task``.

        When they turned their own account on for this agent (``use_own``), a copy of
        the runtime runs on their CLI sign-in or one of their own model APIs, with the
        model and reasoning level they chose winning over the route's; this happens
        only where each run gets a container of its own, which mounts only that
        person's sign-in. When they leave the agent on the service's account, any
        model or reasoning level they chose for it still applies to their own task
        without touching ``runtime`` or anyone else's runs.
        """
        login = task.requested_by
        if self.people is None or not login:
            return runtime, task
        try:
            setup = (await self.people.get(login)).get(runtime.name)
        except ValueError:
            return runtime, task
        if setup is None:
            return runtime, task
        if not setup.use_own:
            updates: dict[str, Any] = {}
            if setup.model and not (
                is_quick(task) and (task.model or getattr(runtime, "quick_model", None))
            ):
                service_provider = getattr(runtime, "provider", None)
                if (
                    service_provider is None
                    or not service_provider.models
                    or setup.model in service_provider.models
                ):
                    updates["model"] = setup.model
            if setup.effort and task.budget != "quick":
                updates["effort"] = setup.effort
            return runtime, task.model_copy(update=updates) if updates else task
        if (
            task.service_account
            or getattr(runtime, "container_sandbox", None) is None
            or not hasattr(runtime, "account_home")
        ):
            return runtime, task
        try:
            apis = await self.people.providers(login)
        except ValueError:
            apis = {}
        mine = copy.copy(runtime)
        mine.account = login.lower()  # type: ignore[attr-defined]
        mine.account_home = self.people.home(login)  # type: ignore[attr-defined]
        if setup.options and isinstance(getattr(runtime, "options", None), dict):
            # Their settings over the service's, on this copy alone: the service's
            # runtime and everyone else's runs keep their own.
            mine.options = {**runtime.options, **setup.options}  # type: ignore[attr-defined]
        api = apis.get(setup.provider) if setup.provider else None
        model = setup.model or (api.model_ids[0] if api and api.models else None)
        protocol = (
            protocol_for(
                str(getattr(type(runtime), "default_name", runtime.name)),
                api.protocol,
                api.model(model),
            )
            if api is not None
            else None
        )
        effort = (
            task.effort if task.budget == "quick" else (setup.effort or task.effort)
        )
        if api is not None and setup.provider and protocol is not None:
            mine.provider = ProviderBinding(  # type: ignore[attr-defined]
                id=f"own-{login.lower()}",
                name=f"{login}'s {api.name or setup.provider}",
                protocol=protocol,
                base_url=api.base_url,
                models=tuple(api.model_ids),
                api_key=await self.people.provider_key(login, setup.provider),
                specs=tuple(api.models),
            )
            mine.model = model  # type: ignore[attr-defined]
            task = task.model_copy(update={"model": model, "effort": effort})
        else:
            if (
                setup.model
                and not setup.provider
                and not (is_quick(task) and getattr(runtime, "quick_model", None))
            ):
                mine.model = setup.model  # type: ignore[attr-defined]
                task = task.model_copy(update={"model": setup.model, "effort": effort})
            else:
                if getattr(runtime, "provider", None) is not None:
                    # The service's model belongs to its provider, not to this sign-in.
                    mine.model = None  # type: ignore[attr-defined]
                if effort != task.effort:
                    task = task.model_copy(update={"effort": effort})
            mine.provider = None  # type: ignore[attr-defined]
        return mine, task

    async def _attempt(
        self,
        runtime: AgentRuntime,
        task: AgentTask,
        *,
        service_slot: ResolvedServiceAccount | None = None,
    ) -> AgentResult:
        runtime, task = await self._account(runtime, task)
        result: AgentResult | None = None
        await self._report(task, runtime.name, AgentEvent(type=AgentEventType.STARTED))
        try:
            async for event in runtime.run(task):
                if event.type == AgentEventType.FINAL and event.result is not None:
                    result = event.result
                else:
                    await self._report(task, runtime.name, event)
        except Exception as exc:  # an adapter bug must not take the playbook down
            result = AgentResult(
                runtime=runtime.name,
                ok=False,
                error=f"runtime raised {exc!r}",
                error_kind="crash",
            )
        if result is None:
            result = AgentResult(
                runtime=runtime.name,
                ok=False,
                error="runtime ended without a result",
                error_kind="crash",
            )
        if (
            result.account is None
            and service_slot is not None
            and result.service_account is None
        ):
            result = result.model_copy(update={"service_account": service_slot.id})
        await self._report(
            task,
            runtime.name,
            AgentEvent(
                type=AgentEventType.FINAL,
                # What the agent answered in full, for the job's watchers and the
                # draft it wrote (``JobStep.output``).
                text=result.text,
                result=result.model_copy(update={"error": scrub(result.error or "")}),
            ),
        )
        if self.record_run is not None:
            await self.record_run(
                AgentRunRecord(
                    id=new_id("run"),
                    job_id=task.job_id,
                    repo=task.repo,
                    runtime=runtime.name,
                    task_kind=str(task.kind),
                    activity=task.activity,
                    ok=result.ok,
                    permissions=task.permissions,
                    error=result.error,
                    session=result.session,
                    input_tokens=result.usage.input_tokens,
                    cached_input_tokens=result.usage.cached_input_tokens,
                    output_tokens=result.usage.output_tokens,
                    cost_usd=result.usage.cost_usd,
                    transcript_path=result.transcript_path,
                    duration_seconds=result.duration_seconds,
                    requested_by=task.requested_by,
                    account=result.account,
                    service_account=result.service_account,
                    created_at=self.clock.now(),
                )
            )
        return result

    async def _has_other_usable(
        self,
        current: str,
        names: list[str],
        whole: AgentTask,
        on_service: set[str],
        *,
        service_only: bool = False,
    ) -> bool:
        """Whether any runtime in ``names`` besides ``current`` can run ``whole`` now."""
        for other in names:
            if other == current:
                continue
            if service_only:
                candidate = whole.model_copy(
                    update={"requested_by": None, "service_account": True}
                )
            elif other in on_service:
                candidate = whole.model_copy(update={"service_account": True})
            else:
                candidate = whole
            if await self._unusable(other, str(candidate.kind), candidate) is None:
                return True
        return False

    def _open_timeout_breaker(self, name: str, kind: str) -> None:
        breaker = self.output_breakers.setdefault((name, kind), BreakerState())
        breaker.open_until = self.clock.now() + self.cooldown
        breaker.reason = "timeout"

    def _record_invalid_output(self, name: str, kind: str, streak: int = 1) -> None:
        breaker = self.output_breakers.setdefault((name, kind), BreakerState())
        breaker.invalid_streak += streak
        if breaker.invalid_streak >= 2:
            breaker.open_until = self.clock.now() + self.cooldown
            breaker.reason = "invalid output twice in a row"

    def _succeeded(self, name: str, kind: str = "") -> None:
        self.output_breakers.pop((name, kind), None)
        self.breakers.pop(name, None)

    def _failed(self, name: str, result: AgentResult) -> None:
        if result.error_kind in _BREAKING_KINDS:
            breaker = self.breakers.setdefault(name, BreakerState())
            cooldown = self.cooldown
            if result.error_kind == "quota":
                retry_secs = result.retry_after_seconds or parse_retry_after(
                    result.error or ""
                )
                if retry_secs is not None and retry_secs > 0:
                    cooldown = timedelta(seconds=retry_secs)
            breaker.open_until = self.clock.now() + cooldown
            breaker.reason = str(result.error_kind)
