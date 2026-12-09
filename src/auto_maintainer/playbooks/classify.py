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

"""PR classification & task-topic clustering playbooks.

Internal only: produces no public forge action. Each repository defines (or lets an
agent discover) its own controlled PR category taxonomy, while an agent groups
open PRs into primary categories and concrete multi-PR task topics (with overlap /
duplicate detection and human override learning).
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, Field

from ..domain.agents import AgentTask, TaskKind
from ..domain.events import Event, EventKind
from ..domain.ports import Store
from ..domain.pr_taxonomy import (
    CATEGORY_COLORS,
    CategoryColor,
    ClassificationCorrection,
    Confidence,
    DeterministicSignals,
    PrCategoryDef,
    PrClassification,
    PrTaxonomy,
    PrTopic,
    TaxonomySuggestion,
    extract_deterministic_signals,
    heuristic_classify,
    needs_reclassification,
    slugify,
    summarize_paths,
    top_directories,
)
from ..domain.profile import RepoProfile
from ..domain.records import JobStatus
from ..domain.scoring import recompute
from ..domain.snapshot import PrSnapshot
from ..profiles.knowledge import Knowledge
from .base import Playbook, PlaybookContext, PlaybookResult, in_scope
from .evaluate import haystack, rubric_of
from .prompts import schema_hint, untrusted

AUTO_TAXONOMY_STATE = "pr_taxonomy_auto:{repo}"
"""Auto-discovered taxonomy kept until maintainers save a custom one in memory."""
CORRECTIONS_STATE = "pr_classify_corrections:{repo}"
"""Recent human category overrides fed as few-shot lessons to the classifying agent."""
SUGGESTIONS_STATE = "pr_classify_suggestions:{repo}"
"""Agent suggestions for new categories when several PRs fall into fallback."""
LAST_RECONCILE_STATE = "pr_classify_reconcile:{repo}"
"""ISO timestamp of the last full topic reconciliation for a repository."""
DISCOVER_TRIED_STATE = "pr_classify_discover:{repo}"
"""ISO timestamp of the last automatic taxonomy discovery attempt."""

BATCH_SIZE = 30
MAX_CORRECTIONS = 25
RECONCILE_INTERVAL = timedelta(hours=24)
DISCOVER_RETRY = timedelta(hours=24)
ACTIVE_STATUSES = (JobStatus.QUEUED, JobStatus.RUNNING, JobStatus.WAITING)


# ---- Shared helpers (also imported by web APIs) --------------------------------------


async def resolve_taxonomy(
    knowledge: Knowledge, store: Store, repo: str
) -> tuple[PrTaxonomy | None, Literal["approved", "auto", "none"]]:
    """Return the active taxonomy for ``repo`` and where it came from."""
    approved = await knowledge.pr_taxonomy(repo)
    if approved is not None:
        return approved, "approved"
    raw = await store.get_state(AUTO_TAXONOMY_STATE.format(repo=repo))
    if isinstance(raw, dict):
        try:
            return PrTaxonomy.model_validate(raw), "auto"
        except Exception:
            pass
    return None, "none"


async def load_corrections(store: Store, repo: str) -> list[ClassificationCorrection]:
    raw = await store.get_state(CORRECTIONS_STATE.format(repo=repo))
    if not isinstance(raw, list):
        return []
    out: list[ClassificationCorrection] = []
    for item in raw:
        try:
            out.append(ClassificationCorrection.model_validate(item))
        except Exception:
            continue
    return out[-MAX_CORRECTIONS:]


async def record_correction(
    store: Store, repo: str, correction: ClassificationCorrection
) -> list[ClassificationCorrection]:
    items = [
        c for c in await load_corrections(store, repo) if c.number != correction.number
    ]
    items.append(correction)
    trimmed = items[-MAX_CORRECTIONS:]
    await store.set_state(
        CORRECTIONS_STATE.format(repo=repo),
        [c.model_dump(mode="json") for c in trimmed],
    )
    return trimmed


async def load_suggestions(store: Store, repo: str) -> list[TaxonomySuggestion]:
    raw = await store.get_state(SUGGESTIONS_STATE.format(repo=repo))
    if not isinstance(raw, list):
        return []
    out: list[TaxonomySuggestion] = []
    for item in raw:
        try:
            out.append(TaxonomySuggestion.model_validate(item))
        except Exception:
            continue
    return out


# ---- Structured agent output schemas -------------------------------------------------


class DiscoverCategoryItem(BaseModel):
    id: str = Field(
        description="Stable lowercase snake_case slug, e.g. 'hardware_support'."
    )
    label: str = Field(
        description="Concise display name in the repository's internal language."
    )
    description: str = Field(
        description="Clear inclusion and exclusion rules so every PR maps unambiguously."
    )
    paths: list[str] = Field(
        default_factory=list,
        description="Optional glob patterns (e.g. 'pkg/envs/**') that strongly hint this category.",
    )
    keywords: list[str] = Field(
        default_factory=list,
        description="Optional short keywords in titles or summaries hinting this category.",
    )
    color: CategoryColor = Field(
        default="blue",
        description="One of: blue, green, purple, amber, rose, teal, indigo, slate.",
    )


class DiscoverTaxonomyAnswer(BaseModel):
    categories: list[DiscoverCategoryItem] = Field(
        description="5 to 10 mutually distinct, high-cohesion PR categories tailored to this repository."
    )
    fallback_label: str = Field(
        default="Other",
        description="Display label for the fallback 'other' bucket, in the internal language.",
    )
    grouping_notes: str = Field(
        default="",
        description="1 to 3 sentences explaining the repository's boundary rules (e.g. when a bug fix in a subsystem goes to Bug Fix vs that subsystem).",
    )


class TopicSpec(BaseModel):
    id: str = Field(
        description="Stable lowercase snake_case slug for this concrete task/initiative."
    )
    title: str = Field(
        description="Short human-readable task title in the repository's internal language."
    )
    summary: str = Field(
        default="",
        description="One concise sentence describing what this task group is building or fixing.",
    )
    category_id: str | None = Field(
        default=None,
        description="Primary category id most associated with this topic.",
    )
    issue_number: int | None = Field(
        default=None,
        description="Linked issue number if the task corresponds to a specific issue.",
    )
    overlap_warning: str | None = Field(
        default=None,
        description="Set ONLY if two or more PRs in this topic appear duplicate, competing, or likely to conflict; explain concisely in the internal language.",
    )


class ClassifiedPrItem(BaseModel):
    number: int = Field(description="PR number.")
    category_id: str = Field(
        description="Exactly one valid category id from the taxonomy (or fallback_id)."
    )
    secondary_categories: list[str] = Field(
        default_factory=list,
        description="0 to 2 secondary category ids if the PR spans multiple areas.",
    )
    topic_id: str | None = Field(
        default=None,
        description="Topic id ONLY when this PR belongs to a concrete multi-PR task/initiative or linked issue track; null for standalone PRs.",
    )
    confidence: Confidence = Field(
        default="medium", description="high, medium, or low."
    )
    rationale: str = Field(
        default="",
        description="One short phrase explaining why this category/topic was chosen, in the internal language.",
    )


class BatchClassifyAnswer(BaseModel):
    items: list[ClassifiedPrItem] = Field(
        description="Classification for every PR in the input batch."
    )
    topics: list[TopicSpec] = Field(
        default_factory=list,
        description="All active topics referenced by items in this batch (existing ones updated + any newly created multi-PR topics).",
    )
    merge_topics: dict[str, str] = Field(
        default_factory=dict,
        description="Optional map of redundant old_topic_id -> canonical_topic_id to consolidate duplicate topics.",
    )
    suggested_category: TaxonomySuggestion | None = Field(
        default=None,
        description="Optional suggestion for a new category ONLY if 4+ PRs fell into fallback with a clear shared theme.",
    )


class SingleClassifyAnswer(BaseModel):
    category_id: str = Field(
        description="Exactly one valid category id from the taxonomy (or fallback_id)."
    )
    secondary_categories: list[str] = Field(default_factory=list)
    topic_id: str | None = Field(
        default=None,
        description="Existing active topic id if this PR clearly belongs to it, or new_topic.id if creating one, else null.",
    )
    new_topic: TopicSpec | None = Field(
        default=None,
        description="Provide ONLY when deterministic signals (linked issue / stacked PR / overlapping open PR) show a multi-PR task not yet in active topics.",
    )
    confidence: Confidence = Field(default="medium")
    rationale: str = Field(
        default="",
        description="One short phrase explaining the classification in the internal language.",
    )


# ---- Prompt builders -----------------------------------------------------------------


def _taxonomy_block(taxonomy: PrTaxonomy) -> str:
    lines = [
        f"Controlled categories (choose ONLY from these ids, or '{taxonomy.fallback_id}' for {taxonomy.fallback_label}):"
    ]
    for cat in taxonomy.categories:
        hints = []
        if cat.paths:
            hints.append(f"paths: {', '.join(cat.paths[:5])}")
        if cat.keywords:
            hints.append(f"keywords: {', '.join(cat.keywords[:6])}")
        hint_str = f" [{'; '.join(hints)}]" if hints else ""
        lines.append(f"- {cat.id} ({cat.label}): {cat.description}{hint_str}")
    lines.append(
        f"- {taxonomy.fallback_id} ({taxonomy.fallback_label}): Does not clearly fit any category above."
    )
    if taxonomy.grouping_notes:
        lines.append(f"\nRepository boundary rules:\n{taxonomy.grouping_notes}")
    return "\n".join(lines)


def _topics_block(topics: list[PrTopic], by_topic: dict[str, list[int]]) -> str:
    if not topics:
        return "Active task topics: none yet."
    lines = [
        "Existing active task topics (reuse these ids instead of inventing synonyms):"
    ]
    for tp in topics[:40]:
        members = by_topic.get(tp.id, [])
        issue_note = f", issue #{tp.issue_number}" if tp.issue_number else ""
        cat_note = f", category={tp.category_id}" if tp.category_id else ""
        mem_note = (
            f", PRs: {', '.join(f'#{n}' for n in members[:8])}" if members else ""
        )
        lines.append(
            f"- {tp.id}: {tp.title}{cat_note}{issue_note}{mem_note} — {tp.summary}"
        )
    return "\n".join(lines)


def _corrections_block(
    corrections: list[ClassificationCorrection], taxonomy: PrTaxonomy
) -> str:
    if not corrections:
        return ""
    lines = ["Maintainer corrections on past PRs (follow these preferences closely):"]
    for c in corrections[-12:]:
        dirs = f" [{', '.join(c.top_paths[:3])}]" if c.top_paths else ""
        lines.append(
            f"- PR #{c.number} {c.title!r}{dirs}: "
            f"{taxonomy.label_for(c.from_category)} ({c.from_category}) -> "
            f"{taxonomy.label_for(c.to_category)} ({c.to_category})"
        )
    return "\n".join(lines)


def _pr_digest_line(
    pr: PrSnapshot,
    summary: str,
    signals: DeterministicSignals,
    existing: PrClassification | None,
) -> str:
    dirs = summarize_paths(pr, depth=3, limit=5)
    parts = [
        f"PR #{pr.number} by @{pr.author} (base={pr.base_ref}, head={pr.head_ref})",
        f"Title: {pr.title}",
    ]
    if pr.labels:
        parts.append(f"Labels: {', '.join(pr.labels[:8])}")
    if summary:
        parts.append(f"Summary: {summary[:260]}")
    elif pr.body:
        first_para = " ".join(pr.body.strip().splitlines()[:4])[:260]
        if first_para:
            parts.append(f"Body excerpt: {first_para}")
    if dirs:
        parts.append(f"Changed dirs: {', '.join(dirs)}")
    else:
        parts.append(f"Diff size: +{pr.additions}/-{pr.deletions}")

    # Deterministic links
    rel: list[str] = []
    for child, parent in signals.stacked_pairs:
        if child == pr.number:
            rel.append(f"stacked on #{parent}")
        elif parent == pr.number:
            rel.append(f"base for stacked #{child}")
    if pr.number in signals.pr_references:
        rel.append(
            "references PRs "
            + ", ".join(f"#{n}" for n in signals.pr_references[pr.number])
        )
    for issue_num, linked in signals.issue_links.items():
        if pr.number in linked:
            title = signals.issue_titles.get(issue_num, "")
            sec = signals.pr_tracking_section.get(pr.number, "")
            sec_s = f" [{sec}]" if sec else ""
            rel.append(
                f"linked issue #{issue_num}{' ' + title[:60] if title else ''}{sec_s}"
            )
    if pr.number in signals.file_overlaps:
        ov = [
            f"#{other} ({int(score * 100)}% overlap: {', '.join(paths[:2])})"
            for other, score, paths in signals.file_overlaps[pr.number][:3]
        ]
        rel.append("file overlap with " + "; ".join(ov))
    if rel:
        parts.append("Signals: " + " | ".join(rel))
    if existing and existing.overridden:
        parts.append(
            f"Human-pinned: category={existing.effective_category}"
            + (
                f", topic={existing.effective_topic}"
                if existing.effective_topic
                else ""
            )
        )
    elif existing:
        parts.append(
            f"Current: category={existing.effective_category}"
            + (
                f", topic={existing.effective_topic}"
                if existing.effective_topic
                else ""
            )
        )
    return "\n  ".join(parts)


# ---- Main Playbook -------------------------------------------------------------------


class ClassifyPlaybook(Playbook):
    """Classifies open PRs into repository categories and concrete task topics.

    Auto-triggers on PR open / material updates and periodic scans, and also runs
    on demand from the dashboard (``classify_discover``, ``classify_batch``,
    ``classify_reconcile``, ``classify``).
    """

    name = "classify"
    triggers = (
        EventKind.PR_OPENED,
        EventKind.PR_SYNCHRONIZED,
        EventKind.PR_UPDATED,
        EventKind.PR_CLASSIFY,
        EventKind.DASHBOARD_COMMAND,
    )
    pool = "agent"

    def accepts(self, event: Event, profile: RepoProfile | None) -> bool:
        if profile is None or not event.repo:
            return False
        if event.kind == EventKind.DASHBOARD_COMMAND:
            return event.payload.get("command") in (
                "classify",
                "classify_discover",
                "classify_batch",
                "classify_reconcile",
            )
        if event.kind == EventKind.PR_CLASSIFY:
            return True
        return event.number is not None

    def key(self, event: Event) -> str:
        if event.kind == EventKind.DASHBOARD_COMMAND:
            cmd = event.payload.get("command", "classify")
            if event.number is not None:
                return f"classify:{event.repo}#{event.number}:{cmd}:{event.id}"
            return f"classify:{event.repo}:{cmd}:{event.id}"
        if event.kind == EventKind.PR_CLASSIFY:
            mode = event.payload.get("mode", "batch")
            if event.number is not None:
                return f"classify:{event.repo}#{event.number}:{mode}:{event.id}"
            return f"classify:{event.repo}:{mode}:{event.id}"
        return f"classify:{event.repo}#{event.number}@{(event.sha or '-')[:12]}"

    async def run(self, ctx: PlaybookContext, event: Event) -> PlaybookResult:
        profile = ctx.require_profile()
        assert event.repo
        if event.payload.get("by"):
            ctx.requested_by = str(event.payload["by"])
        if event.payload.get("agent"):
            ctx.agent = str(event.payload["agent"])
        ctx.trusted_input = False

        mode = self._mode_of(event)
        if mode == "discover":
            return await self._discover_and_classify(
                ctx,
                profile,
                classify_after=bool(event.payload.get("classify_after", True)),
            )
        if mode in ("batch", "all", "reconcile"):
            return await self._run_batch(ctx, profile, mode=mode)
        assert event.number is not None
        return await self._run_single(
            ctx,
            profile,
            event.number,
            forced=event.kind in (EventKind.DASHBOARD_COMMAND, EventKind.PR_CLASSIFY),
        )

    def _mode_of(self, event: Event) -> str:
        if event.kind == EventKind.DASHBOARD_COMMAND:
            cmd = str(event.payload.get("command") or "classify")
            if cmd == "classify_discover":
                return "discover"
            if cmd == "classify_reconcile":
                return "reconcile"
            if cmd == "classify_batch":
                return str(event.payload.get("mode") or "batch")
            return "single" if event.number is not None else "batch"
        if event.kind == EventKind.PR_CLASSIFY:
            return str(
                event.payload.get("mode")
                or ("single" if event.number is not None else "batch")
            )
        return "single"

    # -- Discover taxonomy -------------------------------------------------------

    async def _discover_and_classify(
        self,
        ctx: PlaybookContext,
        profile: RepoProfile,
        *,
        classify_after: bool = True,
    ) -> PlaybookResult:
        repo = profile.repo
        await ctx.store.set_state(
            DISCOVER_TRIED_STATE.format(repo=repo), ctx.clock.now().isoformat()
        )
        prs = [
            p
            for p in await ctx.store.list_snapshots(repo, open_only=True)
            if in_scope(p, profile)
        ]
        if not prs:
            return PlaybookResult(result={"skipped": "no open PRs"})

        if ctx.report_step is not None:
            await ctx.report_step(
                f"Inspecting {len(prs)} open PRs to discover categories"
            )
        evaluations = {e.number: e for e in await ctx.store.list_evaluations(repo)}
        issues = await ctx.store.list_issue_snapshots(repo, open_only=True)
        signals = extract_deterministic_signals(prs, issues)

        # Build compact repo digest (capped at 120 most recent PRs to stay fast)
        ordered = sorted(
            prs,
            key=lambda p: p.updated_at or p.created_at or ctx.clock.now(),
            reverse=True,
        )[:120]
        dir_counts: dict[str, int] = {}
        for p in ordered:
            for d in top_directories(p, depth=2, limit=5):
                dir_counts[d] = dir_counts.get(d, 0) + 1
        top_dirs_line = ", ".join(
            f"{d} ({n})"
            for d, n in sorted(dir_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:20]
        )
        pr_lines = [
            _pr_digest_line(
                p,
                evaluations[p.number].summary if p.number in evaluations else "",
                signals,
                None,
            )
            for p in ordered
        ]
        prompt = "\n\n".join(
            [
                f"You are designing a PR task-type taxonomy for repository {repo} "
                f"for its maintainers' internal dashboard. Write category labels, descriptions, "
                f"and grouping notes in {profile.languages.internal}.",
                "Goal: Create 5 to 10 crisp, mutually distinct, domain-meaningful workstream / task-type "
                "categories that match how maintainers actually triage and divide work in this repository "
                "(for example: new hardware/environment/model integrations, core runtime/algorithms, bug fixes, "
                "performance, infra/CI, docs/examples — tailored specifically to what appears in this repository's PRs and directories).",
                "Rules:\n"
                "- Prefer actionable workstream categories over generic git prefixes.\n"
                "- Every category description MUST state clear inclusion and exclusion boundaries so an agent classifying future PRs will not hesitate.\n"
                "- Assign distinct colors from the allowed list.\n"
                "- Include helpful path globs and keywords where obvious.\n"
                "- Judge ONLY from the provided PR summaries and directories; do not run commands or read files.",
                f"Most active directories across open PRs: {top_dirs_line or '(none)'}",
                untrusted("open_prs", "\n\n".join(pr_lines), 28_000),
                schema_hint(DiscoverTaxonomyAnswer.model_json_schema()),
            ]
        )
        res = await ctx.ask(
            AgentTask(
                kind=TaskKind.CLASSIFY,
                prompt=prompt,
                workdir=ctx.scratch(),
                mode="read_only",
                output_schema=DiscoverTaxonomyAnswer.model_json_schema(),
                repo=repo,
            ),
            DiscoverTaxonomyAnswer,
        )
        if not res.ok or res.structured is None:
            return PlaybookResult(failed=res.error or "taxonomy discovery failed")
        ans = DiscoverTaxonomyAnswer.model_validate(res.structured)
        seen_ids: set[str] = set()
        cats: list[PrCategoryDef] = []
        for idx, item in enumerate(ans.categories):
            cid = slugify(item.id or item.label, fallback=f"cat_{idx + 1}")
            if cid == "other" or cid in seen_ids:
                continue
            seen_ids.add(cid)
            color: CategoryColor = (
                item.color
                if item.color in CATEGORY_COLORS
                else CATEGORY_COLORS[len(cats) % len(CATEGORY_COLORS)]
            )
            cats.append(
                PrCategoryDef(
                    id=cid,
                    label=item.label.strip() or cid,
                    description=item.description.strip(),
                    paths=[p.strip() for p in item.paths if p.strip()][:20],
                    keywords=[k.strip() for k in item.keywords if k.strip()][:20],
                    color=color,
                )
            )
        if not cats:
            return PlaybookResult(failed="agent returned no categories")

        taxonomy = PrTaxonomy(
            categories=cats,
            fallback_id="other",
            fallback_label=ans.fallback_label.strip() or "Other",
            grouping_notes=ans.grouping_notes.strip(),
            updated_at=ctx.clock.now(),
            updated_by="agent",
        )
        await ctx.store.set_state(
            AUTO_TAXONOMY_STATE.format(repo=repo),
            taxonomy.model_dump(mode="json"),
        )
        result: dict[str, Any] = {
            "discovered": len(cats),
            "categories": [c.id for c in cats],
        }
        if classify_after:
            batch_res = await self._run_batch(
                ctx, profile, mode="all", taxonomy_override=taxonomy
            )
            result["batch"] = batch_res.result
        return PlaybookResult(result=result)

    # -- Batch classify & reconcile ----------------------------------------------

    async def _run_batch(
        self,
        ctx: PlaybookContext,
        profile: RepoProfile,
        *,
        mode: str = "batch",
        taxonomy_override: PrTaxonomy | None = None,
    ) -> PlaybookResult:
        repo = profile.repo
        taxonomy = taxonomy_override
        if taxonomy is None:
            taxonomy, _ = await resolve_taxonomy(ctx.knowledge, ctx.store, repo)
        if taxonomy is None:
            return await self._discover_and_classify(ctx, profile, classify_after=True)

        open_prs = [
            p
            for p in await ctx.store.list_snapshots(repo, open_only=True)
            if in_scope(p, profile)
        ]
        if not open_prs:
            return PlaybookResult(result={"classified": 0, "topics": 0})

        existing_map = {
            c.number: c for c in await ctx.store.list_pr_classifications(repo)
        }
        evaluations = {e.number: e for e in await ctx.store.list_evaluations(repo)}
        issues = await ctx.store.list_issue_snapshots(repo, open_only=True)
        signals = extract_deterministic_signals(open_prs, issues)
        corrections = await load_corrections(ctx.store, repo)
        topics_list = await ctx.store.list_pr_topics(repo, active_only=True)
        topics_by_id = {tp.id: tp for tp in topics_list}

        if mode == "batch":
            targets = [
                p
                for p in open_prs
                if needs_reclassification(p, existing_map.get(p.number), taxonomy)
            ]
        else:
            # "all" or "reconcile": inspect every open PR (human overrides are preserved on save)
            targets = list(open_prs)

        if not targets:
            await self._archive_empty_topics(
                ctx, repo, open_prs, existing_map, topics_by_id
            )
            if mode == "reconcile":
                await ctx.store.set_state(
                    LAST_RECONCILE_STATE.format(repo=repo), ctx.clock.now().isoformat()
                )
            return PlaybookResult(result={"classified": 0, "skipped": "all up to date"})

        targets.sort(
            key=lambda p: p.updated_at or p.created_at or ctx.clock.now(),
            reverse=True,
        )
        chunks = [
            targets[i : i + BATCH_SIZE] for i in range(0, len(targets), BATCH_SIZE)
        ]
        classified_count = 0
        suggestions: list[TaxonomySuggestion] = []
        valid_ids = taxonomy.valid_ids()

        for idx, chunk in enumerate(chunks, start=1):
            if ctx.report_step is not None:
                await ctx.report_step(
                    f"Classifying batch {idx}/{len(chunks)} ({len(chunk)} PRs)"
                )
            by_topic: dict[str, list[int]] = {}
            for num, cls in existing_map.items():
                if cls.effective_topic:
                    by_topic.setdefault(cls.effective_topic, []).append(num)
            pr_blocks = [
                _pr_digest_line(
                    p,
                    evaluations[p.number].summary if p.number in evaluations else "",
                    signals,
                    existing_map.get(p.number),
                )
                for p in chunk
            ]
            reconcile_hint = (
                "This is a global reconciliation pass: actively merge redundant/synonymous topics "
                "via merge_topics, consolidate PRs working on the same concrete task or linked issue "
                "into a single topic, and flag overlap_warning on any topic whose PRs look duplicate "
                "or heavily conflicting."
                if mode in ("reconcile", "all")
                else "Assign each PR one primary category from the controlled list, and link it to an "
                "existing or new multi-PR topic ONLY when it clearly shares a concrete task/issue/stack "
                "with other PRs."
            )
            prompt = "\n\n".join(
                [
                    f"Classify these {len(chunk)} open pull requests in {repo} for maintainers' "
                    f"internal dashboard. Write all titles, summaries, rationales, and overlap warnings "
                    f"in {profile.languages.internal}.",
                    reconcile_hint,
                    "Rules:\n"
                    "- Use ONLY category ids from the taxonomy below (or fallback_id).\n"
                    "- Prefer directory paths and diff context over vague PR titles.\n"
                    "- Do NOT create a topic for an isolated standalone PR; topics are for concrete tasks "
                    "with 2+ related PRs, a stacked PR chain, or a linked tracking/feature issue.\n"
                    "- Never invent PR numbers; return an entry for every PR in the batch.\n"
                    "- Judge ONLY from the provided data; do not run commands or read files.",
                    _taxonomy_block(taxonomy),
                    _topics_block(list(topics_by_id.values()), by_topic),
                    _corrections_block(corrections, taxonomy),
                    untrusted("prs_batch", "\n\n".join(pr_blocks), 28_000),
                    schema_hint(BatchClassifyAnswer.model_json_schema()),
                ]
            )
            res = await ctx.ask(
                AgentTask(
                    kind=TaskKind.CLASSIFY,
                    prompt=prompt,
                    workdir=ctx.scratch(),
                    mode="read_only",
                    output_schema=BatchClassifyAnswer.model_json_schema(),
                    repo=repo,
                ),
                BatchClassifyAnswer,
            )
            if not res.ok or res.structured is None:
                continue
            ans = BatchClassifyAnswer.model_validate(res.structured)

            # 1. Process topic merges
            merged_alias: dict[str, str] = {}
            for old_id, new_id in ans.merge_topics.items():
                old_slug = slugify(old_id, fallback="")
                new_slug = slugify(new_id, fallback="")
                if old_slug and new_slug and old_slug != new_slug:
                    merged_alias[old_slug] = new_slug

            # 2. Upsert topics returned by the agent
            now = ctx.clock.now()
            for spec in ans.topics:
                tid = slugify(spec.id or spec.title, fallback="")
                if not tid:
                    continue
                tid = merged_alias.get(tid, tid)
                prev_tp = topics_by_id.get(tid)
                source = (
                    prev_tp.source
                    if prev_tp and prev_tp.source == "human"
                    else ("issue" if spec.issue_number else "agent")
                )
                cat_id = (
                    spec.category_id
                    if spec.category_id in valid_ids
                    else (prev_tp.category_id if prev_tp else None)
                )
                tp = PrTopic(
                    repo=repo,
                    id=tid,
                    title=prev_tp.title
                    if prev_tp and prev_tp.source == "human"
                    else spec.title.strip() or tid,
                    summary=spec.summary.strip()
                    or (prev_tp.summary if prev_tp else ""),
                    category_id=cat_id,
                    issue_number=spec.issue_number
                    or (prev_tp.issue_number if prev_tp else None),
                    status="active",
                    source=source,
                    overlap_warning=(spec.overlap_warning or "").strip() or None,
                    updated_at=now,
                )
                await ctx.store.save_pr_topic(tp)
                topics_by_id[tid] = tp

            # 3. Apply topic merges to existing classifications not in this chunk
            if merged_alias:
                for num, old_cls in list(existing_map.items()):
                    if old_cls.topic_id in merged_alias:
                        updated = old_cls.model_copy(
                            update={
                                "topic_id": merged_alias[old_cls.topic_id],
                                "updated_at": now,
                            }
                        )
                        await ctx.store.save_pr_classification(updated)
                        existing_map[num] = updated
                for old_slug in merged_alias:
                    old_tp = topics_by_id.pop(old_slug, None)
                    if old_tp is not None:
                        await ctx.store.save_pr_topic(
                            old_tp.model_copy(
                                update={"status": "archived", "updated_at": now}
                            )
                        )

            # 4. Save per-PR classifications (preserving any human overrides!)
            chunk_by_num = {p.number: p for p in chunk}
            for item in ans.items:
                pr = chunk_by_num.get(item.number)
                if pr is None:
                    continue
                cat_id = (
                    item.category_id
                    if item.category_id in valid_ids
                    else taxonomy.fallback_id
                )
                sec = [
                    c
                    for c in item.secondary_categories
                    if c in valid_ids and c != cat_id and c != taxonomy.fallback_id
                ][:2]
                tid = slugify(item.topic_id, fallback="") if item.topic_id else None
                if tid:
                    tid = merged_alias.get(tid, tid)
                    if tid not in topics_by_id:
                        tid = None
                prev = existing_map.get(pr.number)
                record = PrClassification(
                    repo=repo,
                    number=pr.number,
                    category_id=cat_id,
                    secondary_categories=sec,
                    topic_id=tid,
                    confidence=item.confidence,
                    rationale=item.rationale.strip()[:500],
                    classified_sha=pr.head_sha,
                    classified_title=pr.title,
                    classified_dirs=top_directories(pr, depth=2, limit=6),
                    classified_by="agent",
                    category_override=prev.category_override if prev else None,
                    topic_override=prev.topic_override if prev else None,
                    override_by=prev.override_by if prev else None,
                    override_at=prev.override_at if prev else None,
                    updated_at=now,
                )
                await ctx.store.save_pr_classification(record)
                existing_map[pr.number] = record
                classified_count += 1
                await self._refresh_stage_goal_boost(
                    ctx, profile, pr, record, taxonomy, topics_by_id
                )

            if ans.suggested_category and ans.suggested_category.id not in valid_ids:
                suggestions.append(ans.suggested_category)

        # Archive topics that no longer have any open PRs
        await self._archive_empty_topics(
            ctx, repo, open_prs, existing_map, topics_by_id
        )
        if suggestions:
            await ctx.store.set_state(
                SUGGESTIONS_STATE.format(repo=repo),
                [s.model_dump(mode="json") for s in suggestions[:3]],
            )
        else:
            await ctx.store.set_state(SUGGESTIONS_STATE.format(repo=repo), [])
        if mode in ("reconcile", "all"):
            await ctx.store.set_state(
                LAST_RECONCILE_STATE.format(repo=repo), ctx.clock.now().isoformat()
            )
        active_topics = sum(1 for tp in topics_by_id.values() if tp.status == "active")
        return PlaybookResult(
            result={
                "classified": classified_count,
                "topics": active_topics,
                "suggestions": len(suggestions),
            }
        )

    # -- Incremental single-PR classify ------------------------------------------

    async def _run_single(
        self,
        ctx: PlaybookContext,
        profile: RepoProfile,
        number: int,
        *,
        forced: bool = False,
    ) -> PlaybookResult:
        repo = profile.repo
        pr = await ctx.forge.get_pr(repo, number) or await ctx.store.get_snapshot(
            repo, number
        )
        if pr is None or not in_scope(pr, profile):
            return PlaybookResult(result={"skipped": "out of scope"})

        taxonomy, _ = await resolve_taxonomy(ctx.knowledge, ctx.store, repo)
        if taxonomy is None:
            return PlaybookResult(result={"skipped": "no taxonomy yet"})

        existing = await ctx.store.get_pr_classification(repo, number)
        if not forced and not needs_reclassification(pr, existing, taxonomy):
            return PlaybookResult(result={"skipped": "already classified"})

        open_prs = [
            p
            for p in await ctx.store.list_snapshots(repo, open_only=True)
            if in_scope(p, profile)
        ]
        if all(p.number != pr.number for p in open_prs):
            open_prs.append(pr)
        issues = await ctx.store.list_issue_snapshots(repo, open_only=True)
        signals = extract_deterministic_signals(open_prs, issues)
        ev = await ctx.store.get_evaluation(repo, number)
        summary = ev.summary if ev else ""

        # Instant heuristic fallback so UI has a signal even before the agent finishes
        if existing is None:
            pre = heuristic_classify(
                pr,
                taxonomy,
                summary=summary,
                tracking_section=signals.pr_tracking_section.get(pr.number, ""),
            )
            if pre is not None:
                await ctx.store.save_pr_classification(pre)
                existing = pre

        topics_list = await ctx.store.list_pr_topics(repo, active_only=True)
        topics_by_id = {tp.id: tp for tp in topics_list}
        all_cls = await ctx.store.list_pr_classifications(repo)
        by_topic: dict[str, list[int]] = {}
        for c in all_cls:
            if c.effective_topic:
                by_topic.setdefault(c.effective_topic, []).append(c.number)
        corrections = await load_corrections(ctx.store, repo)

        prompt = "\n\n".join(
            [
                f"Classify pull request #{pr.number} in {repo} for maintainers' internal dashboard. "
                f"Write rationale and any new topic title/summary in {profile.languages.internal}.",
                "Rules:\n"
                "- Choose exactly one category_id from the controlled list below.\n"
                "- Reuse an existing active topic_id if this PR belongs to that concrete task.\n"
                "- Create new_topic ONLY if deterministic signals (linked issue, stacked PR, or strong file overlap) "
                "show a multi-PR task not yet in the active topics list; otherwise set topic_id to null.\n"
                "- Judge ONLY from the provided data; do not run commands or read files.",
                _taxonomy_block(taxonomy),
                _topics_block(topics_list, by_topic),
                _corrections_block(corrections, taxonomy),
                untrusted(
                    "pr",
                    _pr_digest_line(pr, summary, signals, existing),
                    12_000,
                ),
                schema_hint(SingleClassifyAnswer.model_json_schema()),
            ]
        )
        res = await ctx.ask(
            AgentTask(
                kind=TaskKind.CLASSIFY,
                prompt=prompt,
                workdir=ctx.scratch(),
                mode="read_only",
                output_schema=SingleClassifyAnswer.model_json_schema(),
                repo=repo,
                pr=pr.number,
            ),
            SingleClassifyAnswer,
        )
        if not res.ok or res.structured is None:
            return PlaybookResult(
                result={
                    "category": existing.effective_category if existing else None,
                    "fallback": True,
                }
            )
        ans = SingleClassifyAnswer.model_validate(res.structured)
        valid_ids = taxonomy.valid_ids()
        now = ctx.clock.now()
        cat_id = (
            ans.category_id if ans.category_id in valid_ids else taxonomy.fallback_id
        )
        sec = [
            c
            for c in ans.secondary_categories
            if c in valid_ids and c != cat_id and c != taxonomy.fallback_id
        ][:2]

        tid = slugify(ans.topic_id, fallback="") if ans.topic_id else None
        if ans.new_topic is not None:
            new_tid = slugify(ans.new_topic.id or ans.new_topic.title, fallback="")
            if new_tid:
                tp = PrTopic(
                    repo=repo,
                    id=new_tid,
                    title=ans.new_topic.title.strip() or new_tid,
                    summary=ans.new_topic.summary.strip(),
                    category_id=ans.new_topic.category_id
                    if ans.new_topic.category_id in valid_ids
                    else cat_id,
                    issue_number=ans.new_topic.issue_number,
                    status="active",
                    source="issue" if ans.new_topic.issue_number else "agent",
                    overlap_warning=(ans.new_topic.overlap_warning or "").strip()
                    or None,
                    updated_at=now,
                )
                await ctx.store.save_pr_topic(tp)
                topics_by_id[new_tid] = tp
                if not tid:
                    tid = new_tid
        if tid and tid not in topics_by_id:
            tid = None

        record = PrClassification(
            repo=repo,
            number=pr.number,
            category_id=cat_id,
            secondary_categories=sec,
            topic_id=tid,
            confidence=ans.confidence,
            rationale=ans.rationale.strip()[:500],
            classified_sha=pr.head_sha,
            classified_title=pr.title,
            classified_dirs=top_directories(pr, depth=2, limit=6),
            classified_by="agent",
            category_override=existing.category_override if existing else None,
            topic_override=existing.topic_override if existing else None,
            override_by=existing.override_by if existing else None,
            override_at=existing.override_at if existing else None,
            updated_at=now,
        )
        await ctx.store.save_pr_classification(record)
        await self._refresh_stage_goal_boost(
            ctx, profile, pr, record, taxonomy, topics_by_id
        )
        return PlaybookResult(
            result={
                "category": record.effective_category,
                "topic": record.effective_topic,
                "confidence": record.confidence,
            }
        )

    async def _archive_empty_topics(
        self,
        ctx: PlaybookContext,
        repo: str,
        open_prs: list[PrSnapshot],
        cls_map: dict[int, PrClassification],
        topics_by_id: dict[str, PrTopic],
    ) -> None:
        open_nums = {p.number for p in open_prs}
        used = {
            cls.effective_topic
            for num, cls in cls_map.items()
            if num in open_nums and cls.effective_topic
        }
        now = ctx.clock.now()
        for tid, tp in list(topics_by_id.items()):
            if tp.status == "active" and tid not in used and tp.source != "human":
                archived = tp.model_copy(
                    update={"status": "archived", "updated_at": now}
                )
                await ctx.store.save_pr_topic(archived)
                topics_by_id[tid] = archived

    async def _refresh_stage_goal_boost(
        self,
        ctx: PlaybookContext,
        profile: RepoProfile,
        pr: PrSnapshot,
        record: PrClassification,
        taxonomy: PrTaxonomy,
        topics_by_id: dict[str, PrTopic],
    ) -> None:
        """Recompute PR priority stage-goal boost when classification adds category/topic text."""
        if not profile.priority.enabled:
            return
        ev = await ctx.store.get_evaluation(pr.repo, pr.number)
        if ev is None:
            return
        goals = await ctx.knowledge.stage_goals(pr.repo, profile)
        if not any(g.is_live(ctx.clock.now()) for g in goals):
            return
        state = ctx.classify(pr).state
        tp = (
            topics_by_id.get(record.effective_topic) if record.effective_topic else None
        )
        extra = " ".join(
            part
            for part in [
                record.effective_category,
                taxonomy.label_for(record.effective_category),
                tp.title if tp else "",
            ]
            if part
        )
        updated = recompute(
            ev,
            rubric_of(profile),
            goals,
            haystack(pr, ev, state, extra),
            ctx.clock.now(),
        )
        if updated.matched_goals != ev.matched_goals or updated.total != ev.total:
            await ctx.store.save_evaluation(updated)


class ClassifyScan(Playbook):
    """Periodic scan that automatically keeps open PR classifications & topics fresh."""

    name = "classify_scan"
    triggers = ()
    tick_names = ("review_scan",)

    def key(self, event: Event) -> str:
        return f"classify_scan:{event.repo}:{event.id}"

    def accepts(self, event: Event, profile: RepoProfile | None) -> bool:
        return profile is not None and event.repo is not None

    async def run(self, ctx: PlaybookContext, event: Event) -> PlaybookResult:
        profile = ctx.require_profile()
        repo = profile.repo

        # Avoid piling up concurrent classify jobs for the same repo
        if await ctx.store.list_jobs(
            list(ACTIVE_STATUSES), repo=repo, playbooks=["classify"], limit=5
        ):
            return PlaybookResult(result={"skipped": "classify already active"})

        open_prs = [
            p
            for p in await ctx.store.list_snapshots(repo, open_only=True)
            if in_scope(p, profile)
        ]
        if not open_prs:
            return PlaybookResult(result={"skipped": "no open PRs"})

        taxonomy, _ = await resolve_taxonomy(ctx.knowledge, ctx.store, repo)
        if taxonomy is None:
            raw = await ctx.store.get_state(DISCOVER_TRIED_STATE.format(repo=repo))
            if isinstance(raw, str):
                try:
                    if ctx.clock.now() - datetime.fromisoformat(raw) < DISCOVER_RETRY:
                        return PlaybookResult(result={"skipped": "discover cooldown"})
                except ValueError:
                    pass
            return PlaybookResult(
                events=[
                    Event(
                        kind=EventKind.PR_CLASSIFY,
                        repo=repo,
                        payload={"mode": "discover", "classify_after": True},
                        source="scan",
                    )
                ],
                result={"triggered": "discover"},
            )

        existing = {c.number: c for c in await ctx.store.list_pr_classifications(repo)}
        missing = [
            p
            for p in open_prs
            if needs_reclassification(p, existing.get(p.number), taxonomy)
        ]
        if missing:
            return PlaybookResult(
                events=[
                    Event(
                        kind=EventKind.PR_CLASSIFY,
                        repo=repo,
                        payload={"mode": "batch"},
                        source="scan",
                    )
                ],
                result={"triggered": "batch", "unclassified": len(missing)},
            )

        # Periodic topic reconciliation & overlap detection every 24h when >= 3 open PRs
        if len(open_prs) >= 3:
            raw_rec = await ctx.store.get_state(LAST_RECONCILE_STATE.format(repo=repo))
            due = True
            if isinstance(raw_rec, str):
                try:
                    due = (
                        ctx.clock.now() - datetime.fromisoformat(raw_rec)
                        >= RECONCILE_INTERVAL
                    )
                except ValueError:
                    due = True
            if due:
                return PlaybookResult(
                    events=[
                        Event(
                            kind=EventKind.PR_CLASSIFY,
                            repo=repo,
                            payload={"mode": "reconcile"},
                            source="scan",
                        )
                    ],
                    result={"triggered": "reconcile"},
                )

        return PlaybookResult(result={"skipped": "up to date"})
