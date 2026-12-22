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

"""View rules and translations for the PR detail page (``ui/src/prActions.ts``)."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path
from urllib.parse import quote

import pytest

UI_SRC = Path(__file__).resolve().parents[1] / "ui" / "src"
PR_ACTIONS_TS = UI_SRC / "prActions.ts"


def _node_ts_argv() -> list[str] | None:
    node = shutil.which("node")
    if node is None:
        return None
    for flags in (
        ["--input-type=module-typescript"],
        ["--experimental-strip-types", "--input-type=module-typescript"],
    ):
        probe = subprocess.run(
            [node, *flags, "-e", "const x: number = 1; void x;"],
            capture_output=True,
            text=True,
        )
        if probe.returncode == 0:
            return [node, *flags]
    return None


def test_pr_actions_view_rules() -> None:
    argv = _node_ts_argv()
    if argv is None:
        pytest.skip("needs Node.js with TypeScript support")
    module_url = f"file://{quote(str(PR_ACTIONS_TS))}"
    script = f"""
import assert from "node:assert/strict";
import {{
  activePrActionPanel,
  agentName,
  canFixServicePrCi,
  describeRunCi,
  describeServicePrMerge,
  docsCheckLink,
  docsCheckUrl,
  fixableFindings,
  isDocsBuildPage,
  prMenuItems,
  resolveAgentChoices,
  resolvePrReviewButton,
  serviceNeedsPoll,
}} from {module_url!r};

assert.equal(agentName("claude-code"), "Claude Code");
assert.equal(agentName("gemini"), "Gemini CLI");
assert.equal(agentName("custom-cli"), "custom-cli");
assert.equal(agentName(null), "");

const agents = [
  {{ name: "claude-code", enabled: true, installed: true, usable: true, mine: null }},
  {{ name: "codex", enabled: true, installed: true, usable: false, mine: "sign-in" }},
  {{ name: "gemini", enabled: false, installed: true, usable: true, mine: null }},
  {{ name: "opencode", enabled: true, installed: false, usable: true, mine: null }},
  {{ name: "antigravity", enabled: true, installed: true, usable: true, mine: null }},
];
const routes = [
  {{ task: "review", primary: "claude-code", runs_on: "claude-code" }},
  {{ task: "verify", primary: "claude-code", runs_on: "antigravity" }},
];

// A user's own agent leads on interactive tasks when no personal default is set;
// choosing it explicitly collapses to "".
const reviewDefault = resolveAgentChoices("codex", "review", true, agents, routes);
assert.equal(reviewDefault.primary, "codex");
assert.equal(reviewDefault.primaryOnService, false);
assert.equal(reviewDefault.current, "");
assert.deepEqual(
  reviewDefault.others.map((a) => a.name),
  ["claude-code", "antigravity"],
);

// A personal default on the service's account wins over a configured personal agent.
const serviceDefault = resolveAgentChoices("antigravity", "review", true, agents, routes, {{
  agent: "antigravity",
  own: false,
}});
assert.equal(serviceDefault.primary, "antigravity");
assert.equal(serviceDefault.primaryOnService, true);
assert.equal(serviceDefault.current, "");
assert.deepEqual(
  serviceDefault.others.map((a) => a.name),
  ["claude-code", "codex"],
);
assert.equal(
  resolveAgentChoices("codex", "review", true, agents, routes, {{
    agent: "antigravity",
    own: false,
  }}).current,
  "codex",
);

// Choosing the service's account of an agent the user also runs on their own marks primaryOnService.
const sameAgentService = resolveAgentChoices(
  "",
  "review",
  true,
  [
    {{ name: "claude-code", enabled: true, installed: true, usable: true, mine: "api" }},
    {{ name: "antigravity", enabled: true, installed: true, usable: true, mine: null }},
  ],
  routes,
  {{ agent: "claude-code", own: false }},
);
assert.equal(sameAgentService.primary, "claude-code");
assert.equal(sameAgentService.primaryOnService, true);

// A personal default on the user's own account stays primary even when the service account is signed out.
const ownDefault = resolveAgentChoices("", "review", true, agents, routes, {{
  agent: "codex",
  own: true,
}});
assert.equal(ownDefault.primary, "codex");
assert.equal(ownDefault.primaryOnService, false);

