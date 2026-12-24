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

"""Tidying a repository's lessons with an agent (design 5.11): lessons are approved
one at a time, so a file collects repeats and lessons a later one replaced. Reviewers
talk about one file with an agent on the Lessons tab (``web/lessons_talk.py``): it
summarizes the file (repeats merged, related lessons under topics, each standing on
its own, nothing added, every dropped lesson listed with why) and revises it as they
ask. What it writes is a T2 memory change that never merges on its own: a maintainer
of the repository reads it on the tab and applies or discards it. A newer revision
replaces the draft that waits.
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from ..domain.lessons import LessonsFile, Section, parse, render
from ..domain.memory import MemoryChange, MemoryChangeState, repo_dir
from ..domain.ports import Store
from ..profiles.knowledge import LESSON_FILES
from .lessons import MAX_REVIEW_LESSONS, REVIEW_LESSONS_SCOPE

SUMMARY_TITLE = "lessons: summarize"
"""How the agent's drafts are titled, so the tab shows them as the agent's."""

READERS = {
    "review": "every review, follow-up, revision, and quality score",
    "priority": "priority scoring",
    "agent": "the agents' work in it (reviews, reproductions, fixes, CI diagnoses)",
}

TALK = (
    "You keep the {heading} of {repo}: rules its maintainers approved one at a time, "
    "which {readers} there reads. Its reviewers talk with you here to tidy them: "
    "summarize, reword, merge, regroup, add, or drop lessons. To summarize, rewrite "
    "them as one tidy list: merge lessons that say the same thing, put related "
    "lessons under short topics, and word each so it stands on its own. Keep every "
    "rule that still holds, with its specifics (paths, labels, numbers), and add none "
    "of your own unless a reviewer states one; drop a lesson only when another says "
    "it, a later one replaces it, or a reviewer asks, and list each dropped lesson "
    "with why. When your answer changes the lessons, return the whole list in "
    "`groups`; when it does not, leave `groups` null. Nothing applies until a "
    "maintainer applies your draft. {no_code} Write in {language}."
)

REVIEW_TALK = (
    "You keep the {heading} of {repo}: repo-wide review calibration rules that "
    "{readers} there reads. Its reviewers talk with you here to audit, prune, "
    "summarize, reword, merge, regroup, add, or drop lessons.\n\n"
    "{scope}\n\n"
    "When asked to summarize or audit:\n"
    "- Inspect the repository checkout in your working directory first — especially "
    "`AGENTS.md`, `CLAUDE.md`, and `.agents/skills/` (such as `review-pr/SKILL.md`) "
    "— to see what the repository already documents or enforces.\n"
    f"- Rewrite the file into a lean, high-signal list (target <= {MAX_REVIEW_LESSONS} "
    "bullets) grouped under short topics when helpful, wording each rule so it stands "
    "on its own. Add no new rules of your own unless a reviewer states one.\n"
    "- Actively drop (and list every dropped bullet in `dropped` with why and where "
    "it belongs instead):\n"
    "  1. Duplicates, near-duplicates, or superseded bullets.\n"
    "  2. Single-module, subsystem, or file-specific architecture, API, config, or "
    "validator conventions — tell the reviewer to move them into the repository's own "
    "`AGENTS.md` or `.agents/skills/`.\n"
    "  3. CLI, container, build, test-machine, or tooling workarounds — suggest "
    "moving them to `agent_lessons.md`.\n"
    "  4. Rules already covered by, or conflicting with, the repository's review "
    "skill (`SKILL.md`), `AGENTS.md`, or service code.\n"
    "  5. Generic truisms that bloat review prompts without changing behavior.\n"
    "- When your answer changes the lessons, return the whole revised list in "
    "`groups` (which may be `[]` if every bullet should be dropped, as long as "
    "`dropped` explains each); when it does not, leave `groups` null. Nothing applies "
    "until a maintainer applies your draft. {no_code} Write in {language}."
)


def talk_prompt(
    kind: str, *, heading: str, repo: str, no_code: str, language: str
) -> str:
    """System prompt for the Lessons tab conversation on ``kind``."""
    template = REVIEW_TALK if kind == "review" else TALK
    return template.format(
        heading=heading,
        repo=repo,
        readers=READERS[kind],
        scope=REVIEW_LESSONS_SCOPE,
        no_code=no_code,
        language=language,
    )


class LessonGroup(BaseModel):
    title: str = Field(
        "",
        description="A short topic for the lessons under it; empty for lessons that "
        "fit no topic.",
    )
    lessons: list[str] = Field(
        description="Each lesson as one or a few sentences that stand on their own; "
        "a lesson may keep a short numbered list."
    )


class DroppedLesson(BaseModel):
    lesson: str = Field(description="The lesson as the file has it.")
    why: str = Field(
        description=(
            "Why it was dropped (e.g. duplicate of another lesson, superseded, "
            "single-module detail that belongs in AGENTS.md / .agents/skills/, "
            "tool/container workaround that belongs in agent_lessons.md, already "
            "covered by or conflicts with the review skill, or asked by a reviewer)."
        )
    )


class LessonsTurn(BaseModel):
    """One answer in the conversation about a lessons file."""

    reply: str = Field(description="The answer to the newest message.")
    groups: list[LessonGroup] | None = Field(
        default=None,
        description="The whole revised list when this answer changes the lessons; "
        "null when they stay as they are.",
    )
    dropped: list[DroppedLesson] = Field(default_factory=list)


def lessons_path(repo: str, kind: str) -> str:
    return f"{repo_dir(repo)}/{LESSON_FILES[kind][0]}"


async def base_lessons(
    store: Store, memory_text: str, repo: str, kind: str
) -> tuple[LessonsFile, MemoryChange | None]:
    """What a revision builds on: the newest draft of the file that nobody approved
    yet, else the file as applied (``memory_text``); with that draft."""
    path, heading = lessons_path(repo, kind), LESSON_FILES[kind][1]
    for change in sorted(
        await store.list_memory_changes(MemoryChangeState.OPEN),
        key=lambda c: c.created_at,
        reverse=True,
    ):
        if change.files.get(path) is not None and not change.approvals:
            return parse(change.files[path] or "", heading), change
    return parse(memory_text, heading), None


def revised_lessons(current: LessonsFile, groups: list[LessonGroup]) -> LessonsFile:
    return LessonsFile(
        heading=current.heading,
        sections=[
            Section(title=g.title.strip(), items=[x for x in g.lessons if x.strip()])
            for g in groups
        ],
    )


def unchanged(current: LessonsFile, after: LessonsFile) -> bool:
    return render(current) == render(after)
