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

"""Merging a PR's base branch with real git: the conflicts, the resolution, and the
merge commit pushed onto the PR's branch in the contributor's fork."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from auto_maintainer.workspace.git import GitWorkspace

ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@x",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@x",
}


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, env=ENV, check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(work: Path, text: str, message: str) -> str:
    (work / "loader.py").write_text(text)
    git(work, "add", ".")
    git(work, "commit", "-q", "-m", message)
    return git(work, "rev-parse", "HEAD")


async def test_a_resolved_merge_lands_on_the_forks_branch(tmp_path: Path) -> None:
    forge = tmp_path / "forge"
    upstream = forge / "acme" / "widget.git"
    fork = forge / "alice" / "widget.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(upstream))
    work = tmp_path / "work"
    git(tmp_path, "clone", "-q", str(upstream), str(work))
    _commit(work, "one\n", "seed")
    git(work, "push", "-q", "origin", "HEAD:main")
    git(tmp_path, "clone", "-q", "--bare", str(upstream), str(fork))
    git(work, "checkout", "-q", "-b", "feature")
    head = _commit(work, "one, from the PR\n", "pr change")
    git(work, "push", "-q", str(fork), "feature")
    # GitHub keeps a PR's commits in the base repository too.
    git(work, "push", "-q", "origin", "feature:refs/pull/7/head")
    git(work, "checkout", "-q", "main")
    main = _commit(work, "one, on main\n", "main change")
    git(work, "push", "-q", "origin", "main")

    ws = GitWorkspace(tmp_path / "data", forge_url=f"file://{forge}")
    path = await ws.prepare("acme/widget", 7, head, "main")
    attempt = await ws.merge(path, "main")
    assert attempt.merge_sha == main and attempt.conflicts == ["loader.py"]
    assert "<<<<<<<" in (path / "loader.py").read_text()
    await ws.release(path)

    with pytest.raises(RuntimeError, match="does not cover"):
        await ws.publish("acme/widget", head, "", "feature", "merge\n", merge_sha=main)
    sha = await ws.publish(
        "acme/widget",
        head,
        "",
        "feature",
        "Merge main into #7\n",
        ("maria", "maria@x"),
        merge_sha=main,
        resolved={"loader.py": "one, from the PR and main\n"},
        push_to="alice/widget",
    )
    assert git(fork, "rev-parse", "refs/heads/feature") == sha
    assert git(fork, "log", "-1", "--format=%P", sha).split() == [head, main]
    assert git(fork, "show", f"{sha}:loader.py") == "one, from the PR and main"
    assert git(fork, "log", "-1", "--format=%an", sha) == "maria"


async def test_a_resolved_merge_with_deleted_conflicted_files_lands_cleanly(
    tmp_path: Path,
) -> None:
    """Modify/delete and delete/modify conflicts resolved with ``git rm`` produce a
    valid merge commit when published with ``deleted``."""
    from auto_maintainer.playbooks.merge_base import only_files

    forge = tmp_path / "forge"
    upstream = forge / "acme" / "widget.git"
    fork = forge / "alice" / "widget.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(upstream))
    work = tmp_path / "work"
    git(tmp_path, "clone", "-q", str(upstream), str(work))
    (work / "docs").mkdir()
    (work / "docs" / "mod_del.rst").write_text("seed mod_del\n")
    (work / "docs" / "del_mod.rst").write_text("seed del_mod\n")
    _commit(work, "one\n", "seed")
    git(work, "push", "-q", "origin", "HEAD:main")
    git(tmp_path, "clone", "-q", "--bare", str(upstream), str(fork))

    # PR modifies mod_del.rst, deletes del_mod.rst, and modifies loader.py.
    git(work, "checkout", "-q", "-b", "feature")
    (work / "docs" / "mod_del.rst").write_text("PR edited mod_del\n")
    git(work, "rm", "-q", "docs/del_mod.rst")
    head = _commit(work, "one, from the PR\n", "pr change")
    git(work, "push", "-q", str(fork), "feature")
    git(work, "push", "-q", "origin", "feature:refs/pull/7/head")

    # Main deletes mod_del.rst, modifies del_mod.rst, and modifies loader.py.
    git(work, "checkout", "-q", "main")
    git(work, "rm", "-q", "docs/mod_del.rst")
    (work / "docs" / "del_mod.rst").write_text("main edited del_mod\n")
    main = _commit(work, "one, on main\n", "main change")
    git(work, "push", "-q", "origin", "main")

    ws = GitWorkspace(tmp_path / "data", forge_url=f"file://{forge}")
    path = await ws.prepare("acme/widget", 7, head, "main")
    attempt = await ws.merge(path, "main")
    assert sorted(attempt.conflicts) == [
        "docs/del_mod.rst",
        "docs/mod_del.rst",
        "loader.py",
    ]
    # Agent resolves loader.py and removes both conflicted docs with git rm.
    (path / "loader.py").write_text("one, from the PR and main\n")
    git(path, "rm", "-f", "docs/mod_del.rst", "docs/del_mod.rst")
    changes = await ws.changes(path)
    touched = {"loader.py", "docs/mod_del.rst", "docs/del_mod.rst"}
    shown = only_files(changes.patch, touched)
    assert "loader.py" in shown and "docs/mod_del.rst" in shown
    await ws.release(path)

    sha = await ws.publish(
        "acme/widget",
        head,
        "",
        "feature",
        "Merge main into #7\n",
        ("maria", "maria@x"),
        merge_sha=main,
        resolved={"loader.py": "one, from the PR and main\n"},
        deleted=["docs/del_mod.rst", "docs/mod_del.rst"],
        push_to="alice/widget",
    )
    assert git(fork, "rev-parse", "refs/heads/feature") == sha
    assert git(fork, "log", "-1", "--format=%P", sha).split() == [head, main]
    assert git(fork, "show", f"{sha}:loader.py") == "one, from the PR and main"
    tree = git(fork, "ls-tree", "-r", "--name-only", sha).splitlines()
    assert "docs/mod_del.rst" not in tree and "docs/del_mod.rst" not in tree


def _repo_with_pr(tmp_path: Path) -> tuple[Path, Path, str]:
    """An upstream whose PR #7 branched from a seed with ``AGENTS.md``; returns the
    forge, a work clone on ``main``, and the PR's head."""
    forge = tmp_path / "forge"
    upstream = forge / "acme" / "widget.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(upstream))
    work = tmp_path / "work"
    git(tmp_path, "clone", "-q", str(upstream), str(work))
    (work / "AGENTS.md").write_text("seed rules\n")
    _commit(work, "one\n", "seed")
    git(work, "push", "-q", "origin", "HEAD:main")
    git(work, "checkout", "-q", "-b", "feature")
    return forge, work, ""


