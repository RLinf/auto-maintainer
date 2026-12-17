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

"""The action pipeline (design 4.3): policy decides, then shadow, propose, or execute.

Every action takes this path, whoever created it. An approved proposal is decided
again before it runs, so a pause, a hard limit, or a moved head still applies.
"""

from __future__ import annotations

import difflib
import json
import logging
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

from ..domain.actions import (
    PAYLOADS,
    PUBLIC_TEXT_FIELDS,
    Action,
    ActionKind,
    ActionStatus,
    Autonomy,
    Decision,
    DecisionKind,
    Proposal,
    ProposalState,
)
from ..domain.clock import Clock
from ..domain.events import Event, EventKind
from ..domain.forges import info_of
from ..domain.ids import same_commit
from ..domain.memory import Signal, SignalKind
from ..domain.ports import EventSink, Store
from ..domain.profile import RepoProfile
from ..domain.records import ActionRecord, AuditEntry
from ..policy.engine import (
    PAUSED_RULE,
    REPO_WRITE_CAP_RULE,
    WRITE_CAP_RULE,
    PolicyFacts,
    decide,
    level_for,
)
from ..policy.leak_guard import TIER_BLIND, check_text
from ..profiles.knowledge import Knowledge
from ..profiles.service import ProfileService
from .executor import Actuator

log = logging.getLogger(__name__)

PAUSE_KEY = "paused"

REVIEW_PLAYBOOKS = frozenset({"review", "followup"})
"""Playbooks whose pending outputs are retired when a newer review runs."""

REVIEW_ACTION_KINDS = frozenset({ActionKind.REVIEW_POST, ActionKind.REVIEW_UPDATE})
"""Action kinds that represent a review draft or revision even without playbook provenance."""

RUN_ON_REQUEST = frozenset({ActionKind.LAB_REPRODUCE})
"""Drafts that run once made, approved by the person they are drafted for: a
reproduction someone asked for, whose request is its approval. The repository's
rule still decides on that approval (``off`` refuses it, a pause holds it)."""

REVISED_ON_REQUEST = frozenset({"reproduce"})
"""Playbooks whose edit of a posted review (``review.update``) runs without a
separate approval: a reproduction's result goes into the review at once when the
service posted it (and someone asked for the reproduction or approved the review)
or when the review's own author asked for it and is signed in. A review someone
else posted waits for its author."""

SCHEDULED = frozenset(
    {
        ActionKind.PR_UPDATE_BRANCH,
        ActionKind.LABEL_CI_GATE,
        ActionKind.CI_APPROVE_RUN,
        ActionKind.CI_RERUN_FAILED,
        ActionKind.CI_CANCEL,
        ActionKind.PR_MERGE,
        ActionKind.PR_FIX,
    }
)
"""Steps of merge scheduling (design 5.5) that the schedule approves: drafted for
the maintainer who scheduled the PR (``Provenance.scheduled_by``) and approved as
them when made, while their arm stands at the action's head. The repository's rule
still decides on that approval (``off`` refuses it, a pause holds it). A ``pr.fix``
counts only as the schedule's resolution of a conflict with the base (``merge_ref``)
or its CI fix (``schedule_fix``), onto the PR's own branch (``target: branch``)."""
AS_SCHEDULER = frozenset(
    {ActionKind.PR_UPDATE_BRANCH, ActionKind.CI_APPROVE_RUN, ActionKind.PR_FIX}
)
"""Of ``SCHEDULED``, the steps that run with the scheduler's own sign-in: a base
merge is a commit, which the service's account never makes (and as a GitHub App it
could not make one on a contributor's fork), and approving a fork's workflows, or
pushing an agent's resolution of a conflict, is only ever a person's."""
ONLY_THE_SCHEDULER = AS_SCHEDULER
"""The steps the schedule approves only with the scheduler's own sign-in; without
it they wait for the scheduler, in Approvals, and the schedule says so."""
NOT_UNSEEN = frozenset({ActionKind.CI_APPROVE_RUN, ActionKind.PR_FIX})
"""Of ``ONLY_THE_SCHEDULER``, the steps never approved for code its scheduler has
not seen (an arm automatic scheduling made, or one that followed later commits,
``MergeArm.unseen``): running a fork's code with the repository's secrets, or
pushing an agent's code as someone. A base merge brings in only the base, so it runs
for those too."""

RECOVERABLE_KINDS = frozenset({ActionKind.PR_FIX})
"""Action kinds whose failed proposals may be returned to pending for editing and retry."""


class ApprovalError(ValueError):
    pass


