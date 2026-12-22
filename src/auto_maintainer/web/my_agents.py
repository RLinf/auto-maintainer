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

"""Agent accounts on the dashboard: each person's own, and the service's sign-ins.

A signed-in person may sign each agent CLI in to their own account, or keep model
APIs of their own (``/api/me/providers``) and run an agent on one of them, with the
model and reasoning level they choose, for the work they ask for
(``/api/me/agents``). Their APIs serve only their own agents and tasks: nobody
else's run ever gets them. Every route here works on the signed-in person's own
login and nobody else's; their keys go in and never come back. Their own account
runs only where each agent run gets a container of its own
(``Service.agents_isolated``). Asking an endpoint about its models goes out from
the host, so a person's requests may not reach the host itself or a link-local
address (``model_apis.refused_address``).

Signing an agent CLI in for the service itself changes the service, so it needs
``service_gate``, as every service setting does (``/api/settings/agents``).
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from ..domain.access import Grant
from ..domain.agent_options import option_problems, options_of, set_options
from ..domain.agents import (
    AgentLogin,
    PersonalAgent,
    PersonalDefault,
    quota_below_reserve,
)
from ..domain.events import EventKind
from ..domain.ports import PersonalAgents
from ..domain.settings import (
    DEFAULT_SERVICE_ACCOUNT,
    PROVIDER_PROTOCOLS,
    REASONING_LEVELS,
    effective_agents,
    effective_service_accounts,
    protocol_for,
    service_account_key,
)
from ..service import Service
from .api import service_of, visible_repos
from .auth import User, current_user
from .model_apis import ApiForm, ProbeBody, list_models, refused_address
from .settings import can_sign_in, examined, provider_row, runtime_choices


class SetupBody(BaseModel):
    use_own: bool = False
    provider: str | None = Field(default=None, max_length=64)
    """One of the user's own model APIs; none, the CLI's own sign-in."""
    model: str | None = Field(default=None, max_length=200)
    effort: str | None = None


class OptionsBody(BaseModel):
    options: dict[str, Any]


class DefaultBody(BaseModel):
    agent: str | None = None
    """``None`` clears the choice."""
    own: bool = False
    """On the user's own account of ``agent``, rather than the service's."""


class CodeBody(BaseModel):
    code: str = Field(min_length=1, max_length=4000)


class SignInBody(BaseModel):
    option: str | None = Field(default=None, max_length=64)
    """What to sign in to, where the CLI offers several (``sign_in_options``)."""


def sign_in_options(runtime: Any) -> list[dict[str, str]]:
    """The account kinds a CLI's sign-in offers, for the dashboard to pick from."""
    return [
        {"id": o, "label": label} for o, label in getattr(runtime, "login_options", ())
    ]


def _adapter(runtime: Any, name: str) -> str:
    """The adapter a runtime comes from, for its provider protocols."""
    return str(getattr(type(runtime), "default_name", name))


def _people(service: Service) -> PersonalAgents:
    if service.a.people is None:
        raise HTTPException(409, "this host keeps no personal agent accounts")
    return service.a.people


async def _providers(service: Service, user: User) -> list[dict[str, Any]]:
    """The user's own model APIs, as the forms show them."""
    people = service.a.people
    if people is None:
        return []
    keyed = await people.keyed(user.login)
    setups = await people.get(user.login)
    return [
        {
            **provider_row(pid, p),
            "has_key": pid in keyed,
            "used_by": sorted(n for n, s in setups.items() if s.provider == pid),
        }
        for pid, p in sorted((await people.providers(user.login)).items())
    ]


def _service_provider_models(runtime: Any) -> list[dict[str, Any]] | None:
    """Model ids and reasoning levels of the service provider ``runtime`` runs on,
    when it runs on one; never includes URLs or keys."""
    provider = getattr(runtime, "provider", None)
    if provider is None:
        return None
    specs = {s.id: s for s in getattr(provider, "specs", ())}
    ids = list(getattr(provider, "models", ())) or list(specs)
    return [
        {
            "id": mid,
            "reasoning": list(specs[mid].reasoning) if mid in specs else [],
            "tested_at": specs[mid].tested_at if mid in specs else None,
        }
        for mid in ids
    ]


