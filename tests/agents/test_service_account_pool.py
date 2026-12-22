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

"""Service backup account pool: priority ordering, 5% reserve skip, sticky &
round-robin strategies, ACP quota-banner detection & reset-time parsing,
container isolation, and owner-only dashboard APIs."""

from __future__ import annotations

import contextlib
import os
import stat
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import BaseModel

from auto_maintainer.agents.acp import _sentinel_error
from auto_maintainer.agents.adapters.claude_code import ClaudeCodeRuntime
from auto_maintainer.agents.container import ContainerSandbox
from auto_maintainer.agents.exec import (
    MAX_QUOTA_COOLDOWN_SECONDS,
    classify_failure,
    parse_retry_after,
)
from auto_maintainer.agents.registry import pools_of
from auto_maintainer.agents.router import AgentRouter
from auto_maintainer.domain.agents import (
    AgentEvent,
    AgentEventType,
    AgentQuota,
    AgentResult,
    AgentTask,
    Capabilities,
    QuotaBucket,
    RuntimeHealth,
    TaskKind,
    quota_below_reserve,
)
from auto_maintainer.domain.clock import FixedClock
from auto_maintainer.domain.profile import Route
from auto_maintainer.domain.records import AgentRunRecord
from auto_maintainer.domain.settings import (
    DEFAULT_MIN_QUOTA_REMAINING,
    ProviderBinding,
    ResolvedServiceAccount,
    RuntimeConfig,
    ServiceAccount,
    ServiceAccountPool,
    check_settings,
    effective_service_accounts,
    is_service_account_key,
    parse_service_account_key,
    parse_settings,
    service_account_key,
)
from auto_maintainer.store.service_accounts import ServiceAccountStore
from auto_maintainer.testing.demo import build_demo
from auto_maintainer.web.app import create_app


class _Answer(BaseModel):
    verdict: str


class _PoolRuntime:
    """Fake runtime recording which service account / provider / home ran each call."""

    def __init__(
        self,
        name: str,
        responder: Any,
        *,
        provider: ProviderBinding | None = None,
    ) -> None:
        self.name = name
        self._responder = responder
        self.provider: ProviderBinding | None = provider
        self.account: str | None = None
        self.service_account: str | None = None
        self.account_home: Path | None = None
        self.model: str | None = None
        self.quick_model: str | None = None
        self.effort: str | None = None
        self.calls: list[dict[str, Any]] = []

    def capabilities(self) -> Capabilities:
        return Capabilities(sessions=True, bypass=True)

    async def probe(self) -> RuntimeHealth:
        return RuntimeHealth(name=self.name, available=True)

    async def run(self, task: AgentTask) -> AsyncIterator[AgentEvent]:
        self.calls.append(
            {
                "service_account": self.service_account,
                "account_home": self.account_home,
                "provider": self.provider.id if self.provider else None,
                "model": task.model or self.model,
                "resume_session": task.resume_session,
                "prompt": task.prompt,
            }
        )
        result = self._responder(self, task)
        yield AgentEvent(type=AgentEventType.FINAL, text=result.text, result=result)


def _task(tmp_path: Path, prompt: str = "review this PR", **extra: Any) -> AgentTask:
    return AgentTask(
        kind=TaskKind.REVIEW,
        prompt=prompt,
        workdir=tmp_path,
        **extra,
    )


# -- domain & settings validation -----------------------------------------------------


def test_service_account_keys_never_collide_with_github_logins() -> None:
    assert service_account_key(None) is None
    assert service_account_key("default") is None
    assert service_account_key("backup-1") == "service:backup-1"
    assert parse_service_account_key(None) == "default"
    assert parse_service_account_key("service:backup-1") == "backup-1"
    assert parse_service_account_key("alice") is None
    assert is_service_account_key(None) is True
    assert is_service_account_key("service:backup-1") is True
    assert is_service_account_key("alice") is False