// A personal default on a signed-out service agent falls back to the route, not personal agents.
const signedOutServiceDefault = resolveAgentChoices(
  "",
  "review",
  true,
  [
    {{ name: "claude-code", enabled: true, installed: true, usable: true, mine: null }},
    {{ name: "codex", enabled: true, installed: true, usable: false, mine: "sign-in" }},
    {{ name: "antigravity", enabled: true, installed: true, usable: false, mine: null }},
  ],
  routes,
  {{ agent: "antigravity", own: false }},
);
assert.equal(signedOutServiceDefault.primary, "claude-code");
assert.equal(signedOutServiceDefault.primaryOnService, false);

// A personal default pointing at a disabled agent, or own: true without a personal account,
// falls back to the user's own agents (matching AgentRouter.firsts).
assert.equal(
  resolveAgentChoices("", "review", true, agents, routes, {{ agent: "gemini", own: false }}).primary,
  "codex",
);
assert.equal(
  resolveAgentChoices("", "review", true, agents, routes, {{ agent: "antigravity", own: true }}).primary,
  "codex",
);

// Non-default usable agent stays selected; disabled remembered agent resets once loaded.
const explicit = resolveAgentChoices("antigravity", "review", true, agents, routes);
assert.equal(explicit.current, "antigravity");
assert.equal(resolveAgentChoices("gemini", "review", true, agents, routes).current, "");
assert.equal(resolveAgentChoices("gemini", "review", false, [], routes).current, "gemini");

// Verification keeps its configured route instead of switching to the user's own agent or personal default.
const verify = resolveAgentChoices("", "verify", true, agents, routes, {{
  agent: "claude-code",
  own: false,
}});
assert.equal(verify.primary, "antigravity");
assert.equal(verify.primaryOnService, false);

// Contextual CI hides "none", turns "passed" into a pill, and gates "approval" on canPush.
assert.deepEqual(describeRunCi("none", true), {{ inline: "none", actionable: false, disabled: true }});
assert.deepEqual(describeRunCi("passed", true), {{ inline: "pill", actionable: false, disabled: true }});
assert.deepEqual(describeRunCi("running", true), {{ inline: "running", actionable: false, disabled: true }});
assert.deepEqual(describeRunCi("approval", false), {{ inline: "button", actionable: true, disabled: true }});
assert.deepEqual(describeRunCi("approval", true), {{ inline: "button", actionable: true, disabled: false }});
assert.deepEqual(describeRunCi("gated", false), {{ inline: "button", actionable: true, disabled: false }});
assert.deepEqual(describeRunCi("failed", false), {{ inline: "button", actionable: true, disabled: false }});

// Actions menu items follow open/closed state, review findings, failed jobs, and CI state.
assert.deepEqual(
  prMenuItems({{ isOpen: true, hasReviewFindings: true, failedCount: 2, ciState: "failed" }}),
  ["fix", "change", "reproduce", "fix-ci", "run-ci", "merge-base"],
);
assert.deepEqual(
  prMenuItems({{ isOpen: false, hasReviewFindings: false, failedCount: 2, ciState: "passed" }}),
  ["reproduce"],
);
// An open PR is changed as the person describes, beside fixing a review's findings.
assert.deepEqual(
  prMenuItems({{ isOpen: true, hasReviewFindings: false, failedCount: 0, ciState: "none" }}),
  ["change", "reproduce", "merge-base"],
);

// A follow-up leaves its new findings and the earlier ones it does not mark resolved.
assert.equal(fixableFindings({{ findings: [{{ id: "F1" }}, {{ id: "F2" }}] }}), 2);
assert.equal(
  fixableFindings({{
    statuses: [{{ id: "F1", status: "resolved" }}, {{ id: "F2", status: "partial" }}, {{ id: "F3", status: "open" }}],
    new_findings: [{{ id: "F8" }}],
  }}),
  3,
);
assert.equal(fixableFindings({{ statuses: [{{ id: "F1", status: "resolved" }}], new_findings: [] }}), 0);
assert.equal(fixableFindings(undefined), 0);