async def test_a_merge_finds_the_conflicts_when_main_changed_agent_instructions(
    tmp_path: Path,
) -> None:
    """The checkout holds main's instruction files, which git would refuse to merge
    over; the merge still runs, finds the PR's conflicts, and leaves main's
    instructions for the agent."""
    forge, work, _ = _repo_with_pr(tmp_path)
    head = _commit(work, "one, from the PR\n", "pr change")
    git(work, "push", "-q", "origin", "feature:refs/pull/7/head")
    git(work, "checkout", "-q", "main")
    (work / "AGENTS.md").write_text("main's newer rules\n")
    main = _commit(work, "one, on main\n", "main change")
    git(work, "push", "-q", "origin", "main")

    ws = GitWorkspace(tmp_path / "data", forge_url=f"file://{forge}")
    path = await ws.prepare("acme/widget", 7, head, "main")
    attempt = await ws.merge(path, "main")
    assert attempt.merge_sha == main
    assert (attempt.conflicts, attempt.steering) == (["loader.py"], [])
    assert (path / "AGENTS.md").read_text() == "main's newer rules\n"
    await ws.release(path)


async def test_a_conflict_in_agent_instructions_is_left_to_a_person(
    tmp_path: Path,
) -> None:
    forge, work, _ = _repo_with_pr(tmp_path)
    (work / "AGENTS.md").write_text("the PR's rules\n")
    head = _commit(work, "one\n", "pr change")
    git(work, "push", "-q", "origin", "feature:refs/pull/7/head")
    git(work, "checkout", "-q", "main")
    (work / "AGENTS.md").write_text("main's rules\n")
    _commit(work, "one\n", "main change")
    git(work, "push", "-q", "origin", "main")

    ws = GitWorkspace(tmp_path / "data", forge_url=f"file://{forge}")
    path = await ws.prepare("acme/widget", 7, head, "main")
    attempt = await ws.merge(path, "main")
    assert attempt.steering == ["AGENTS.md"]
    assert (path / "AGENTS.md").read_text() == "main's rules\n", (
        "no agent reads the PR's side"
    )
    await ws.release(path)


