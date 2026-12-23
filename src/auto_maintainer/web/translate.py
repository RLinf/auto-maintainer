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

"""Reading and posting reviews/comments in independent languages (design 5.13).

A review or comment draft can be displayed in each user's dashboard language by
default (cached per action text & target language, without mutating the draft),
while the language actually posted to the forge is controlled independently
(defaulting to the repository's ``languages.public`` setting, with per-user
default and per-proposal override).
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from ..domain.agents import TaskKind
from ..domain.records import ActionRecord
from ..playbooks.translate import (
    _IN_FLIGHT,
    LANGUAGES,
    POST_LANGUAGE_KINDS,
    TRANSLATE,
    PostLanguageChoice,
    Translation,
    TranslationError,
    UserLanguagePrefs,
    _key,
    detect_text_language,
    load_user_language_prefs,
    normalize_lang_code,
    pretranslate_payload,
    save_user_language_prefs,
    schedule_pretranslate_payload,
    translate_texts_core,
)
from ..service import Service
from .api import require_view, service_of
from .auth import User, current_user

__all__ = [
    "_IN_FLIGHT",
    "LANGUAGES",
    "POST_LANGUAGE_KINDS",
    "TRANSLATE",
    "PostLanguageChoice",
    "TranslateBody",
    "Translation",
    "UserLanguagePrefs",
    "_key",
    "build_router",
    "detect_text_language",
    "load_user_language_prefs",
    "normalize_lang_code",
    "prepare_post_language_payload",
    "pretranslate_stored_action",
    "save_user_language_prefs",
    "schedule_pretranslate_stored_action",
    "translate_action",
    "translate_texts",
]


class TranslateBody(BaseModel):
    to: str = Field(description="The dashboard's language code: en or zh.")
    force: bool = False


async def translate_texts(
    service: Service,
    user: User,
    *,
    repo: str,
    number: int | None,
    body: str,
    comments: list[str],
    to: str,
    cache_scope: str,
    force: bool = False,
) -> dict[str, Any]:
    """Translate ``body`` and ``comments`` into ``to`` (``en`` or ``zh``), with
    language detection short-circuit, SQLite content-hash caching, and in-flight
    deduplication."""
    if to not in LANGUAGES:
        raise HTTPException(422, f"the dashboard has no language {to!r}")
    profile = await service.profiles.active(repo)
    route = (
        profile.route(str(TaskKind.TRANSLATE), service.info.routing)
        if profile
        else service.settings.routing.get(str(TaskKind.TRANSLATE))
    )
    if route is None:
        raise HTTPException(500, "no agent route for translations")
    try:
        return await translate_texts_core(
            service.store,
            service.a.agents,
            route,
            service.settings.scratch_dir,
            repo=repo,
            number=number,
            body=body,
            comments=comments,
            to=to,
            cache_scope=cache_scope,
            requested_by=user.login,
            force=force,
        )
    except TranslationError as exc:
        raise HTTPException(502, str(exc)) from exc


async def translate_action(
    service: Service,
    user: User,
    action_id: str,
    to: str,
    *,
    force: bool = False,
) -> dict[str, Any]:
    """The translation of an action's posted text (its ``body`` and its inline
    comments' bodies) into ``to``, from the cache or from an agent."""
    if to not in LANGUAGES:
        raise HTTPException(422, f"the dashboard has no language {to!r}")
    record = await service.store.get_action(action_id)
    if record is None:
        raise HTTPException(404, "unknown action")
    await require_view(service, user, record.action.repo)
    payload = record.action.payload
    body = payload.get("body")
    if not isinstance(body, str) or not body.strip():
        raise HTTPException(409, "this action has no text to translate")
    comments = [
        str(c.get("body") or "")
        for c in payload.get("comments") or []
        if isinstance(c, dict)
    ]
    return await translate_texts(
        service,
        user,
        repo=record.action.repo,
        number=record.action.number,
        body=body,
        comments=comments,
        to=to,
        cache_scope=action_id,
        force=force,
    )