// Live PR updates that invalidate an open inline form return the popover to the menu.
const closedClean = {{ isOpen: false, hasReviewFindings: false, failedCount: 0, ciState: "none" as const }};
assert.equal(activePrActionPanel("fix", closedClean), "menu");
assert.equal(activePrActionPanel("change", closedClean), "menu");
assert.equal(activePrActionPanel("fix-ci", closedClean), "menu");
assert.equal(activePrActionPanel("merge-base", closedClean), "menu");
assert.equal(activePrActionPanel("reproduce", closedClean), "reproduce");

// A docs build's check gives the PR page its Docs link: by its name, its workflow,
// or the host Read the Docs' details link points at; a docs check with no link does not.
const docs = [
  {{ name: "unit", workflow: "CI", details_url: "https://ci.test/runs/1" }},
  {{ name: "docs/readthedocs.org:widget", workflow: "docs", details_url: "https://readthedocs.org/projects/widget/builds/7" }},
];
assert.equal(docsCheckUrl(docs), "https://readthedocs.org/projects/widget/builds/7");
assert.equal(docsCheckUrl([{{ name: "build-preview", details_url: "https://docs.test/pr/42" }}]), "https://docs.test/pr/42");
assert.equal(docsCheckUrl([{{ name: "preview", details_url: "https://widget.readthedocs.io/en/pr-42/" }}]), "https://widget.readthedocs.io/en/pr-42/");
assert.equal(docsCheckUrl([{{ name: "preview", details_url: "https://widget--42.org.readthedocs.build/en/42/" }}]), "https://widget--42.org.readthedocs.build/en/42/");
assert.equal(docsCheckUrl([{{ name: "docs", details_url: null }}]), null);
assert.equal(docsCheckUrl([{{ name: "unit", details_url: "https://ci.test/runs/1" }}]), null);
assert.equal(docsCheckUrl([]), null);

// Built docs previews always beat in-progress/failed build pages, even if the build page comes first.
assert.equal(isDocsBuildPage("https://app.readthedocs.org/projects/widget/builds/123/"), true);
assert.equal(isDocsBuildPage("https://widget--42.org.readthedocs.build/en/42/"), false);
const mixed = [
  {{ name: "docs/readthedocs.org:widget-cn", status: "in_progress", conclusion: null, details_url: "https://app.readthedocs.org/projects/widget-cn/builds/99/" }},
  {{ name: "docs/readthedocs.org:widget", status: "completed", conclusion: "success", details_url: "https://widget--42.org.readthedocs.build/en/42/" }},
];
assert.deepEqual(docsCheckLink(mixed, "zh"), {{
  url: "https://widget--42.org.readthedocs.build/en/42/",
  kind: "preview",
  state: "ready",
  name: "docs/readthedocs.org:widget",
}});

// When both EN and ZH previews are built, follow the dashboard language.
const both = [
  {{ name: "docs/readthedocs.org:widget", status: "completed", conclusion: "success", details_url: "https://widget--42.org.readthedocs.build/en/42/" }},
  {{ name: "docs/readthedocs.org:widget-cn", status: "completed", conclusion: "success", details_url: "https://widget--42.org.readthedocs.build/zh-cn/42/" }},
];
assert.equal(docsCheckUrl(both, "en"), "https://widget--42.org.readthedocs.build/en/42/");
assert.equal(docsCheckUrl(both, "zh"), "https://widget--42.org.readthedocs.build/zh-cn/42/");

// When only build pages exist, label them honestly as running or failed builds.
assert.deepEqual(
  docsCheckLink([
    {{ name: "docs/readthedocs.org:widget", status: "completed", conclusion: "failure", details_url: "https://app.readthedocs.org/projects/widget/builds/10/" }},
  ]),
  {{
    url: "https://app.readthedocs.org/projects/widget/builds/10/",
    kind: "build",
    state: "failed",
    name: "docs/readthedocs.org:widget",
  }},
);
assert.deepEqual(
  docsCheckLink([
    {{ name: "docs/readthedocs.org:widget", status: "in_progress", conclusion: null, details_url: "https://app.readthedocs.org/projects/widget/builds/11/" }},
  ]),
  {{
    url: "https://app.readthedocs.org/projects/widget/builds/11/",
    kind: "build",
    state: "running",
    name: "docs/readthedocs.org:widget",
  }},
);

