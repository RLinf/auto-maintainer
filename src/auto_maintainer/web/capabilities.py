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

"""Self-describing dashboard capability catalog and permission-faithful ASGI
action dispatcher for Web Chat and Feishu Bot.

Everything a signed-in person can do on the dashboard (within their real
permissions) is discoverable via ``GET /api/capabilities`` (readable by agents
through ``am-read``) and executable by the core via ``ProposedAction(kind="api_call")``
through the live FastAPI ASGI app using that person's own session cookie + CSRF
token. Every route's real ``ConfigGate``, ``Grant``, ``FeishuAccess``,
``can_post_as``, and ``code_maintainer`` check runs identically to a browser
click. Browser-only / secret-bearing / recursive routes remain hard-blocked.
"""

from __future__ import annotations

import json
import logging
import secrets
from dataclasses import dataclass, field
from typing import Any, get_args
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Depends, Request
from fastapi.routing import APIRoute
from pydantic import BaseModel

from ..domain.actions import ActionKind
from ..domain.records import AuditEntry
from ..domain.secrets import find_secrets, redact_secrets
from ..service import Service
from .api import service_of
from .auth import CSRF_COOKIE, SESSION_COOKIE, User, current_user
from .feishu_access import can_see_feishu

log = logging.getLogger(__name__)

ALLOWED_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

# Proposal action kinds that accept ``as_me=True`` (mirroring pipeline.approve).
_POST_AS_SUPPORTED_KINDS = frozenset(
    {
        ActionKind.REVIEW_POST,
        ActionKind.REVIEW_UPDATE,
        ActionKind.PR_FIX,
        ActionKind.PR_UPDATE_BRANCH,
        ActionKind.PR_APPROVE,
        ActionKind.PR_MERGE,
        ActionKind.PR_EDIT,
        ActionKind.ISSUE_COMMENT,
        ActionKind.ISSUE_LABEL,
        ActionKind.ISSUE_EDIT,
        ActionKind.CI_APPROVE_RUN,
        ActionKind.THREAD_RESOLVE,
    }
)

# Routes strictly kept browser-only / host-only / non-recursive.
# Never allow chat to touch raw API keys, OAuth flows, ownership transfer, or recurse.
FORBIDDEN_PREFIXES = (
    "/api/chat",
    "/api/setup",
    "/api/settings/secrets",
    "/api/settings/forges",
    "/api/settings/owner",
    "/api/me/providers",
    "/api/agent-logins",
    "/api/events",
)

FORBIDDEN_SUBSTRINGS = (
    "/sign-in",
    "/sign-out",
)

# Routes that expose Feishu / Roadmap / Mainline / Scrum surfaces and must be
# omitted from capability discovery when the user lacks Feishu group access.
FEISHU_ROUTE_MARKERS = (
    "/scrum",
    "/mainlines",
    "/mainline",
    "/feishu",
    "/dispatch/digest",
    "/dispatch/send-digest",
    "/dispatch/feishu",
    "/dispatch/plan",
)

