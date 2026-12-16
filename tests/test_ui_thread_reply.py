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

"""Identifying context extraction, wiring, and translations for ``thread.reply`` proposal cards."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from urllib.parse import quote

import pytest

UI_SRC = Path(__file__).resolve().parents[1] / "ui" / "src"
THREAD_TS = UI_SRC / "proposalThread.ts"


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


def test_thread_reply_context_rules() -> None:
    argv = _node_ts_argv()
    if argv is None:
        pytest.skip("needs Node.js with TypeScript support")
    module_url = f"file://{quote(str(THREAD_TS))}"
    script = f"""
import assert from "node:assert/strict";
import {{
  threadReplyContext,
  threadReplySearchText,
}} from {module_url!r};

// Non-thread.reply proposals produce null context and empty search text.
const reviewProp = {{
  action: {{ action: {{ kind: "review.post", discriminator: "F1", payload: {{ body: "LGTM" }} }} }},
}};
assert.equal(threadReplyContext(reviewProp), null);
assert.equal(threadReplySearchText(reviewProp), "");

// Multiple thread.reply proposals with identical bodies remain distinct via thread context.
const f1 = {{
  thread: {{
    comment_id: 4732244491,
    path: "rlinf/runner.py",
    line: 42,
    author: "rlinf-bot",
    excerpt: "**F1 · major · correctness: Missing lock**",
    url: "https://github.com/RLinf/RLinf/pull/1811#discussion_r4732244491",
  }},
  action: {{
    action: {{
      kind: "thread.reply",
      discriminator: "F1",
      payload: {{ comment_id: 4732244491, body: "Resolved in `83e14d8`." }},
    }},
  }},
}};
const f5 = {{
  thread: {{
    comment_id: 4732244498,
    path: "rlinf/worker.py",
    line: 108,
    author: "rlinf-bot",
    excerpt: "**F5 · minor · cleanup: Unused helper**",
    url: "https://github.com/RLinf/RLinf/pull/1811#discussion_r4732244498",
  }},
  action: {{
    action: {{
      kind: "thread.reply",
      discriminator: "F5",
      payload: {{ comment_id: 4732244498, body: "Resolved in `83e14d8`." }},
    }},
  }},
}};
assert.deepEqual(threadReplyContext(f1), {{
  finding: "F1",
  commentId: 4732244491,
  path: "rlinf/runner.py",
  line: 42,
  location: "rlinf/runner.py:42",
  author: "rlinf-bot",
  excerpt: "**F1 · major · correctness: Missing lock**",
  url: "https://github.com/RLinf/RLinf/pull/1811#discussion_r4732244491",
}});
assert.notEqual(threadReplyContext(f1)?.location, threadReplyContext(f5)?.location);
assert.match(threadReplySearchText(f5), /F5/);
assert.match(threadReplySearchText(f5), /rlinf\\/worker\\.py:108/);
assert.match(threadReplySearchText(f5), /#4732244498/);
assert.match(threadReplySearchText(f5), /Unused helper/);

// Falls back to payload fields when proposal.thread is absent, handles path without line,
// and drops non-http(s) URLs.
const payloadOnly = {{
  action: {{
    action: {{
      kind: "thread.reply",
      discriminator: "F6",
      payload: {{
        comment_id: 4732244500,
        body: "Resolved in `83e14d8`.",
        path: "rlinf/config.py",
        author: "alice",
        excerpt: "Validate batch size",
        url: "javascript:alert(1)",
      }},
    }},
  }},
}};
assert.deepEqual(threadReplyContext(payloadOnly), {{
  finding: "F6",
  commentId: 4732244500,
  path: "rlinf/config.py",
  line: null,
  location: "rlinf/config.py",
  author: "alice",
  excerpt: "Validate batch size",
  url: "",
}});

// Legacy proposals with only comment_id still resolve an identifier.
const legacy = {{
  action: {{
    action: {{
      kind: "thread.reply",
      discriminator: "",
      payload: {{ comment_id: 99, body: "Resolved." }},
    }},
  }},
}};
assert.deepEqual(threadReplyContext(legacy), {{
  finding: "",
  commentId: 99,
  path: "",
  line: null,
  location: "",
  author: "",
  excerpt: "",
  url: "",
}});
"""
    proc = subprocess.run([*argv, "-e", script], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_thread_reply_card_wiring_and_translations() -> None:
    i18n_src = (UI_SRC / "i18n.tsx").read_text(encoding="utf-8")
    zh_map: dict[str, str] = {}
    for m in re.finditer(
        r'^\s*(?:"((?:\\.|[^"\\])*)"|([A-Za-z_][A-Za-z0-9_]*))\s*:\s*"((?:\\.|[^"\\])+)"',
        i18n_src,
        re.MULTILINE,
    ):
        key = json.loads(f'"{m.group(1)}"') if m.group(1) is not None else m.group(2)
        zh_map[key] = json.loads(f'"{m.group(3)}"')

    for key in (
        "Replying to",
        "Comment",
        "Original comment",
        "Reply in threads",
        "Select all thread replies",
        "Select thread reply",
        "Posting…",
        "thread reply approved",
        "thread replies approved",
        "thread reply rejected",
        "thread replies rejected",
        "Some thread replies failed",
    ):
        assert key in zh_map, f"missing zh translation for {key!r}"

    proposal_src = (UI_SRC / "proposal.tsx").read_text(encoding="utf-8")
    card_src = proposal_src[
        proposal_src.index("export function ProposalCard") : proposal_src.index(
            "function KindBody"
        )
    ]
    header_idx = card_src.index('<div className="proposal"')
    collapsed_body_idx = card_src.index("{!collapsed && (", header_idx)
    ctx_idx = card_src.index('className="thread-reply-context"', collapsed_body_idx)
    compact_idx = card_src.index("{compact && !expanded ?", collapsed_body_idx)
    # Header carries the finding pill and collapsed location; the context box sits
    # inside {!collapsed} and ahead of {compact && !expanded ?} so both PR and Approvals
    # pages show which comment each thread.reply targets.
    assert "threadCtx?.finding" in card_src[header_idx:collapsed_body_idx]
    assert collapsed_body_idx < ctx_idx < compact_idx

    # Single thread.reply cards and ThreadReplyBatchCard both support posting as me or as service.
    assert (
        '"thread.reply"'
        in proposal_src[: proposal_src.index("export function ProposalCard")]
    )
    batch_src = proposal_src[
        proposal_src.index("export function ThreadReplyBatchCard") :
    ]
    assert "selectedThreadReplyIds" in batch_src
    assert "toggleAllThreadReplies" in batch_src
    assert "toggleThreadReplySelected" in batch_src
    assert 't("Post as me")' in batch_src
    assert 't("Post as the service account")' in batch_src
    assert "<RejectButton" in batch_src

    jobs_src = (UI_SRC / "jobs.tsx").read_text(encoding="utf-8")
    assert "groupThreadReplyProposals(drafts)" in jobs_src
    assert "groupThreadReplyProposals(produced)" in jobs_src
    assert "<ThreadReplyBatchCard" in jobs_src

    inbox_src = (UI_SRC / "pages" / "Inbox.tsx").read_text(encoding="utf-8")
    assert "threadReplySearchText(p)" in inbox_src
    assert "groupThreadReplyProposals(items)" in inbox_src
    assert "<ThreadReplyBatchCard" in inbox_src

    home_src = (UI_SRC / "pages" / "Home.tsx").read_text(encoding="utf-8")
    assert "groupThreadReplyProposals(" in home_src
    assert "<ThreadReplyBatchCard" in home_src


def test_thread_reply_batch_grouping_and_selection_rules() -> None:
    argv = _node_ts_argv()
    if argv is None:
        pytest.skip("needs Node.js with TypeScript support")
    module_url = f"file://{quote(str(THREAD_TS))}"
    script = f"""
import assert from "node:assert/strict";
import {{
  groupThreadReplyProposals,
  isDecidableThreadReply,
  selectedThreadReplyIds,
  toggleAllThreadReplies,
  toggleThreadReplySelected,
}} from {module_url!r};

const makeReply = (id: string, repo: string, number: number, opts: {{ state?: string; can_decide?: boolean; finding?: string }} = {{}}) => ({{
  id,
  state: opts.state ?? "pending",
  can_decide: opts.can_decide ?? true,
  action: {{
    action: {{
      kind: "thread.reply",
      repo,
      number,
      discriminator: opts.finding ?? id,
      payload: {{ comment_id: 100, body: "Resolved." }},
    }},
  }},
}});

const makeReview = (id: string, repo: string, number: number) => ({{
  id,
  state: "pending",
  can_decide: true,
  action: {{ action: {{ kind: "review.post", repo, number, payload: {{ body: "LGTM" }} }} }},
}});

// 2+ pending thread.reply proposals on the same PR collapse into one batch at the first member's
// position; a single reply on another PR, non-pending replies, and other kinds remain single cards.
const r1 = makeReview("rev1", "acme/widget", 42);
const t1 = makeReply("tr1", "acme/widget", 42, {{ finding: "F1" }});
const label = {{ id: "lbl1", state: "pending", action: {{ action: {{ kind: "label.apply", repo: "acme/widget", number: 42, payload: {{ labels: ["bug"] }} }} }} }};
const t2 = makeReply("tr2", "acme/widget", 42, {{ finding: "F2" }});
const t3 = makeReply("tr3", "acme/widget", 42, {{ finding: "F3" }});
const otherPrSingle = makeReply("tr4", "acme/widget", 99, {{ finding: "F1" }});
const otherRepo1 = makeReply("tr5", "acme/other", 42, {{ finding: "F1" }});
const otherRepo2 = makeReply("tr6", "acme/other", 42, {{ finding: "F2" }});
const approvedReply = makeReply("tr7", "acme/widget", 42, {{ state: "approved", finding: "F9" }});

const grouped = groupThreadReplyProposals([r1, t1, label, t2, otherPrSingle, otherRepo1, t3, approvedReply, otherRepo2]);
assert.deepEqual(
  grouped.map((g) => (g.kind === "single" ? ["single", g.proposal.id] : ["batch", g.key, g.proposals.map((p) => p.id)])),
  [
    ["single", "rev1"],
    ["batch", "thread-reply-batch:acme/widget#42", ["tr1", "tr2", "tr3"]],
    ["single", "lbl1"],
    ["single", "tr4"],
    ["batch", "thread-reply-batch:acme/other#42", ["tr5", "tr6"]],
    ["single", "tr7"],
  ],
);

// Selection defaults to all pending decidable items, excluding non-decidable and non-pending items.
const mixed = [
  makeReply("a", "acme/widget", 42),
  makeReply("b", "acme/widget", 42, {{ can_decide: false }}),
  makeReply("c", "acme/widget", 42),
  makeReply("d", "acme/widget", 42, {{ state: "failed" }}),
];
assert.equal(isDecidableThreadReply(mixed[0]), true);
assert.equal(isDecidableThreadReply(mixed[1]), false);
assert.equal(isDecidableThreadReply(mixed[3]), false);

const initialUnchecked = new Set<string>();
assert.deepEqual(selectedThreadReplyIds(mixed, initialUnchecked), ["a", "c"]);

// Toggling one item unchecks and re-checks without mutating the prior set.
const afterUncheckA = toggleThreadReplySelected(initialUnchecked, "a");
assert.equal(initialUnchecked.size, 0);
assert.deepEqual(selectedThreadReplyIds(mixed, afterUncheckA), ["c"]);
assert.deepEqual(selectedThreadReplyIds(mixed, toggleThreadReplySelected(afterUncheckA, "a")), ["a", "c"]);

// Newly arriving decidable replies are selected by default even while another item is unchecked.
const withNew = [...mixed, makeReply("e", "acme/widget", 42)];
assert.deepEqual(selectedThreadReplyIds(withNew, afterUncheckA), ["c", "e"]);

// toggleAllThreadReplies selects all when partially selected, then deselects all when all are selected.
const decidableIds = ["a", "c", "e"];
const allOn = toggleAllThreadReplies(afterUncheckA, decidableIds);
assert.deepEqual(selectedThreadReplyIds(withNew, allOn), ["a", "c", "e"]);
const allOff = toggleAllThreadReplies(allOn, decidableIds);
assert.deepEqual(selectedThreadReplyIds(withNew, allOff), []);
const backOn = toggleAllThreadReplies(allOff, decidableIds);
assert.deepEqual(selectedThreadReplyIds(withNew, backOn), ["a", "c", "e"]);
"""
    proc = subprocess.run([*argv, "-e", script], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr or proc.stdout