def test_effective_service_accounts_implicit_and_reordered_default() -> None:
    cfg = RuntimeConfig(
        adapter="antigravity",
        model="gemini-4",
        accounts=[ServiceAccount(id="backup-1", label="Team #2")],
    )
    eff = effective_service_accounts(cfg)
    assert [a.id for a in eff] == ["default", "backup-1"]
    assert eff[0].model == "gemini-4"
    assert cfg.account_min_remaining == DEFAULT_MIN_QUOTA_REMAINING

    reordered = RuntimeConfig(
        adapter="antigravity",
        model="gemini-4",
        accounts=[
            ServiceAccount(id="backup-1", label="Primary override"),
            ServiceAccount(id="default"),
            ServiceAccount(id="backup-2", enabled=False),
        ],
    )
    eff2 = effective_service_accounts(reordered)
    assert [a.id for a in eff2] == ["backup-1", "default", "backup-2"]
    assert eff2[1].model == "gemini-4"
    assert eff2[2].enabled is False


def test_check_settings_validates_account_pool_entries() -> None:
    defaults = {"review": Route(primary="claude-code")}
    dup = parse_settings(
        """
schema: 1
agents:
  antigravity:
    accounts:
      - id: backup-1
      - id: backup-1
"""
    )
    assert any("duplicate account id" in p for p in check_settings(dup, defaults))

    bad_provider = parse_settings(
        """
schema: 1
providers:
  oa:
    protocol: openai
    base_url: https://api.example/v1
    models: [gpt-5]
agents:
  antigravity:
    accounts:
      - id: backup-api
        provider: oa
"""
    )
    assert any(
        "cannot use a openai provider" in p
        for p in check_settings(bad_provider, defaults)
    )

    valid = parse_settings(
        """
schema: 1
providers:
  anth:
    protocol: anthropic
    base_url: https://anth.example/v1
    models: [claude-sonnet-4-6]
agents:
  claude-code:
    account_strategy: sticky
    account_min_remaining: 0.05
    accounts:
      - id: default
      - id: backup-cli
        label: Backup CLI
      - id: backup-api
        provider: anth
        model: claude-sonnet-4-6
"""
    )
    assert check_settings(valid, defaults) == []


def test_quota_below_reserve_honors_5pct_default_model_match_and_expiry() -> None:
    now = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
    future = now + timedelta(hours=5)
    past = now - timedelta(minutes=1)

    low_claude_high_gemini = AgentQuota(
        runtime="antigravity",
        read_at=now,
        buckets=[
            QuotaBucket(
                group="Claude", name="Sonnet", remaining=0.04, resets_at=future
            ),
            QuotaBucket(group="Gemini", name="Pro", remaining=0.80, resets_at=future),
        ],
    )
    assert (
        quota_below_reserve(low_claude_high_gemini, 0.05, now, model="claude-opus-4-6")
        is not None
    )
    assert (
        quota_below_reserve(low_claude_high_gemini, 0.05, now, model="gemini-4-pro")
        is None
    )
    # Unknown model only skips if ALL model groups are at/below reserve.
    assert quota_below_reserve(low_claude_high_gemini, 0.05, now, model=None) is None

    at_exact_5pct = AgentQuota(
        runtime="claude-code",
        read_at=now,
        buckets=[
            QuotaBucket(group="", name="5-hour", remaining=0.05, resets_at=future)
        ],
    )
    assert quota_below_reserve(at_exact_5pct, 0.05, now) is not None
    assert quota_below_reserve(at_exact_5pct, 0.04, now) is None

    expired = AgentQuota(
        runtime="claude-code",
        read_at=now - timedelta(hours=6),
        buckets=[QuotaBucket(group="", name="5-hour", remaining=0.0, resets_at=past)],
    )
    assert quota_below_reserve(expired, 0.05, now) is None


# -- quota sentinel & reset duration parsing ------------------------------------------