# Bilingual search aliases so Chinese or English queries match dashboard endpoints.
_QUERY_ALIASES: dict[str, tuple[str, ...]] = {
    "审批": ("proposal", "approve", "reject", "memory"),
    "批准": ("approve", "proposal", "memory"),
    "拒绝": ("reject", "proposal", "memory"),
    "草稿": ("proposal", "draft", "edit"),
    "合入": ("merge", "schedule"),
    "合并": ("merge", "merge-base", "merge-now"),
    "调度": ("schedule", "merge-schedule", "dispatch", "ci"),
    "排队": ("merge-schedule", "order"),
    "主线": ("mainline", "roadmap", "progress"),
    "路线图": ("mainline", "roadmap", "scrum"),
    "进展": ("scrum", "progress", "mainline"),
    "日报": ("scrum", "digest"),
    "分配": ("assign", "dispatch", "claim"),
    "指派": ("assign", "dispatch"),
    "认领": ("claim", "assign"),
    "语言": ("language", "translate"),
    "翻译": ("translate", "language"),
    "暂停": ("pause",),
    "恢复": ("resume", "job"),
    "继续": ("resume", "job"),
    "中断": ("resume", "job", "pause"),
    "停止": ("stop", "cancel", "job"),
    "取消": ("cancel", "delete"),
    "分类": ("classify", "taxonomy", "topic"),
    "主题": ("topic", "taxonomy"),
    "评审": ("review", "quality", "comment"),
    "审查": ("review", "quality"),
    "修复": ("fix", "fix-ci", "merge-base"),
    "冲突": ("merge-base", "conflict"),
    "复现": ("reproduce", "lab"),
    "测试机": ("lab", "machine"),
    "问题": ("question", "issue"),
    "回答": ("question", "answer"),
    "记忆": ("memory", "lesson"),
    "经验": ("lesson", "learning"),
    "偏好": ("notes", "language-prefs", "alias", "me"),
    "设置": ("settings", "policy", "config"),
    "权限": ("access", "governance", "people"),
    "飞书": ("feishu", "digest", "scrum"),
    "通知": ("notify", "digest", "feishu", "alerts"),
    "提醒": ("notify", "digest", "feishu", "alerts"),
    "部署": ("deploy", "service"),
    "优先级": ("override", "evaluate", "priority"),
    "刷新": ("refresh", "sync"),
    "同步": ("sync", "pull", "push", "refresh"),
    "重跑": ("retry", "rerun", "flaky", "ci", "branch-ci"),
    "主分支": ("branch-ci", "ci", "main"),
    "默认分支": ("branch-ci", "ci"),
    "main": ("branch-ci", "ci"),
    "诊断": ("ci-diagnose", "diagnose", "branch-ci"),
    "别名": ("alias",),
    "昵称": ("alias",),
}


def is_api_call_allowed(method: str, path: str) -> tuple[bool, str]:
    """Validate whether ``method`` + ``path`` may be invoked via chat ``api_call``."""
    m = (method or "").strip().upper()
    if m not in ALLOWED_WRITE_METHODS:
        return (
            False,
            f"method {m!r} is not allowed (use am-read for GET, or POST/PUT/PATCH/DELETE for api_call)",
        )
    raw = (path or "").strip()
    parts = urlsplit(raw)
    if (
        not raw
        or parts.scheme
        or parts.netloc
        or not parts.path.startswith("/api/")
        or ".." in parts.path.split("/")
    ):
        return (
            False,
            f"invalid API path {raw!r}: must be a relative /api/... path",
        )
    norm = parts.path.rstrip("/") or "/"
    for prefix in FORBIDDEN_PREFIXES:
        if norm == prefix or norm.startswith(prefix + "/"):
            return (
                False,
                f"{norm} is restricted to the browser/host UI for security (secrets, sign-in, ownership, or chat recursion)",
            )
    for marker in FORBIDDEN_SUBSTRINGS:
        if marker in norm:
            return (
                False,
                f"{norm} is restricted to the browser UI (interactive authentication flow)",
            )
    return True, ""


def _is_feishu_route(path: str) -> bool:
    low = path.lower()
    return any(marker in low for marker in FEISHU_ROUTE_MARKERS)


def _categorize_route(path: str) -> str:
    low = path.lower()
    if (
        low.startswith("/api/proposals")
        or low.startswith("/api/memory/")
        or low.startswith("/api/questions")
    ):
        return "approvals"
    if low.startswith("/api/merge-schedule"):
        return "merge_schedule"
    if low.startswith("/api/issues"):
        return "issues"
    if "/scrum" in low or "/mainlines" in low or low.endswith("/mainline"):
        return "scrum_roadmap"
    if "/dispatch" in low or low.startswith("/api/access/feishu"):
        return "dispatch"
    if (
        "/taxonomy" in low
        or "/classify" in low
        or "/topics" in low
        or "/classification" in low
    ):
        return "taxonomy"
    if low.startswith("/api/prs") or low in (
        "/api/reviews",
        "/api/evaluations",
        "/api/quality",
    ):
        return "prs"
    if (
        low.startswith("/api/me")
        or low.startswith("/api/settings/feishu/me")
        or low.startswith("/api/aliases")
    ):
        return "personal"
    if low.startswith("/api/repos") or low.startswith("/api/learning"):
        return "repos_governance"
    if low.startswith("/api/access"):
        return "access"
    if (
        low.startswith("/api/settings")
        or low.startswith("/api/service")
        or low.startswith("/api/jobs")
        or low in ("/api/pause", "/api/resume")
    ):
        return "service_settings"
    return "other"