async def _agent_row(service: Service, user: User, name: str) -> dict[str, Any]:
    runtime = service.runtime(name)
    people = service.a.people
    setup = (await people.get(user.login)).get(name) if people else None
    login = next(
        (
            p.state
            for p in service.logins.values()
            if p.state.agent == name
            and p.state.account == user.login.lower()
            and p.state.state in ("starting", "waiting")
        ),
        None,
    )
    return {
        "name": name,
        "can_sign_in": can_sign_in(runtime),
        "sign_in_options": sign_in_options(runtime),
        "signed_in": await service.signed_in(name, user.login.lower())
        if can_sign_in(runtime)
        else None,
        "adapter": _adapter(runtime, name),
        "protocols": sorted(PROVIDER_PROTOCOLS.get(_adapter(runtime, name), ())),
        "isolated": service.agents_isolated(name),
        # Whether the service's own account of it can run: signed in, or on a provider.
        "service_usable": service.agent_usable(name),
        "choices": runtime_choices(runtime),
        "service_model": getattr(runtime, "model", None),
        "service_effort": getattr(runtime, "effort", None),
        "service_provider_models": _service_provider_models(runtime),
        "setup": (setup or PersonalAgent(agent=name)).model_dump(mode="json"),
        "login": login.model_dump(mode="json") if login else None,
        # The CLI settings it offers, and the service's, which the person's own
        # account takes for any they leave unset.
        "option_schema": [
            o.model_dump(mode="json") for o in options_of(_adapter(runtime, name))
        ],
        "service_options": dict(getattr(runtime, "options", {}) or {}),
    }


def _ready(service: Service, name: str) -> None:
    if service.runtime(name) is None or not service.agent_ready(name):
        raise HTTPException(404, f"no agent {name!r} is installed here")


def _login_of(service: Service, user: User, login_id: str) -> Any:
    """A sign-in the user started; nobody else's."""
    process = service.logins.get(login_id)
    if process is None or process.state.by.lower() != user.login.lower():
        raise HTTPException(404, "no such sign-in")
    return process


