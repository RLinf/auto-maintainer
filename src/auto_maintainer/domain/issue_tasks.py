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

"""Task-assignment / tracking issue parsing, PR reconciliation, inbox triage,
stale-claim detection, and deterministic Markdown body updates.

Pure domain logic: no I/O, no forge calls, no repository-specific hardcoding.
"""

from __future__ import annotations

import difflib
import re
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from .clock import utc_now
from .markers import parse_markers
from .snapshot import IssueComment, IssueSnapshot, LinkedPr

TaskStatus = Literal["done", "pr_merged", "pr_open", "in_progress", "stale", "open"]
DriftKind = Literal["mark_done", "link_pr", "mark_claimed"]
CommentIntent = Literal["claim", "proposal", "pr_update", "question", "progress"]

DEFAULT_STALE_DAYS = 14

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_CHECKLIST_RE = re.compile(r"^(\s*)([-*])\s+\[([ xX])\]\s+(.+?)\s*$")
_NUMBERED_LIST_RE = re.compile(r"^\s*\d+\.\s+")
_META_SECTION_RE = re.compile(
    r"\b(?:how\s+to\s+contribute|minimal\s+pr\s+checklist|pr\s+checklist|"
    r"submission\s+checklist|guidelines?|want\s+to\s+propose)\b",
    re.I,
)
_TAG_PREFIX_RE = re.compile(r"^(?:`?\[([^\]`]{1,24})\]`?\s*)+")
_SINGLE_TAG_RE = re.compile(r"`?\[([^\]`]{1,24})\]`?")
_BOLD_RE = re.compile(r"\*\*([^*]+)\*\*")
_CJK_BADGE_RE = re.compile(r"【([^】]+)】")
_MENTION_RE = re.compile(r"(?<![A-Za-z0-9_-])@([A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))")
_PR_URL_RE = re.compile(
    r"https?://[^/\s)]+/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/(?:pull|merge_requests)/(\d+)",
    re.I,
)
_FULL_REF_RE = re.compile(
    r"(?<![A-Za-z0-9_./-])([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d+)\b"
)
_SHORT_REPO_REF_RE = re.compile(
    r"\b([A-Za-z0-9_.-]+-[A-Za-z0-9_.-]+)\s*(?:PR\s*)?#(\d+)\b", re.I
)
_MD_LINK_PR_RE = re.compile(
    r"\[[^\]]*#(\d+)[^\]]*\]\(https?://[^/\s)]+/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/(?:pull|merge_requests)/\1\)",
    re.I,
)
_LOCAL_REF_RE = re.compile(r"(?<![A-Za-z0-9_/#-])#(\d+)\b")

_CLAIM_RE = re.compile(
    r"\b(?:claim(?:ing)?|i['’]?d\s+like\s+to\s+(?:take|start\s+with|work\s+on|claim)|"
    r"like\s+to\s+take|take\s+the|working\s+on|mark\s+.+?\s+as\s+in\s+progress|"
    r"reserve\s+it|sign\s+me\s+up)\b|认领|我来做|接手",
    re.I,
)
_PROPOSAL_RE = re.compile(
    r"\b(?:propose|would\s+you\s+be\s+open\s+to|useful\s+addition|"
    r"add\s+(?:a|an|this)\s+.+?\s+entry|new\s+(?:task|algorithm|item|entry)|"
    r"follow-up\s+to)\b|提议|建议新增|新任务",
    re.I,
)
_PR_UPDATE_RE = re.compile(
    r"\b(?:opened|submitted|put\s+up|is\s+open\s+for\s+review|marked\s+.+?\s+ready|"
    r"draft\s+pr|pull/\d+|pr\s*#\d+)\b",
    re.I,
)
_QUESTION_RE = re.compile(
    r"\?|\b(?:would\s+you|should\s+i|is\s+there\s+(?:a|any)|preferred|recommended\s+way|"
    r"overlapping\s+work|useful\s+scope|fit\s+the\s+intended)\b|请问|是否|建议",
    re.I,
)
_PROGRESS_RE = re.compile(
    r"\b(?:quick\s+update|progress|completed|verified|replayed|passed|locally|"
    r"in\s+progress|investigating)\b|进展|已完成|验证",
    re.I,
)

_STOP_WORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "from",
        "via",
        "into",
        "that",
        "this",
        "your",
        "add",
        "new",
        "use",
        "using",
        "based",
        "model",
        "models",
        "policy",
        "policies",
        "world",
        "robot",
        "robots",
        "task",
        "tasks",
        "suite",
        "benchmark",
        "benchmarks",
        "integration",
        "adapter",
        "backend",
        "recipe",
        "training",
        "eval",
        "evaluation",
        "env",
        "envs",
        "environment",
        "environments",
        "algorithm",
        "algorithms",
        "easy",
        "medium",
        "hard",
        "hardware",
        "open",
        "source",
        "real",
        "gpu",
        "cpu",
        "rl",
        "vla",
        "llm",
        "ppo",
        "sac",
        "grpo",
        "feat",
        "docs",
        "fix",
        "chore",
    }
)


class TaskClaim(BaseModel):
    assignee: str
    prs: list[str] = Field(default_factory=list)
    scope: str = ""
    done: bool = False
    source: Literal["body", "comment", "pr"] = "body"
    comment_id: int | None = None
    claimed_at: datetime | None = None


class TaskDrift(BaseModel):
    kind: DriftKind
    summary: str
    assignee: str = ""
    prs: list[str] = Field(default_factory=list)
    scope: str = ""
    done: bool = False


class TaskItem(BaseModel):
    id: str
    line_index: int
    section: str = ""
    subsection: str = ""
    title: str
    aliases: list[str] = Field(default_factory=list)
    description: str = ""
    tags: list[str] = Field(default_factory=list)
    checked: bool = False
    raw_line: str = ""
    status_badge: str = ""
    body_claims: list[TaskClaim] = Field(default_factory=list)
    inferred_claims: list[TaskClaim] = Field(default_factory=list)
    linked_prs: list[LinkedPr] = Field(default_factory=list)
    status: TaskStatus = "open"
    assignees: list[str] = Field(default_factory=list)
    claimed_at: datetime | None = None
    last_activity_at: datetime | None = None
    days_inactive: int | None = None
    is_stale: bool = False
    drift: TaskDrift | None = None


class ClaimConflict(BaseModel):
    task_id: str
    task_title: str
    claimed_by: list[str] = Field(default_factory=list)