def _summarize_route(route: APIRoute) -> str:
    doc = (route.endpoint.__doc__ or "").strip()
    if doc:
        first = " ".join(doc.split("\n\n")[0].split())
        if first:
            return first[:180]
    name = (route.name or "").replace("_", " ").strip()
    return name or route.path


def _unwrap_model(tp: Any) -> type[BaseModel] | None:
    if isinstance(tp, type) and issubclass(tp, BaseModel):
        return tp
    for arg in get_args(tp):
        if isinstance(arg, type) and issubclass(arg, BaseModel):
            return arg
    return None


def _extract_body_fields(route: APIRoute) -> dict[str, Any]:
    """Extract a compact, LLM-friendly summary of the route's Pydantic JSON body."""
    body_field = getattr(route, "body_field", None)
    if body_field is None:
        return {}
    field_info = getattr(body_field, "field_info", None)
    ann_raw = getattr(field_info, "annotation", None) or getattr(
        body_field, "type_", None
    )
    tp = _unwrap_model(ann_raw)
    if tp is None:
        return {}
    fields: dict[str, Any] = {}
    for fname, finfo in tp.model_fields.items():
        ann = str(finfo.annotation)
        ann = ann.replace("typing.", "").replace("<class '", "").replace("'>", "")
        if len(ann) > 80:
            ann = ann[:77] + "..."
        spec: dict[str, Any] = {"type": ann}
        if finfo.is_required():
            spec["required"] = True
        elif finfo.default is not None and not callable(finfo.default):
            try:
                json.dumps(finfo.default)
                spec["default"] = finfo.default
            except TypeError:
                pass
        if finfo.description:
            spec["desc"] = " ".join(finfo.description.split())[:120]
        fields[fname] = spec
    return fields


def _iter_api_routes(routes: Any, prefix: str = "") -> list[tuple[str, APIRoute]]:
    """Recursively collect ``(full_path, APIRoute)`` across flat routes and
    FastAPI's ``_IncludedRouter`` wrappers."""
    out: list[tuple[str, APIRoute]] = []
    for route in routes or ():
        if isinstance(route, APIRoute):
            full = (
                f"{prefix.rstrip('/')}/{route.path.lstrip('/')}"
                if prefix
                else route.path
            )
            out.append((full, route))
            continue
        orig = getattr(route, "original_router", None)
        if orig is not None:
            ctx = getattr(route, "include_context", None)
            sub_pref = str(getattr(ctx, "prefix", "") or "")
            combined = (
                f"{prefix.rstrip('/')}/{sub_pref.lstrip('/')}" if sub_pref else prefix
            )
            out.extend(_iter_api_routes(getattr(orig, "routes", ()), combined))
            continue
        sub = getattr(route, "routes", None)
        if sub is not None:
            sub_pref = str(getattr(route, "path", "") or "")
            combined = (
                f"{prefix.rstrip('/')}/{sub_pref.lstrip('/')}" if sub_pref else prefix
            )
            out.extend(_iter_api_routes(sub, combined))
    return out


