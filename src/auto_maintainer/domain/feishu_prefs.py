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

"""Per-user Feishu notification & bot preferences + proactive Feishu card builders.

Pure domain module (zero I/O):
- ``FeishuUserPrefs``: every signed-in user configures their own Feishu behavior
  (master switch, language, bot chat reasoning mode, granular proactive alert
  toggles, and OOO quiet mode) on Settings -> Feishu.
- Card builders for proactive Feishu DMs: review/fix/reproduce finished,
  self-improvement PR opened or failed, agent question waiting, merge/action/scope
  system alerts, and personal test DM.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping
from typing import Any, Literal

from pydantic import BaseModel

FEISHU_USER_PREFS_PREFIX = "feishu_user_prefs:"
FEISHU_SELF_IMPROVE_GROUPS_KEY = "feishu_self_improve_groups"
"""Store state key tracking Feishu group chats that initiated self-improvement PRs
so PR open, merge, and deploy status cards feed back to the originating group."""


def feishu_user_prefs_key(login: str) -> str:
    return f"{FEISHU_USER_PREFS_PREFIX}{login.strip().lower()}"


def feishu_pr_url(base_url: str, repo: str, number: int) -> str:
    """Canonical Auto-Maintainer dashboard URL for a pull request (``/pr/...``)."""
    b = (base_url or "").rstrip("/")
    return f"{b}/pr/{repo}/{number}" if (b and repo) else ""


def feishu_issue_url(base_url: str, repo: str, number: int) -> str:
    """Canonical Auto-Maintainer dashboard URL for an issue (``/issues/...``)."""
    b = (base_url or "").rstrip("/")
    return f"{b}/issues/{repo}/{number}" if (b and repo) else ""


def feishu_chat_url(base_url: str, thread_id: str) -> str:
    """Canonical Auto-Maintainer dashboard URL for a chat thread."""
    b = (base_url or "").rstrip("/")
    return f"{b}/chat/{thread_id}" if (b and thread_id) else ""


def feishu_mention(open_id: str, fallback: str = "") -> str:
    """Render a native Feishu card markdown ``@`` mention (``<at id=ou_...></at>``)."""
    oid = (open_id or "").strip()
    if oid.lower().startswith("ou_"):
        return f"<at id={oid}></at>"
    return fallback


_PROTECTED_TOKEN_RE = re.compile(
    r"(```[\s\S]*?```|`[^`\n]+`|<at\b[^>]*>.*?</at>|\[[^\]]+\]\([^)\s]+\))",
    re.IGNORECASE,
)
_QUOTED_AT_RE = re.compile(r'<at\s+id="(ou_[A-Za-z0-9_-]+)"\s*></at>')
_GH_ITEM_URL_RE = re.compile(
    r"https?://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/(pull|issues)/(\d+)(?:/)?(?![/\w#?-])",
    re.IGNORECASE,
)
_WRONG_PRS_PATH_RE = re.compile(
    r"/prs/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/(\d+)(?=[)\s.,;!?]|$)"
)
_REPO_NUM_RE = re.compile(
    r"(?<![A-Za-z0-9_./-])([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d+)\b"
)
_KIND_NUM_RE = re.compile(r"\b(PR|pr|Issue|issue)\s*#(\d+)\b")
_BARE_NUM_RE = re.compile(r"(?<![A-Za-z0-9_./&#])#(\d+)\b")
_AT_MENTION_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-])(?:\*\*@([A-Za-z0-9](?:[A-Za-z0-9-]{0,38})|[\u4e00-\u9fff]{2,6})\*\*|@([A-Za-z0-9](?:[A-Za-z0-9-]{0,38})|[\u4e00-\u9fff]{2,6}))(?![A-Za-z0-9_.-])"
)
_BARE_URL_RE = re.compile(r"https?://[^\s<>)\]]+")


def extract_feishu_item_refs(
    text: str,
    *,
    default_repo: str = "",
    managed_repos: Collection[str] = (),
) -> set[tuple[str, int]]:
    """Extract ``(canonical_repo, number)`` references mentioned in ``text``."""
    repo_by_low = {r.lower(): r for r in managed_repos if r}
    if default_repo:
        repo_by_low.setdefault(default_repo.lower(), default_repo)
    found: set[tuple[str, int]] = set()
    for m in _REPO_NUM_RE.finditer(text or ""):
        canon = repo_by_low.get(m.group(1).lower())
        if canon:
            found.add((canon, int(m.group(2))))
    if default_repo:
        for m in _BARE_NUM_RE.finditer(text or ""):
            num = int(m.group(1))
            if num > 0:
                found.add((default_repo, num))
    return found


def enrich_feishu_markdown(
    text: str,
    *,
    base_url: str = "",
    default_repo: str = "",
    managed_repos: Collection[str] = (),
    issue_numbers: Collection[tuple[str, int]] = (),
    mention_map: Mapping[str, str] | None = None,
) -> str:
    """Enrich Feishu card markdown with Auto-Maintainer links and native ``@`` mentions.

    - Rewrites managed-repo GitHub PR/Issue URLs (unless explicitly labeled GitHub)
      and bare ``owner/repo#N`` / ``PR #N`` / ``Issue #N`` / ``#N`` into clickable
      Auto-Maintainer URLs (``/pr/...`` or ``/issues/...``).
    - Fixes accidental ``/prs/{owner}/{repo}/{num}`` links to ``/pr/...``.
    - Converts ``@login`` / ``@中文名`` (and ``**@login**``) into native Feishu
      ``<at id=ou_...></at>`` mentions when present in ``mention_map``.
    - Preserves code fences, inline code spans, existing ``<at>`` tags, and email addresses.
    """
    if not text:
        return text

    b = (base_url or "").rstrip("/")
    repo_by_low = {r.lower(): r for r in managed_repos if r}
    if default_repo:
        repo_by_low.setdefault(default_repo.lower(), default_repo)
    issue_set = {(r.lower(), int(n)) for r, n in issue_numbers}
    mentions_low = {
        k.strip().lower(): v.strip()
        for k, v in (mention_map or {}).items()
        if k and v and v.strip().lower().startswith("ou_")
    }

    def _item_url(repo: str, num: int, *, force_kind: str | None = None) -> str:
        if not b or not repo:
            return ""
        is_issue = (
            force_kind == "issue"
            if force_kind in ("pr", "issue")
            else (repo.lower(), num) in issue_set
        )
        return (
            feishu_issue_url(b, repo, num) if is_issue else feishu_pr_url(b, repo, num)
        )

    def _rewrite_md_link(token: str) -> str:
        if not b:
            return token
        sep = token.rfind("](")
        if sep <= 0 or not token.endswith(")"):
            return token
        label = token[1:sep]
        url = token[sep + 2 : -1]
        # Fix accidental /prs/{owner}/{repo}/{num} -> /pr/{owner}/{repo}/{num}
        if url.startswith(b + "/prs/"):
            fixed = _WRONG_PRS_PATH_RE.sub(r"/pr/\1/\2", url)
            return f"[{label}]({fixed})"
        # Rewrite managed-repo GitHub PR/Issue URLs unless label explicitly says GitHub
        if "github" not in label.lower():
            m = _GH_ITEM_URL_RE.fullmatch(url)
            if m:
                canon = repo_by_low.get(m.group(1).lower())
                if canon:
                    kind = "issue" if m.group(2).lower() == "issues" else "pr"
                    new_url = _item_url(canon, int(m.group(3)), force_kind=kind)
                    if new_url:
                        return f"[{label}]({new_url})"
        return token

    def _enrich_plain_no_urls(seg: str) -> str:
        out = seg
        if b:
            # 1. Explicit owner/repo#N
            def _sub_repo_num(m: re.Match[str]) -> str:
                canon = repo_by_low.get(m.group(1).lower())
                if not canon:
                    return m.group(0)
                num = int(m.group(2))
                url = _item_url(canon, num)
                return f"[{canon}#{num}]({url})" if url else m.group(0)

            out = _REPO_NUM_RE.sub(_sub_repo_num, out)

            # 2. Explicit PR #N / Issue #N (skip ones already converted inside [...](...))
            if default_repo:
                parts_inner = _PROTECTED_TOKEN_RE.split(out)
                rebuilt: list[str] = []
                for idx, piece in enumerate(parts_inner):
                    if idx % 2 == 1:
                        rebuilt.append(piece)
                        continue

                    def _sub_kind_num(m: re.Match[str]) -> str:
                        word = m.group(1)
                        num = int(m.group(2))
                        kind = "issue" if word.lower() == "issue" else "pr"
                        url = _item_url(default_repo, num, force_kind=kind)
                        return f"[{word} #{num}]({url})" if url else m.group(0)

                    piece = _KIND_NUM_RE.sub(_sub_kind_num, piece)

                    # 3. Bare #N (only outside links created in step 2)
                    sub_parts = _PROTECTED_TOKEN_RE.split(piece)
                    sub_rebuilt: list[str] = []
                    for j, sp in enumerate(sub_parts):
                        if j % 2 == 1:
                            sub_rebuilt.append(sp)
                            continue

                        def _sub_bare_num(m: re.Match[str]) -> str:
                            num = int(m.group(1))
                            if num <= 0:
                                return m.group(0)
                            url = _item_url(default_repo, num)
                            return f"[#{num}]({url})" if url else m.group(0)

                        sub_rebuilt.append(_BARE_NUM_RE.sub(_sub_bare_num, sp))
                    rebuilt.append("".join(sub_rebuilt))
                out = "".join(rebuilt)

        # 4. @login / @中文名 -> native Feishu <at id=ou_...></at>
        if mentions_low:
            parts_m = _PROTECTED_TOKEN_RE.split(out)
            out_m: list[str] = []
            for idx, piece in enumerate(parts_m):
                if idx % 2 == 1:
                    out_m.append(piece)
                    continue

                def _sub_mention(m: re.Match[str]) -> str:
                    name = m.group(1) or m.group(2)
                    oid = mentions_low.get(name.lower())
                    if oid:
                        return f"<at id={oid}></at>"
                    return m.group(0)

                out_m.append(_AT_MENTION_RE.sub(_sub_mention, piece))
            out = "".join(out_m)

        return out

    def _enrich_plain(seg: str) -> str:
        # Handle bare URLs separately so we don't mangle URL fragments or query params
        out_chunks: list[str] = []
        last = 0
        for m in _BARE_URL_RE.finditer(seg):
            if m.start() > last:
                out_chunks.append(_enrich_plain_no_urls(seg[last : m.start()]))
            raw_url = m.group(0)
            trailing = ""
            while raw_url and raw_url[-1] in ".,;:!?)。，；！？":
                trailing = raw_url[-1] + trailing
                raw_url = raw_url[:-1]
            replaced = raw_url
            if b:
                if raw_url.startswith(b + "/prs/"):
                    replaced = _WRONG_PRS_PATH_RE.sub(r"/pr/\1/\2", raw_url)
                else:
                    gm = _GH_ITEM_URL_RE.fullmatch(raw_url)
                    if gm:
                        canon = repo_by_low.get(gm.group(1).lower())
                        if canon:
                            kind = "issue" if gm.group(2).lower() == "issues" else "pr"
                            num = int(gm.group(3))
                            url = _item_url(canon, num, force_kind=kind)
                            label = f"Issue #{num}" if kind == "issue" else f"PR #{num}"
                            if url:
                                replaced = f"[{label}]({url})"
            out_chunks.append(replaced + trailing)
            last = m.end()
        if last < len(seg):
            out_chunks.append(_enrich_plain_no_urls(seg[last:]))
        return "".join(out_chunks)

    tokens = _PROTECTED_TOKEN_RE.split(text)
    result: list[str] = []
    for idx, tok in enumerate(tokens):
        if idx % 2 == 0:
            result.append(_enrich_plain(tok))
        elif tok.startswith("`"):
            result.append(tok)
        elif tok.lower().startswith("<at"):
            result.append(_QUOTED_AT_RE.sub(r"<at id=\1></at>", tok))
        elif tok.startswith("["):
            result.append(_rewrite_md_link(tok))
        else:
            result.append(tok)
    return "".join(result)


class FeishuUserPrefs(BaseModel):
    """Per-user Feishu bot and proactive notification preferences."""

    enabled: bool = True
    language: Literal["auto", "zh", "en"] = "auto"
    reply_mode: Literal["auto", "quick", "deep"] = "auto"
    notify_review_done: bool = True
    notify_self_improve: bool = True
    notify_agent_question: bool = True
    notify_ci_alerts: bool = True
    notify_assign: bool = True
    notify_daily_reminder: bool = True
    notify_system_alerts: bool = True
    quiet_when_ooo: bool = True


def parse_feishu_user_prefs(raw: Any) -> FeishuUserPrefs:
    if isinstance(raw, FeishuUserPrefs):
        return raw
    if isinstance(raw, dict):
        try:
            return FeishuUserPrefs.model_validate(raw)
        except Exception:
            return FeishuUserPrefs()
    return FeishuUserPrefs()


def pref_is_zh(prefs: FeishuUserPrefs, fallback_lang: str = "zh") -> bool:
    if prefs.language == "zh":
        return True
    if prefs.language == "en":
        return False
    return not fallback_lang.lower().startswith("en")


def allows_notification(
    prefs: FeishuUserPrefs,
    category: Literal[
        "review_done",
        "self_improve",
        "agent_question",
        "ci_alerts",
        "assign",
        "daily_reminder",
        "system_alerts",
    ],
    *,
    is_ooo: bool = False,
) -> bool:
    """Whether ``prefs`` permits sending a proactive Feishu DM for ``category``."""
    if not prefs.enabled:
        return False
    if is_ooo and prefs.quiet_when_ooo:
        return False
    mapping = {
        "review_done": prefs.notify_review_done,
        "self_improve": prefs.notify_self_improve,
        "agent_question": prefs.notify_agent_question,
        "ci_alerts": prefs.notify_ci_alerts,
        "assign": prefs.notify_assign,
        "daily_reminder": prefs.notify_daily_reminder,
        "system_alerts": prefs.notify_system_alerts,
    }
    return bool(mapping.get(category, True))


def build_proactive_card(
    *,
    title: str,
    markdown: str,
    template: str = "blue",
    link_url: str = "",
    link_label: str = "",
    secondary_url: str = "",
    secondary_label: str = "",
) -> dict[str, Any]:
    """Build a crisp, consistent Feishu Interactive Card for proactive alerts."""
    parts = [markdown.strip()] if markdown.strip() else []
    links: list[str] = []
    if link_url and link_label:
        links.append(f"[{link_label}]({link_url})")
    if secondary_url and secondary_label:
        links.append(f"[{secondary_label}]({secondary_url})")
    if links:
        parts.append(" · ".join(links))
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text", "content": title[:100]},
            "template": template,
        },
        "elements": [{"tag": "markdown", "content": "\n\n".join(parts) or "(empty)"}],
    }


def build_feishu_test_dm_card(
    login: str, *, dashboard_url: str = "", zh: bool = True
) -> dict[str, Any]:
    if zh:
        return build_proactive_card(
            title="auto-maintainer · 飞书私聊连接成功",
            markdown=(
                f"你好 **@{login}**！这是一条来自 auto-maintainer 的测试私聊。\n\n"
                "现在你可以直接在这里私聊管理 PR、调度 CI/Merge、批准自我改进，也会按你在 **设置 → 飞书** 中的开关收到主动通知。"
            ),
            template="green",
            link_url=f"{dashboard_url}/settings?tab=feishu" if dashboard_url else "",
            link_label="管理我的飞书通知设置",
        )
    return build_proactive_card(
        title="auto-maintainer · Feishu DM Connected",
        markdown=(
            f"Hi **@{login}**! This is a test DM from auto-maintainer.\n\n"
            "You can now chat right here to manage PRs, schedule CI/merges, approve self-improvements, "
            "and receive proactive alerts according to your **Settings → Feishu** preferences."
        ),
        template="green",
        link_url=f"{dashboard_url}/settings?tab=feishu" if dashboard_url else "",
        link_label="Manage my Feishu preferences",
    )