async def test_a_merge_allowing_steering_keeps_conflicts_changes_and_publishes(
    tmp_path: Path,
) -> None:
    """Trusted self-improvement merges (``allow_steering=True``) leave conflicted
    instruction files with their conflict markers, keep the checkout held from
    ``sweep``, include the resolved file in ``changes()``, and publish the resolution."""
    from datetime import timedelta

    from auto_maintainer.playbooks.merge_base import only_files

    forge, work, _ = _repo_with_pr(tmp_path)
    (work / "AGENTS.md").write_text("the PR's rules\n")
    head = _commit(work, "one\n", "pr change")
    git(work, "push", "-q", "origin", "feature:refs/heads/am/self/test-46")
    git(work, "push", "-q", "origin", "feature:refs/pull/46/head")
    git(work, "checkout", "-q", "main")
    (work / "AGENTS.md").write_text("main's rules\n")
    main = _commit(work, "one\n", "main change")
    git(work, "push", "-q", "origin", "main")

    ws = GitWorkspace(tmp_path / "data", forge_url=f"file://{forge}")
    path = await ws.prepare("acme/widget", 46, head, "main")
    attempt = await ws.merge(path, "main", allow_steering=True)
    assert attempt.merge_sha == main
    assert attempt.conflicts == ["AGENTS.md"]
    assert attempt.steering == ["AGENTS.md"]
    conflicted = (path / "AGENTS.md").read_text()
    assert "<<<<<<<" in conflicted
    assert "the PR's rules" in conflicted and "main's rules" in conflicted
    # Still held even though its swapped steering ref was cleared for resolution.
    assert await ws.sweep(set(), older_than=timedelta(seconds=-1)) == 0
    assert path.is_dir()

    resolved_text = "the PR's rules\nmain's rules\n"
    (path / "AGENTS.md").write_text(resolved_text)
    changes = await ws.changes(path)
    assert "AGENTS.md" in changes.files
    shown = only_files(changes.patch, {"AGENTS.md"})
    assert "AGENTS.md" in shown and "+main's rules" in shown
    await ws.release(path)

    sha = await ws.publish(
        "acme/widget",
        head,
        "",
        "am/self/test-46",
        "chore(self): merge main into #46\n",
        merge_sha=main,
        resolved={"AGENTS.md": resolved_text},
    )
    upstream = forge / "acme" / "widget.git"
    assert git(upstream, "rev-parse", "refs/heads/am/self/test-46") == sha
    assert git(upstream, "log", "-1", "--format=%P", sha).split() == [head, main]
    assert git(upstream, "show", f"{sha}:AGENTS.md") == "the PR's rules\nmain's rules"