class ResolvedComment(BaseModel):
    """Persisted manual resolution of a tracking-issue comment (no forge write)."""

    comment_id: int
    by: str
    at: datetime


class CommentTriage(BaseModel):
    """Cached quick-model classification of whether a tracking-issue comment needs a reply."""

    comment_id: int
    updated_at: str = ""
    """Canonical version stamp (``comment_version_stamp``) of the comment when triaged."""
    needs_reply: bool = True
    reason: str = ""
    """Short label explaining the classification."""
    triaged_at: datetime
    triaged_by: str = ""


def resolved_comments_key(repo: str, number: int) -> str:
    """Store state key for manually resolved comments on a tracking issue."""
    return f"issue_comment_resolved:{repo}#{number}"


def comment_triage_key(repo: str, number: int) -> str:
    """Store state key for cached reply-necessity triage on a tracking issue."""
    return f"issue_comment_triage:{repo}#{number}"


def comment_version_stamp(comment: IssueComment) -> str:
    """Canonical version stamp used to cache triage per comment ID + ``updated_at``."""
    dt = comment.updated_at or comment.created_at
    return dt.isoformat() if dt is not None else ""


def load_resolved_comments(data: Any) -> dict[int, ResolvedComment]:
    """Load persisted resolved comments from a ``service_state`` JSON value."""
    out: dict[int, ResolvedComment] = {}
    if not isinstance(data, dict):
        return out
    for raw_id, value in data.items():
        try:
            cid = int(raw_id)
            out[cid] = ResolvedComment.model_validate(value)
        except (ValueError, TypeError):
            continue
    return out


def load_comment_triages(data: Any) -> dict[int, CommentTriage]:
    """Load persisted comment triage records from a ``service_state`` JSON value."""
    out: dict[int, CommentTriage] = {}
    if not isinstance(data, dict):
        return out
    for raw_id, value in data.items():
        try:
            cid = int(raw_id)
            out[cid] = CommentTriage.model_validate(value)
        except (ValueError, TypeError):
            continue
    return out


class AnalyzedComment(BaseModel):
    id: int
    author: str
    body: str
    created_at: datetime | None = None
    updated_at: datetime | None = None
    is_maintainer: bool = False
    handled: bool = False
    handled_by: str | None = None
    handled_at: datetime | None = None
    resolved: bool = False
    resolved_by: str | None = None
    resolved_at: datetime | None = None
    triage_needs_reply: bool | None = None
    triage_reason: str = ""
    triaged_at: datetime | None = None
    intents: list[CommentIntent] = Field(default_factory=list)
    matched_task_ids: list[str] = Field(default_factory=list)
    matched_task_titles: list[str] = Field(default_factory=list)
    mentioned_prs: list[LinkedPr] = Field(default_factory=list)
    conflicts: list[ClaimConflict] = Field(default_factory=list)
    proposed_title: str = ""
    suggested_scope: str = ""


class ContributorSummary(BaseModel):
    login: str
    done: int = 0
    pr_merged: int = 0
    pr_open: int = 0
    in_progress: int = 0
    stale: int = 0
    total: int = 0
    task_ids: list[str] = Field(default_factory=list)
    task_titles: list[str] = Field(default_factory=list)
    prs: list[LinkedPr] = Field(default_factory=list)


class TrackingSummary(BaseModel):
    total: int = 0
    done: int = 0
    pr_merged: int = 0
    pr_open: int = 0
    in_progress: int = 0
    stale: int = 0
    open: int = 0
    drift_count: int = 0
    pending_comments: int = 0
    low_priority_comments: int = 0
    resolved_comments: int = 0
    stale_count: int = 0
    merged_to_close_count: int = 0


class TrackingSection(BaseModel):
    section: str
    subsections: list[str] = Field(default_factory=list)


class TrackingBoard(BaseModel):
    repo: str
    number: int
    sections: list[TrackingSection] = Field(default_factory=list)
    tasks: list[TaskItem] = Field(default_factory=list)
    comments: list[AnalyzedComment] = Field(default_factory=list)
    contributors: list[ContributorSummary] = Field(default_factory=list)
    linked_prs: list[LinkedPr] = Field(default_factory=list)
    summary: TrackingSummary = Field(default_factory=TrackingSummary)
    uses_cjk_badges: bool = False
    stale_days: int = DEFAULT_STALE_DAYS


class TaskUpdateOp(BaseModel):
    op: Literal["set_status", "release", "add_task"]
    line_index: int | None = None
    checked: bool | None = None
    assignee: str = ""
    prs: list[str] = Field(default_factory=list)
    scope: str = ""
    done: bool = False
    append_claim: bool = False
    # For add_task:
    section: str = ""
    subsection: str = ""
    title: str = ""
    description: str = ""
    tags: list[str] = Field(default_factory=list)


class BodyUpdatePreview(BaseModel):
    title: str
    base_body: str
    new_body: str
    diff: str
    changed_lines: int = 0


def _norm_text(text: str) -> str:
    """Normalize task/PR text for fuzzy cross-reference matching (e.g.
    ``$\\tau^2$-bench`` -> ``tau2 bench``, ``Dr. GRPO`` -> ``dr grpo``)."""
    s = text.lower()
    s = s.replace("\\tau", "tau").replace("τ", "tau")
    s = s.replace("^2", "2").replace("²", "2").replace("³", "3")
    s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", s)
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _compact(text: str) -> str:
    return _norm_text(text).replace(" ", "")


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", _norm_text(text)).strip("-")[:48] or "task"


def _strip_quotes(body: str) -> str:
    """Remove Markdown blockquotes so comment analysis inspects only the author's
    own words, not quoted history."""
    out = [line for line in body.splitlines() if not line.lstrip().startswith(">")]
    return "\n".join(out).strip()


def _format_pr_ref(repo: str, number: int, issue_repo: str) -> str:
    if repo.lower() == issue_repo.lower():
        return f"#{number}"
    return f"{repo}#{number}"