def test_parse_retry_after_and_acp_quota_sentinel() -> None:
    banner = (
        "⚠ Individual quota reached. Please upgrade your subscription "
        "to increase your limits. Resets in 44h18m"
    )
    sentinel = _sentinel_error(banner, output_tokens=0)
    assert sentinel is not None
    assert classify_failure(0, "", sentinel) == "quota"
    assert parse_retry_after(sentinel) == 44 * 3600 + 18 * 60

    assert parse_retry_after("Resets in 2d 3h 15m") == 2 * 86400 + 3 * 3600 + 15 * 60
    assert parse_retry_after("try again in 30 minutes") == 1800
    assert parse_retry_after("Retry-After: 120") == 120
    assert parse_retry_after("Resets in 999h") == MAX_QUOTA_COOLDOWN_SECONDS
    assert parse_retry_after("no duration here") is None

    # Bare 0-token banner without warning icon is caught; real review text is never caught.
    assert (
        _sentinel_error("Individual quota reached. Resets in 2h", output_tokens=0)
        is not None
    )
    assert (
        _sentinel_error("Individual quota reached. Resets in 2h", output_tokens=25)
        is None
    )
    assert (
        _sentinel_error(
            "This PR introduces a quota manager for rate limits.", output_tokens=0
        )
        is None
    )


# -- isolated host storage ------------------------------------------------------------


async def test_service_account_store_isolates_homes_and_cleans_safely(
    tmp_path: Path,
) -> None:
    store = ServiceAccountStore(tmp_path / "service-accounts")
    home_a = store.home("antigravity", "backup-1")
    home_b = store.home("antigravity", "backup-2")
    assert home_a != home_b
    assert stat.S_IMODE(os.stat(home_a).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(home_a.parent).st_mode) == 0o700

    (home_a / ".gemini").mkdir()
    (home_a / ".gemini/token").write_text("secret-a")
    (home_b / ".gemini").mkdir()
    (home_b / ".gemini/token").write_text("secret-b")
    assert set(store.all_homes()) == {home_a, home_b}

    # Sign out only removes the requested home_paths and ignores traversal.
    await store.sign_out("antigravity", "backup-1", (".gemini", "../.."))
    assert not (home_a / ".gemini").exists()
    assert (home_b / ".gemini/token").exists()

    await store.delete("antigravity", "backup-1")
    assert not home_a.exists()
    assert home_b.exists()
    with pytest.raises(ValueError):
        await store.delete("antigravity", "default")


# -- router pool failover, strategies, reserve skip, container isolation --------------


async def test_priority_failover_parses_reset_time_and_returns_when_recovered(
    tmp_path: Path,
) -> None:
    clock = FixedClock(datetime(2026, 12, 18, 10, 0, tzinfo=UTC))
    accounts = ServiceAccountStore(tmp_path / "service-accounts")
    recorded: list[AgentRunRecord] = []

    def respond(rt: _PoolRuntime, task: AgentTask) -> AgentResult:
        if rt.service_account == "default" and clock.now() < datetime(
            2026, 12, 20, 6, 0, tzinfo=UTC
        ):
            return AgentResult(
                runtime=rt.name,
                service_account=rt.service_account,
                ok=False,
                error="Individual quota reached. Resets in 44h18m",
                error_kind="quota",
                retry_after_seconds=44 * 3600 + 18 * 60,
            )
        return AgentResult(
            runtime=rt.name,
            service_account=rt.service_account,
            ok=True,
            text='{"verdict": "ok"}',
        )

    rt = _PoolRuntime("antigravity", respond)
    pool = ServiceAccountPool(
        accounts=(
            ResolvedServiceAccount(id="default"),
            ResolvedServiceAccount(id="backup-1", label="Team #2"),
        ),
        strategy="priority",
    )
    router = AgentRouter(
        {"antigravity": rt},
        clock=clock,
        account_pools={"antigravity": pool},
        record_run=lambda r: _append(recorded, r),
    )
    router.service_accounts = accounts
    route = Route(primary="antigravity")

    # Run 1: default hits 44h18m quota -> immediately fails over to backup-1 in same run.
    res1 = await router.run(_task(tmp_path), route, _Answer)
    assert res1.ok and res1.service_account == "backup-1"
    assert [c["service_account"] for c in rt.calls] == ["default", "backup-1"]
    assert rt.calls[0]["account_home"] is None
    assert rt.calls[1]["account_home"] == accounts.home("antigravity", "backup-1")
    breaker = router.breaker_info("antigravity", "default")
    assert breaker is not None and breaker.open_until == clock.now() + timedelta(
        hours=44, minutes=18
    )
    assert all(r.account is None for r in recorded)
    assert [r.service_account for r in recorded] == ["default", "backup-1"]

    # Run 2 (10 hours later): default still cooling down -> goes straight to backup-1.
    clock.advance(hours=10)
    res2 = await router.run(_task(tmp_path), route, _Answer)
    assert res2.ok and res2.service_account == "backup-1"
    assert rt.calls[-1]["service_account"] == "backup-1"

    # Run 3 (after 44h18m reset): strict priority automatically returns to default!
    clock.advance(hours=35)
    res3 = await router.run(_task(tmp_path), route, _Answer)
    assert res3.ok and res3.service_account == "default"
    assert rt.calls[-1]["service_account"] == "default"