def list_capabilities(
    app: Any,
    *,
    can_see_feishu_flag: bool = True,
    query: str = "",
    category: str = "",
    include_reads: bool = False,
) -> list[dict[str, Any]]:
    """Introspect live FastAPI routes into a compact capability catalog."""
    raw_q = (query or "").strip().lower()
    terms: list[str] = []
    if raw_q:
        for tok in raw_q.split():
            terms.append(tok)
            for zh_key, en_alts in _QUERY_ALIASES.items():
                if zh_key in tok:
                    terms.extend(en_alts)
    cat_filter = (category or "").strip().lower()

    entries: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for path, route in _iter_api_routes(getattr(app, "routes", [])):
        if not path.startswith("/api/"):
            continue
        if not can_see_feishu_flag and _is_feishu_route(path):
            continue
        methods = sorted(
            m
            for m in (route.methods or set())
            if m in ALLOWED_WRITE_METHODS or (include_reads and m == "GET")
        )
        for method in methods:
            if method != "GET":
                ok, _ = is_api_call_allowed(method, path)
                if not ok:
                    continue
            elif any(
                path.rstrip("/") == pref or path.rstrip("/").startswith(pref + "/")
                for pref in ("/api/events", "/api/setup")
            ):
                continue
            sig = (method, path)
            if sig in seen:
                continue
            seen.add(sig)
            cat = _categorize_route(path)
            if cat_filter and cat != cat_filter:
                continue
            summary = _summarize_route(route)
            body_fields = _extract_body_fields(route) if method != "GET" else {}
            if terms:
                hay = " ".join(
                    [
                        method.lower(),
                        path.lower(),
                        cat,
                        summary.lower(),
                        " ".join(body_fields.keys()).lower(),
                    ]
                )
                if not any(t in hay for t in terms):
                    continue
            item: dict[str, Any] = {
                "method": method,
                "path": path,
                "category": cat,
                "summary": summary,
            }
            if body_fields:
                item["body"] = body_fields
            entries.append(item)

    entries.sort(key=lambda e: (e["category"], e["path"], e["method"]))
    return entries


@dataclass
class ApiCallResult:
    ok: bool
    status: int
    note: str
    created_proposals: list[str] = field(default_factory=list)
    created_changes: list[str] = field(default_factory=list)
    created_jobs: list[str] = field(default_factory=list)
    data: Any = None


def _extract_ids(data: Any) -> tuple[list[str], list[str], list[str]]:
    """Extract created proposal, memory change, and job IDs from an API response."""
    proposals: list[str] = []
    changes: list[str] = []
    jobs: list[str] = []

    def _visit(obj: Any) -> None:
        if isinstance(obj, list):
            for item in obj[:25]:
                _visit(item)
            return
        if not isinstance(obj, dict):
            return
        # Proposal IDs
        pid = obj.get("proposal_id") or obj.get("proposal")
        if isinstance(pid, str) and pid.startswith("prop_"):
            proposals.append(pid)
        elif isinstance(pid, dict) and isinstance(pid.get("id"), str):
            proposals.append(pid["id"])
        if isinstance(obj.get("proposals"), list):
            for item in obj["proposals"]:
                if isinstance(item, str) and item.startswith("prop_"):
                    proposals.append(item)
                elif isinstance(item, dict) and isinstance(item.get("id"), str):
                    proposals.append(item["id"])
        # Memory change IDs
        cid = obj.get("change_id") or obj.get("change")
        if isinstance(cid, str) and cid.startswith("mem_"):
            changes.append(cid)
        elif isinstance(cid, dict) and isinstance(cid.get("id"), str):
            changes.append(cid["id"])
        # Job IDs
        jid = obj.get("job_id") or obj.get("job")
        if isinstance(jid, str) and jid.startswith("job_"):
            jobs.append(jid)
        elif isinstance(jid, dict) and isinstance(jid.get("id"), str):
            jobs.append(jid["id"])
        # Direct object with id prefix
        oid = obj.get("id")
        if isinstance(oid, str):
            if (
                oid.startswith("prop_")
                and "state" in obj
                and obj.get("state") == "pending"
            ):
                proposals.append(oid)
            elif (
                oid.startswith("mem_") and "state" in obj and obj.get("state") == "open"
            ):
                changes.append(oid)
            elif oid.startswith("job_"):
                jobs.append(oid)

    _visit(data)
    return (
        list(dict.fromkeys(proposals)),
        list(dict.fromkeys(changes)),
        list(dict.fromkeys(jobs)),
    )