def extract_pr_refs(
    text: str,
    issue_repo: str,
    *,
    issue_number: int | None = None,
    known_repos: set[str] | None = None,
) -> list[tuple[str, int]]:
    """Extract unique ``(repo, number)`` PR references from Markdown text."""
    found: list[tuple[str, int]] = []
    seen: set[tuple[str, int]] = set()
    owner = issue_repo.partition("/")[0]
    repo_by_short: dict[str, str] = {}
    for r in known_repos or ():
        _, _, name = r.partition("/")
        if name:
            repo_by_short[name.lower()] = r

    def add(repo: str, num: int) -> None:
        if (
            issue_number is not None
            and repo.lower() == issue_repo.lower()
            and num == issue_number
        ):
            return
        key = (repo.lower(), num)
        if key not in seen:
            seen.add(key)
            found.append((repo, num))

    explicit_nums: set[int] = set()
    for m in _PR_URL_RE.finditer(text):
        explicit_nums.add(int(m.group(2)))
        add(m.group(1), int(m.group(2)))
    for m in _FULL_REF_RE.finditer(text):
        explicit_nums.add(int(m.group(2)))
        add(m.group(1), int(m.group(2)))
    for m in _SHORT_REPO_REF_RE.finditer(text):
        short = m.group(1)
        num = int(m.group(2))
        resolved = repo_by_short.get(short.lower())
        if resolved is None and owner:
            resolved = f"{owner}/{short}"
        if resolved:
            explicit_nums.add(num)
            add(resolved, num)
    scrubbed = _MD_LINK_PR_RE.sub(" ", text)
    for m in _LOCAL_REF_RE.finditer(scrubbed):
        num = int(m.group(1))
        if num in explicit_nums:
            continue
        start = m.start()
        prefix = scrubbed[max(0, start - 40) : start]
        if re.search(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", prefix) or re.search(
            r"[A-Za-z0-9_.-]+-[A-Za-z0-9_.-]+\s*(?:PR\s*)?$", prefix, re.I
        ):
            continue
        if re.search(r"\b(?:issue|issues/|follow-up\s+to)\s*$", prefix, re.I):
            continue
        add(issue_repo, num)
    return found


def _parse_badge_claims(
    badges: list[str], issue_repo: str, known_repos: set[str]
) -> list[TaskClaim]:
    claims: list[TaskClaim] = []
    for raw in badges:
        mentions = _MENTION_RE.findall(raw)
        prs = [
            _format_pr_ref(r, n, issue_repo)
            for r, n in extract_pr_refs(raw, issue_repo, known_repos=known_repos)
        ]
        done = bool(
            re.search(r"🎉|\bdone\b|\bmerged\b|\bcompleted\b|已完成", raw, re.I)
        )
        # Extract optional partial scope before "contributing" / "done"
        scope = ""
        m_scope = re.match(
            r"^\s*(?:🚀|🎉|✅)?\s*(.+?)\s+(?:contributing|in\s+progress|done)\b",
            raw,
            re.I,
        )
        if m_scope:
            cand = m_scope.group(1).strip(" -—:,")
            if cand and cand.lower() not in ("in", "is"):
                scope = cand
        if mentions:
            for user in dict.fromkeys(mentions):
                claims.append(
                    TaskClaim(
                        assignee=user,
                        prs=prs,
                        scope=scope,
                        done=done,
                        source="body",
                    )
                )
        elif prs or done:
            claims.append(
                TaskClaim(
                    assignee="",
                    prs=prs,
                    scope=scope,
                    done=done,
                    source="body",
                )
            )
    return claims


def _parse_tasks(
    issue: IssueSnapshot, known_repos: set[str]
) -> tuple[list[TaskItem], list[TrackingSection], bool]:
    lines = (issue.body or "").splitlines()
    section = ""
    subsection = ""
    in_meta_section = False
    after_numbered = False
    tasks: list[TaskItem] = []
    section_map: dict[str, list[str]] = {}
    uses_cjk_badges = "【" in (issue.body or "")

    for idx, line in enumerate(lines):
        hm = _HEADING_RE.match(line)
        if hm:
            level = len(hm.group(1))
            text = hm.group(2).strip()
            after_numbered = False
            if _META_SECTION_RE.search(text):
                in_meta_section = True
                continue
            in_meta_section = False
            if level <= 3:
                section = text
                subsection = ""
                section_map.setdefault(section, [])
            else:
                subsection = text
                if section:
                    subs = section_map.setdefault(section, [])
                    if subsection not in subs:
                        subs.append(subsection)
            continue

        if _NUMBERED_LIST_RE.match(line):
            after_numbered = True
            continue
        if not line.strip():
            after_numbered = False
            continue

        cm = _CHECKLIST_RE.match(line)
        if not cm:
            continue
        indent, _, mark, rest = cm.groups()
        if in_meta_section:
            continue
        if after_numbered and len(indent) >= 2:
            continue

        checked = mark.lower() == "x"
        badges = _CJK_BADGE_RE.findall(rest)
        clean = _CJK_BADGE_RE.sub("", rest).strip()

        tags: list[str] = []
        tag_m = _TAG_PREFIX_RE.match(clean)
        if tag_m:
            tags = [
                t.strip() for t in _SINGLE_TAG_RE.findall(tag_m.group(0)) if t.strip()
            ]
            clean = clean[tag_m.end() :].strip()

        bolds = [b.strip() for b in _BOLD_RE.findall(clean) if b.strip()]
        if bolds:
            # Lines like "**SWE-Gym** (...) & **$\tau$-bench / $\tau^2$-bench** (...) — desc"
            sep_split = re.split(r"\s+[—–]\s+", clean, maxsplit=1)
            head_part = sep_split[0]
            desc = sep_split[1].strip() if len(sep_split) > 1 else ""
            head_bolds = [b.strip() for b in _BOLD_RE.findall(head_part) if b.strip()]
            title = " & ".join(head_bolds) if len(head_bolds) > 1 else bolds[0]
            if not desc:
                after_first = clean.split(f"**{bolds[0]}**", 1)[-1].lstrip(" —–-:")
                desc = after_first.strip()
        else:
            sep_split = re.split(r"\s+[—–-]\s+", clean, maxsplit=1)
            title = sep_split[0].strip()
            desc = sep_split[1].strip() if len(sep_split) > 1 else ""

        aliases = list(dict.fromkeys([title, *bolds]))
        body_claims = _parse_badge_claims(badges, issue.repo, known_repos)
        status_badge = "".join(f"【{b}】" for b in badges)

        tasks.append(
            TaskItem(
                id=f"L{idx}:{_slug(title)}",
                line_index=idx,
                section=section,
                subsection=subsection,
                title=title,
                aliases=aliases,
                description=desc,
                tags=tags,
                checked=checked,
                raw_line=line,
                status_badge=status_badge,
                body_claims=body_claims,
            )
        )
        if section:
            section_map.setdefault(section, [])
            if subsection and subsection not in section_map[section]:
                section_map[section].append(subsection)

    sections = [
        TrackingSection(section=sec, subsections=subs)
        for sec, subs in section_map.items()
    ]
    return tasks, sections, uses_cjk_badges