async def test_sticky_and_round_robin_strategies(tmp_path: Path) -> None:
    clock = FixedClock(datetime(2026, 12, 18, 10, 0, tzinfo=UTC))
    accounts = ServiceAccountStore(tmp_path / "service-accounts")
    fail_ids: set[str] = {"default"}

    def respond(rt: _PoolRuntime, task: AgentTask) -> AgentResult:
        if rt.service_account in fail_ids:
            return AgentResult(
                runtime=rt.name,
                service_account=rt.service_account,
                ok=False,
                error="quota exceeded",
                error_kind="quota",
            )
        return AgentResult(
            runtime=rt.name,
            service_account=rt.service_account,
            ok=True,
            text="done",
        )

    # Sticky rotation: stays on backup-1 even after default recovers, until backup-1 fails.
    rt_sticky = _PoolRuntime("antigravity", respond)
    router_sticky = AgentRouter(
        {"antigravity": rt_sticky},
        clock=clock,
        cooldown_seconds=60,
        account_pools={
            "antigravity": ServiceAccountPool(
                accounts=(
                    ResolvedServiceAccount(id="default"),
                    ResolvedServiceAccount(id="backup-1"),
                    ResolvedServiceAccount(id="backup-2"),
                ),
                strategy="sticky",
            )
        },
    )
    router_sticky.service_accounts = accounts
    route = Route(primary="antigravity")

    r1 = await router_sticky.run(_task(tmp_path), route)
    assert r1.service_account == "backup-1"

    # Default recovers, yet sticky stays on backup-1!
    fail_ids.clear()
    clock.advance(seconds=120)
    r2 = await router_sticky.run(_task(tmp_path), route)
    assert r2.service_account == "backup-1"

    # Now backup-1 runs out -> advances to backup-2 (not back to default!).
    fail_ids.add("backup-1")
    r3 = await router_sticky.run(_task(tmp_path), route)
    assert r3.service_account == "backup-2"

    # Backup-2 runs out -> wraps around to default!
    fail_ids.add("backup-2")
    r4 = await router_sticky.run(_task(tmp_path), route)
    assert r4.service_account == "default"

    # Round-robin distributes consecutive healthy tasks across all slots.
    fail_ids.clear()
    rt_rr = _PoolRuntime("antigravity", respond)
    router_rr = AgentRouter(
        {"antigravity": rt_rr},
        clock=clock,
        account_pools={
            "antigravity": ServiceAccountPool(
                accounts=(
                    ResolvedServiceAccount(id="default"),
                    ResolvedServiceAccount(id="backup-1"),
                    ResolvedServiceAccount(id="backup-2"),
                ),
                strategy="round_robin",
            )
        },
    )
    router_rr.service_accounts = accounts
    picked = [
        (await router_rr.run(_task(tmp_path), route)).service_account for _ in range(4)
    ]
    assert picked == ["default", "backup-1", "backup-2", "default"]