def build_router() -> APIRouter:
    r = APIRouter(prefix="/api")

    @r.get("/me/agents")
    async def my_agents(
        request: Request, user: User = Depends(current_user)
    ) -> dict[str, Any]:
        """The agents installed here, with how the user runs each one."""
        service = service_of(request)
        names = sorted(
            n
            for n in getattr(service.a.agents, "runtimes", None) or {}
            if service.agent_ready(n)
        )
        people = service.a.people
        chosen = await people.default(user.login) if people is not None else None
        return {
            "personal": people is not None,
            "agents": [await _agent_row(service, user, n) for n in names],
            "providers": await _providers(service, user),
            "default": chosen.model_dump(mode="json") if chosen else None,
            "service_default": service.runs_on(service.info.routing.get("review")),
        }

    @r.put("/me/agents-default")
    async def set_my_default(
        request: Request, body: DefaultBody, user: User = Depends(current_user)
    ) -> dict[str, Any]:
        """Choose the agent the work the user asks for tries first when they pick
        none: one of the service's, or one they run on their own account; or none,
        for their own agents first and then the service's default."""
        service = service_of(request)
        people = _people(service)
        if body.agent is None:
            await people.put_default(user.login, None)
            return {"default": None}
        _ready(service, body.agent)
        if body.own:
            setup = (await people.get(user.login)).get(body.agent)
            if setup is None or not setup.use_own:
                raise HTTPException(
                    409,
                    f"your requests do not run {body.agent} on your own account yet: "
                    "choose your sign-in or model API for it first",
                )
        choice = PersonalDefault(agent=body.agent, own=body.own)
        await people.put_default(user.login, choice)
        return {"default": choice.model_dump(mode="json")}

    @r.put("/me/agents/{name}")
    async def set_my_agent(
        request: Request, name: str, body: SetupBody, user: User = Depends(current_user)
    ) -> dict[str, Any]:
        """Choose what agent ``name`` runs the user's requests on (the service's
        account, their CLI sign-in, or one of their own model APIs) and the model
        and reasoning level they prefer for it."""
        service = service_of(request)
        if body.use_own:
            if not await service.access_anywhere(user.login, Grant.OWN_AGENTS):
                raise HTTPException(
                    403,
                    "your role does not let you use your own agent accounts; the service's owner or a "
                    "service admin can change that",
                )
        elif not (
            await service.access_anywhere(user.login, Grant.OWN_AGENTS)
            or await service.access_anywhere(user.login, Grant.USE_AGENTS)
            or await service.access_anywhere(user.login, Grant.USE_MODELS)
        ):
            raise HTTPException(
                403,
                "your role does not let you configure agents; the service's owner or a "
                "service admin can change that",
            )
        _ready(service, name)
        people = _people(service)
        if body.use_own and not service.agents_isolated(name):
            raise HTTPException(
                409,
                "agents run on the host here, where every run could read every "
                "person's sign-in, so personal accounts are off",
            )
        effort = (body.effort or "").strip() or None
        if effort and effort not in REASONING_LEVELS:
            raise HTTPException(
                422, f"the reasoning level is one of {', '.join(REASONING_LEVELS)}"
            )
        model = (body.model or "").strip() or None
        provider_id = body.provider or None if body.use_own else None
        if provider_id:
            api = (await people.providers(user.login)).get(provider_id)
            if api is None:
                raise HTTPException(422, f"you have no model API {provider_id!r}")
            model = model or (api.model_ids[0] if api.models else None)
            if api.models and model not in api.model_ids:
                raise HTTPException(422, f"{provider_id} lists no model {model!r}")
            spec = api.model(model)
            adapter = _adapter(service.runtime(name), name)
            if protocol_for(adapter, api.protocol, spec) is None:
                raise HTTPException(
                    422, f"{name} cannot use {model or provider_id} over its APIs"
                )
            if effort and spec and spec.reasoning and effort not in spec.reasoning:
                raise HTTPException(
                    422,
                    f"{model} takes the reasoning levels {', '.join(spec.reasoning)}",
                )
        elif not body.use_own:
            runtime = service.runtime(name)
            service_provider = getattr(runtime, "provider", None)
            if service_provider is not None:
                if (
                    model
                    and service_provider.models
                    and model not in service_provider.models
                ):
                    raise HTTPException(
                        422, f"{name}'s service provider lists no model {model!r}"
                    )
                chosen_model = (
                    model
                    or getattr(runtime, "model", None)
                    or (service_provider.models[0] if service_provider.models else None)
                )
                spec = service_provider.spec(chosen_model)
                if effort and spec and spec.reasoning and effort not in spec.reasoning:
                    raise HTTPException(
                        422,
                        f"{chosen_model} takes the reasoning levels {', '.join(spec.reasoning)}",
                    )
        kept = (await people.get(user.login)).get(name)
        setup = PersonalAgent(
            agent=name,
            use_own=body.use_own,
            provider=provider_id,
            model=model,
            effort=effort,
            options=kept.options if kept else {},
        )
        await people.put(user.login, setup)
        reset = getattr(service.a.agents, "reset_breakers", None)
        if callable(reset):
            reset(name, account=user.login)
        return await _agent_row(service, user, name)

    @r.put("/me/agents/{name}/options")
    async def set_my_agent_options(
        request: Request,
        name: str,
        body: OptionsBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """The CLI settings the user's own account of agent ``name`` runs with, over
        the service's; an option left out takes the service's. They apply to this
        person's runs alone, passed with each run, never written to the CLI's own
        configuration."""
        service = service_of(request)
        if not await service.access_anywhere(user.login, Grant.OWN_AGENTS):
            raise HTTPException(
                403,
                "your role does not let you use your own agent accounts; the service's owner or a "
                "service admin can change that",
            )
        _ready(service, name)
        adapter = _adapter(service.runtime(name), name)
        chosen = set_options(adapter, body.options)
        problems = option_problems(adapter, chosen)
        unknown = set(body.options) - {o.key for o in options_of(adapter)}
        if unknown:
            problems.append(f"{name} has no option {', '.join(sorted(unknown))}")
        if problems:
            raise HTTPException(422, "; ".join(problems))
        people = _people(service)
        setup = (await people.get(user.login)).get(name) or PersonalAgent(agent=name)
        await people.put(user.login, setup.model_copy(update={"options": chosen}))
        return await _agent_row(service, user, name)

    @r.put("/me/providers/{provider_id}")
    async def put_my_provider(
        request: Request,
        provider_id: str,
        body: ApiForm,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Add or change one of the user's own model APIs. A key typed into the form
        is stored apart, for the runs of the user's own tasks only, and never sent
        back."""
        service = service_of(request)
        if not await service.access_anywhere(user.login, Grant.OWN_MODELS):
            raise HTTPException(
                403,
                "your role does not let you add your own model APIs; the service's owner or a "
                "service admin can change that",
            )
        people = _people(service)
        try:
            provider = body.model_copy(update={"api_key": None}).provider()
        except ValueError as e:
            raise HTTPException(422, str(e)) from e
        try:
            await people.put_provider(user.login, provider_id, provider)
        except ValueError as e:
            raise HTTPException(422, str(e)) from e
        if body.key:
            await people.set_provider_key(user.login, provider_id, body.key.strip())
        reset = getattr(service.a.agents, "reset_breakers", None)
        if callable(reset):
            reset(account=user.login)
        return {"providers": await _providers(service, user)}

    @r.delete("/me/providers/{provider_id}")
    async def delete_my_provider(
        request: Request, provider_id: str, user: User = Depends(current_user)
    ) -> dict[str, Any]:
        """Remove one of the user's model APIs with its key; their agents that ran
        on it go back to their CLI's sign-in."""
        service = service_of(request)
        people = _people(service)
        if provider_id not in await people.providers(user.login):
            raise HTTPException(404, f"you have no model API {provider_id!r}")
        await people.put_provider(user.login, provider_id, None)
        return {"providers": await _providers(service, user)}

    async def _probe_key(service: Service, user: User, body: ProbeBody) -> str | None:
        """The key a personal probe uses, after checking the user may make one: a
        person with a repository here, to an address the host may reach for them."""
        if not await visible_repos(service, user):
            raise HTTPException(403, "only people with a repository here ask endpoints")
        refused = await refused_address(body.base_url)
        if refused:
            raise HTTPException(422, refused)
        if body.key:
            return body.key.strip()
        if body.provider:
            return await _people(service).provider_key(user.login, body.provider)
        return None

    @r.post("/me/providers/query")
    async def query_my_provider(
        request: Request, body: ProbeBody, user: User = Depends(current_user)
    ) -> dict[str, Any]:
        """The models one of the user's endpoints lists, with what it says of each,
        before or after it is saved; spends no tokens."""
        service = service_of(request)
        key = await _probe_key(service, user, body)
        return await list_models(body.protocol, body.base_url, key)

    @r.post("/me/providers/examine")
    async def examine_my_provider(
        request: Request, body: ProbeBody, user: User = Depends(current_user)
    ) -> dict[str, Any]:
        """Talk to one of the user's models to learn what it can do, on their key;
        spends a few thousand of their tokens."""
        service = service_of(request)
        if not body.model:
            raise HTTPException(422, "name the model to examine")
        key = await _probe_key(service, user, body)
        return await examined(body, key)

    @r.post("/me/agents/{name}/sign-in")
    async def sign_me_in(
        request: Request,
        name: str,
        body: SignInBody | None = None,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Start agent ``name``'s own sign-in for the user's own account, to the
        account kind ``option`` where the CLI offers several."""
        service = service_of(request)
        if not await service.access_anywhere(user.login, Grant.OWN_AGENTS):
            raise HTTPException(
                403,
                "your role does not let you sign your own agent accounts in; the service's owner or a "
                "service admin can change that",
            )
        _ready(service, name)
        try:
            state = service.start_login(
                name, user.login.lower(), user.login, body.option if body else None
            )
        except ValueError as e:
            raise HTTPException(409, str(e)) from e
        return state.model_dump(mode="json")

    @r.post("/me/agents/{name}/sign-out")
    async def sign_me_out(
        request: Request, name: str, user: User = Depends(current_user)
    ) -> dict[str, Any]:
        """Remove the user's own sign-in to agent ``name`` from this host."""
        service = service_of(request)
        _ready(service, name)
        runtime = service.runtime(name)
        if service.a.people is not None:
            await service.a.people.sign_out(
                user.login, tuple(getattr(runtime, "home_paths", ()))
            )
        service.forget_signed_in(name, user.login.lower())
        return await _agent_row(service, user, name)

    @r.post("/settings/agents/{name}/sign-in")
    async def sign_service_in(
        request: Request,
        name: str,
        body: SignInBody | None = None,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Start agent ``name``'s own sign-in for the service's account: its owner
        only, as for every service setting."""
        service = service_of(request)
        decision = await service.service_gate(user.login)
        if not decision.allowed:
            raise HTTPException(403, decision.reason)
        _ready(service, name)
        try:
            state = service.start_login(
                name, None, user.login, body.option if body else None
            )
        except ValueError as e:
            raise HTTPException(409, str(e)) from e
        return state.model_dump(mode="json")

    @r.get("/settings/agents/sign-ins")
    async def service_sign_ins(
        request: Request, user: User = Depends(current_user)
    ) -> dict[str, bool | None]:
        """Whether each installed agent CLI is signed in for the service."""
        service = service_of(request)
        names = [
            n
            for n in getattr(service.a.agents, "runtimes", None) or {}
            if service.agent_ready(n)
        ]
        return {n: await service.signed_in(n) for n in names}

    @r.get("/settings/agents/accounts-status")
    async def service_accounts_status(
        request: Request,
        fresh: bool = False,
        agent: str | None = None,
        account: str | None = None,
        user: User = Depends(current_user),
    ) -> dict[str, dict[str, Any]]:
        """Live sign-in, cached quota, breaker, and active status for every service
        account pool slot across installed agents. Pass ``fresh=true&agent=X&account=Y``
        to ask the CLI for a fresh quota reading of that slot."""
        service = service_of(request)
        _, legacy = await service.settings_text()
        agents = effective_agents(service.service_config, legacy)
        router = service.a.agents
        breaker_fn = getattr(router, "breaker_info", None)
        active_fn = getattr(router, "active_service_account", None)
        now = service.clock.now()
        out: dict[str, dict[str, Any]] = {}
        for name, cfg in agents.items():
            if not cfg.enabled or not service.agent_ready(name):
                continue
            if agent and name != agent:
                continue
            runtime = service.runtime(name)
            can_cli = can_sign_in(runtime)
            active_id = active_fn(name) if callable(active_fn) else None
            slots_status: dict[str, Any] = {}
            for slot in effective_service_accounts(cfg):
                if account and slot.id != account:
                    continue
                login_acct = service_account_key(slot.id)
                is_fresh = bool(fresh and agent == name and account == slot.id)
                signed = (
                    await service.signed_in(name, login_acct)
                    if can_cli and not slot.provider
                    else None
                )
                if slot.provider:
                    quota = None
                elif is_fresh:
                    quota = await service.agent_quota(
                        name, fresh=True, account=login_acct
                    )
                else:
                    quota = service.cached_quota(name, login_acct)
                breaker = breaker_fn(name, slot.id) if callable(breaker_fn) else None
                min_rem = (
                    slot.min_remaining
                    if slot.min_remaining is not None
                    else cfg.account_min_remaining
                )
                below = (
                    quota_below_reserve(
                        quota, min_rem, now, model=slot.model or cfg.model
                    )
                    if not slot.provider
                    else None
                )
                pending_login = next(
                    (
                        p.state.model_dump(mode="json")
                        for p in service.logins.values()
                        if p.state.agent == name
                        and p.state.account == login_acct
                        and p.state.state in ("starting", "waiting")
                    ),
                    None,
                )
                slots_status[slot.id] = {
                    "signed_in": signed,
                    "quota": quota.model_dump(mode="json") if quota else None,
                    "breaker": (
                        {
                            "open_until": breaker.open_until.isoformat(),
                            "reason": breaker.reason,
                        }
                        if breaker is not None and breaker.open_until is not None
                        else None
                    ),
                    "active": active_id == slot.id,
                    "below_reserve": below,
                    "login": pending_login,
                }
            out[name] = slots_status
        return out

    @r.post("/settings/agents/{name}/accounts/{account_id}/sign-in")
    async def sign_service_account_in(
        request: Request,
        name: str,
        account_id: str,
        body: SignInBody | None = None,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Start agent ``name``'s CLI sign-in for service pool slot ``account_id``
        (owner only)."""
        service = service_of(request)
        decision = await service.service_gate(user.login)
        if not decision.allowed:
            raise HTTPException(403, decision.reason)
        _ready(service, name)
        _, legacy = await service.settings_text()
        agents = effective_agents(service.service_config, legacy)
        if name not in agents:
            raise HTTPException(404, f"there is no agent named {name!r}")
        valid_ids = {a.id for a in effective_service_accounts(agents[name])}
        if account_id not in valid_ids:
            raise HTTPException(404, f"{name} has no service account {account_id!r}")
        login_acct = service_account_key(account_id)
        try:
            state = service.start_login(
                name, login_acct, user.login, body.option if body else None
            )
        except ValueError as e:
            raise HTTPException(409, str(e)) from e
        return state.model_dump(mode="json")

    @r.post("/settings/agents/{name}/accounts/{account_id}/sign-out")
    async def sign_service_account_out(
        request: Request,
        name: str,
        account_id: str,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Remove a backup service account's CLI sign-in from this host (owner only)."""
        service = service_of(request)
        decision = await service.service_gate(user.login)
        if not decision.allowed:
            raise HTTPException(403, decision.reason)
        if account_id == DEFAULT_SERVICE_ACCOUNT:
            raise HTTPException(
                422,
                "cannot remove the host's default sign-in here; use Sign in again to replace it",
            )
        _ready(service, name)
        _, legacy = await service.settings_text()
        agents = effective_agents(service.service_config, legacy)
        if name not in agents:
            raise HTTPException(404, f"there is no agent named {name!r}")
        valid_ids = {a.id for a in effective_service_accounts(agents[name])}
        if account_id not in valid_ids:
            raise HTTPException(404, f"{name} has no service account {account_id!r}")
        if service.a.service_accounts is None:
            raise HTTPException(409, "this host keeps no service backup account homes")
        runtime = service.runtime(name)
        await service.a.service_accounts.sign_out(
            name, account_id, tuple(getattr(runtime, "home_paths", ()))
        )
        login_acct = service_account_key(account_id)
        service.forget_signed_in(name, login_acct)
        qkey = name if login_acct is None else f"{name}@{login_acct.lower()}"
        service._quotas.pop(qkey, None)
        service._quota_tried.pop(qkey, None)
        await service.check_sign_ins()
        service.tell_dashboards(EventKind.SERVICE_CHANGED)
        return {"ok": True, "agent": name, "account": account_id}

    @r.get("/agent-logins/{login_id}")
    async def login_state(
        request: Request, login_id: str, user: User = Depends(current_user)
    ) -> AgentLogin:
        return _login_of(service_of(request), user, login_id).state

    @r.post("/agent-logins/{login_id}/code")
    async def login_code(
        request: Request,
        login_id: str,
        body: CodeBody,
        user: User = Depends(current_user),
    ) -> AgentLogin:
        """Hand the code the sign-in page showed to the waiting CLI."""
        process = _login_of(service_of(request), user, login_id)
        try:
            await process.submit(body.code)
        except RuntimeError as e:
            raise HTTPException(409, str(e)) from e
        return process.state

    @r.delete("/agent-logins/{login_id}")
    async def cancel_login(
        request: Request, login_id: str, user: User = Depends(current_user)
    ) -> AgentLogin:
        process = _login_of(service_of(request), user, login_id)
        await process.cancel()
        return process.state

    return r