async def pretranslate_stored_action(
    service: Service,
    action_id: str,
    *,
    requested_by: str | None = None,
) -> list[str]:
    """Best-effort pre-translation for an already-stored action (for example after
    a conversation turn revises a review draft)."""
    record = await service.store.get_action(action_id)
    if record is None or record.action.kind not in POST_LANGUAGE_KINDS:
        return []
    profile = await service.profiles.active(record.action.repo)
    return await pretranslate_payload(
        service.store,
        service.a.agents,
        service.info.routing,
        service.settings.scratch_dir,
        profile=profile,
        action_id=record.action.id,
        repo=record.action.repo,
        number=record.action.number,
        payload=record.action.payload,
        requested_by=requested_by,
    )


async def schedule_pretranslate_stored_action(
    service: Service,
    action_id: str,
    *,
    requested_by: str | None = None,
) -> None:
    """Start background pre-translation for an already-stored action without
    blocking the HTTP response."""
    record = await service.store.get_action(action_id)
    if record is None or record.action.kind not in POST_LANGUAGE_KINDS:
        return
    profile = await service.profiles.active(record.action.repo)
    schedule_pretranslate_payload(
        service.store,
        service.a.agents,
        service.info.routing,
        service.settings.scratch_dir,
        profile=profile,
        action_id=record.action.id,
        repo=record.action.repo,
        number=record.action.number,
        payload=record.action.payload,
        requested_by=requested_by,
    )


async def prepare_post_language_payload(
    service: Service,
    user: User,
    record: ActionRecord,
    edited_payload: dict[str, Any] | None,
    post_language: PostLanguageChoice | None,
) -> dict[str, Any] | None:
    """Resolve ``post_language`` before approving a text-posting proposal.

    Translates the action's ``body`` and inline ``comments`` into the target
    posting language when they are currently in another language (reusing cached
    translations when available), and sets ``post_language`` on the payload when
    explicitly overriding the repository's public language.
    """
    action = record.action
    if post_language is None or action.kind not in POST_LANGUAGE_KINDS:
        return edited_payload

    profile = await service.profiles.active(action.repo)
    repo_public = normalize_lang_code(profile.languages.public if profile else "en")
    target = repo_public if post_language == "repo" else post_language
    override_field: str | None = target if target != repo_public else None

    base = dict(edited_payload if edited_payload is not None else action.payload)
    body = base.get("body")
    body_text = body if isinstance(body, str) else ""
    raw_comments = (
        [dict(c) for c in base.get("comments") or [] if isinstance(c, dict)]
        if isinstance(base.get("comments"), list)
        else None
    )
    comment_bodies = [str(c.get("body") or "") for c in (raw_comments or [])]

    changed = edited_payload is not None
    if body_text.strip() or any(c.strip() for c in comment_bodies):
        combined = body_text + "\n\x1e\n" + "\n\x1e\n".join(comment_bodies)
        if detect_text_language(combined) != target:
            tr = await translate_texts(
                service,
                user,
                repo=action.repo,
                number=action.number,
                body=body_text,
                comments=comment_bodies,
                to=target,
                cache_scope=action.id,
            )
            base["body"] = tr["body"]
            if raw_comments is not None:
                tr_comments = tr.get("comments") or []
                for i, c in enumerate(raw_comments):
                    if i < len(tr_comments):
                        c["body"] = tr_comments[i]
                base["comments"] = raw_comments
            changed = True

    if base.get("post_language") != override_field:
        base["post_language"] = override_field
        changed = True

    return base if changed else None


def build_router() -> APIRouter:
    r = APIRouter(prefix="/api")

    @r.post("/actions/{action_id}/translate")
    async def translate(
        request: Request,
        action_id: str,
        body: TranslateBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Translate a review draft, posted review, or comment into the
        dashboard's language, for reading only; what is posted stays as it is."""
        return await translate_action(
            service_of(request), user, action_id, body.to, force=body.force
        )

    @r.get("/me/language-prefs")
    async def get_my_language_prefs(
        request: Request, user: User = Depends(current_user)
    ) -> dict[str, Any]:
        """Return the signed-in user's review display & posting language defaults."""
        prefs = await load_user_language_prefs(service_of(request).store, user.login)
        return prefs.model_dump(mode="json")

    @r.put("/me/language-prefs")
    async def put_my_language_prefs(
        request: Request,
        body: UserLanguagePrefs,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Save the signed-in user's review display & posting language defaults."""
        saved = await save_user_language_prefs(
            service_of(request).store, user.login, body
        )
        return saved.model_dump(mode="json")

    return r