async def test_proactive_5pct_reserve_skip_and_per_account_override(
    tmp_path: Path,
) -> None:
    clock = FixedClock(datetime(2026, 12, 18, 10, 0, tzinfo=UTC))
    accounts = ServiceAccountStore(tmp_path / "service-accounts")
    resets_at = clock.now() + timedelta(hours=3)
    quotas = {
        None: AgentQuota(
            runtime="antigravity",
            read_at=clock.now(),
            buckets=[
                QuotaBucket(
                    group="", name="weekly", remaining=0.04, resets_at=resets_at
                )
            ],
        ),
        "service:backup-1": AgentQuota(
            runtime="antigravity",
            read_at=clock.now(),
            buckets=[
                QuotaBucket(
                    group="", name="weekly", remaining=0.03, resets_at=resets_at
                )
            ],
        ),
    }

    rt = _PoolRuntime(
        "antigravity",
        lambda r, t: AgentResult(
            runtime=r.name, service_account=r.service_account, ok=True, text="ok"
        ),
    )
    router = AgentRouter(
        {"antigravity": rt},
        clock=clock,
        account_pools={
            "antigravity": ServiceAccountPool(
                accounts=(
                    ResolvedServiceAccount(id="default", min_remaining=0.05),
                    ResolvedServiceAccount(id="backup-1", min_remaining=0.0),
                ),
                strategy="priority",
            )
        },
    )
    router.service_accounts = accounts
    router.quota_check = lambda name, acct: quotas.get(acct)

    # Default (4% <= 5% reserve) is skipped BEFORE spawning; backup-1 (0% reserve) runs.
    res = await router.run(_task(tmp_path), Route(primary="antigravity"))
    assert res.ok and res.service_account == "backup-1"
    assert [c["service_account"] for c in rt.calls] == ["backup-1"]

    # Once default's reset window passes, priority returns to default.
    clock.advance(hours=4)
    res2 = await router.run(_task(tmp_path), Route(primary="antigravity"))
    assert res2.ok and res2.service_account == "default"


async def test_session_continuity_and_fresh_prompt_on_account_switch(
    tmp_path: Path,
) -> None:
    clock = FixedClock(datetime(2026, 12, 18, 10, 0, tzinfo=UTC))
    accounts = ServiceAccountStore(tmp_path / "service-accounts")
    fail_backup = False

    def respond(rt: _PoolRuntime, task: AgentTask) -> AgentResult:
        if rt.service_account == "backup-1" and fail_backup:
            return AgentResult(
                runtime=rt.name,
                service_account=rt.service_account,
                ok=False,
                error="quota exceeded",
                error_kind="quota",
            )
        return AgentResult(
            runtime=rt.name,
            service_account=rt.service_account,
            ok=True,
            text="reply",
            session="sess-b1" if rt.service_account == "backup-1" else "sess-def",
        )

    rt = _PoolRuntime("antigravity", respond)
    router = AgentRouter(
        {"antigravity": rt},
        clock=clock,
        account_pools={
            "antigravity": ServiceAccountPool(
                accounts=(
                    ResolvedServiceAccount(id="default"),
                    ResolvedServiceAccount(id="backup-1"),
                ),
                strategy="priority",
            )
        },
    )
    router.service_accounts = accounts
    route = Route(primary="antigravity")

    # Simulate default open on turn 1 so backup-1 creates sess-b1.
    router.breakers["antigravity"] = router.breakers.get(
        "antigravity"
    ) or _open_breaker(clock.now() + timedelta(minutes=5))
    r1 = await router.run(_task(tmp_path), route)
    assert r1.session == "sess-b1" and r1.service_account == "backup-1"

    # Default recovers, but turn 2 resumes sess-b1 -> keeps backup-1 for session affinity!
    clock.advance(minutes=10)
    r2 = await router.run(
        _task(
            tmp_path,
            prompt="follow up",
            resume_session="sess-b1",
            fresh_prompt="full fresh context",
        ),
        route,
    )
    assert r2.service_account == "backup-1"
    assert rt.calls[-1]["resume_session"] == "sess-b1"
    assert rt.calls[-1]["prompt"] == "follow up"

    # Turn 3: backup-1 hits quota -> switches to default with resume_session=None and fresh_prompt!
    fail_backup = True
    r3 = await router.run(
        _task(
            tmp_path,
            prompt="follow up 2",
            resume_session="sess-b1",
            fresh_prompt="full fresh context 2",
        ),
        route,
    )
    assert r3.ok and r3.service_account == "default"
    assert rt.calls[-1]["resume_session"] is None
    assert rt.calls[-1]["prompt"] == "full fresh context 2"