def _format_api_summary(
    method: str, path: str, status: int, data: Any, raw_text: str
) -> str:
    """Produce a concise, secret-redacted human-readable receipt for an api_call."""
    if 200 <= status < 300:
        detail = ""
        if isinstance(data, dict):
            for key in (
                "detail",
                "message",
                "summary",
                "state",
                "status",
                "run",
                "reason",
            ):
                val = data.get(key)
                if isinstance(val, str) and val.strip():
                    detail = val.strip()[:180]
                    break
            if not detail:
                bits: list[str] = []
                for key in (
                    "ok",
                    "applied",
                    "sent",
                    "updated",
                    "aligned",
                    "assigned",
                    "removed",
                    "pr",
                    "url",
                ):
                    if key in data and data[key] not in (None, "", []):
                        bits.append(f"{key}={data[key]}")
                if bits:
                    detail = ", ".join(bits[:5])[:180]
        note = f"✓ Executed `{method} {path}`" + (f" ({detail})" if detail else "")
        return redact_secrets(note)[0]

    err = ""
    if isinstance(data, dict):
        d = data.get("detail") or data.get("error") or data.get("message")
        if isinstance(d, str):
            err = d
        elif d is not None:
            err = json.dumps(d, ensure_ascii=False)[:220]
    if not err:
        err = raw_text.strip()[:220] or f"HTTP {status}"
    err = redact_secrets(err)[0]
    if status == 403:
        return f"Permission denied ({method} {path}): {err}"
    return f"✗ Failed `{method} {path}` (HTTP {status}): {err}"


async def execute_api_call(
    app: Any,
    service: Service,
    user: User,
    *,
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
) -> ApiCallResult:
    """Execute one dashboard API write call through the live FastAPI ASGI app
    strictly under ``user``'s real session & permissions."""
    m = (method or "").strip().upper()
    raw_path = (path or "").strip()
    allowed, why = is_api_call_allowed(m, raw_path)
    if not allowed:
        return ApiCallResult(
            ok=False, status=403, note=f"Blocked `{m} {raw_path}`: {why}"
        )
    if app is None:
        return ApiCallResult(
            ok=False,
            status=503,
            note=f"Cannot execute `{m} {raw_path}`: dashboard app handle is unavailable in this context.",
        )

    body_dict = dict(payload) if isinstance(payload, dict) else {}
    if body_dict:
        try:
            serialized = json.dumps(body_dict, ensure_ascii=False)
        except TypeError as exc:
            return ApiCallResult(
                ok=False,
                status=422,
                note=f"Invalid JSON payload for `{m} {raw_path}`: {exc}",
            )
        if found := find_secrets(serialized):
            return ApiCallResult(
                ok=False,
                status=400,
                note=(
                    f"Blocked `{m} {raw_path}`: payload contains what looks like a secret "
                    f"({', '.join(found)}). Set API keys/secrets directly on the Settings page."
                ),
            )

    # Normalize proposal approval calls:
    # 1. Strip invalid as_me=True on service-only kinds (e.g. code.update, label.apply).
    # 2. Merge partial payload overrides (e.g. {"target": "branch"} or {"draft": True}
    #    on pr.fix) onto the existing action payload so callers never need to resend full diffs.
    if m == "POST":
        segs = [s for s in urlsplit(raw_path).path.split("/") if s]
        if (
            len(segs) == 4
            and segs[0] == "api"
            and segs[1] == "proposals"
            and segs[3] == "approve"
        ):
            prop = await service.store.get_proposal(segs[2])
            if prop is not None:
                rec = await service.store.get_action(prop.action_id)
                if rec is not None:
                    if (
                        body_dict.get("as_me") is True
                        and rec.action.kind not in _POST_AS_SUPPORTED_KINDS
                    ):
                        body_dict["as_me"] = False
                    if isinstance(body_dict.get("payload"), dict):
                        body_dict["payload"] = {
                            **(rec.action.payload or {}),
                            **body_dict["payload"],
                        }

    cookie = app.state.sessions.session_for(User(login=user.login))
    csrf = secrets.token_urlsafe(24)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://dashboard",
            timeout=60,
            cookies={SESSION_COOKIE: cookie, CSRF_COOKIE: csrf},
            headers={"x-am-csrf": csrf},
        ) as client:
            if m in ("POST", "PUT", "PATCH"):
                resp = await client.request(m, raw_path, json=body_dict)
            else:
                resp = await client.request(m, raw_path)
    except httpx.HTTPError as exc:
        return ApiCallResult(
            ok=False,
            status=502,
            note=f"✗ Failed `{m} {raw_path}`: dashboard request error: {exc}",
        )

    parsed: Any = None
    try:
        parsed = resp.json()
    except Exception:
        parsed = None

    ok = 200 <= resp.status_code < 300
    props, chgs, jobs = _extract_ids(parsed) if ok else ([], [], [])
    note = _format_api_summary(m, raw_path, resp.status_code, parsed, resp.text)

    try:
        await service.store.add_audit(
            AuditEntry(
                kind="chat_api_call",
                actor=user.login,
                summary=f"chat api_call {m} {raw_path} -> {resp.status_code}",
                data={
                    "method": m,
                    "path": raw_path,
                    "status": resp.status_code,
                    "ok": ok,
                },
            )
        )
    except Exception:
        log.debug("failed recording chat_api_call audit", exc_info=True)

    return ApiCallResult(
        ok=ok,
        status=resp.status_code,
        note=note,
        created_proposals=props,
        created_changes=chgs,
        created_jobs=jobs,
        data=parsed,
    )


