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

"""Add composite indexes on jobs/actions and remove null tombstones from service_state.

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-17 16:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index(
        "ix_jobs_repo_playbook_updated",
        "jobs",
        ["repo", "playbook", "updated_at"],
    )
    op.create_index(
        "ix_jobs_repo_number_updated",
        "jobs",
        ["repo", "number", "updated_at"],
    )
    op.create_index(
        "ix_actions_repo_kind_created",
        "actions",
        ["repo", "kind", "created_at"],
    )
    op.create_index(
        "ix_actions_repo_kind_status_created",
        "actions",
        ["repo", "kind", "status", "created_at"],
    )
    # Earlier ``set_state(key, None)`` wrote JSON ``null`` tombstones instead of
    # deleting the row; drop those dead rows so prefix scans stay compact.
    op.execute("DELETE FROM service_state WHERE value = 'null'")


def downgrade() -> None:
    op.drop_index("ix_actions_repo_kind_status_created", table_name="actions")
    op.drop_index("ix_actions_repo_kind_created", table_name="actions")
    op.drop_index("ix_jobs_repo_number_updated", table_name="jobs")
    op.drop_index("ix_jobs_repo_playbook_updated", table_name="jobs")
