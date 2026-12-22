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

"""Isolated host home directories for service backup agent accounts.

``<data>/service-accounts/<agent>/<account_id>/home/`` (mode 0700) holds one
backup CLI account's own sign-in and session artifacts. Credentials stay strictly
on the host, are never written to the memory repository, and each container mounts
only the single account selected for that run.
"""

from __future__ import annotations

import re
import shutil
from pathlib import Path

from ..domain.settings import ACCOUNT_ID, DEFAULT_SERVICE_ACCOUNT

_AGENT_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


class ServiceAccountStore:
    """Implements ``ServiceAccountHomes`` over ``<data>/service-accounts``."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def _folder(self, agent: str, account_id: str) -> Path:
        agent_key = agent.strip().lower()
        if not _AGENT_NAME.match(agent_key):
            raise ValueError(f"{agent!r} is not a valid agent name")
        acct = account_id.strip()
        if acct == DEFAULT_SERVICE_ACCOUNT or not ACCOUNT_ID.match(acct):
            raise ValueError(f"{account_id!r} is not a valid backup account id")
        agent_dir = self.root / agent_key
        folder = agent_dir / acct
        for path in (self.root, agent_dir, folder):
            path.mkdir(mode=0o700, parents=True, exist_ok=True)
            path.chmod(0o700)
        return folder

    def home(self, agent: str, account_id: str) -> Path:
        home = self._folder(agent, account_id) / "home"
        home.mkdir(mode=0o700, exist_ok=True)
        home.chmod(0o700)
        return home

    async def sign_out(
        self, agent: str, account_id: str, paths: tuple[str, ...]
    ) -> None:
        """Remove one CLI's sign-in files (``home_paths``) from this backup account's home."""
        home = self.home(agent, account_id)
        home_resolved = home.resolve()
        for rel in paths:
            target = (home / rel).resolve()
            if not target.is_relative_to(home_resolved) or target == home_resolved:
                continue
            if target.is_dir() and not target.is_symlink():
                shutil.rmtree(target)
            else:
                target.unlink(missing_ok=True)

    async def delete(self, agent: str, account_id: str) -> None:
        """Delete the backup account's entire isolated folder on this host."""
        agent_key = agent.strip().lower()
        acct = account_id.strip()
        if not _AGENT_NAME.match(agent_key) or acct == DEFAULT_SERVICE_ACCOUNT:
            raise ValueError(f"cannot delete service account {agent!r}/{account_id!r}")
        if not ACCOUNT_ID.match(acct):
            raise ValueError(f"{account_id!r} is not a valid backup account id")
        folder = self.root / agent_key / acct
        if not folder.exists():
            return
        root_resolved = self.root.resolve()
        folder_resolved = folder.resolve()
        if (
            folder_resolved.is_relative_to(root_resolved)
            and folder_resolved != root_resolved
        ):
            shutil.rmtree(folder_resolved)

    def all_homes(self) -> list[Path]:
        """Every existing backup account home folder, for disk cleanup."""
        if not self.root.is_dir():
            return []
        return sorted(p for p in self.root.glob("*/*/home") if p.is_dir())