def _task_match_keys(task: TaskItem) -> list[str]:
    """Candidate normalized phrases for matching comments & PR titles to ``task``."""
    keys: list[str] = []
    for raw in [task.title, *task.aliases]:
        # Split on "/", "&", "(...)", "," to capture sub-items like "FastTD3", "Go2", "τ²-bench"
        norm_full = _norm_text(raw)
        if len(norm_full) >= 3:
            keys.append(norm_full)
        for part in re.split(r"[/&,()]|\band\b|\bor\b", raw):
            n = _norm_text(part)
            if len(n) >= 3 and n not in _STOP_WORDS:
                keys.append(n)
    # Also include repo names from upstream links in the description, e.g. "(NVlabs/humanoidmimicgen)"
    for m in re.finditer(r"\[([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)\]", task.description):
        repo_part = m.group(1).partition("/")[2]
        n = _norm_text(repo_part)
        if len(n) >= 4 and n not in _STOP_WORDS:
            keys.append(n)
    return list(dict.fromkeys(keys))


def _match_score(text_norm: str, text_tokens: set[str], task: TaskItem) -> float:
    best = 0.0
    for key in _task_match_keys(task):
        if len(key) < 3:
            continue
        # Whole-phrase word-boundary match
        if re.search(rf"(?<![a-z0-9]){re.escape(key)}(?![a-z0-9])", text_norm):
            score = 10.0 + min(len(key), 30) * 0.2
            if key == _norm_text(task.title):
                score += 5.0
            best = max(best, score)
            continue
        # Joined-word match only against whole tokens (so "dr grpo" matches "drgrpo",
        # but "mimicgen" never falsely matches inside "humanoidmimicgen")
        key_c = key.replace(" ", "")
        if len(key_c) >= 5 and key_c in text_tokens:
            best = max(best, 8.5 + min(len(key_c), 25) * 0.15)
    return best


def _match_tasks_in_text(text: str, tasks: list[TaskItem]) -> list[TaskItem]:
    norm = _norm_text(text)
    if not norm:
        return []
    tokens = set(norm.split())
    scored = [
        (score, task)
        for task in tasks
        if (score := _match_score(norm, tokens, task)) > 0.0
    ]
    scored.sort(key=lambda pair: -pair[0])
    return [task for _, task in scored]


def _extract_proposed_title(text: str, skip_names: set[str] | None = None) -> str:
    skip = {s.lower() for s in (skip_names or set()) if s}
    for m in _BOLD_RE.finditer(text):
        cand = m.group(1).strip()
        if 2 <= len(cand) <= 80 and cand.lower() not in skip:
            return cand
    m_q = re.search(r"[‘'\"`]([^’'\"`]{3,60})[’'\"`]", text)
    if m_q:
        cand = m_q.group(1).strip()
        if cand.lower() not in skip:
            return cand
    return ""


def _extract_claim_scope(text: str, task: TaskItem) -> str:
    """Detect partial-claim scope like 'Unitree Go2 EDU' or 'τ²-bench Retail'."""
    norm_title = _norm_text(task.title)
    m = re.search(
        r"\b(?:claim|take)\s+(?:the\s+)?(?:\*\*|`)?([^*\n`.,;]{3,50})(?:\*\*|`)?\s+(?:portion|part|subset|of)\b",
        text,
        re.I,
    )
    if m:
        cand = m.group(1).strip()
        if _norm_text(cand) != norm_title:
            return cand
    return ""


def _is_maintainer_comment(comment: IssueComment, maintainers_low: set[str]) -> bool:
    """Whether ``comment`` was written by a repository maintainer/reviewer or posted
    through auto-maintainer (identified by its marker)."""
    return comment.author.lower() in maintainers_low or bool(
        parse_markers(comment.body)
    )


def _is_comment_handled(
    comment: IssueComment,
    comment_tasks: set[str],
    all_comments: list[IssueComment],
    comment_index: int,
    maintainers_low: set[str],
    tasks: list[TaskItem],
) -> tuple[bool, str | None, datetime | None]:
    author_low = comment.author.lower()
    if _is_maintainer_comment(comment, maintainers_low):
        return True, comment.author, comment.created_at

    own_text = _strip_quotes(comment.body)
    own_lines = [
        line.strip() for line in own_text.splitlines() if len(line.strip()) >= 28
    ]
    # Earlier comments by the same author, to tell if a maintainer reply quoted an earlier one instead
    earlier_by_author = [
        (i, _strip_quotes(c.body))
        for i, c in enumerate(all_comments[:comment_index])
        if c.author.lower() == author_low
    ]

    for later in all_comments[comment_index + 1 :]:
        if not _is_maintainer_comment(later, maintainers_low):
            continue
        later_body = later.body or ""
        later_quoted = "\n".join(
            line.lstrip("> ").strip()
            for line in later_body.splitlines()
            if line.lstrip().startswith(">")
        )
        later_own = _strip_quotes(later_body)

        # 1. Direct quote of this comment
        if own_lines and any(
            snippet[:45].lower() in later_quoted.lower() for snippet in own_lines[:5]
        ):
            return True, later.author, later.created_at

        # 2. Maintainer mentions @author
        mentions_low = {m.lower() for m in _MENTION_RE.findall(later_own)}
        if author_low in mentions_low:
            # Check if this reply exclusively quoted a *different* comment by the same author
            quoted_other = False
            if later_quoted:
                for _, prev_body in earlier_by_author:
                    prev_lines = [
                        ln.strip()
                        for ln in prev_body.splitlines()
                        if len(ln.strip()) >= 28
                    ]
                    if any(
                        sn[:45].lower() in later_quoted.lower() for sn in prev_lines[:5]
                    ):
                        quoted_other = True
                        break
            if quoted_other:
                # Only counts as handling THIS comment too if the reply mentions one of THIS comment's tasks
                later_task_ids = {t.id for t in _match_tasks_in_text(later_own, tasks)}
                if not (comment_tasks and comment_tasks & later_task_ids):
                    continue
            return True, later.author, later.created_at

    return False, None, None


def _pr_key(repo: str, number: int) -> tuple[str, int]:
    return (repo.lower(), number)