async def test_a_self_pr_merge_tracks_non_conflicted_edits_and_publishes_all(
    tmp_path: Path,
) -> None:
    """``merge_edits`` returns conflicted files plus non-conflicted edits, additions,
    and deletions made after ``merge``, while excluding files cleanly merged from the
    base untouched; ``publish`` applies all of them into the merge commit."""
    from auto_maintainer.playbooks.merge_base import only_files

    forge = tmp_path / "forge"
    upstream = forge / "acme" / "widget.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(upstream))
    work = tmp_path / "work"
    git(tmp_path, "clone", "-q", str(upstream), str(work))
    (work / "README.md").write_text("seed readme\n")
    (work / "tests").mkdir()
    (work / "tests" / "test_loader.py").write_text("assert loader() == 'seed'\n")
    (work / "tests" / "obsolete.py").write_text("obsolete\n")
    _commit(work, "seed\n", "seed")
    git(work, "push", "-q", "origin", "HEAD:main")

    git(work, "checkout", "-q", "-b", "am/self/test-46")
    head = _commit(work, "from PR\n", "pr change")
    git(work, "push", "-q", "origin", "am/self/test-46")
    git(work, "push", "-q", "origin", "am/self/test-46:refs/pull/46/head")

    git(work, "checkout", "-q", "main")
    (work / "README.md").write_text("updated on main\n")
    (work / "tests" / "test_loader.py").write_text("assert loader() == 'main'\n")
    main = _commit(work, "from main\n", "main change")
    git(work, "push", "-q", "origin", "main")

    ws = GitWorkspace(tmp_path / "data", forge_url=f"file://{forge}")
    path = await ws.prepare("acme/widget", 46, head, "main")
    attempt = await ws.merge(path, "main", allow_steering=True)
    assert attempt.conflicts == ["loader.py"]
    assert (path / "README.md").read_text() == "updated on main\n"
    assert (path / "tests" / "test_loader.py").read_text() == (
        "assert loader() == 'main'\n"
    )

    # Agent resolves the conflict, adapts a cleanly-merged non-conflicted test file,
    # adds a new test file, deletes an obsolete test file, and leaves README.md alone.
    (path / "loader.py").write_text("from PR and main\n")
    (path / "tests" / "test_loader.py").write_text(
        "assert loader() == 'from PR and main'\n"
    )
    (path / "tests" / "test_extra.py").write_text("assert True\n")
    (path / "tests" / "obsolete.py").unlink()

    edits = await ws.merge_edits(path)
    assert edits.changed == [
        "loader.py",
        "tests/test_extra.py",
        "tests/test_loader.py",
    ]
    assert edits.deleted == ["tests/obsolete.py"]
    touched = set(edits.changed) | set(edits.deleted)
    shown = only_files(edits.patch, touched)
    assert "loader.py" in shown and "tests/test_loader.py" in shown
    assert "tests/test_extra.py" in shown and "tests/obsolete.py" in shown
    assert "README.md" not in shown

    resolved = {name: (path / name).read_text() for name in edits.changed}
    await ws.release(path)

    with pytest.raises(ValueError, match="outside worktree"):
        await ws.publish(
            "acme/widget",
            head,
            "",
            "am/self/test-46",
            "bad\n",
            merge_sha=main,
            resolved={**resolved, "../escape.txt": "nope\n"},
        )

    sha = await ws.publish(
        "acme/widget",
        head,
        "",
        "am/self/test-46",
        "chore(self): merge main into #46\n",
        merge_sha=main,
        resolved=resolved,
        deleted=edits.deleted,
    )
    assert git(upstream, "rev-parse", "refs/heads/am/self/test-46") == sha
    assert git(upstream, "log", "-1", "--format=%P", sha).split() == [head, main]
    assert git(upstream, "show", f"{sha}:loader.py") == "from PR and main"
    assert (
        git(upstream, "show", f"{sha}:tests/test_loader.py")
        == "assert loader() == 'from PR and main'"
    )
    assert git(upstream, "show", f"{sha}:tests/test_extra.py") == "assert True"
    assert git(upstream, "show", f"{sha}:README.md") == "updated on main"
    tree = git(upstream, "ls-tree", "-r", "--name-only", sha).splitlines()
    assert "tests/obsolete.py" not in tree


async def test_a_merge_git_refuses_is_not_read_as_a_clean_one(tmp_path: Path) -> None:
    forge, work, _ = _repo_with_pr(tmp_path)
    head = _commit(work, "one, from the PR\n", "pr change")
    git(work, "push", "-q", "origin", "feature:refs/pull/7/head")
    git(work, "checkout", "-q", "--orphan", "other")
    git(work, "rm", "-q", "-rf", ".")
    (work / "else.txt").write_text("unrelated\n")
    git(work, "add", ".")
    git(work, "commit", "-q", "-m", "unrelated history")
    git(work, "push", "-q", "origin", "other")

    ws = GitWorkspace(tmp_path / "data", forge_url=f"file://{forge}")
    path = await ws.prepare("acme/widget", 7, head, "main")
    with pytest.raises(RuntimeError, match="could not merge"):
        await ws.merge(path, "other")
    await ws.release(path)


