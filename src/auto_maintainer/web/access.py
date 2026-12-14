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

"""Who may do what (design 2.7): each person reads their own role and permissions in
every repository the service serves; the service's owner and its service admins
read and change ``config/access.yaml``, which says it."""

from __future__ import annotations

import asyncio
from typing import Any

import yaml
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from ..domain.access import (
    ABOUT,
    ACCESS_PATH,
    ADMIN_ONLY,
    DEFAULTS,
    GATED,
    GROUPS,
    ROLE_NAMES,
    Grant,
    PeopleRole,
    Role,
    default_role,
    dump_access,
    parse_access,
)
from ..domain.dispatch import MemberDispatchProfile, is_bot_login
from ..domain.records import AuditEntry
from ..playbooks.dispatch_plan import load_digest_config
from .api import access_of, permissions_of, service_of, shows_owner
from .auth import User, current_user
from .feishu_access import (
    can_see_feishu,
    invalidate_feishu_group_cache,
    is_protected_feishu_open_id_change,
    is_service_manager,
)
from .feishu_bot import (
    list_known_feishu_chats,
    record_feishu_chat,
    sync_feishu_chat_members,
)


class AccessBody(BaseModel):
    """The new ``config/access.yaml``: its ``text``, or its ``config`` as the page
    edits it (written as YAML by ``dump_access``)."""

    text: str | None = Field(default=None, max_length=200_000)
    config: dict[str, Any] | None = None
    title: str = Field(default="access: update", max_length=200)


class PersonProfileBody(BaseModel):
    """Unified person-level Feishu identity, review capacity, OOO, and exclusion settings."""

    feishu_open_id: str = Field(default="", max_length=120)
    weekly_review_cap: int = Field(default=6, ge=0, le=50)
    weekly_owner_cap: int = Field(default=4, ge=0, le=50)
    ooo_until: str | None = Field(default=None, max_length=20)
    ooo_note: str = Field(default="", max_length=200)
    focus_areas: list[str] = Field(default_factory=list, max_length=20)
    exclude_from_review: bool = False
    exclude_reason: str = Field(default="", max_length=120)
    repo: str | None = None


class AccessSyncFeishuBody(BaseModel):
    chat_id: str = Field(default="", max_length=120)


def _merge_profiles(profiles: list[MemberDispatchProfile]) -> dict[str, Any]:
    """Merge per-repo dispatch profiles for one login into a single person view."""
    if not profiles:
        return {
            "feishu_open_id": "",
            "weekly_review_cap": 6,
            "weekly_owner_cap": 4,
            "ooo_until": None,
            "ooo_note": "",
            "focus_areas": [],
            "exclude_from_review": False,
            "exclude_reason": "",
        }
    feishu_id = ""
    for p in profiles:
        val = (p.feishu_open_id or "").strip()
        if val.lower().startswith("ou_"):
            feishu_id = val
            break
        if val and not feishu_id:
            feishu_id = val
    ooo_until = next((p.ooo_until for p in profiles if p.ooo_until), None)
    ooo_note = next((p.ooo_note for p in profiles if p.ooo_note), "")
    excluded = any(p.exclude_from_review for p in profiles)
    exclude_reason = next((p.exclude_reason for p in profiles if p.exclude_reason), "")
    areas: list[str] = []
    seen_a: set[str] = set()
    for p in profiles:
        for a in p.focus_areas:
            low = a.strip().lower()
            if low and low not in seen_a:
                seen_a.add(low)
                areas.append(a.strip())
    newest = max(
        profiles, key=lambda p: p.updated_at.timestamp() if p.updated_at else 0
    )
    return {
        "feishu_open_id": feishu_id,
        "weekly_review_cap": newest.weekly_review_cap,
        "weekly_owner_cap": newest.weekly_owner_cap,
        "ooo_until": ooo_until,
        "ooo_note": ooo_note,
        "focus_areas": areas,
        "exclude_from_review": excluded,
        "exclude_reason": exclude_reason,
    }


async def _feishu_ready(service: Any) -> bool:
    if service.a.feishu is None:
        return False
    try:
        st = await service.a.feishu.status()
        return bool(st.get("app_configured") or st.get("webhook_configured"))
    except Exception:
        return False


def dump_yaml(data: dict[str, Any]) -> str:
    return yaml.safe_dump(data, sort_keys=False, allow_unicode=True)


