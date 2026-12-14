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

"""Daily Scrum board models, Feishu Scrum document parser, and structured section
renderers for safe, section-targeted Feishu Docx/Wiki write-back.

Strictly internal (never reaches ``PublicText``). No I/O.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from .clock import utc_now
from .mainlines import MainlineRoadmap, resolve_person_name
from .records import PersonAlias

ScrumEntryKind = Literal["progress", "todo", "blocker", "milestone"]

MAX_RELEASE_MILESTONES = 50
MAX_SCRUM_DAY_ENTRIES = 2000
MAX_SCRUM_TRACKED_PRS = 500
MAX_ENTRY_TEXT = 4000
MAX_ENTRY_OWNERS = 30
MAX_ENTRY_PRS = 50

_DATE_HEADING_RE = re.compile(
    r"^#{1,3}\s*(?:\*\*)?\s*(\d{4})[./-](\d{1,2})[./-](\d{1,2})\s*(?:\*\*)?\s*$"
)
_TOP_HEADING_RE = re.compile(r"^#\s+(.+?)\s*$")
_LIST_PREFIX_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
_BOLD_ONLY_OR_LEAD_RE = re.compile(r"^\*\*(.+?)\*\*(.*)$")
_OPEN_ID_MENTION_RE = re.compile(r"@(ou_[A-Za-z0-9]+)")
_AT_HANDLE_RE = re.compile(r"@([A-Za-z0-9_.-]{2,40})")
_GH_PR_RE = re.compile(
    r"https?://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/(\d+)",
    re.IGNORECASE,
)
_HASH_PR_RE = re.compile(r"(?<![A-Za-z0-9_./&#])(?:PR\s*)?#(\d+)\b", re.IGNORECASE)
_CHECKBOX_RE = re.compile(r"^\[([ xX])\]\s*")
_ISO_OR_DOT_DATE_RE = re.compile(r"(\d{4})[./-](\d{1,2})[./-](\d{1,2})")


def scrum_board_key(repo: str) -> str:
    """Where ``Store`` keeps a repository's daily Scrum board & Release state."""
    return f"scrum_board:{repo}"


def format_feishu_date_heading(date_iso: str) -> str:
    """Format ``YYYY-MM-DD`` as ``YYYY.MM.DD`` for Feishu Scrum section headings."""
    m = _ISO_OR_DOT_DATE_RE.search(date_iso or "")
    if not m:
        return (date_iso or "").strip()
    return f"{int(m.group(1)):04d}.{int(m.group(2)):02d}.{int(m.group(3)):02d}"


def normalize_date_iso(raw: str) -> str | None:
    """Normalize ``YYYY.MM.DD`` / ``YYYY-MM-DD`` / ``YYYY/M/D`` into ``YYYY-MM-DD``."""
    m = _ISO_OR_DOT_DATE_RE.search(raw or "")
    if not m:
        return None
    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if not (2000 <= y <= 2100 and 1 <= mo <= 12 and 1 <= d <= 31):
        return None
    return f"{y:04d}-{mo:02d}-{d:02d}"


def parse_date_heading(line: str) -> str | None:
    """Return ``YYYY-MM-DD`` if ``line`` is a Scrum daily date heading (e.g. ``# 2026.12.11``)."""
    m = _DATE_HEADING_RE.match((line or "").strip())
    if not m:
        return None
    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if not (2000 <= y <= 2100 and 1 <= mo <= 12 and 1 <= d <= 31):
        return None
    return f"{y:04d}-{mo:02d}-{d:02d}"


class ReleaseInfo(BaseModel):
    """Top-level release banner shared with the Feishu Scrum ``# Release`` section."""

    model_config = ConfigDict(extra="ignore")

    version: str = Field(default="", max_length=64)
    theme: str = Field(default="", max_length=300)
    release_manager: str = Field(default="", max_length=80)
    code_freeze_date: str | None = None
    release_date: str | None = None
    milestones: list[str] = Field(
        default_factory=list, max_length=MAX_RELEASE_MILESTONES
    )