class ActionPipeline:
    def __init__(
        self,
        store: Store,
        profiles: ProfileService,
        knowledge: Knowledge,
        actuator: Actuator,
        bus: EventSink,
        clock: Clock,
        dev_mode: bool = False,
        write_caps: tuple[int, int] = (300, 100),
        sandbox_repo: str | None = None,
        service_login: str = "",
        standby: bool = False,
        signed_in: Callable[[str], Awaitable[bool]] | None = None,
    ) -> None:
        self.signed_in = signed_in
        """Whether a person signed in so that actions can run as them."""
        self.service_login = service_login
        """The service's own account, which posts what nobody posts as themselves:
        ``ONE_PER_SHA`` counts per posting account."""
        self.store = store
        self.profiles = profiles
        self.knowledge = knowledge
        self.actuator = actuator
        self.bus = bus
        self.clock = clock
        self.dev_mode = dev_mode
        self.write_caps = write_caps
        self.sandbox_repo = sandbox_repo
        self.standby = standby
        """This host stands by for another serving the same repositories (``local.yaml``
        ``standby``): it records the forge writes it would make on its own, the merge
        schedule's steps among them, and makes only those a person asked for or
        approved."""

    def capped(self, repo: str) -> bool:
        """Whether dev mode holds ``repo``'s actions at shadow. A development instance
        with a sandbox repository acts on it for real and on nothing else."""
        return self.dev_mode and repo != self.sandbox_repo

    def outside_sandbox(self, repo: str) -> bool:
        return self.dev_mode and bool(self.sandbox_repo) and repo != self.sandbox_repo

    # -- pause ---------------------------------------------------------------------

    async def paused(self, repo: str | None) -> bool:
        if await self.store.get_state(PAUSE_KEY):
            return True
        if repo:
            record = await self.store.get_repo(repo)
            return bool(record and record.paused)
        return False

    async def set_paused(
        self, paused: bool, actor: str, repo: str | None = None, reason: str = ""
    ) -> None:
        if repo is None:
            await self.store.set_state(PAUSE_KEY, paused)
        else:
            record = await self.store.get_repo(repo)
            if record is None:
                raise ValueError(f"{repo} is not configured")
            record.paused = paused
            await self.store.save_repo(record)
        await self.store.add_audit(
            AuditEntry(
                kind="pause",
                repo=repo,
                actor=actor,
                summary=("paused" if paused else "resumed")
                + (f": {reason}" if reason else ""),
            )
        )
        if not paused:
            await self.release_held(repo)

    # -- decisions -------------------------------------------------------------------

    async def _executed_on_sha(self, action: Action, post_as: str | None) -> int:
        """How many actions of ``action``'s kind ran on its PR's head commit under
        the account ``post_as`` names (the service's own when ``None``)."""
        if action.number is None or not action.head_sha:
            return 0
        account = (post_as or self.service_login).lower()
        records = await self.store.list_actions(
            repo=action.repo,
            number=action.number,
            kinds=[action.kind],
            statuses=[ActionStatus.EXECUTED, ActionStatus.INTENT],
        )
        return sum(
            1
            for r in records
            if r.action.id != action.id
            and same_commit(r.action.head_sha, action.head_sha)
            and (r.post_as or self.service_login).lower() == account
        )

    async def _facts(
        self, action: Action, approved_by: str | None, post_as: str | None = None
    ) -> PolicyFacts:
        now = self.clock.now()
        hour = now - timedelta(hours=1)
        executed = await self._executed_on_sha(action, post_as)
        count = self.store.count_actions
        statuses = [ActionStatus.EXECUTED, ActionStatus.INTENT, ActionStatus.QUEUED]
        return PolicyFacts(
            dev_mode=self.capped(action.repo),
            outside_sandbox=self.outside_sandbox(action.repo),
            paused=await self.paused(action.repo),
            standby=self.standby,
            approved_by=approved_by,
            author_is_team=action.hints.author_is_team,
            recommendation=action.hints.recommendation,
            changed_paths=action.hints.changed_paths,
            executed_on_sha=executed,
            posting_as_person=bool(post_as),
            public_writes_last_hour=await count(statuses, hour),
            repo_public_writes_last_hour=await count(statuses, hour, repo=action.repo),
            max_public_writes_per_hour=self.write_caps[0],
            max_repo_public_writes_per_hour=self.write_caps[1],
        )

    async def _scheduled(self, action: Action) -> bool:
        """Whether the merge schedule approves ``action``: a ``SCHEDULED`` step for
        a PR whose arm is its scheduler's, drafted for them, at the arm's head."""
        who = action.provenance.scheduled_by
        if (
            action.kind not in SCHEDULED
            or not who
            or action.draft_for != who
            or action.number is None
            or not action.head_sha
        ):
            return False
        if action.kind == ActionKind.PR_FIX and not (
            (action.payload.get("merge_ref") or action.payload.get("schedule_fix"))
            and action.payload.get("target") == "branch"
        ):
            return False
        arm = await self.store.get_arm(action.repo, action.number)
        return (
            arm is not None
            and arm.armed_by.lower() == who.lower()
            and same_commit(arm.sha, action.head_sha)
            # Automatic scheduling armed it, or commits came after its scheduler
            # saw it: running a fork's code with the repository's secrets, or
            # pushing an agent's resolution as someone, stays a person's decision.
            and not ((arm.auto or arm.unseen) and action.kind in NOT_UNSEEN)
        )

    async def _revised_on_request(self, action: Action) -> bool:
        """Whether ``action`` is approved on creation: an edit of a posted review by
        a ``REVISED_ON_REQUEST`` playbook, when the service posted it (and someone
        asked for the reproduction or approved the review) or when the review's own
        author asked for it and is signed in."""
        if (
            action.kind != ActionKind.REVIEW_UPDATE
            or action.provenance.playbook not in REVISED_ON_REQUEST
            or not action.draft_for
        ):
            return False
        author = action.payload.get("author") or None
        if author is None:
            return True
        who = action.provenance.requested_by
        return (
            bool(who)
            and author.lower() == who.lower()
            and action.draft_for.lower() == who.lower()
            and bool(self.signed_in and await self.signed_in(action.draft_for))
        )

    async def _auto_approved_ci(
        self, action: Action, profile: RepoProfile | None
    ) -> bool:
        """Whether ``ci.start.auto_approve`` approves ``action`` on creation as
        the maintainer named in ``ci.start.auto_approve.by``.

        Requires ``by`` to match both ``draft_for`` and ``requested_by``, to be
        signed in, and ``policy[ci.approve_run]`` not to explicitly restrict to
        ``propose`` (``off`` is already denied by ``decide``).
        """
        if (
            self.standby
            or profile is None
            or action.kind != ActionKind.CI_APPROVE_RUN
            or not action.payload.get("auto")
            or not action.draft_for
        ):
            return False
        cfg = profile.ci.start.auto_approve
        if not cfg.enabled or not cfg.by:
            return False
        who = action.draft_for
        req = action.provenance.requested_by or ""
        if who.lower() != cfg.by.lower() or req.lower() != cfg.by.lower():
            return False
        facts = await self._facts(action, None, who)
        if level_for(ActionKind.CI_APPROVE_RUN, profile, facts) == Autonomy.PROPOSE:
            return False
        return bool(self.signed_in and await self.signed_in(who))

    async def _profile_for(self, action: Action) -> RepoProfile | None:
        return await self.profiles.active(action.repo)

    async def submit(self, action: Action, force_propose: bool = False) -> ActionRecord:
        """Decide ``action`` and route it. Submitting the same action twice is a no-op.

        ``force_propose`` turns an ``execute`` decision into a proposal, for actions a
        maintainer asked for in chat: they see exactly what will run before it does.
        """
        profile = await self._profile_for(action)
        if profile is None:
            if action.kind.touches_repository:
                decision = Decision(
                    kind=DecisionKind.DENY,
                    rule="no_profile",
                    reason=f"{action.repo} has no approved profile",
                )
            else:
                decision = Decision(kind=DecisionKind.EXECUTE, rule="internal")
        else:
            # A draft for someone is theirs to post as themselves (never blocked by
            # ONE_PER_SHA on submission) or as the service (checked on approval in
            # ``_redecide``).
            facts = await self._facts(action, None, action.draft_for)
            if force_propose:
                # Someone asked for it; a standby host proposes it to them too.
                facts.standby = False
            decision = decide(action, profile, facts)
        if (
            force_propose
            and decision.kind == DecisionKind.EXECUTE
            and action.kind.touches_repository
        ):
            decision = Decision(
                kind=DecisionKind.PROPOSE,
                rule="requested_in_chat",
                reason=decision.rule,
            )
        if (
            action.draft_for
            and (
                (action.kind.touches_repository and not self.capped(action.repo))
                or action.kind == ActionKind.CODE_UPDATE
            )
            and decision.kind in (DecisionKind.SHADOW, DecisionKind.EXECUTE)
        ):
            decision = Decision(
                kind=DecisionKind.PROPOSE,
                rule="requested_review",
                reason=f"draft for {action.draft_for}",
            )
        if (
            action.kind == ActionKind.LAB_REPRODUCE
            and action.payload.get("proposed_by_review")
            and not self.capped(action.repo)
            and decision.kind in (DecisionKind.SHADOW, DecisionKind.EXECUTE)
        ):
            decision = Decision(
                kind=DecisionKind.PROPOSE,
                rule="review_reproduction_proposal",
                reason="proposed by review; approve to run on test machine",
            )
        if (
            self.standby
            and (
                (action.kind in SCHEDULED and action.provenance.scheduled_by)
                or (
                    action.kind == ActionKind.CI_APPROVE_RUN
                    and action.payload.get("auto")
                )
            )
            and decision.kind != DecisionKind.DENY
        ):
            # The host serving the repositories runs their merge schedule and
            # automatic CI approval; a standby copy of it records the steps it
            # would take, or both would take them.
            decision = Decision(
                kind=DecisionKind.SHADOW,
                rule="standby records the merge schedule's steps",
            )
        status = {
            DecisionKind.SHADOW: ActionStatus.SHADOWED,
            DecisionKind.DENY: ActionStatus.DENIED,
            DecisionKind.PROPOSE: ActionStatus.PROPOSED,
            DecisionKind.EXECUTE: ActionStatus.QUEUED,
        }[decision.kind]
        approver: str | None = None
        post_as: str | None = None
        if action.kind == ActionKind.CODE_PR and decision.kind == DecisionKind.EXECUTE:
            requested_by = (
                action.payload.get("requested_by") or action.provenance.requested_by
            )
            approved_by = action.payload.get("approved_by")
            if (
                requested_by
                and approved_by
                and requested_by.lower() == approved_by.lower()
            ):
                approver = requested_by
                if (
                    info_of(requested_by).id == info_of(action.repo).id
                    and self.signed_in is not None
                    and await self.signed_in(requested_by)
                ):
                    post_as = requested_by
            elif approved_by:
                approver = approved_by
        record, new = await self.store.add_action(
            ActionRecord(
                action=action,
                decision=decision,
                status=status,
                approver=approver,
                post_as=post_as,
            )
        )
        if not new:
            return record
        await self.store.add_audit(
            AuditEntry(
                kind="decision",
                repo=action.repo,
                number=action.number,
                actor=action.provenance.requested_by or "service",
                action_id=action.id,
                summary=f"{action.kind}: {decision.kind} ({decision.rule})"
                + (f": {decision.reason}" if decision.reason else ""),
            )
        )
        if decision.kind == DecisionKind.PROPOSE:
            warnings = await self._warnings(action, profile)
            proposal = Proposal(
                action_id=action.id,
                repo=action.repo,
                warnings=warnings,
                requested_by=action.draft_for,
            )
            await self.store.add_proposal(proposal)
            await self.bus.publish(
                Event(
                    kind=EventKind.PROPOSAL_CREATED,
                    repo=action.repo,
                    number=action.number,
                    payload={"action_id": action.id, "kind": action.kind},
                    source="pipeline",
                )
            )
            if (
                action.kind in RUN_ON_REQUEST
                and action.draft_for
                and not action.payload.get("proposed_by_review")
            ):
                await self.approve(proposal.id, action.draft_for)
                return await self.store.get_action(action.id) or record
            if await self._revised_on_request(action):
                assert action.draft_for
                await self.approve(
                    proposal.id,
                    action.draft_for,
                    post_as=action.payload.get("author") or None,
                )
                return await self.store.get_action(action.id) or record
            if await self._scheduled(action):
                assert action.draft_for
                as_them = action.kind in AS_SCHEDULER and bool(
                    self.signed_in and await self.signed_in(action.draft_for)
                )
                if as_them or action.kind not in ONLY_THE_SCHEDULER:
                    await self.approve(
                        proposal.id,
                        action.draft_for,
                        post_as=action.draft_for if as_them else None,
                    )
                return await self.store.get_action(action.id) or record
            if await self._auto_approved_ci(action, profile):
                assert action.draft_for
                await self.approve(
                    proposal.id,
                    action.draft_for,
                    post_as=action.draft_for,
                )
                return await self.store.get_action(action.id) or record
        elif decision.kind == DecisionKind.EXECUTE:
            self.actuator.enqueue(action.id, action.repo, kind=action.kind)
        elif decision.kind == DecisionKind.DENY and decision.rule == WRITE_CAP_RULE:
            await self.set_paused(True, "service", reason=decision.reason)
        elif (
            decision.kind == DecisionKind.DENY and decision.rule == REPO_WRITE_CAP_RULE
        ):
            # Only the repository that reached its cap pauses; the others go on.
            await self.set_paused(
                True, "service", repo=action.repo, reason=decision.reason
            )
        return record

    async def _warnings(self, action: Action, profile: RepoProfile | None) -> list[str]:
        if profile is None or action.kind not in PUBLIC_TEXT_FIELDS:
            return []
        entities = await self.knowledge.internal_entities(profile.repo, profile)
        out: list[str] = []
        explicit_lang = str(action.payload.get("post_language") or "").strip().lower()
        enforce_lang = action.kind != ActionKind.PR_MERGE and (
            not explicit_lang or explicit_lang.startswith("en")
        )
        for text in _public_texts(action):
            result = check_text(
                text,
                profile,
                {"*"},
                entities,
                tiers=action.kind not in TIER_BLIND,
                language=enforce_lang,
            )
            out += [
                f"blocked: {e}" for e in result.errors if "mentions @" not in e
            ] + result.warnings
        return sorted(set(out))

    # -- proposals ---------------------------------------------------------------------

    async def approve(
        self,
        proposal_id: str,
        login: str,
        edited_payload: dict[str, Any] | None = None,
        *,
        post_as: str | None = None,
    ) -> Proposal:
        """Approve a proposal. ``post_as`` (the approver's own login) posts a review
        draft with their GitHub account instead of the service's."""
        proposal = await self.store.get_proposal(proposal_id)
        if proposal is None:
            raise ApprovalError(f"proposal {proposal_id} does not exist")
        if proposal.state != ProposalState.PENDING:
            raise ApprovalError(
                f"proposal {proposal_id} is {proposal.state}, not pending"
            )
        record = await self.store.get_action(proposal.action_id)
        assert record is not None, f"proposal {proposal_id} points at a missing action"
        action = record.action
        if edited_payload is not None:
            await self._apply_edits(proposal, record, login, edited_payload)
        author = (
            action.payload.get("author") or None
            if action.kind == ActionKind.REVIEW_UPDATE
            else None
        )
        if action.kind == ActionKind.REVIEW_UPDATE and post_as != author:
            # GitHub lets only a review's author edit it.
            raise ApprovalError(
                f"{author} posted this review, so only they can change it, as themselves"
                if author
                else "the service posted this review, so it changes it under its own name"
            )
        if post_as is not None:
            if post_as != login or action.kind not in (
                ActionKind.REVIEW_POST,
                ActionKind.REVIEW_UPDATE,
                ActionKind.THREAD_REPLY,
                ActionKind.PR_FIX,
                ActionKind.PR_UPDATE_BRANCH,
                ActionKind.PR_APPROVE,
                ActionKind.PR_MERGE,
                ActionKind.PR_EDIT,
                ActionKind.ISSUE_COMMENT,
                ActionKind.ISSUE_LABEL,
                ActionKind.ISSUE_EDIT,
                ActionKind.CI_APPROVE_RUN,
                ActionKind.THREAD_RESOLVE,
            ):
                raise ApprovalError(
                    "only a review draft, a review's revision, a thread reply, a fix, "
                    "a branch update, an approval, a merge, an edit of the PR or "
                    "issue, an issue comment or label, or resolving a review thread "
                    "can be done as its approver"
                )
            record.post_as = post_as
        elif action.kind == ActionKind.PR_FIX:
            raise ApprovalError("a fix PR is opened as the maintainer who approves it")
        elif action.kind == ActionKind.PR_APPROVE:
            raise ApprovalError("a PR is approved only by a person, as themselves")
        elif action.kind == ActionKind.PR_EDIT:
            raise ApprovalError("a PR is edited only by a person, as themselves")
        elif action.kind == ActionKind.ISSUE_EDIT:
            raise ApprovalError("an issue is edited only by a person, as themselves")
        elif action.kind == ActionKind.THREAD_RESOLVE:
            raise ApprovalError(
                "a review thread is resolved only by a person, as themselves"
            )
        elif action.kind == ActionKind.CI_APPROVE_RUN:
            raise ApprovalError(
                "a held workflow is approved only by a person, as themselves"
            )
        proposal.state = ProposalState.APPROVED
        proposal.decided_by = login
        proposal.decided_at = self.clock.now()
        proposal.warnings = [
            w for w in proposal.warnings if not w.startswith("not done: ")
        ]
        await self.store.save_proposal(proposal)
        await self._redecide(record, login)
        await self.bus.publish(
            Event(
                kind=EventKind.PROPOSAL_DECIDED,
                repo=action.repo,
                number=action.number,
                payload={
                    "proposal": proposal.id,
                    "action_id": action.id,
                    "state": "approved",
                    "by": login,
                },
            )
        )
        return proposal

    async def save_edits(
        self,
        proposal_id: str,
        login: str,
        edited_payload: dict[str, Any],
        *,
        person: bool = True,
        head_sha: str | None = None,
    ) -> Proposal:
        """Keep a person's edits to a pending draft without deciding it, so they can
        come back to it; approving later posts what was saved. With ``person=False``
        the service revises its own draft (a reproduction's results added to a review):
        it is not marked edited and leaves no signal to learn from. ``head_sha``, when
        given for a pending ``review.post`` draft, advances the commit the draft covers
        to match the diff its revision was rendered against."""
        proposal = await self.store.get_proposal(proposal_id)
        if proposal is None:
            raise ApprovalError(f"proposal {proposal_id} does not exist")
        if proposal.state != ProposalState.PENDING:
            raise ApprovalError(
                f"proposal {proposal_id} is {proposal.state}, not pending"
            )
        record = await self.store.get_action(proposal.action_id)
        assert record is not None, f"proposal {proposal_id} points at a missing action"
        if await self._apply_edits(
            proposal, record, login, edited_payload, person=person, head_sha=head_sha
        ):
            # The leak check reads the text as it now is.
            proposal.warnings = await self._warnings(
                record.action, await self._profile_for(record.action)
            )
            await self.store.save_action(record)
            await self.store.save_proposal(proposal)
        return proposal

    async def _apply_edits(
        self,
        proposal: Proposal,
        record: ActionRecord,
        login: str,
        edited_payload: dict[str, Any],
        *,
        person: bool = True,
        head_sha: str | None = None,
    ) -> bool:
        """Validate ``edited_payload`` against the action's payload model and put it
        in place; returns whether it changed anything."""
        action = record.action
        typed = PAYLOADS[action.kind].model_validate(edited_payload)
        new_payload = typed.model_dump(mode="json")
        if action.kind == ActionKind.REVIEW_UPDATE:
            # Which review is edited, and by whom, stay as drafted; the text changes.
            for key in ("target", "target_id", "kind", "revises", "author"):
                new_payload[key] = action.payload.get(key, new_payload[key])
        elif action.kind == ActionKind.THREAD_REPLY:
            # Which review comment is replied to, and its context, stay as drafted.
            for key in ("comment_id", "path", "line", "author", "excerpt", "url"):
                new_payload[key] = action.payload.get(key, new_payload[key])
        new_head = (
            head_sha
            if head_sha
            and action.kind == ActionKind.REVIEW_POST
            and not same_commit(action.head_sha, head_sha)
            else None
        )
        if new_payload == action.payload and new_head is None:
            return False
        if not person:
            action.payload = new_payload
            if new_head is not None:
                action.head_sha = new_head
            record.action = action
            return True
        if new_payload != action.payload:
            await self.store.add_signal(
                Signal(
                    kind=SignalKind.DRAFT_EDITED,
                    repo=action.repo,
                    number=action.number,
                    source=login,
                    payload={
                        "action_kind": action.kind,
                        "diff": _payload_diff(action.payload, new_payload),
                    },
                )
            )
            if action.kind == ActionKind.LABEL_APPLY:
                removed = set(action.payload.get("labels") or []) - set(
                    new_payload.get("labels") or []
                )
                proposal.declined = sorted(set(proposal.declined) | removed)
        action.payload = new_payload
        if new_head is not None:
            action.head_sha = new_head
        record.action = action
        proposal.edited = True
        return True

    async def _redecide(self, record: ActionRecord, login: str) -> None:
        action = record.action
        profile = await self._profile_for(action)
        if profile is None:
            if action.kind.touches_repository:
                record.status = ActionStatus.FAILED
                record.error = f"{action.repo} has no approved profile"
                await self.store.save_action(record)
                await self._back_to_reviewers(action.id, record.error)
                return
            if await self.paused(action.repo):
                decision = Decision(
                    kind=DecisionKind.PROPOSE,
                    rule=PAUSED_RULE,
                    reason="the service is paused",
                )
            else:
                decision = Decision(
                    kind=DecisionKind.EXECUTE,
                    rule="internal",
                    reason=f"approved by {login}",
                )
        else:
            decision = decide(
                action, profile, await self._facts(action, login, record.post_as)
            )
        if (
            action.draft_for
            and decision.kind == DecisionKind.SHADOW
            and not self.capped(action.repo)
        ):
            # A reviewer asked for this draft and a maintainer approved posting it.
            decision = Decision(
                kind=DecisionKind.EXECUTE,
                rule="requested_review",
                reason=f"draft for {action.draft_for}, approved by {login}",
            )
        record.decision = decision
        record.approver = login
        if decision.kind == DecisionKind.EXECUTE:
            record.status = ActionStatus.QUEUED
            record.error = None
            await self.store.save_action(record)
            self.actuator.enqueue(action.id, action.repo, login, action.kind)
        else:
            record.status = ActionStatus.PROPOSED
            record.error = f"held after approval: {decision.reason or decision.rule}"
            await self.store.save_action(record)
            if decision.rule != PAUSED_RULE:  # a pause holds it until released
                await self._back_to_reviewers(action.id, record.error)
        await self.store.add_audit(
            AuditEntry(
                kind="proposal",
                repo=action.repo,
                number=action.number,
                actor=login,
                action_id=action.id,
                summary=f"approved; {decision.kind} ({decision.rule})",
            )
        )

    async def _back_to_reviewers(self, action_id: str, why: str) -> None:
        """Return an approved proposal that will not run to pending, with ``why``
        among its warnings, so its reviewers see it and can change or reject it."""
        proposal = await self.store.proposal_for_action(action_id)
        if proposal is None or proposal.state != ProposalState.APPROVED:
            return
        proposal.state = ProposalState.PENDING
        proposal.decided_by = proposal.decided_at = None
        proposal.warnings = [
            *(w for w in proposal.warnings if not w.startswith("not done: ")),
            f"not done: {why}",
        ]
        await self.store.save_proposal(proposal)

    async def reopen(self, proposal_id: str, login: str) -> Proposal:
        """Return a failed recoverable proposal (a ``pr.fix`` draft) to pending,
        keeping the failure reason among its warnings, so a maintainer can switch
        delivery mode, edit it, and approve it again."""
        proposal = await self.store.get_proposal(proposal_id)
        if proposal is None:
            raise ApprovalError(f"proposal {proposal_id} does not exist")
        if proposal.state != ProposalState.FAILED:
            raise ApprovalError(
                f"proposal {proposal_id} is {proposal.state}, not failed"
            )
        record = await self.store.get_action(proposal.action_id)
        assert record is not None, f"proposal {proposal_id} points at a missing action"
        action = record.action
        if action.kind not in RECOVERABLE_KINDS:
            raise ApprovalError(
                f"{action.kind} proposals cannot be recovered after failure"
            )
        if record.status != ActionStatus.FAILED:
            raise ApprovalError(f"action {action.id} is {record.status}, not failed")
        proposal.state = ProposalState.PENDING
        proposal.decided_by = proposal.decided_at = None
        if record.error:
            proposal.warnings = [
                *(w for w in proposal.warnings if not w.startswith("not done: ")),
                f"not done: {record.error}",
            ]
        record.status = ActionStatus.PROPOSED
        record.approver = None
        record.post_as = None
        record.updated_at = self.clock.now()
        await self.store.save_action(record)
        await self.store.save_proposal(proposal)
        await self.store.add_audit(
            AuditEntry(
                kind="proposal",
                repo=action.repo,
                number=action.number,
                actor=login,
                action_id=action.id,
                summary="reopened after failure",
            )
        )
        await self.bus.publish(
            Event(
                kind=EventKind.PROPOSAL_CREATED,
                repo=action.repo,
                number=action.number,
                payload={
                    "proposal": proposal.id,
                    "action_id": action.id,
                    "kind": action.kind,
                    "reopened_by": login,
                },
                source="pipeline",
            )
        )
        return proposal

    async def reject(self, proposal_id: str, login: str, reason: str = "") -> Proposal:
        clean = reason.strip()
        proposal = await self.store.get_proposal(proposal_id)
        if proposal is None or proposal.state != ProposalState.PENDING:
            raise ApprovalError(f"proposal {proposal_id} is not pending")
        record = await self.store.get_action(proposal.action_id)
        proposal.state = ProposalState.REJECTED
        proposal.decided_by = login
        proposal.decided_at = self.clock.now()
        proposal.reason = clean or None
        await self.store.save_proposal(proposal)
        if record is not None:
            record.status = ActionStatus.DENIED
            record.error = (
                f"rejected by {login}: {clean}" if clean else f"rejected by {login}"
            )
            await self.store.save_action(record)
            await self.store.add_signal(
                Signal(
                    kind=SignalKind.PROPOSAL_REJECTED,
                    repo=record.action.repo,
                    number=record.action.number,
                    source=login,
                    payload={"action_kind": record.action.kind, "reason": clean},
                )
            )
            await self.store.add_audit(
                AuditEntry(
                    kind="proposal",
                    repo=record.action.repo,
                    number=record.action.number,
                    actor=login,
                    action_id=record.action.id,
                    summary=f"rejected: {clean}" if clean else "rejected",
                )
            )
            await self.bus.publish(
                Event(
                    kind=EventKind.PROPOSAL_DECIDED,
                    repo=record.action.repo,
                    number=record.action.number,
                    payload={
                        "proposal": proposal.id,
                        "action_id": record.action.id,
                        "state": "rejected",
                        "by": login,
                    },
                )
            )
        return proposal

    async def _supersede(self, proposal: Proposal, record: ActionRecord) -> None:
        proposal.state = ProposalState.SUPERSEDED
        await self.store.save_proposal(proposal)
        record.status = ActionStatus.SUPERSEDED
        await self.store.save_action(record)
        await self.bus.publish(
            Event(
                kind=EventKind.PROPOSAL_DECIDED,
                repo=record.action.repo,
                number=record.action.number,
                payload={
                    "proposal": proposal.id,
                    "action_id": record.action.id,
                    "state": ProposalState.SUPERSEDED.value,
                },
                source="pipeline",
            )
        )

    async def supersede_stale(self, repo: str, number: int, head_sha: str) -> int:
        """Mark pending proposals for an older head of ``repo#number`` as superseded.

        A review draft a reviewer asked for stays until a newer review starts: it
        reviews its own commit, and posts there when approved
        (``HandlerSpec.approved_on_its_commit``).
        """
        count = 0
        for proposal in await self.store.list_proposals(ProposalState.PENDING, repo):
            record = await self.store.get_action(proposal.action_id)
            if (
                record is None
                or record.action.number != number
                or not record.action.head_sha
                or (
                    record.action.kind == ActionKind.REVIEW_POST
                    and record.action.draft_for
                )
            ):
                continue
            if not same_commit(record.action.head_sha, head_sha):
                await self._supersede(proposal, record)
                count += 1
        return count

    async def supersede_review_drafts(
        self,
        repo: str,
        number: int,
        head_sha: str,
        *,
        exclude_job_id: str | None = None,
    ) -> int:
        """Mark pending review drafts and other pending items produced by earlier
        reviews of ``repo#number`` for an older head than ``head_sha`` as superseded.

        Unlike ``supersede_stale`` on push, this includes requested ``review.post``
        drafts (``draft_for`` set), ``review.update`` drafts, and pending side
        actions from ``review`` or ``followup`` playbooks. Pending items at
        ``head_sha`` stay, so separate-agent or per-reviewer drafts on the same
        commit are kept.
        """
        if not head_sha:
            return 0
        count = 0
        for proposal in await self.store.list_proposals(ProposalState.PENDING, repo):
            record = await self.store.get_action(proposal.action_id)
            if (
                record is None
                or record.action.number != number
                or not record.action.head_sha
                or (
                    exclude_job_id and record.action.provenance.job_id == exclude_job_id
                )
                or not _from_review(record.action)
            ):
                continue
            if not same_commit(record.action.head_sha, head_sha):
                await self._supersede(proposal, record)
                count += 1
        return count

    async def release_held(self, repo: str | None = None) -> int:
        """Re-decide approved proposals that were held, for example while paused."""
        released = 0
        for proposal in await self.store.list_proposals(ProposalState.APPROVED, repo):
            record = await self.store.get_action(proposal.action_id)
            if (
                record
                and record.status == ActionStatus.PROPOSED
                and proposal.decided_by
            ):
                await self._redecide(record, proposal.decided_by)
                released += 1
        return released


def _from_review(action: Action) -> bool:
    return (
        action.kind in REVIEW_ACTION_KINDS
        or action.provenance.playbook in REVIEW_PLAYBOOKS
    )


def _public_texts(action: Action) -> list[str]:
    texts = []
    for field in PUBLIC_TEXT_FIELDS.get(action.kind, ()):
        if field.endswith("[].body"):
            texts += [
                c.get("body", "") for c in action.payload.get(field.split("[]")[0], [])
            ]
        elif isinstance(action.payload.get(field), str):
            texts.append(action.payload[field])
    return texts


def _payload_diff(old: dict[str, Any], new: dict[str, Any]) -> str:
    a = json.dumps(old, indent=1, sort_keys=True, ensure_ascii=False).splitlines()
    b = json.dumps(new, indent=1, sort_keys=True, ensure_ascii=False).splitlines()
    return "\n".join(difflib.unified_diff(a, b, "draft", "approved", lineterm=""))[
        :20_000
    ]
