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

    for key in ("Replying to", "Comment", "Original comment"):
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

    inbox_src = (UI_SRC / "pages" / "Inbox.tsx").read_text(encoding="utf-8")
    assert "threadReplySearchText(p)" in inbox_src