def capabilities_prompt_block(*, can_see_feishu_flag: bool) -> str:
    """Compact, action-first capability contract injected into BOTH Web Chat and
    Feishu Bot system prompts so agents execute dashboard operations directly
    instead of telling the user to click web UI buttons."""
    feishu_line = (
        "- **Scrum, Roadmap & Feishu**: edit daily Scrum / tracked PRs / align status / pull or push Feishu Scrum "
        "(`PUT/POST /api/repos/{repo}/scrum/...`), update mainline progress (`POST /api/repos/{repo}/mainlines/{id}/progress`), "
        "sync mainlines / apply or discard draft / override PR mainline (`/api/repos/{repo}/mainlines/...`, `PUT /api/prs/{repo}/{n}/mainline`), "
        "dispatch plan / send Feishu digest / sync Feishu members (`/api/repos/{repo}/dispatch/...`, `POST /api/access/feishu-sync-members`), "
        "personal Feishu notification prefs (`PUT /api/settings/feishu/me`).\n"
        if can_see_feishu_flag
        else ""
    )
    return (
        "ACTION-FIRST FULL DASHBOARD CAPABILITY:\n"
        '- Anything the user can do on the web dashboard (within their real permissions), YOU can execute or stage directly right here via `proposals` — either a dedicated shortcut kind OR universal `kind="api_call"` (`method`: POST/PUT/PATCH/DELETE, `path`: `/api/...`, `payload`: JSON body).\n'
        "- **NEVER tell the user to 'open the webpage and click button X'** when an API capability exists — do it for them directly (every `api_call` runs strictly under the user's own session & permissions; if they lack permission, the server returns a clear 403 explanation).\n"
        "- Only refer the user to the web UI for strictly browser-only flows (GitHub OAuth sign-in, entering raw API keys/secrets, or transferring service ownership), or as a helpful reference link AFTER you have already executed/staged the action.\n"
        "- **DISCOVERY**: Before emitting `kind=\"api_call\"` for any endpoint whose exact path or JSON body fields you are not 100% sure of, call `am-read '/api/capabilities?q=<keyword>'` (English or Chinese keyword, e.g. `am-read '/api/capabilities?q=scrum'`, `am-read '/api/capabilities?q=approve'`, `am-read '/api/capabilities?category=prs'`) to inspect the exact live path, HTTP method, and Pydantic body schema!\n"
        '- **COMMON DIRECT CAPABILITIES (`kind="api_call"` or shortcuts)**:\n'
        "  - **Approvals & Decisions**: approve/edit/reject/reopen pending proposals (`POST /api/proposals/{id}/approve` with `{as_me, post_language, payload}` — set `as_me: true` for `pr.fix`/`pr.approve`/`pr.edit`/`issue.edit`/`ci.approve_run`/`thread.resolve`, optional for `review.post`/`issue.comment`, and omit/`false` for `code.update` and other service-run actions; `reject`, `edit`, `reopen`), approve/reject memory changes (`POST /api/memory/changes/{id}/approve|reject`), answer pending agent questions (`POST /api/questions/{id}/answer`).\n"
        '  - **PR Operations**: review (`kind="review"`), approve PR (`POST /api/prs/{repo}/{n}/approve`), merge now (`POST /api/prs/{repo}/{n}/merge-now`), merge base / resolve conflicts (`POST /api/prs/{repo}/{n}/merge-base`), resolve review threads (`POST /api/prs/{repo}/{n}/threads/resolve`), fix code / fix CI (`kind="change"` / `kind="fix_ci"`), CI diagnose (`POST /api/prs/{repo}/{n}/ci-diagnose`), lab test / reproduce (`POST /api/prs/{repo}/{n}/lab|reproduce`), edit PR title/body (`POST /api/prs/{repo}/{n}/edit`), priority override (`POST /api/prs/{repo}/{n}/override`), score quality (`POST /api/quality`), refresh PR (`POST /api/prs/{repo}/{n}/refresh`), assign/claim (`kind="assign"`, `POST/DELETE /api/prs/{repo}/{n}/claim`).\n'
        '  - **Merge Schedule & CI**: arm/unarm/reorder (`kind="schedule_merge"`), cancel/retry/mark-flaky CI (`POST /api/merge-schedule/{repo}/{n}/cancel-ci|retry|flaky`), run CI (`kind="run_ci"`), configure merge schedule (`PUT /api/merge-schedule/{repo}/settings|merging|ci-start|ready|blocking|flaky|flake-patterns`).\n'
        "  - **Issues**: sync/evaluate (`POST /api/issues/sync|evaluate`), diagnose/draft reply/override/triage or resolve comments (`POST /api/issues/{repo}/{n}/...`).\n"
        f"{feishu_line}"
        "  - **Taxonomy & Topics**: classify PRs, manage categories & topics (`POST/PUT/PATCH/DELETE /api/repos/{repo}/taxonomy|classify|topics`, `PUT /api/prs/{repo}/{n}/classification`).\n"
        '  - **Repo, Team, Personal & Service Controls**: pause/resume repo or service (`POST /api/repos/{repo}/pause|resume`, `POST /api/pause|resume`), pause/steer/resume/stop job (`POST /api/jobs/{id}/pause|steer|resume|stop` — resume works for paused jobs and failed review/follow-up jobs with optional `{agent, account: "service"|"own"|"default", instruction}`), update repo policy/settings/automation (`PUT /api/repos/{repo}/policy/{kind}|settings|review-automation|review-guides`), edit lessons/governance, update personal language prefs (`PUT /api/me/language-prefs`), alias (`PUT /api/me/alias`), review capacity/OOO (`PUT /api/access/people/{login}/profile`), service agent/model/routing settings (`PUT /api/settings/...`), self-improve/merge/deploy (`kind="improve"`, `kind="code_merge"`, `kind="service_deploy"`).\n'
        "- Only emit state-changing proposals when the user asks to perform that action (never mutate unasked on pure read/analysis questions)."
    )


def build_router() -> APIRouter:
    r = APIRouter(prefix="/api")

    @r.get("/capabilities")
    async def get_capabilities(
        request: Request,
        q: str = "",
        category: str = "",
        include_reads: bool = False,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """List dashboard API capabilities available to chat/Feishu agents, with
        HTTP method, path template, summary, and Pydantic request body fields."""
        service = service_of(request)
        feishu_ok = await can_see_feishu(service, user)
        items = list_capabilities(
            request.app,
            can_see_feishu_flag=feishu_ok,
            query=q,
            category=category,
            include_reads=include_reads,
        )
        categories = sorted({i["category"] for i in items})
        return {
            "count": len(items),
            "categories": categories,
            "capabilities": items,
        }

    return r