class EmbeddedBitableRef(BaseModel):
    """Metadata for a Feishu Bitable embedded via ``reference_base`` inside a Scrum doc."""

    model_config = ConfigDict(extra="ignore")

    app_token: str
    table_id: str
    view_id: str | None = None
    title: str = ""
    section_heading: str = ""
    pr_field: str = "PR Index"
    summary_field: str = "PR Summary"
    status_field: str = "Status"
    status_options: list[str] = Field(default_factory=list)
    owner_field: str = "PR负责人"
    reviewer_field: str = "Reviewer"
    comments_field: str = "Comments"
    score_field: str = "score"


class ScrumEntry(BaseModel):
    """One daily Scrum progress update, TODO item, or blocker."""

    model_config = ConfigDict(extra="ignore")

    id: str = Field(min_length=1, max_length=64)
    mainline_id: str | None = None
    mainline_title: str = Field(default="", max_length=160)
    deliverable_id: str | None = None
    subtopic: str = Field(default="", max_length=160)
    indent: int = Field(default=0, ge=0, le=5)
    text: str = Field(min_length=1, max_length=MAX_ENTRY_TEXT)
    kind: ScrumEntryKind = "progress"
    done: bool = False
    owners: list[str] = Field(default_factory=list, max_length=MAX_ENTRY_OWNERS)
    pr_numbers: list[int] = Field(default_factory=list, max_length=MAX_ENTRY_PRS)
    updated_by: str = Field(default="", max_length=80)
    updated_at: datetime = Field(default_factory=utc_now)


class ScrumTrackedPr(BaseModel):
    """One PR row aligned with the Scrum ``# PR`` table (or embedded Feishu Bitable)."""

    model_config = ConfigDict(extra="ignore")

    number: int
    record_id: str | None = None
    summary: str = Field(default="", max_length=600)
    doc_status: str = Field(default="", max_length=80)
    owner_text: str = Field(default="", max_length=160)
    reviewer_text: str = Field(default="", max_length=200)
    score_text: str = Field(default="", max_length=32)
    note: str = Field(default="", max_length=2000)
    """Progress comments text (maps 1:1 to Bitable ``Comments`` column)."""
    priority_tag: str = Field(default="", max_length=24)
    pinned: bool = True
    dirty: bool = False
    """True when modified locally in Auto-Maintainer and pending Bitable write-back."""


class ScrumDay(BaseModel):
    """One day's Scrum progress log (corresponds to ``# YYYY.MM.DD`` in Feishu Scrum)."""

    model_config = ConfigDict(extra="ignore")

    date: str = Field(min_length=8, max_length=16)
    summary: str = Field(default="", max_length=600)
    entries: list[ScrumEntry] = Field(
        default_factory=list, max_length=MAX_SCRUM_DAY_ENTRIES
    )
    updated_at: datetime = Field(default_factory=utc_now)
    updated_by: str = Field(default="", max_length=80)
    feishu_synced_at: datetime | None = None
    feishu_revision: str | None = None


class ScrumBoardState(BaseModel):
    """Persistent daily Scrum & Release state for one repository."""

    model_config = ConfigDict(extra="ignore")

    repo: str
    release: ReleaseInfo = Field(default_factory=ReleaseInfo)
    tracked_prs: list[ScrumTrackedPr] = Field(
        default_factory=list, max_length=MAX_SCRUM_TRACKED_PRS
    )
    embedded_bitable: EmbeddedBitableRef | None = None
    days: dict[str, ScrumDay] = Field(default_factory=dict)
    auto_sync_feishu: bool = False
    """Default manual write-back; users may toggle auto-sync on the Roadmap page."""
    scrum_source_id: str | None = None
    last_imported_revision: str | None = None
    last_synced_revision: str | None = None
    last_synced_at: datetime | None = None


def _stable_entry_id(date: str, idx: int, text: str) -> str:
    h = hashlib.sha1(f"{date}:{idx}:{text[:80]}".encode()).hexdigest()[:10]
    return f"sc_{h}"