async def test_provider_backup_slot_and_runtime_fallback(tmp_path: Path) -> None:
    clock = FixedClock(datetime(2026, 12, 18, 10, 0, tzinfo=UTC))
    accounts = ServiceAccountStore(tmp_path / "service-accounts")
    gw = ProviderBinding(
        id="gw",
        name="Gateway",
        protocol="anthropic",
        base_url="https://gw.example/v1",
        models=("claude-sonnet-4-6",),
        api_key="sk-secret-pool-key",
    )
    cfg = {
        "claude-code": RuntimeConfig(
            adapter="claude-code",
            accounts=[
                ServiceAccount(id="default"),
                ServiceAccount(
                    id="api-fallback", provider="gw", model="claude-sonnet-4-6"
                ),
            ],
        ),
        "codex": RuntimeConfig(adapter="codex"),
    }
    pools = pools_of(cfg, {"gw": gw})

    def claude_respond(rt: _PoolRuntime, task: AgentTask) -> AgentResult:
        if rt.provider is None:
            return AgentResult(
                runtime=rt.name, ok=False, error="quota reached", error_kind="quota"
            )
        return AgentResult(runtime=rt.name, ok=True, text="from api")

    rt_claude = _PoolRuntime("claude-code", claude_respond)
    rt_codex = _PoolRuntime(
        "codex",
        lambda r, t: AgentResult(runtime=r.name, ok=True, text="from codex"),
    )
    router = AgentRouter(
        {"claude-code": rt_claude, "codex": rt_codex},
        clock=clock,
        account_pools=pools,
    )
    router.service_accounts = accounts

    res = await router.run(
        _task(tmp_path), Route(primary="claude-code", fallback=["codex"])
    )
    assert res.ok and res.text == "from api" and res.service_account == "api-fallback"
    assert rt_claude.calls[-1]["provider"] == "gw"
    assert rt_claude.calls[-1]["model"] == "claude-sonnet-4-6"
    assert rt_codex.calls == []

    # If the API backup also fails with auth, router falls back to codex.
    rt_claude._responder = lambda r, t: AgentResult(
        runtime=r.name, ok=False, error="401 unauthorized", error_kind="auth"
    )
    res2 = await router.run(
        _task(tmp_path), Route(primary="claude-code", fallback=["codex"])
    )
    assert res2.ok and res2.runtime == "codex" and res2.text == "from codex"


def test_container_mounts_only_selected_backup_account_home(tmp_path: Path) -> None:
    store = ServiceAccountStore(tmp_path / "service-accounts")
    home_1 = store.home("claude-code", "backup-1")
    home_2 = store.home("claude-code", "backup-2")
    (home_1 / ".claude").mkdir()
    (home_2 / ".claude").mkdir()
    host_home = tmp_path / "host-home"
    (host_home / ".claude").mkdir(parents=True)

    sandbox = ContainerSandbox("am-agent:test", home=host_home)
    prepared = sandbox.prepare(
        "run-1",
        tmp_path / "work",
        tmp_path / "run",
        "/bin/echo",
        ["/bin/echo"],
        {},
        home_paths=ClaudeCodeRuntime.home_paths,
        home_source=home_1,
    )
    joined = " ".join(prepared.argv)
    assert f"src={home_1 / '.claude'}" in joined
    assert str(home_2) not in joined
    assert f"src={host_home / '.claude'}" not in joined