def _effective(effective: Any, *, arming_who: str | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {
        "repo": effective.repo,
        "role": effective.role,
        "role_from": effective.role_from,
        "github_permission": str(effective.github_permission),
        "maintains": effective.maintains,
        "grants": {str(g): why for g, why in effective.grants.items()},
        "withheld": {str(g): why for g, why in effective.withheld.items()},
        "limits": effective.limits.model_dump(),
    }
    if arming_who is not None:
        out["arming_who"] = arming_who
    return out


def _catalog() -> dict[str, Any]:
    """Every permission, grouped, and each role's defaults: what the file changes."""
    return {
        "groups": [
            {
                "name": name,
                "grants": [
                    {
                        "id": str(g),
                        "about": ABOUT[g],
                        "gated": g in GATED,
                        "admin_only": g in ADMIN_ONLY,
                    }
                    for g in grants
                ],
            }
            for name, grants in GROUPS
        ],
        "roles": [
            {
                "id": str(role),
                "name": ROLE_NAMES[role],
                "grants": sorted(str(g) for g in DEFAULTS[role]),
            }
            for role in Role
        ],
    }


def build_router() -> APIRouter:
    r = APIRouter(prefix="/api/access")

    async def _manager(request: Request, user: User) -> Any:
        service = service_of(request)
        owner = (await shows_owner(service, user.login)).allowed
        if not (owner or service.access.is_admin(user.login)):
            raise HTTPException(
                403, "only the service's owner and its service admins manage access"
            )
        return service

    @r.get("/me")
    async def mine(
        request: Request, user: User = Depends(current_user)
    ) -> dict[str, Any]:
        """The person's role and permissions in each repository the service serves."""
        service = service_of(request)
        repos = []
        for record in await service.store.list_repos():
            effective = await access_of(service, user, record.repo)
            if effective.role is not None:
                profile = await service.profiles.active(record.repo)
                arming_who = (
                    profile.merge.arming.who
                    if profile is not None and profile.merge.enabled
                    else None
                )
                repos.append(_effective(effective, arming_who=arming_who))
        owner = (await shows_owner(service, user.login)).allowed
        my_profiles: list[MemberDispatchProfile] = []
        for record in await service.store.list_repos():
            if not record.active:
                continue
            for p in await service.store.list_member_dispatch(record.repo):
                if p.login.lower() == user.login.lower():
                    my_profiles.append(p)
        feishu_ok = await can_see_feishu(service, user)
        return {
            "login": user.login,
            "owner": owner,
            "admin": service.access.is_admin(user.login),
            "manages": owner or service.access.is_admin(user.login),
            "can_see_feishu": feishu_ok,
            "repos": repos,
            "profile": _merge_profiles(my_profiles),
            "feishu_configured": (await _feishu_ready(service)) if feishu_ok else False,
            **_catalog(),
        }

    @r.get("")
    async def read(
        request: Request, user: User = Depends(current_user)
    ) -> dict[str, Any]:
        """``config/access.yaml``, whether it is in force, and what it changes."""
        service = await _manager(request, user)
        repos = []
        for record in await service.store.list_repos():
            loaded = await service.governance.load(record.repo)
            mapping = service.access.mapping(record.repo)
            roles = []
            if loaded.stored and not loaded.error:
                gov = loaded.governance
                for role in sorted(gov.roles, key=lambda r: -r.level):
                    held = PeopleRole(
                        id=role.id,
                        name=role.name,
                        maintains=role.maintains,
                        github_permission=role.github_permission,
                    )
                    roles.append(
                        {
                            "id": role.id,
                            "name": role.name,
                            "members": sum(1 for m in gov.members if m.role == role.id),
                            "maintains": role.maintains,
                            "default": default_role(held),
                            "mapped": mapping.get(role.id),
                        }
                    )
            profile = await service.profiles.active(record.repo)
            repos.append(
                {
                    "repo": record.repo,
                    "people_roles": roles,
                    "arming_who": profile.merge.arming.who if profile else "write",
                    "merge_enabled": bool(profile and profile.merge.enabled),
                }
            )
        known_chats: list[str] = []
        default_chat_id = ""
        for record in await service.store.list_repos():
            if not record.active:
                continue
            dcfg = await load_digest_config(service.store, record.repo)
            cid = str(dcfg.get("chat_id") or "").strip()
            if cid:
                if not default_chat_id:
                    default_chat_id = cid
                if cid not in known_chats:
                    known_chats.append(cid)
        for cid in await list_known_feishu_chats(service.store):
            if cid not in known_chats:
                known_chats.append(cid)
        if not default_chat_id and known_chats:
            default_chat_id = known_chats[0]
        return {
            "path": ACCESS_PATH,
            "text": await service.a.memory.read_text(ACCESS_PATH) or "",
            "problem": service.access_problem,
            "config": service.access.model_dump(mode="json", by_alias=True),
            "admins": service.access.admins,
            "owner": (await shows_owner(service, user.login)).allowed,
            "repos": repos,
            "agents": sorted(getattr(service.a.agents, "runtimes", {}) or {}),
            "machines": sorted(n for n, m in service.machines.items() if not m.owner),
            "feishu_configured": await _feishu_ready(service),
            "default_feishu_chat_id": default_chat_id,
            "feishu_chats": known_chats,
            **_catalog(),
        }

    @r.get("/people")
    async def people(
        request: Request, user: User = Depends(current_user)
    ) -> list[dict[str, Any]]:
        """Everyone the service knows (signed in, in a People record, or in the
        file), with their role in each repository it serves and where it came
        from."""
        service = await _manager(request, user)
        served = [r.repo for r in await service.store.list_repos()]
        signed = {lg.lower(): lg for lg in await service.a.user_tokens.logins()}
        known: dict[str, str] = dict(signed)
        profiles_by_login: dict[str, list[MemberDispatchProfile]] = {}
        for repo in served:
            for login in await service.governance.members_of(repo):
                known.setdefault(login.lower(), login)
            for prof in await service.store.list_member_dispatch(repo):
                if is_bot_login(prof.login):
                    continue
                known.setdefault(prof.login.lower(), prof.login)
                profiles_by_login.setdefault(prof.login.lower(), []).append(prof)
        for login in [*service.access.people, *service.access.admins]:
            known.setdefault(login.lower(), login)
        logins = sorted(known.values(), key=str.lower)
        perms = {repo: await permissions_of(service, repo, logins) for repo in served}
        gate = asyncio.Semaphore(8)

        async def one(login: str, repo: str) -> Any:
            async with gate:
                return await service.access_for(
                    login, repo, perms[repo].get(login.lower())
                )

        found = await asyncio.gather(
            *(one(login, repo) for login in logins for repo in served)
        )
        rows = []
        for i, login in enumerate(logins):
            here = found[i * len(served) : (i + 1) * len(served)]
            person = service.access.person(login)
            rows.append(
                {
                    "login": login,
                    "signed_in": login.lower() in signed,
                    "admin": service.access.is_admin(login),
                    "set": person.model_dump(mode="json") if person else None,
                    "profile": _merge_profiles(
                        profiles_by_login.get(login.lower(), [])
                    ),
                    "repos": {
                        e.repo: {
                            "role": e.role,
                            "role_from": e.role_from,
                            "github_permission": str(e.github_permission),
                            "maintains": e.maintains,
                            "can_schedule": e.can(Grant.MERGE_SCHEDULE),
                            "can_configure": e.can(Grant.REPO_CONFIGURE),
                        }
                        for e in here
                    },
                }
            )
        return rows

    @r.get("/{repo:path}/people/{login}")
    async def of_person(
        request: Request, repo: str, login: str, user: User = Depends(current_user)
    ) -> dict[str, Any]:
        """Someone's role and permissions in ``repo``, with where each came from."""
        service = await _manager(request, user)
        return _effective(await access_of(service, User(login=login), repo))

    @r.put("")
    async def change(
        request: Request, body: AccessBody, user: User = Depends(current_user)
    ) -> dict[str, Any]:
        """Change ``config/access.yaml``: applied at once for the owner, and for a
        service admin unless it changes who the service admins are."""
        service = await _manager(request, user)
        try:
            if body.config is not None:
                text = dump_access(parse_access(dump_yaml(body.config)))
            elif body.text is not None:
                text = body.text
            else:
                raise ValueError("send the file's text or its config")
            change, decision = await service.change_access(text, user.login, body.title)
        except ValueError as e:
            raise HTTPException(422, str(e)) from e
        return {
            "change": change.id,
            "state": change.state,
            "applied": service.access_problem is None and change.state == "merged",
            "reason": decision.reason,
        }

    @r.put("/people/{login}/profile")
    async def save_person_profile(
        request: Request,
        login: str,
        body: PersonProfileBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Save a person's unified Feishu identity, review capacity, OOO, and exclusion."""
        service = service_of(request)
        target = login.strip().lstrip("@")
        if not target:
            raise HTTPException(400, "login is required")
        is_self = user.login.lower() == target.lower()
        manager = await is_service_manager(service, user.login)
        if not is_self and not manager:
            raise HTTPException(
                403,
                "only the person themselves, the owner, or a service admin may edit this profile",
            )

        if body.repo:
            target_repos = [body.repo.strip()]
        else:
            target_repos = [
                r.repo for r in await service.store.list_repos() if r.active
            ]
        # Prevent non-managers from self-binding an arbitrary Feishu open_id (ou_...)
        # which would bypass the Feishu group membership access gate.
        existing_oids: set[str] = set()
        for repo in target_repos:
            for p in await service.store.list_member_dispatch(repo):
                if p.login.lower() == target.lower() and p.feishu_open_id:
                    existing_oids.add(p.feishu_open_id.strip())
        if not manager and is_protected_feishu_open_id_change(
            body.feishu_open_id, existing_oids
        ):
            raise HTTPException(
                403,
                "only the service owner, a service admin, or the Feishu bot verification flow may bind a Feishu open_id (ou_...)",
            )
        now = service.a.clock.now()
        saved: list[MemberDispatchProfile] = []
        for repo in target_repos:
            prof = MemberDispatchProfile(
                repo=repo,
                login=target,
                weekly_review_cap=body.weekly_review_cap,
                weekly_owner_cap=body.weekly_owner_cap,
                ooo_until=(body.ooo_until or "").strip() or None,
                ooo_note=body.ooo_note.strip(),
                focus_areas=[a.strip() for a in body.focus_areas if a.strip()],
                feishu_open_id=body.feishu_open_id.strip(),
                exclude_from_review=body.exclude_from_review,
                exclude_reason=body.exclude_reason.strip(),
                updated_by=user.login,
                updated_at=now,
            )
            await service.store.save_member_dispatch(prof)
            saved.append(prof)
        if manager:
            invalidate_feishu_group_cache(service.store)

        await service.store.add_audit(
            AuditEntry(
                kind="people_profile",
                repo=target_repos[0] if len(target_repos) == 1 else None,
                actor=user.login,
                summary=f"updated person profile for @{target} across {len(target_repos)} repo(s)",
                data={
                    "login": target,
                    "repos": target_repos,
                    "exclude_from_review": body.exclude_from_review,
                    "feishu_bound": bool(body.feishu_open_id.strip()),
                },
            )
        )
        return {
            "login": target,
            "repos_updated": len(target_repos),
            "profile": _merge_profiles(saved),
        }

    @r.post("/feishu-sync-members")
    async def sync_feishu_members_global(
        request: Request,
        body: AccessSyncFeishuBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Auto-match recognizable Feishu group members across all active repositories."""
        service = await _manager(request, user)
        if service.a.feishu is None:
            raise HTTPException(409, "Feishu adapter is not enabled on this host")
        active_repos = [r.repo for r in await service.store.list_repos() if r.active]
        chat_id = body.chat_id.strip()
        if not chat_id:
            for repo in active_repos:
                dcfg = await load_digest_config(service.store, repo)
                cid = str(dcfg.get("chat_id") or "").strip()
                if cid:
                    chat_id = cid
                    break
        if not chat_id:
            known = await list_known_feishu_chats(service.store)
            if known:
                chat_id = known[0]
        if not chat_id:
            raise HTTPException(
                400,
                "Provide a Feishu group chat_id (oc_...) where the app bot is a member.",
            )
        await record_feishu_chat(service.store, chat_id, "group")
        matched_by_login: dict[str, dict[str, str]] = {}
        unmatched_by_oid: dict[str, dict[str, str]] = {}
        already_bound = 0
        total_members = 0
        try:
            for repo in active_repos:
                res = await sync_feishu_chat_members(
                    service, repo, chat_id, actor=user.login
                )
                total_members = max(total_members, int(res.get("total_members", 0)))
                already_bound = max(already_bound, int(res.get("already_bound", 0)))
                for m in res.get("matched") or []:
                    matched_by_login[m["login"].lower()] = m
                for u in res.get("unmatched") or []:
                    unmatched_by_oid[u["open_id"]] = u
        except Exception as exc:
            raise HTTPException(502, str(exc)) from exc
        return {
            "matched": list(matched_by_login.values()),
            "already_bound": already_bound,
            "unmatched": list(unmatched_by_oid.values()),
            "total_members": total_members,
            "repos_synced": len(active_repos),
        }

    return r