def parse_tracking_issue(
    issue: IssueSnapshot,
    *,
    maintainers: set[str] | None = None,
    extra_prs: list[LinkedPr] | None = None,
    resolved: dict[int, ResolvedComment] | None = None,
    triages: dict[int, CommentTriage] | None = None,
    now: datetime | None = None,
    stale_days: int = DEFAULT_STALE_DAYS,
) -> TrackingBoard:
    """Parse a tracking/task-assignment issue into an interactive board state."""
    now = now or utc_now()
    resolved_map = resolved or {}
    triage_map = triages or {}
    maintainers_low = {m.lower() for m in (maintainers or set()) if m}
    if issue.author:
        maintainers_low.add(issue.author.lower())

    # Deduplicate all known linked PRs (timeline + extra local PR snapshots)
    pr_map: dict[tuple[str, int], LinkedPr] = {}
    for pr in [*(issue.linked_prs or ()), *(extra_prs or ())]:
        key = _pr_key(pr.repo, pr.number)
        existing = pr_map.get(key)
        if existing is None or (not existing.title and pr.title):
            pr_map[key] = pr
    known_repos = {issue.repo, *(pr.repo for pr in pr_map.values())}

    tasks, sections, uses_cjk_badges = _parse_tasks(issue, known_repos)
    task_by_id = {t.id: t for t in tasks}

    # Build a lookup of PR refs mentioned in each task's existing body badge
    pr_to_task_ids: dict[tuple[str, int], list[str]] = {}
    for task in tasks:
        for claim in task.body_claims:
            for pr_str in claim.prs:
                for r, n in extract_pr_refs(
                    pr_str, issue.repo, known_repos=known_repos
                ):
                    pr_to_task_ids.setdefault(_pr_key(r, n), []).append(task.id)

    # First pass over comments: analyze intents, matched tasks, PRs, and inferred claims
    analyzed_comments: list[AnalyzedComment] = []
    # Track per-task comment activity timestamps & claims
    task_last_activity: dict[str, datetime] = {}

    for idx, c in enumerate(issue.comments):
        own_text = _strip_quotes(c.body)
        is_maint = _is_maintainer_comment(c, maintainers_low)
        matched = _match_tasks_in_text(own_text, tasks)
        matched_ids = [t.id for t in matched]
        matched_titles = [t.title for t in matched]

        pr_refs = extract_pr_refs(
            own_text,
            issue.repo,
            issue_number=issue.number,
            known_repos=known_repos,
        )
        mentioned_prs: list[LinkedPr] = []
        for r, n in pr_refs:
            k = _pr_key(r, n)
            pr_obj = pr_map.get(k)
            if pr_obj is None:
                pr_obj = LinkedPr(
                    repo=r,
                    number=n,
                    state="OPEN",
                    url=f"https://github.com/{r}/pull/{n}",
                )
                pr_map[k] = pr_obj
            mentioned_prs.append(pr_obj)

        intents: list[CommentIntent] = []
        if not is_maint:
            if _CLAIM_RE.search(own_text):
                intents.append("claim")
            if _PROPOSAL_RE.search(own_text):
                intents.append("proposal")
            if mentioned_prs and _PR_UPDATE_RE.search(own_text):
                intents.append("pr_update")
            if _QUESTION_RE.search(own_text):
                intents.append("question")
            if _PROGRESS_RE.search(own_text):
                intents.append("progress")

        handled, handled_by, handled_at = _is_comment_handled(
            c,
            set(matched_ids),
            issue.comments,
            idx,
            maintainers_low,
            tasks,
        )

        # Associate mentioned PRs with the closest matched task in the same comment.
        # Skip PRs that are only cited as upstream/background context (e.g. "Since Repo#250 already adds...")
        # unless they are confirmed cross-referenced on the issue's timeline.
        if not is_maint and mentioned_prs and matched:
            for pr_obj in mentioned_prs:
                pk = _pr_key(pr_obj.repo, pr_obj.number)
                if pk in pr_to_task_ids:
                    continue
                is_known_pr = bool(pr_obj.title or pr_obj.author)
                # Find the sentence mentioning this PR
                pr_line = next(
                    (
                        ln
                        for ln in own_text.splitlines()
                        if f"#{pr_obj.number}" in ln
                        or f"/pull/{pr_obj.number}" in ln
                        or f"#{pr_obj.number}" in ln.replace(" ", "")
                    ),
                    "",
                )
                if not is_known_pr and re.search(
                    r"\b(?:since|builds?\s+on|stacked\s+on|already\s+adds?|upstream|reference)\b",
                    pr_line,
                    re.I,
                ):
                    continue
                if len(matched) == 1:
                    pr_to_task_ids.setdefault(pk, []).append(matched[0].id)
                else:
                    pr_title_match = (
                        _match_tasks_in_text(pr_obj.title, matched)
                        if pr_obj.title
                        else []
                    )
                    if pr_title_match:
                        pr_to_task_ids.setdefault(pk, []).append(pr_title_match[0].id)
                    elif pr_line:
                        line_m = _match_tasks_in_text(pr_line, matched)
                        if line_m:
                            pr_to_task_ids.setdefault(pk, []).append(line_m[0].id)

        # Detect conflicts & record inferred claims from non-maintainer comments
        conflicts: list[ClaimConflict] = []
        suggested_scope = ""
        if not is_maint and ("claim" in intents or "pr_update" in intents):
            for t in matched:
                existing_others = [
                    cl.assignee
                    for cl in [*t.body_claims, *t.inferred_claims]
                    if cl.assignee and cl.assignee.lower() != c.author.lower()
                ]
                scope = _extract_claim_scope(own_text, t)
                if scope and not suggested_scope:
                    suggested_scope = scope
                if existing_others and "claim" in intents and not scope:
                    conflicts.append(
                        ClaimConflict(
                            task_id=t.id,
                            task_title=t.title,
                            claimed_by=list(dict.fromkeys(existing_others)),
                        )
                    )
                # Attach inferred claim if not already recorded for this author on this task
                already_claimed_by_user = any(
                    cl.assignee.lower() == c.author.lower() for cl in t.inferred_claims
                )
                task_pr_strs = [
                    _format_pr_ref(p.repo, p.number, issue.repo)
                    for p in mentioned_prs
                    if t.id in pr_to_task_ids.get(_pr_key(p.repo, p.number), [])
                ]
                if not already_claimed_by_user:
                    # Only attribute claim to a task if the line/sentence actually claims it
                    # or it's the only matched task in a claim comment
                    if (
                        len(matched) == 1
                        or task_pr_strs
                        or any(
                            _CLAIM_RE.search(ln)
                            and _match_score(
                                _norm_text(ln), set(_norm_text(ln).split()), t
                            )
                            > 0
                            for ln in own_text.splitlines()
                        )
                    ):
                        t.inferred_claims.append(
                            TaskClaim(
                                assignee=c.author,
                                prs=task_pr_strs,
                                scope=scope,
                                source="comment",
                                comment_id=c.id,
                                claimed_at=c.created_at,
                            )
                        )
                elif task_pr_strs:
                    for cl in t.inferred_claims:
                        if cl.assignee.lower() == c.author.lower():
                            for ref in task_pr_strs:
                                if ref not in cl.prs:
                                    cl.prs.append(ref)

        if c.created_at is not None:
            for tid in matched_ids:
                prev = task_last_activity.get(tid)
                if prev is None or c.created_at > prev:
                    task_last_activity[tid] = c.created_at

        proposed_title = ""
        if "proposal" in intents and not matched_ids:
            repo_names = {
                part
                for r in known_repos
                for part in (r, r.partition("/")[0], r.partition("/")[2])
                if part
            }
            proposed_title = _extract_proposed_title(own_text, repo_names)

        res_rec = resolved_map.get(c.id) if (not is_maint and not handled) else None
        triage_rec = triage_map.get(c.id) if not is_maint else None
        if triage_rec is not None and triage_rec.updated_at != comment_version_stamp(c):
            triage_rec = None

        analyzed_comments.append(
            AnalyzedComment(
                id=c.id,
                author=c.author,
                body=c.body,
                created_at=c.created_at,
                updated_at=c.updated_at,
                is_maintainer=is_maint,
                handled=handled,
                handled_by=handled_by,
                handled_at=handled_at,
                resolved=res_rec is not None,
                resolved_by=res_rec.by if res_rec is not None else None,
                resolved_at=res_rec.at if res_rec is not None else None,
                triage_needs_reply=(
                    triage_rec.needs_reply if triage_rec is not None else None
                ),
                triage_reason=triage_rec.reason if triage_rec is not None else "",
                triaged_at=triage_rec.triaged_at if triage_rec is not None else None,
                intents=intents,
                matched_task_ids=matched_ids,
                matched_task_titles=matched_titles,
                mentioned_prs=mentioned_prs,
                conflicts=conflicts,
                proposed_title=proposed_title,
                suggested_scope=suggested_scope,
            )
        )

    # Second pass: match any remaining linked_prs from timeline by PR title / author
    for pk, pr in pr_map.items():
        if pk in pr_to_task_ids:
            continue
        if pr.title:
            title_matches = _match_tasks_in_text(pr.title, tasks)
            if title_matches:
                pr_to_task_ids.setdefault(pk, []).append(title_matches[0].id)
                continue
        # Fallback: if the PR's author claimed exactly one task on this issue without a PR yet
        if pr.author:
            author_tasks = [
                t
                for t in tasks
                if any(
                    cl.assignee.lower() == pr.author.lower()
                    for cl in [*t.body_claims, *t.inferred_claims]
                )
            ]
            if len(author_tasks) == 1:
                pr_to_task_ids.setdefault(pk, []).append(author_tasks[0].id)

    # Populate each task's linked_prs, assignees, status, staleness, and body drift
    for pk, tids in pr_to_task_ids.items():
        pr = pr_map.get(pk)
        if pr is None:
            continue
        for tid in dict.fromkeys(tids):
            t = task_by_id.get(tid)
            if t is None:
                continue
            if not any(_pr_key(p.repo, p.number) == pk for p in t.linked_prs):
                t.linked_prs.append(pr)

    for t in tasks:
        # Collect unique assignees (body claims first, then inferred comment claims, then PR authors)
        assignees: list[str] = []
        seen_a: set[str] = set()
        for login in [
            *(cl.assignee for cl in t.body_claims),
            *(cl.assignee for cl in t.inferred_claims),
            *(
                pr.author
                for pr in t.linked_prs
                if pr.author and pr.author.lower() not in maintainers_low
            ),
        ]:
            if login and login.lower() not in seen_a:
                seen_a.add(login.lower())
                assignees.append(login)
        t.assignees = assignees

        # Claimed timestamp & last activity
        claim_times = [
            cl.claimed_at for cl in t.inferred_claims if cl.claimed_at is not None
        ]
        t.claimed_at = min(claim_times) if claim_times else None

        act_times = [
            dt
            for dt in [
                task_last_activity.get(t.id),
                *(pr.updated_at for pr in t.linked_prs),
                *(pr.merged_at for pr in t.linked_prs),
                t.claimed_at,
            ]
            if dt is not None
        ]
        t.last_activity_at = max(act_times) if act_times else None
        if t.last_activity_at is not None:
            delta = now - t.last_activity_at
            t.days_inactive = max(0, int(delta.total_seconds() // 86400))

        merged_prs = [
            p
            for p in t.linked_prs
            if p.state.upper() == "MERGED" or p.merged_at is not None
        ]
        open_prs = [p for p in t.linked_prs if p.state.upper() == "OPEN"]

        if t.checked:
            t.status = "done"
        elif merged_prs and not open_prs:
            t.status = "pr_merged"
        elif open_prs:
            t.status = "pr_open"
        elif assignees or t.body_claims or t.inferred_claims:
            if t.days_inactive is not None and t.days_inactive >= stale_days:
                t.status = "stale"
                t.is_stale = True
            else:
                t.status = "in_progress"
        else:
            t.status = "open"

        # Compute body drift (does the issue body lag behind actual PRs / claims?)
        body_pr_keys = {
            _pr_key(r, n)
            for cl in t.body_claims
            for ref in cl.prs
            for r, n in extract_pr_refs(ref, issue.repo, known_repos=known_repos)
        }
        body_assignees = {cl.assignee.lower() for cl in t.body_claims if cl.assignee}

        if not t.checked and merged_prs and not open_prs:
            pr_refs = [_format_pr_ref(p.repo, p.number, issue.repo) for p in merged_prs]
            primary = merged_prs[0].author or (assignees[0] if assignees else "")
            t.drift = TaskDrift(
                kind="mark_done",
                summary=f"PR {', '.join(pr_refs)} merged — check off [x]",
                assignee=primary,
                prs=pr_refs,
                done=True,
            )
        elif not t.checked and open_prs:
            missing_open = [
                p for p in open_prs if _pr_key(p.repo, p.number) not in body_pr_keys
            ]
            if missing_open:
                all_open_refs = [
                    _format_pr_ref(p.repo, p.number, issue.repo) for p in open_prs
                ]
                primary = missing_open[0].author or (assignees[0] if assignees else "")
                scope = next(
                    (
                        cl.scope
                        for cl in [*t.body_claims, *t.inferred_claims]
                        if cl.scope
                    ),
                    "",
                )
                t.drift = TaskDrift(
                    kind="link_pr",
                    summary=f"Link PR {', '.join(_format_pr_ref(p.repo, p.number, issue.repo) for p in missing_open)}",
                    assignee=primary,
                    prs=all_open_refs,
                    scope=scope,
                    done=False,
                )
        elif not t.checked and t.inferred_claims:
            unlisted = [
                cl
                for cl in t.inferred_claims
                if cl.assignee and cl.assignee.lower() not in body_assignees
            ]
            if unlisted:
                cl = unlisted[-1]
                t.drift = TaskDrift(
                    kind="mark_claimed",
                    summary=f"Mark claimed by @{cl.assignee}"
                    + (f" ({cl.scope})" if cl.scope else ""),
                    assignee=cl.assignee,
                    prs=cl.prs,
                    scope=cl.scope,
                    done=False,
                )

    # Build contributor workload summaries
    contrib_map: dict[str, ContributorSummary] = {}
    for t in tasks:
        for login in t.assignees:
            key = login.lower()
            entry = contrib_map.get(key)
            if entry is None:
                entry = ContributorSummary(login=login)
                contrib_map[key] = entry
            entry.total += 1
            entry.task_ids.append(t.id)
            entry.task_titles.append(t.title)
            if t.status == "done":
                entry.done += 1
            elif t.status == "pr_merged":
                entry.pr_merged += 1
            elif t.status == "pr_open":
                entry.pr_open += 1
            elif t.status == "stale":
                entry.stale += 1
            elif t.status == "in_progress":
                entry.in_progress += 1
            for pr in t.linked_prs:
                if (not pr.author or pr.author.lower() == key) and not any(
                    _pr_key(x.repo, x.number) == _pr_key(pr.repo, pr.number)
                    for x in entry.prs
                ):
                    entry.prs.append(pr)

    contributors = sorted(
        contrib_map.values(),
        key=lambda c: (-c.total, -(c.done + c.pr_merged), -c.pr_open, c.login.lower()),
    )

    summary = TrackingSummary(
        total=len(tasks),
        done=sum(1 for t in tasks if t.status == "done"),
        pr_merged=sum(1 for t in tasks if t.status == "pr_merged"),
        pr_open=sum(1 for t in tasks if t.status == "pr_open"),
        in_progress=sum(1 for t in tasks if t.status == "in_progress"),
        stale=sum(1 for t in tasks if t.status == "stale"),
        open=sum(1 for t in tasks if t.status == "open"),
        drift_count=sum(1 for t in tasks if t.drift is not None),
        pending_comments=sum(
            1
            for c in analyzed_comments
            if not c.is_maintainer
            and not c.handled
            and not c.resolved
            and c.triage_needs_reply is not False
        ),
        low_priority_comments=sum(
            1
            for c in analyzed_comments
            if not c.is_maintainer
            and not c.handled
            and not c.resolved
            and c.triage_needs_reply is False
        ),
        resolved_comments=sum(
            1
            for c in analyzed_comments
            if not c.is_maintainer and not c.handled and c.resolved
        ),
        stale_count=sum(1 for t in tasks if t.is_stale),
        merged_to_close_count=sum(1 for t in tasks if t.status == "pr_merged"),
    )

    return TrackingBoard(
        repo=issue.repo,
        number=issue.number,
        sections=sections,
        tasks=tasks,
        comments=analyzed_comments,
        contributors=contributors,
        linked_prs=list(pr_map.values()),
        summary=summary,
        uses_cjk_badges=uses_cjk_badges,
        stale_days=stale_days,
    )


def format_status_badge(
    *,
    assignee: str = "",
    prs: list[str] | None = None,
    scope: str = "",
    done: bool = False,
    uses_cjk_badges: bool = True,
) -> str:
    """Format a task status annotation matching the issue's existing style."""
    clean_prs = [p.strip() for p in (prs or []) if p and p.strip()]
    clean_assignee = assignee.lstrip("@").strip()
    clean_scope = scope.strip()
    pr_part = ", ".join(clean_prs)
    who_part = f"thanks @{clean_assignee}" if clean_assignee else ""

    if uses_cjk_badges:
        if done:
            lead = f"🎉 {clean_scope} done" if clean_scope else "🎉done"
            middle = f"{lead} in {pr_part}" if pr_part else lead
            inner = f"{middle}, {who_part}" if who_part else middle
            return f"【{inner} 】"
        lead = f"🚀 {clean_scope} contributing" if clean_scope else "🚀contributing"
        middle = f"{lead} in {pr_part}" if pr_part else lead
        inner = f"{middle}, {who_part}" if who_part else middle
        return f"【{inner} 】"

    # Non-CJK fallback style
    if done:
        parts = [f"{clean_scope} done" if clean_scope else "done"]
        if pr_part:
            parts.append(f"in {pr_part}")
        if clean_assignee:
            parts.append(f"by @{clean_assignee}")
        return f" — *{' '.join(parts)}*"
    parts = [f"{clean_scope} in progress" if clean_scope else "in progress"]
    if pr_part:
        parts.append(f"in {pr_part}")
    if clean_assignee:
        parts.append(f"by @{clean_assignee}")
    return f" — *{' '.join(parts)}*"


def _strip_existing_badge(line: str, uses_cjk_badges: bool) -> str:
    if uses_cjk_badges:
        return _CJK_BADGE_RE.sub("", line).rstrip()
    return re.sub(
        r"\s+[—–-]\s+\*(?:[^*]*\b(?:in progress|done|contributing)\b[^*]*)\*\s*$",
        "",
        line,
        flags=re.I,
    ).rstrip()


def _replace_or_append_badge(
    line: str, assignee: str, badge: str, uses_cjk_badges: bool
) -> str:
    """Append ``badge`` to ``line``, replacing any existing single-assignee badge for
    the same ``assignee`` while preserving other contributors' badges."""
    clean_low = assignee.lstrip("@").strip().lower()
    if uses_cjk_badges and clean_low:
        replaced = False

        def _sub(match: re.Match[str]) -> str:
            nonlocal replaced
            mentions = {m.lower() for m in _MENTION_RE.findall(match.group(1))}
            if mentions == {clean_low} and not replaced:
                replaced = True
                return badge
            return match.group(0)

        updated = _CJK_BADGE_RE.sub(_sub, line)
        if replaced:
            return updated.rstrip()
    return line.rstrip() + badge


def _set_checkbox(line: str, checked: bool) -> str:
    mark = "x" if checked else " "
    return re.sub(r"^(\s*[-*]\s+\[)[ xX](\])", rf"\g<1>{mark}\g<2>", line, count=1)


def apply_task_updates(
    title: str,
    body: str,
    operations: list[TaskUpdateOp],
    *,
    uses_cjk_badges: bool | None = None,
) -> BodyUpdatePreview:
    """Apply structured task updates to an issue's Markdown body and return a diff preview."""
    cjk = ("【" in body) if uses_cjk_badges is None else uses_cjk_badges
    eol = "\r\n" if "\r\n" in body else "\n"
    orig_lines = body.splitlines()
    lines = list(orig_lines)

    # First apply in-place edits by line_index (so insertions don't shift line indices)
    additions: list[TaskUpdateOp] = []
    for op in operations:
        if op.op == "add_task":
            additions.append(op)
            continue
        if op.line_index is None or not (0 <= op.line_index < len(lines)):
            continue
        line = lines[op.line_index]
        if not _CHECKLIST_RE.match(line):
            continue
        if op.op == "release":
            line = _set_checkbox(line, False)
            line = _strip_existing_badge(line, cjk)
            lines[op.line_index] = line
        elif op.op == "set_status":
            checked = op.done if op.checked is None else op.checked
            line = _set_checkbox(line, checked)
            badge = (
                format_status_badge(
                    assignee=op.assignee,
                    prs=op.prs,
                    scope=op.scope,
                    done=op.done or checked,
                    uses_cjk_badges=cjk,
                )
                if (op.assignee or op.prs or op.done or checked)
                else ""
            )
            if op.append_claim and badge:
                line = _replace_or_append_badge(line, op.assignee, badge, cjk)
            else:
                line = _strip_existing_badge(line, cjk)
                if badge:
                    line = line + badge
            lines[op.line_index] = line

    # Apply new task insertions (supports inserting right after ``line_index`` when
    # splitting a task line, or at the end of ``section``/``subsection`` otherwise).
    insert_cursor = {i: i + 1 for i in range(len(lines))}
    for op in additions:
        task_title = op.title.strip().strip("*").strip()
        if not task_title:
            continue
        indent = ""
        bullet = "-"
        if op.line_index is not None and 0 <= op.line_index < len(orig_lines):
            ref_m = _CHECKLIST_RE.match(orig_lines[op.line_index])
            if ref_m:
                indent, bullet = ref_m.group(1), ref_m.group(2)
        tag_prefix = " ".join(
            f"`[{t.strip('[] ')}]`" for t in op.tags if t.strip("[] ")
        )
        head = f"{tag_prefix} **{task_title}**" if tag_prefix else f"**{task_title}**"
        desc = op.description.strip()
        new_line = (
            f"{indent}{bullet} [ ] {head} — {desc}"
            if desc
            else f"{indent}{bullet} [ ] {head}"
        )
        if op.assignee or op.prs or op.done:
            if op.done:
                new_line = _set_checkbox(new_line, True)
            new_line += format_status_badge(
                assignee=op.assignee,
                prs=op.prs,
                scope=op.scope,
                done=op.done,
                uses_cjk_badges=cjk,
            )

        if op.line_index is not None and op.line_index in insert_cursor:
            insert_at = insert_cursor[op.line_index]
        else:
            insert_at = _find_insertion_index(
                lines, op.section.strip(), op.subsection.strip()
            )
        lines.insert(insert_at, new_line)
        for k in insert_cursor:
            if insert_cursor[k] >= insert_at:
                insert_cursor[k] += 1

    new_body = eol.join(lines)
    if body.endswith(("\n", "\r\n")) and not new_body.endswith(("\n", "\r\n")):
        new_body += eol

    diff_lines = list(
        difflib.unified_diff(
            orig_lines,
            lines,
            fromfile="current",
            tofile="updated",
            lineterm="",
            n=2,
        )
    )
    changed = sum(
        1
        for d in diff_lines
        if (d.startswith("+") and not d.startswith("+++"))
        or (d.startswith("-") and not d.startswith("---"))
    )
    return BodyUpdatePreview(
        title=title,
        base_body=body,
        new_body=new_body,
        diff="\n".join(diff_lines),
        changed_lines=changed,
    )


def _find_insertion_index(lines: list[str], section: str, subsection: str) -> int:
    """Find the line index right after the last checklist item in ``section``/``subsection``."""
    cur_sec = ""
    cur_sub = ""
    in_target_sub = False
    in_target_sec = False
    last_sub_item: int | None = None
    last_sec_item: int | None = None
    sub_heading_idx: int | None = None
    sec_heading_idx: int | None = None

    for i, line in enumerate(lines):
        hm = _HEADING_RE.match(line)
        if hm:
            level = len(hm.group(1))
            text = hm.group(2).strip()
            if level <= 3:
                cur_sec = text
                cur_sub = ""
                in_target_sec = bool(section) and cur_sec.lower() == section.lower()
                in_target_sub = in_target_sec and not subsection
                if in_target_sec:
                    sec_heading_idx = i
            else:
                cur_sub = text
                in_target_sub = (
                    bool(subsection)
                    and cur_sub.lower() == subsection.lower()
                    and (not section or cur_sec.lower() == section.lower())
                )
                if in_target_sub:
                    sub_heading_idx = i
            continue

        if _CHECKLIST_RE.match(line):
            if in_target_sub:
                last_sub_item = i + 1
            if in_target_sec:
                last_sec_item = i + 1

    if last_sub_item is not None:
        return last_sub_item
    if sub_heading_idx is not None:
        return sub_heading_idx + 1
    if last_sec_item is not None:
        return last_sec_item
    if sec_heading_idx is not None:
        return sec_heading_idx + 1
    return len(lines)