# -- web API & owner gate -------------------------------------------------------------


@contextlib.asynccontextmanager
async def _client(app: Any, login: str) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        await client.get(f"/auth/dev?login={login}")
        client.headers["x-am-csrf"] = client.cookies.get("am_csrf") or ""
        yield client


async def test_service_account_pool_api_owner_gate_and_cleanup(
    tmp_path: Path,
) -> None:
    h = await build_demo(tmp_path)
    h.service.a.service_accounts = ServiceAccountStore(tmp_path / "service-accounts")
    await h.service.reload_settings()
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    try:
        body = {
            "accounts": [
                {"id": "backup-1", "label": "Team Pro #2", "enabled": True},
                {"id": "default", "label": "", "enabled": True},
            ],
            "account_strategy": "sticky",
            "account_min_remaining": 0.05,
        }
        # Non-owner (walt) cannot apply pool directly or reset breaker / sign in.
        async with _client(app, "walt") as walt:
            proposed = await walt.put(
                "/api/settings/agents/antigravity/accounts", json=body
            )
            assert proposed.status_code == 200
            assert proposed.json()["approved"] is False

            r_reset = await walt.post(
                "/api/settings/agents/antigravity/accounts/default/reset-breaker"
            )
            assert r_reset.status_code == 403

            r_signin = await walt.post(
                "/api/settings/agents/antigravity/accounts/default/sign-in", json={}
            )
            assert r_signin.status_code == 403

        # Owner (maria) applies pool immediately; settings view & status expose priority order.
        async with _client(app, "maria") as maria:
            applied = await maria.put(
                "/api/settings/agents/antigravity/accounts", json=body
            )
            assert applied.status_code == 200
            assert applied.json()["approved"] is True

            settings = (await maria.get("/api/settings")).json()
            [agy] = [a for a in settings["agents"] if a["name"] == "antigravity"]
            assert agy["account_strategy"] == "sticky"
            assert agy["account_min_remaining"] == 0.05
            assert [a["id"] for a in agy["accounts"]] == ["backup-1", "default"]
            assert agy["accounts"][0]["priority"] == 1
            assert agy["accounts"][1]["priority"] == 2

            # Seed a file in backup-1's isolated home to verify cleanup on removal.
            b1_home = h.service.a.service_accounts.home("antigravity", "backup-1")
            (b1_home / "marker").write_text("x")

            status = await maria.get("/api/settings/agents/accounts-status")
            assert status.status_code == 200

            usage = await maria.get("/api/agents/usage?days=7")
            assert usage.status_code == 200

            # Cannot sign out the host's default account.
            bad_out = await maria.post(
                "/api/settings/agents/antigravity/accounts/default/sign-out"
            )
            assert bad_out.status_code == 422

            # Reset breaker succeeds for owner.
            ok_reset = await maria.post(
                "/api/settings/agents/antigravity/accounts/backup-1/reset-breaker"
            )
            assert ok_reset.status_code == 200

            # Removing backup-1 as owner deletes its isolated host folder.
            removed = await maria.put(
                "/api/settings/agents/antigravity/accounts",
                json={
                    "accounts": [{"id": "default", "label": "", "enabled": True}],
                    "account_strategy": "priority",
                },
            )
            assert removed.status_code == 200 and removed.json()["approved"] is True
            assert not b1_home.exists()
    finally:
        await h.close()


async def _append(items: list[Any], item: Any) -> None:
    items.append(item)


def _open_breaker(until: datetime) -> Any:
    from auto_maintainer.agents.router import BreakerState

    return BreakerState(open_until=until, reason="quota")