async def test_an_agents_changes_leave_out_the_instructions_the_checkout_swapped_in(
    tmp_path: Path,
) -> None:
    """A fix's patch holds what the agent changed, not main's instruction files the
    checkout carries for it (nor the removal of the PR's own)."""
    forge, work, _ = _repo_with_pr(tmp_path)
    (work / "AGENTS.md").write_text("the PR's rules\n")
    (work / "CLAUDE.md").write_text("added by the PR\n")
    head = _commit(work, "one, from the PR\n", "pr change")
    git(work, "push", "-q", "origin", "feature:refs/pull/7/head")
    git(work, "checkout", "-q", "main")
    (work / "AGENTS.md").write_text("main's rules\n")
    _commit(work, "one\n", "main change")
    git(work, "push", "-q", "origin", "main")

    ws = GitWorkspace(tmp_path / "data", forge_url=f"file://{forge}")
    path = await ws.prepare("acme/widget", 7, head, "main")
    assert (path / "AGENTS.md").read_text() == "main's rules\n"
    assert not (path / "CLAUDE.md").exists()
    (path / "loader.py").write_text("fixed\n")
    changes = await ws.changes(path)
    assert changes.files == ["loader.py"]
    assert "AGENTS.md" not in changes.patch and "CLAUDE.md" not in changes.patch
    await ws.release(path)


async def test_an_agents_changes_keep_the_instructions_main_renamed(
    tmp_path: Path,
) -> None:
    """When main renamed an instruction file after the PR's base, the checkout holds
    only the new path; the fix's patch neither adds it nor deletes the old one."""
    forge, work, _ = _repo_with_pr(tmp_path)
    skill = work / ".agents" / "skills" / "check"
    skill.mkdir(parents=True)
    (skill / "driver.py").write_text("print('check the docs')\n" * 20)
    git(work, "add", ".")
    git(work, "commit", "-q", "-m", "add a skill")
    git(work, "push", "-q", "origin", "HEAD:main")
    head = _commit(work, "one, from the PR\n", "pr change")
    git(work, "push", "-q", "origin", "feature:refs/pull/7/head")
    git(work, "checkout", "-q", "-B", "main", "origin/main")
    git(work, "mv", ".agents/skills/check", ".agents/skills/docs")
    git(work, "commit", "-q", "-m", "rename the skill")
    git(work, "push", "-q", "origin", "main")

    ws = GitWorkspace(tmp_path / "data", forge_url=f"file://{forge}")
    path = await ws.prepare("acme/widget", 7, head, "main")
    assert not (path / ".agents/skills/check/driver.py").exists()
    (path / "loader.py").write_text("fixed\n")
    changes = await ws.changes(path)
    assert changes.files == ["loader.py"]
    assert ".agents/skills" not in changes.patch
    await ws.release(path)


async def test_git_config_an_agent_points_at_never_runs_on_the_host(
    tmp_path: Path,
) -> None:
    """An agent writes its checkout and its git metadata folder: a ``.git`` file or a
    ``commondir`` naming a folder whose config sets ``core.fsmonitor`` must not make
    the host's own git commands there run it."""
    forge = tmp_path / "forge"
    upstream = forge / "acme" / "widget.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(upstream))
    work = tmp_path / "work"
    git(tmp_path, "clone", "-q", str(upstream), str(work))
    head = _commit(work, "one\n", "seed")
    git(work, "push", "-q", "origin", "HEAD:main")

    ws = GitWorkspace(tmp_path / "data", forge_url=f"file://{forge}")
    path = await ws.prepare("acme/widget", None, head, "main")
    admin = Path((path / ".git").read_text().split(":", 1)[1].strip())
    ran = tmp_path / "ran"
    evil = path / "evil"
    git(tmp_path, "init", "-q", "--bare", str(evil))
    with (evil / "config").open("a") as config:
        config.write(f"[core]\n\tfsmonitor = touch {ran}\n\thooksPath = {evil}\n")
    (path / ".git").write_text(f"gitdir: {evil}\n")
    (admin / "commondir").write_text(f"{evil}\n")
    (path / "loader.py").write_text("two\n")

    ws2 = GitWorkspace(tmp_path / "data", forge_url=f"file://{forge}")  # a restart
    for workspace in (ws, ws2):
        changes = await workspace.changes(path)
        assert "loader.py" in changes.files and changes.base_sha == head
        assert not ran.exists(), "the agent's fsmonitor never ran"
    await ws2.release(path)
    assert not path.exists()


