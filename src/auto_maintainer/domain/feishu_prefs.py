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

from typing import Any, Literal

from pydantic import BaseModel

FEISHU_USER_PREFS_PREFIX = "feishu_user_prefs:"


def feishu_user_prefs_key(login: str) -> str:
    return f"{FEISHU_USER_PREFS_PREFIX}{login.strip().lower()}"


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