def _extract_owners(
    text: str,
    *,
    open_id_to_login: Mapping[str, str],
    aliases: Sequence[PersonAlias],
    known_logins: set[str] | frozenset[str],
) -> tuple[list[str], str]:
    """Extract mentioned owners from ``text`` and return ``(owners, cleaned_text)``."""
    owners: list[str] = []
    seen: set[str] = set()

    def _add(who: str) -> None:
        w = (who or "").strip()
        if w and w.lower() not in seen:
            seen.add(w.lower())
            owners.append(w)

    def _replace_oid(match: re.Match[str]) -> str:
        oid = match.group(1)
        login = open_id_to_login.get(oid) or open_id_to_login.get(oid.lower())
        if login:
            _add(login)
            return f"@{login}"
        return ""

    cleaned = _OPEN_ID_MENTION_RE.sub(_replace_oid, text or "")
    for m in _AT_HANDLE_RE.finditer(cleaned):
        raw = m.group(1)
        resolved = resolve_person_name(raw, aliases, known_logins)
        if resolved:
            _add(resolved)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    return owners, cleaned


def _extract_pr_nums(text: str, *, repo: str = "") -> list[int]:
    repo_low = (repo or "").lower()
    found: list[int] = []
    seen: set[int] = set()
    for m in _GH_PR_RE.finditer(text or ""):
        if not repo_low or m.group(1).lower() == repo_low:
            n = int(m.group(2))
            if n not in seen:
                seen.add(n)
                found.append(n)
    for m in _HASH_PR_RE.finditer(text or ""):
        n = int(m.group(1))
        if n not in seen:
            seen.add(n)
            found.append(n)
    return found


def _match_mainline(
    heading: str, roadmap: MainlineRoadmap | None
) -> tuple[str | None, str]:
    clean = heading.strip().strip("*").strip()
    if roadmap is None or not clean:
        return None, clean
    low = clean.lower()
    best_id: str | None = None
    best_score = 0
    for ml in roadmap.mainlines:
        ml_low = ml.title.lower()
        if ml_low == low or ml_low in low or low in ml_low:
            return ml.id, ml.title
        # Token overlap score (handles Chinese + English keywords)
        score = 0
        for tok in re.findall(r"[a-z0-9]{3,}|[\u4e00-\u9fff]{2,}", ml_low):
            if tok in low:
                score += len(tok)
        for d in ml.deliverables:
            for tok in re.findall(r"[a-z0-9]{3,}|[\u4e00-\u9fff]{2,}", d.title.lower()):
                if tok in low:
                    score += 1
        if score > best_score and score >= 4:
            best_score = score
            best_id = ml.id
    if best_id:
        ml = roadmap.mainline(best_id)
        return best_id, ml.title if ml else clean
    return None, clean