// Self-improvement PRs are only ready to merge when clean and CI passed.
assert.deepEqual(
  describeServicePrMerge({{ conflicting: false, ci_status: "passed", ready_to_merge: true }}),
  {{
    ready: true,
    conflicting: false,
    ciStatus: "passed",
    ciPill: "passing",
    ciLabel: "CI passed",
    reasonKey: null,
    checkNames: [],
  }},
);
assert.deepEqual(
  describeServicePrMerge({{ conflicting: false, ci_status: "failed", ci_failed: ["Tests and Ruff"], ready_to_merge: false }}),
  {{
    ready: false,
    conflicting: false,
    ciStatus: "failed",
    ciPill: "failed",
    ciLabel: "CI failed",
    reasonKey: "CI checks failed",
    checkNames: ["Tests and Ruff"],
  }},
);
assert.deepEqual(
  describeServicePrMerge({{ conflicting: false, ci_status: "pending", ci_running: ["Tests and Ruff"], ready_to_merge: false }}),
  {{
    ready: false,
    conflicting: false,
    ciStatus: "pending",
    ciPill: "running",
    ciLabel: "CI running",
    reasonKey: "CI checks are still running",
    checkNames: ["Tests and Ruff"],
  }},
);
assert.deepEqual(
  describeServicePrMerge({{ conflicting: false, ci_status: "unknown", ready_to_merge: false }}),
  {{
    ready: false,
    conflicting: false,
    ciStatus: "unknown",
    ciPill: "pending",
    ciLabel: "CI not passed",
    reasonKey: "Waiting for CI checks to pass",
    checkNames: [],
  }},
);
assert.equal(
  describeServicePrMerge({{ conflicting: true, ci_status: "passed", ready_to_merge: false }}).ready,
  false,
);
assert.equal(
  canFixServicePrCi(describeServicePrMerge({{ conflicting: false, ci_status: "failed", ci_failed: ["Tests and Ruff"], ready_to_merge: false }})),
  true,
);
assert.equal(
  canFixServicePrCi(describeServicePrMerge({{ conflicting: false, ci_status: "passed", ready_to_merge: true }})),
  false,
);
assert.equal(
  canFixServicePrCi(describeServicePrMerge({{ conflicting: false, ci_status: "pending", ci_running: ["Tests and Ruff"], ready_to_merge: false }})),
  false,
);
assert.equal(
  canFixServicePrCi(describeServicePrMerge({{ conflicting: false, ci_status: "failed", ci_failed: [], ready_to_merge: false }})),
  false,
);

// Service status auto-polls while any self-improvement PR has running CI or pending mergeable status.
assert.equal(serviceNeedsPoll(undefined), false);
assert.equal(serviceNeedsPoll([]), false);
assert.equal(
  serviceNeedsPoll([{{ self_improvement: true, ci_status: "passed", mergeable: "MERGEABLE" }}]),
  false,
);
assert.equal(
  serviceNeedsPoll([{{ self_improvement: true, ci_status: "failed", mergeable: "CONFLICTING" }}]),
  false,
);
assert.equal(
  serviceNeedsPoll([{{ self_improvement: true, ci_status: "pending", mergeable: "MERGEABLE" }}]),
  true,
);
assert.equal(
  serviceNeedsPoll([{{ self_improvement: true, ci_status: "unknown", ci_running: ["Tests"], mergeable: "MERGEABLE" }}]),
  true,
);
assert.equal(
  serviceNeedsPoll([{{ self_improvement: true, ci_status: "passed", mergeable: "UNKNOWN" }}]),
  true,
);
assert.equal(
  serviceNeedsPoll([{{ self_improvement: false, ci_status: "pending", mergeable: "UNKNOWN" }}]),
  false,
);