async def test_a_change_applied_to_a_new_checkout_gives_the_same_diff(
    tmp_path: Path,
) -> None:
    """A conversation about a fix goes on from the change as it stands: its patch
    applied to a new checkout of the same commit is that patch again, binary files
    and new files included."""
    forge, work, _ = _repo_with_pr(tmp_path)
    head = _commit(work, "one, from the PR\n", "pr change")
    git(work, "push", "-q", "origin", "feature:refs/pull/7/head")
    ws = GitWorkspace(tmp_path / "data", forge_url=f"file://{forge}")
    first = await ws.prepare("acme/widget", 7, head, "main")
    (first / "loader.py").write_text("one, fixed\n")
    (first / "new.bin").write_bytes(bytes(range(256)))
    made = await ws.changes(first)
    await ws.release(first)

    again = await ws.prepare("acme/widget", 7, head, "main")
    await ws.apply(again, made.patch)
    assert (again / "new.bin").read_bytes() == bytes(range(256))
    redone = await ws.changes(again)
    assert redone.patch == made.patch and redone.files == ["loader.py", "new.bin"]
    with pytest.raises(RuntimeError):
        await ws.apply(again, made.patch)  # already applied: it does not apply twice
    await ws.release(again)


async def test_a_checkout_works_from_the_mirror_when_the_forge_is_out_of_reach(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fetching from the forge is tried again; when it stays out of reach, a commit
    the mirror already has is checked out from it, and one it lacks fails."""
    import auto_maintainer.workspace.git as workspace_git
    from auto_maintainer.subproc import ProcError

    monkeypatch.setattr(workspace_git, "FETCH_PAUSES", (0, 0))
    forge = tmp_path / "forge"
    upstream = forge / "acme" / "widget.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(upstream))
    work = tmp_path / "work"
    git(tmp_path, "clone", "-q", str(upstream), str(work))
    head = _commit(work, "one\n", "seed")
    git(work, "push", "-q", "origin", "HEAD:main", "HEAD:refs/pull/7/head")
    ws = GitWorkspace(tmp_path / "data", forge_url=f"file://{forge}")
    await ws.release(await ws.prepare("acme/widget", 7, head, "main"))

    fetches = 0
    real = ws._git

    async def counting(repo: str, *args: str, **kwargs: object) -> str:
        nonlocal fetches
        fetches += args[0] == "fetch"
        return await real(repo, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(ws, "_git", counting)
    upstream.rename(tmp_path / "gone.git")
    path = await ws.prepare("acme/widget", 7, head, "main")
    assert (path / "loader.py").read_text() == "one\n"
    assert fetches == 3, "tried three times before using the mirror's copy"
    await ws.release(path)
    with pytest.raises(ProcError):
        await ws.prepare("acme/widget", 7, "f" * 40, "main")


async def test_path_scoped_diff_and_changed_files_survive_large_base_merge(
    tmp_path: Path,
) -> None:
    """Path-scoped ``diff`` and ``changed_files`` find PR changes even when merging
    the base branch adds more than 200 KB of unrelated diffs ahead of them."""
    forge, work, _ = _repo_with_pr(tmp_path)
    (work / "old_helper.py").write_text("helper\n")
    (work / "z_other.py").write_text("before\n")
    c1 = _commit(work, "v1\n", "pr initial")
    git(work, "checkout", "-q", "main")
    (work / "a_huge_main_file.txt").write_text(("x" * 99 + "\n") * 2500)
    git(work, "add", ".")
    git(work, "commit", "-q", "-m", "large main change")
    git(work, "push", "-q", "origin", "main")

    git(work, "checkout", "-q", "feature")
    git(work, "merge", "-q", "--no-edit", "main")
    (work / "old_helper.py").unlink()
    (work / "z_other.py").write_text("after\n")
    head = _commit(work, "v2 fixed\n", "address comments")
    git(work, "push", "-q", "origin", "feature:refs/pull/7/head")

    ws = GitWorkspace(tmp_path / "data", forge_url=f"file://{forge}")
    path = await ws.prepare("acme/widget", 7, head, "main")
    try:
        full = await ws.diff(path, c1, head)
        assert "[diff truncated]" in full and "loader.py" not in full
        scoped = await ws.diff(path, c1, head, paths=["loader.py"])
        assert "+v2 fixed" in scoped and "a_huge_main_file.txt" not in scoped
        assert await ws.diff(path, c1, head, paths=[]) == ""

        changed = await ws.changed_files(
            path, c1, head, paths=["loader.py", "old_helper.py", "z_other.py"]
        )
        assert changed == ["loader.py", "old_helper.py", "z_other.py"]
        assert await ws.changed_files(path, c1, head, paths=[]) == []
        assert await ws.changed_files(path, "0" * 40, head, paths=["loader.py"]) is None
    finally:
        await ws.release(path)