def parse_feishu_scrum_markdown(
    markdown: str,
    *,
    repo: str = "",
    roadmap: MainlineRoadmap | None = None,
    aliases: Sequence[PersonAlias] = (),
    known_logins: set[str] | frozenset[str] = frozenset(),
    open_id_to_login: Mapping[str, str] = {},
    max_days: int = 14,
) -> tuple[ReleaseInfo, dict[str, ScrumDay], list[int]]:
    """Parse a Feishu Scrum document into ``(ReleaseInfo, days_by_iso, pr_numbers)``.

    Handles ``# Release``, ``# PR``, and ``# YYYY.MM.DD`` / ``# YYYY-MM-DD`` sections.
    """
    release = ReleaseInfo()
    days: dict[str, ScrumDay] = {}
    pr_nums: list[int] = []
    seen_prs: set[int] = set()

    section: Literal["none", "release", "pr", "day"] = "none"
    current_date: str | None = None
    current_ml_id: str | None = None
    current_ml_title: str = ""
    current_subtopic: str = ""
    pending_todo_mode = False
    entry_idx = 0

    for raw_line in (markdown or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("[AM-SYNC]") or "Auto-Maintainer" in line:
            continue

        # Check dated heading first (e.g. `# 2026.12.11`)
        day_iso = parse_date_heading(line)
        if day_iso is not None:
            if len(days) >= max_days and day_iso not in days:
                section = "none"
                current_date = None
                continue
            section = "day"
            current_date = day_iso
            current_ml_id = None
            current_ml_title = ""
            current_subtopic = ""
            pending_todo_mode = False
            entry_idx = 0
            days.setdefault(day_iso, ScrumDay(date=day_iso))
            continue

        # Top-level heading `# Release`, `# PR`, etc.
        top_m = _TOP_HEADING_RE.match(line)
        if top_m:
            title = top_m.group(1).strip().strip("*").strip().lower()
            if "release" in title or "版本" in title:
                section = "release"
            elif title == "pr" or title.startswith("pr ") or "pull request" in title:
                section = "pr"
            else:
                section = "none"
            current_date = None
            continue

        if section == "release":
            owners, cleaned = _extract_owners(
                line,
                open_id_to_login=open_id_to_login,
                aliases=aliases,
                known_logins=known_logins,
            )
            low = cleaned.lower()
            if "release manager" in low:
                val = re.sub(r"(?i)release\s*manager\s*[:：]?\s*", "", cleaned).strip()
                release.release_manager = (
                    owners[0] if owners else val.lstrip("@").strip()
                )[:80]
            elif low.startswith("主题") or low.startswith("theme"):
                val = re.sub(r"(?i)^(?:主题|theme)\s*[:：]?\s*", "", cleaned)
                val = val.strip("*").strip()
                if val and val != "待添加":
                    release.theme = val[:300]
            elif not _LIST_PREFIX_RE.match(line) and (
                "code freeze" in low or "release date" in low
            ):
                for part in re.split(r"[,，;；]", cleaned):
                    dt = normalize_date_iso(part)
                    if not dt:
                        continue
                    if "freeze" in part.lower():
                        release.code_freeze_date = dt
                    else:
                        release.release_date = dt
            elif not line.startswith("#"):
                item = _LIST_PREFIX_RE.sub("", cleaned).strip("* ").strip()
                if item and len(release.milestones) < MAX_RELEASE_MILESTONES:
                    release.milestones.append(item[:160])
            continue

        if section == "pr":
            for n in _extract_pr_nums(line, repo=repo):
                if n not in seen_prs:
                    seen_prs.add(n)
                    pr_nums.append(n)
            continue

        if section == "day" and current_date is not None:
            if line.startswith("#"):
                hdr = line.lstrip("#").strip().strip("*").strip()
                if hdr.lower() in ("scrum", "daily", "progress", "进展"):
                    continue
                ml_id, ml_title = _match_mainline(hdr, roadmap)
                current_ml_id = ml_id
                current_ml_title = ml_title
                current_subtopic = ""
                pending_todo_mode = False
                continue

            lead_spaces = len(raw_line) - len(raw_line.lstrip(" "))
            raw_indent = min(5, lead_spaces // 2)
            body = _LIST_PREFIX_RE.sub("", line).strip()
            if not body:
                continue

            # Pure "TODO" / "TODO:" marker switches subsequent items to todo
            if re.fullmatch(r"(?i)\*{0,2}todo\*{0,2}\s*[:：]?", body):
                pending_todo_mode = True
                continue

            # Bold section header line (e.g. `**SOTA算法复现与研发** @ou_...`)
            bm = _BOLD_ONLY_OR_LEAD_RE.match(body)
            if bm:
                head_txt = bm.group(1).strip()
                rest_txt = bm.group(2).strip()
                rest_owners, rest_clean = _extract_owners(
                    rest_txt,
                    open_id_to_login=open_id_to_login,
                    aliases=aliases,
                    known_logins=known_logins,
                )
                # If remainder is empty or only mentions, treat as mainline/subtopic header
                rest_no_mentions = _AT_HANDLE_RE.sub("", rest_clean).strip(" ：:·,-")
                if head_txt and not rest_no_mentions and len(head_txt) <= 80:
                    ml_id, ml_title = _match_mainline(head_txt, roadmap)
                    if (
                        (raw_indent == 0)
                        and (ml_id is not None or not current_ml_title)
                        or ml_id is not None
                        and raw_indent <= 1
                    ):
                        current_ml_id = ml_id
                        current_ml_title = ml_title
                        current_subtopic = ""
                    else:
                        current_subtopic = head_txt
                    pending_todo_mode = False
                    continue

            owners, cleaned = _extract_owners(
                body,
                open_id_to_login=open_id_to_login,
                aliases=aliases,
                known_logins=known_logins,
            )
            cleaned = cleaned.strip()
            if not cleaned:
                continue

            # Detect checkbox or TODO/blocker markers
            kind: ScrumEntryKind = "todo" if pending_todo_mode else "progress"
            done = False
            cb = _CHECKBOX_RE.match(cleaned)
            if cb:
                kind = "todo"
                done = cb.group(1).lower() == "x"
                cleaned = cleaned[cb.end() :].strip()
            elif re.search(r"(?i)\btodo\b|待办|需要merge|待修改|待确认", cleaned):
                kind = "todo"
                done = bool(re.search(r"(?i)\bdone\b|已完成|已合入", cleaned))
            elif re.search(r"(?i)\bblocker\b|阻塞|卡住|bug|失败", cleaned):
                kind = "blocker"

            if not cleaned:
                continue

            item_prs = _extract_pr_nums(cleaned, repo=repo)
            for n in item_prs:
                if n not in seen_prs:
                    seen_prs.add(n)
                    pr_nums.append(n)

            if len(days[current_date].entries) >= MAX_SCRUM_DAY_ENTRIES:
                continue

            entry_idx += 1
            days[current_date].entries.append(
                ScrumEntry(
                    id=_stable_entry_id(current_date, entry_idx, cleaned),
                    mainline_id=current_ml_id,
                    mainline_title=current_ml_title,
                    subtopic=current_subtopic,
                    indent=max(0, raw_indent - 1) if raw_indent > 0 else 0,
                    text=cleaned[:MAX_ENTRY_TEXT],
                    kind=kind,
                    done=done,
                    owners=owners[:MAX_ENTRY_OWNERS],
                    pr_numbers=item_prs[:MAX_ENTRY_PRS],
                )
            )

    return release, days, pr_nums


def _pick_field_name(
    fields_meta: Sequence[Mapping[str, Any]], candidates: Sequence[str], default: str
) -> str:
    by_low = {
        str(f.get("field_name") or "").strip().lower(): str(
            f.get("field_name") or ""
        ).strip()
        for f in fields_meta
        if f.get("field_name")
    }
    for cand in candidates:
        got = by_low.get(cand.lower())
        if got:
            return got
    for cand in candidates:
        low_c = cand.lower()
        for low_name, orig in by_low.items():
            if low_c in low_name:
                return orig
    return default


def _cell_to_text(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, str):
        return val.strip()
    if isinstance(val, (int, float)):
        return str(val)
    if isinstance(val, dict):
        if "text" in val and val["text"]:
            return str(val["text"]).strip()
        if "link" in val and val["link"]:
            return str(val["link"]).strip()
        if "name" in val and val["name"]:
            return str(val["name"]).strip()
        return ""
    if isinstance(val, list):
        parts = [_cell_to_text(item) for item in val]
        return "\n".join(p for p in parts if p)
    return str(val).strip()


def _extract_pr_num_from_cell(val: Any, repo: str = "") -> int | None:
    repo_low = (repo or "").lower()
    if isinstance(val, dict):
        link = str(val.get("link") or "")
        text = str(val.get("text") or "")
        m = _GH_PR_RE.search(link) or _GH_PR_RE.search(text)
        if m:
            if not repo_low or m.group(1).lower() == repo_low:
                return int(m.group(2))
            return None
        if text.strip().lstrip("#").isdigit():
            return int(text.strip().lstrip("#"))
        return None
    raw = _cell_to_text(val)
    if not raw:
        return None
    m = _GH_PR_RE.search(raw)
    if m:
        if not repo_low or m.group(1).lower() == repo_low:
            return int(m.group(2))
        return None
    m2 = re.search(r"(?:^|\b)#?(\d{1,7})\b", raw)
    return int(m2.group(1)) if m2 else None


def parse_embedded_bitable_for_repo(
    embedded_tables: Sequence[Mapping[str, Any]],
    *,
    repo: str,
) -> tuple[EmbeddedBitableRef | None, list[ScrumTrackedPr]]:
    """Select the embedded ``reference_base`` Bitable matching ``repo`` and parse its PR rows.

    Matches generically by PR URL repository match first, then by repository short name
    in the section heading or Bitable title.
    """
    if not embedded_tables:
        return None, []

    repo_low = (repo or "").lower()
    short_low = repo_low.rsplit("/", 1)[-1]
    best_tbl: Mapping[str, Any] | None = None
    best_score = -1

    for tbl in embedded_tables:
        score = 0
        heading = str(tbl.get("section_heading") or "").strip().lower()
        title = str(tbl.get("title") or "").strip().lower()
        records = tbl.get("records") or []
        url_hits = 0
        other_repo_hits = 0
        for rec in records[:20]:
            fields = rec.get("fields") or {}
            for v in fields.values():
                s = (
                    str(v.get("link") or "") + " " + str(v.get("text") or "")
                    if isinstance(v, dict)
                    else str(v or "")
                )
                for m in _GH_PR_RE.finditer(s):
                    if m.group(1).lower() == repo_low:
                        url_hits += 1
                    else:
                        other_repo_hits += 1
        if url_hits > 0:
            score += 100 + url_hits
        if other_repo_hits > 0 and url_hits == 0:
            score -= 50
        if short_low and (
            heading == short_low
            or short_low in heading.split()
            or title.startswith(short_low)
        ):
            score += 30
        elif short_low and short_low in title:
            score += 15
        if score > best_score and score > 0:
            best_score = score
            best_tbl = tbl

    if best_tbl is None:
        return None, []

    fields_meta = best_tbl.get("fields") or []
    pr_field = _pick_field_name(
        fields_meta, ("PR Index", "PR", "Pull Request", "PR Link", "链接"), "PR Index"
    )
    summary_field = _pick_field_name(
        fields_meta, ("PR Summary", "Summary", "Title", "标题", "摘要"), "PR Summary"
    )
    status_field = _pick_field_name(fields_meta, ("Status", "状态", "阶段"), "Status")
    owner_field = _pick_field_name(
        fields_meta, ("PR负责人", "Owner", "负责人", "作者"), "PR负责人"
    )
    reviewer_field = _pick_field_name(
        fields_meta, ("Reviewer", "审阅人", "评审人"), "Reviewer"
    )
    comments_field = _pick_field_name(
        fields_meta,
        ("Comments", "进度", "进展", "备注", "Comment", "Notes"),
        "Comments",
    )
    score_field = _pick_field_name(
        fields_meta, ("score", "优先级", "评分", "Priority"), "score"
    )

    status_options: list[str] = []
    for f in fields_meta:
        if str(f.get("field_name") or "").strip() == status_field:
            status_options = [
                str(o.get("name") or "").strip()
                for o in ((f.get("property") or {}).get("options") or [])
                if o.get("name")
            ]
            break

    ref = EmbeddedBitableRef(
        app_token=str(best_tbl.get("app_token") or ""),
        table_id=str(best_tbl.get("table_id") or ""),
        view_id=str(best_tbl.get("view_id") or "") or None,
        title=str(best_tbl.get("title") or ""),
        section_heading=str(best_tbl.get("section_heading") or ""),
        pr_field=pr_field,
        summary_field=summary_field,
        status_field=status_field,
        status_options=status_options,
        owner_field=owner_field,
        reviewer_field=reviewer_field,
        comments_field=comments_field,
        score_field=score_field,
    )

    rows: list[ScrumTrackedPr] = []
    seen: set[int] = set()
    for rec in best_tbl.get("records") or []:
        if len(rows) >= MAX_SCRUM_TRACKED_PRS:
            break
        fields = rec.get("fields") or {}
        rec_id = str(rec.get("record_id") or rec.get("id") or "").strip() or None
        num = _extract_pr_num_from_cell(fields.get(pr_field), repo=repo)
        if num is None or num in seen:
            continue
        seen.add(num)
        rows.append(
            ScrumTrackedPr(
                number=num,
                record_id=rec_id,
                summary=_cell_to_text(fields.get(summary_field))[:600],
                doc_status=_cell_to_text(fields.get(status_field))[:80],
                owner_text=_cell_to_text(fields.get(owner_field))[:160],
                reviewer_text=_cell_to_text(fields.get(reviewer_field))[:200],
                score_text=_cell_to_text(fields.get(score_field))[:32],
                note=_cell_to_text(fields.get(comments_field))[:2000],
                pinned=True,
                dirty=False,
            )
        )
    return ref, rows


def _format_owner_mentions(
    owners: Sequence[str], login_to_open_id: Mapping[str, str]
) -> list[dict[str, Any]]:
    """Build Feishu text_run / mention_user elements for a list of owners."""
    elements: list[dict[str, Any]] = []
    for who in owners:
        w = (who or "").strip().lstrip("@")
        if not w:
            continue
        oid = login_to_open_id.get(w.lower()) or login_to_open_id.get(w)
        elements.append({"text_run": {"content": " "}})
        if oid and oid.lower().startswith("ou_"):
            elements.append({"mention_user": {"user_id": oid}})
        else:
            elements.append({"text_run": {"content": f"@{w}"}})
    return elements


def render_feishu_scrum_release_lines(
    release: ReleaseInfo,
    *,
    login_to_open_id: Mapping[str, str] = {},
    language: str = "zh",
) -> list[dict[str, Any]]:
    """Render structured block specs for the Feishu Scrum ``# Release`` section."""
    zh = language.lower().startswith("zh")
    blocks: list[dict[str, Any]] = []
    if release.release_manager:
        elems: list[dict[str, Any]] = [{"text_run": {"content": "Release manager："}}]
        elems.extend(
            _format_owner_mentions([release.release_manager], login_to_open_id)
        )
        blocks.append({"kind": "text", "elements": elems})
    if release.version or release.theme:
        label = "主题：" if zh else "Theme: "
        body = (
            f"{release.version} · {release.theme}".strip(" ·")
            if release.version and release.theme
            else (release.theme or release.version)
        )
        blocks.append(
            {
                "kind": "text",
                "elements": [
                    {"text_run": {"content": label}},
                    {
                        "text_run": {
                            "content": body,
                            "text_element_style": {"bold": True},
                        }
                    },
                ],
            }
        )
    date_parts: list[str] = []
    if release.code_freeze_date:
        date_parts.append(f"Code freeze: {release.code_freeze_date}")
    if release.release_date:
        date_parts.append(f"Release: {release.release_date}")
    if date_parts:
        blocks.append(
            {
                "kind": "text",
                "elements": [{"text_run": {"content": " · ".join(date_parts)}}],
            }
        )
    if release.milestones:
        blocks.append(
            {
                "kind": "heading5",
                "elements": [
                    {
                        "text_run": {
                            "content": "时间（milestone）：" if zh else "Milestones:"
                        }
                    }
                ],
            }
        )
        for ms in release.milestones:
            blocks.append(
                {"kind": "bullet", "elements": [{"text_run": {"content": ms}}]}
            )
    return blocks


def render_feishu_scrum_pr_lines(
    repo: str,
    pr_rows: Sequence[Mapping[str, Any]],
    *,
    login_to_open_id: Mapping[str, str] = {},
) -> list[dict[str, Any]]:
    """Render structured block specs for the Feishu Scrum ``# PR`` section."""
    short_repo = repo.split("/", 1)[-1] if "/" in repo else repo
    blocks: list[dict[str, Any]] = [
        {
            "kind": "heading4",
            "elements": [
                {
                    "text_run": {
                        "content": short_repo,
                        "text_element_style": {"bold": True},
                    }
                }
            ],
        }
    ]
    if not pr_rows:
        blocks.append(
            {
                "kind": "text",
                "elements": [{"text_run": {"content": "（暂无重点跟踪 PR）"}}],
            }
        )
        return blocks

    for row in pr_rows[:40]:
        num = row.get("number")
        title = str(row.get("title") or "").strip()[:100]
        url = str(row.get("url") or "").strip()
        status = str(row.get("status_label") or "").strip()
        note = str(row.get("note") or "").strip()
        ml_title = str(row.get("mainline_title") or "").strip()
        owners = [str(o) for o in (row.get("owners") or []) if o]

        elems: list[dict[str, Any]] = []
        if url:
            elems.append(
                {
                    "text_run": {
                        "content": f"#{num}",
                        "text_element_style": {"link": {"url": url}, "bold": True},
                    }
                }
            )
        else:
            elems.append(
                {
                    "text_run": {
                        "content": f"#{num}",
                        "text_element_style": {"bold": True},
                    }
                }
            )
        parts: list[str] = []
        if ml_title:
            parts.append(f"[{ml_title}]")
        if title:
            parts.append(title)
        if status:
            parts.append(f"({status})")
        if note:
            parts.append(f"— {note}")
        if parts:
            elems.append({"text_run": {"content": " " + " ".join(parts)}})
        if owners:
            elems.extend(_format_owner_mentions(owners[:3], login_to_open_id))
        blocks.append({"kind": "bullet", "elements": elems})
    return blocks


def render_feishu_scrum_day_lines(
    day: ScrumDay,
    *,
    roadmap: MainlineRoadmap | None = None,
    login_to_open_id: Mapping[str, str] = {},
    pr_urls: Mapping[int, str] = {},
    language: str = "zh",
) -> list[dict[str, Any]]:
    """Render structured Feishu Docx block specs for one ``# YYYY.MM.DD`` Scrum day."""
    zh = language.lower().startswith("zh")
    blocks: list[dict[str, Any]] = [
        {
            "kind": "heading5",
            "elements": [
                {
                    "text_run": {
                        "content": "Scrum",
                        "text_element_style": {"bold": True},
                    }
                }
            ],
        }
    ]
    if day.summary.strip():
        blocks.append(
            {
                "kind": "text",
                "elements": [{"text_run": {"content": day.summary.strip()}}],
            }
        )

    # Group entries by mainline (preserving roadmap order first, then custom titles)
    groups: list[tuple[str, list[ScrumEntry]]] = []
    by_key: dict[str, list[ScrumEntry]] = {}
    title_by_key: dict[str, str] = {}
    ml_order = (
        {ml.id: idx for idx, ml in enumerate(roadmap.mainlines)}
        if roadmap is not None
        else {}
    )

    for entry in day.entries:
        if entry.mainline_id:
            ml = roadmap.mainline(entry.mainline_id) if roadmap else None
            key = f"ml:{entry.mainline_id}"
            title_by_key[key] = (
                ml.title if ml else (entry.mainline_title or entry.mainline_id)
            )
        elif entry.mainline_title.strip():
            key = f"custom:{entry.mainline_title.strip().lower()}"
            title_by_key[key] = entry.mainline_title.strip()
        else:
            key = "general"
            title_by_key[key] = "其他进展" if zh else "General updates"
        by_key.setdefault(key, []).append(entry)

    def _sort_key(k: str) -> tuple[int, str]:
        if k.startswith("ml:"):
            mid = k[3:]
            return (0, f"{ml_order.get(mid, 999):04d}:{title_by_key[k]}")
        if k == "general":
            return (2, "")
        return (1, title_by_key[k])

    for key in sorted(by_key.keys(), key=_sort_key):
        groups.append((title_by_key[key], by_key[key]))

    if not groups:
        blocks.append(
            {
                "kind": "text",
                "elements": [
                    {
                        "text_run": {
                            "content": "（当日暂无进展记录）"
                            if zh
                            else "(No updates recorded yet)"
                        }
                    }
                ],
            }
        )
        return blocks

    for grp_title, items in groups:
        blocks.append(
            {
                "kind": "ordered",
                "elements": [
                    {
                        "text_run": {
                            "content": grp_title,
                            "text_element_style": {"bold": True},
                        }
                    }
                ],
            }
        )
        last_subtopic = ""
        for entry in items:
            sub = (entry.subtopic or "").strip()
            if sub and sub != last_subtopic:
                blocks.append(
                    {
                        "kind": "bullet",
                        "elements": [
                            {
                                "text_run": {
                                    "content": sub,
                                    "text_element_style": {"bold": True},
                                }
                            }
                        ],
                    }
                )
                last_subtopic = sub
            prefix = ""
            if entry.kind == "blocker":
                prefix = "🔴 [阻塞] " if zh else "🔴 [Blocker] "
            elif entry.kind == "milestone":
                prefix = "🏁 [里程碑] " if zh else "🏁 [Milestone] "

            elems: list[dict[str, Any]] = [
                {"text_run": {"content": f"{prefix}{entry.text.strip()}"}}
            ]
            for num in entry.pr_numbers[:5]:
                url = pr_urls.get(num, "")
                elems.append({"text_run": {"content": " "}})
                if url:
                    elems.append(
                        {
                            "text_run": {
                                "content": f"#{num}",
                                "text_element_style": {"link": {"url": url}},
                            }
                        }
                    )
                else:
                    elems.append({"text_run": {"content": f"#{num}"}})
            if entry.owners:
                elems.extend(_format_owner_mentions(entry.owners[:4], login_to_open_id))
            if entry.kind == "todo":
                blocks.append(
                    {"kind": "todo", "done": bool(entry.done), "elements": elems}
                )
            else:
                blocks.append({"kind": "bullet", "elements": elems})
    return blocks