// PR page Review split-button unlocks when another person is reviewing or when switching agents.
assert.deepEqual(resolvePrReviewButton([], "walt", "codex"), {{
  mode: "start",
  myJob: null,
  otherJob: null,
  freshOnStart: false,
}});
const mariaCodex = {{ id: "j1", playbook: "review", status: "running", by: "maria", agent: "codex" }};
const waltCodex = {{ id: "j2", playbook: "review", status: "running", by: "walt", agent: "codex" }};
const serviceCodex = {{ id: "j3", playbook: "followup", status: "queued", by: null, agent: "codex" }};
const fixJob = {{ id: "j4", playbook: "fix", status: "running", by: "walt", agent: "codex" }};
const pausedJob = {{ id: "j5", playbook: "review", status: "paused", by: "walt", agent: "codex" }};
const forkedJob = {{ id: "j6", playbook: "review", status: "running", by: "walt", agent: "codex", forked_from: {{ job: "j1" }} }};

// Non-review, paused, and forked jobs never lock the Review button.
assert.deepEqual(resolvePrReviewButton([fixJob, pausedJob, forkedJob], "walt", "codex"), {{
  mode: "start",
  myJob: null,
  otherJob: null,
  freshOnStart: false,
}});
// Someone else reviewing with the SAME agent leaves the button actionable with freshOnStart=true.
assert.deepEqual(resolvePrReviewButton([mariaCodex], "walt", "codex"), {{
  mode: "start",
  myJob: null,
  otherJob: mariaCodex,
  freshOnStart: true,
}});
// Service automatic review on the SAME agent also allows starting my own fresh review.
assert.deepEqual(resolvePrReviewButton([serviceCodex], "walt", "codex"), {{
  mode: "start",
  myJob: null,
  otherJob: serviceCodex,
  freshOnStart: true,
}});
// Someone else reviewing with a DIFFERENT agent stays actionable without needing fresh=true.
assert.deepEqual(resolvePrReviewButton([mariaCodex], "walt", "claude-code"), {{
  mode: "start",
  myJob: null,
  otherJob: mariaCodex,
  freshOnStart: false,
}});
// My own running review with the SAME agent switches the button to watch mode.
assert.deepEqual(resolvePrReviewButton([mariaCodex, waltCodex], "walt", "codex"), {{
  mode: "watch",
  myJob: waltCodex,
  otherJob: mariaCodex,
  freshOnStart: false,
}});
// Switching to a DIFFERENT agent while my own review runs unlocks the button to start in parallel.
assert.deepEqual(resolvePrReviewButton([waltCodex], "walt", "claude-code"), {{
  mode: "start",
  myJob: null,
  otherJob: waltCodex,
  freshOnStart: false,
}});
"""
    proc = subprocess.run([*argv, "-e", script], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_pr_page_translations_cover_every_literal_key() -> None:
    i18n_src = (UI_SRC / "i18n.tsx").read_text(encoding="utf-8")
    zh_keys = {
        (m.group(1) if m.group(1) is not None else m.group(2)).replace('\\"', '"')
        for m in re.finditer(
            r'^\s*(?:"((?:\\.|[^"\\])*)"|([A-Za-z_][A-Za-z0-9_]*))\s*:\s*"(?:\\.|[^"\\])+"',
            i18n_src,
            re.MULTILINE,
        )
    }
    for required in (
        "Actions",
        "More actions",
        "Back",
        "People",
        "Open on GitHub",
        "Open on GitLab",
        "CI failed",
        "CI not passed",
        "CI checks failed",
        "CI checks are still running",
        "Waiting for CI checks to pass",
        "Push the fix",
        "Pushes a fix onto the PR's branch",
        "Service PR updates to approve",
        "Refresh",
        "Refreshing…",
        "Read the service repository's PRs and commits from GitHub now",
        "Service status refreshed",
        "Could not refresh service status",
    ):
        assert required in zh_keys

    missing: list[str] = []
    for rel in (
        "pages/Pr.tsx",
        "pages/Chat.tsx",
        "assignees.tsx",
        "proposal.tsx",
        "reproduce.tsx",
        "fixCi.tsx",
        "agentPicker.tsx",
        "agent.tsx",
        "reviewTalk.tsx",
        "people.tsx",
    ):
        src = (UI_SRC / rel).read_text(encoding="utf-8")
        for m in re.finditer(r'\bt\(\s*"((?:\\.|[^"\\])*)"\s*\)', src):
            key = m.group(1).replace('\\"', '"')
            if key not in zh_keys:
                missing.append(f"{rel}: {key}")
    assert missing == []
