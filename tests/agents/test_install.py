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

"""Installing agent CLIs (``agents/install.py``), running them in a container where
they were installed, and the DeepSeek Harness adapter."""

from __future__ import annotations

import hashlib
import io
import os
import platform
import tarfile
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest

from auto_maintainer.agents.adapters.dsh import DshRuntime
from auto_maintainer.agents.container import ContainerSandbox
from auto_maintainer.agents.exec import RunFiles
from auto_maintainer.agents.install import AgentInstaller, InstallError
from auto_maintainer.app import _public_github_token
from auto_maintainer.domain.agents import AgentTask, TaskKind
from auto_maintainer.domain.settings import ProviderBinding
from auto_maintainer.forges.base import ForgeSite

FAKE_NPM = """#!/bin/sh
# A stand-in for npm: the registry's latest version is in ./version beside it (9.9.9
# without one); install puts the named package's command into --prefix.
ver=$(cat "$(dirname "$0")/version" 2>/dev/null || echo 9.9.9)
if [ "$1" = view ]; then echo "$ver"; exit 0; fi
prefix="$3"
mkdir -p "$prefix/node_modules/@openai/codex/bin" "$prefix/node_modules/.bin"
printf '{"name": "@openai/codex", "version": "%s"}' "$ver" > "$prefix/node_modules/@openai/codex/package.json"
printf '#!/bin/sh\\necho codex' > "$prefix/node_modules/@openai/codex/bin/codex.js"
chmod +x "$prefix/node_modules/@openai/codex/bin/codex.js"
ln -sf ../@openai/codex/bin/codex.js "$prefix/node_modules/.bin/codex"
echo "added 1 package"
"""


async def test_an_npm_package_is_installed_and_linked_from_the_data_bin(
    tmp_path: Path,
) -> None:
    npm = tmp_path / "npm"
    npm.write_text(FAKE_NPM)
    npm.chmod(0o755)
    data = tmp_path / "data"
    installer = AgentInstaller(data, npm=str(npm))
    assert installer.sources()["codex"] == "npm @openai/codex"
    # Every CLI the service runs comes from its publisher's own npm package or release.
    assert installer.sources()["dsh"] == "npm @deepseek-ai/dsh"
    assert installer.sources()["pi"] == "npm @earendil-works/pi-coding-agent"
    assert installer.sources()["opencode"] == "npm @opencode/cli"
    assert installer.sources()["gemini"] == "npm @google/gemini-cli"
    lines: list[str] = []

    async def on_line(line: str) -> None:
        lines.append(line)

    assert await installer.latest("codex") == "9.9.9"
    done = await installer.install("codex", on_line)
    assert (done.version, done.source) == ("9.9.9", "npm @openai/codex")
    link = data / "bin" / "codex"
    assert os.path.realpath(link) == os.path.realpath(
        data / "agents/codex/9.9.9/node_modules/@openai/codex/bin/codex.js"
    )
    assert "added 1 package" in lines
    with pytest.raises(InstallError, match="cannot be installed"):
        await installer.install("not-an-agent")


async def test_an_upgrade_installs_beside_the_running_version_and_keeps_one_before(
    tmp_path: Path,
) -> None:
    npm = tmp_path / "npm"
    npm.write_text(FAKE_NPM)
    npm.chmod(0o755)
    data = tmp_path / "data"
    agent = data / "agents" / "codex"
    # An install from before versions had folders of their own.
    (agent / "node_modules" / ".bin").mkdir(parents=True)
    (agent / "package.json").write_text("{}")
    installer = AgentInstaller(data, npm=str(npm))

    def release(version: str) -> None:
        (tmp_path / "version").write_text(version)

    release("1.0.0")
    await installer.install("codex")
    assert (agent / "node_modules").is_dir(), "the version before stays for its runs"
    release("1.1.0")
    assert await installer.latest("codex") == "1.1.0"
    running = os.path.realpath(data / "bin" / "codex")
    await installer.install("codex")
    assert os.path.exists(running), "a run that started on 1.0.0 keeps its files"
    assert os.path.realpath(data / "bin" / "codex").startswith(str(agent / "1.1.0"))
    assert (
        not (agent / "node_modules").exists() and not (agent / "package.json").exists()
    )
    release("1.2.0")
    await installer.install("codex")
    assert sorted(p.name for p in agent.iterdir()) == ["1.1.0", "1.2.0"]
    again = await installer.install("codex")
    assert again.version == "1.2.0", "the same version again changes nothing"


async def test_a_failed_npm_install_leaves_the_current_version_in_place(
    tmp_path: Path,
) -> None:
    npm = tmp_path / "npm"
    npm.write_text(
        FAKE_NPM.replace('prefix="$3"', 'prefix="$3"; [ "$ver" = 2.0.0 ] && exit 1')
    )
    npm.chmod(0o755)
    data = tmp_path / "data"
    installer = AgentInstaller(data, npm=str(npm))
    (tmp_path / "version").write_text("1.0.0")
    await installer.install("codex")
    (tmp_path / "version").write_text("2.0.0")
    with pytest.raises(InstallError, match="npm install @openai/codex failed"):
        await installer.install("codex")
    assert os.path.realpath(data / "bin" / "codex").startswith(
        str(data / "agents" / "codex" / "1.0.0")
    )
    assert sorted(p.name for p in (data / "agents" / "codex").iterdir()) == ["1.0.0"]


def _release(archive: bytes, digest: str) -> httpx.MockTransport:
    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.github.com":
            return httpx.Response(
                200,
                json={
                    "tag_name": "1.5.3",
                    "assets": [
                        {
                            "name": "agy_cli_linux_x64.tar.gz",
                            "digest": f"sha256:{digest}",
                            "browser_download_url": "https://github.com/dl/agy.tgz",
                        }
                    ],
                },
            )
        return httpx.Response(200, content=archive)

    return httpx.MockTransport(answer)


def _archive() -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as tar:
        body = b"#!/bin/sh\necho 1.5.3\n"
        info = tarfile.TarInfo("antigravity")
        info.size = len(body)
        tar.addfile(info, io.BytesIO(body))
    return out.getvalue()


@pytest.mark.skipif(
    platform.system() != "Linux" or platform.machine() != "x86_64",
    reason="the release asset is chosen for linux x64",
)
async def test_a_release_build_must_match_its_published_digest(tmp_path: Path) -> None:
    archive = _archive()
    tampered = AgentInstaller(
        tmp_path / "bad", npm="no-npm-here", transport=_release(archive, "0" * 64)
    )
    with pytest.raises(InstallError, match="does not match the digest"):
        await tampered.install("antigravity")
    assert not (tmp_path / "bad" / "bin" / "agy").exists()

    data = tmp_path / "data"
    good = AgentInstaller(
        data,
        npm="no-npm-here",
        transport=_release(archive, hashlib.sha256(archive).hexdigest()),
    )
    assert "codex" not in good.sources(), "npm packages need npm"
    done = await good.install("antigravity")
    assert done.version == "1.5.3"
    assert (data / "bin" / "agy").read_bytes() == b"#!/bin/sh\necho 1.5.3\n"


async def test_release_lookup_authenticates_with_github_token_and_falls_back(
    tmp_path: Path,
) -> None:
    seen: list[tuple[str, str | None]] = []

    def rate_limited_unless_authed(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.host, request.headers.get("authorization")))
        if request.headers.get("authorization") != "Bearer gh-secret":
            return httpx.Response(403, json={"message": "API rate limit exceeded"})
        return httpx.Response(200, json={"tag_name": "v1.6.0", "assets": []})

    async def good_token() -> str:
        return "gh-secret"

    installer = AgentInstaller(
        tmp_path / "authed",
        npm="no-npm-here",
        transport=httpx.MockTransport(rate_limited_unless_authed),
        github_token=good_token,
    )
    assert await installer.latest("antigravity") == "1.6.0"
    assert seen == [("api.github.com", "Bearer gh-secret")]

    # Token lookup failure falls back to an unauthenticated request.
    fallback_seen: list[str | None] = []

    def public_only(request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("authorization")
        fallback_seen.append(auth)
        if auth is not None:
            return httpx.Response(401, json={"message": "Bad credentials"})
        return httpx.Response(200, json={"tag_name": "1.6.1", "assets": []})

    async def broken_token() -> str:
        raise RuntimeError("gh not logged in")

    after_error = AgentInstaller(
        tmp_path / "err",
        npm="no-npm-here",
        transport=httpx.MockTransport(public_only),
        github_token=broken_token,
    )
    assert await after_error.latest("antigravity") == "1.6.1"
    assert fallback_seen == [None]

    # A rejected token retries once unauthenticated.
    fallback_seen.clear()

    async def stale_token() -> str:
        return "expired-token"

    after_401 = AgentInstaller(
        tmp_path / "stale",
        npm="no-npm-here",
        transport=httpx.MockTransport(public_only),
        github_token=stale_token,
    )
    assert await after_401.latest("antigravity") == "1.6.1"
    assert fallback_seen == ["Bearer expired-token", None]

    # When unauthenticated also fails, InstallError reports the status.
    unauthed = AgentInstaller(
        tmp_path / "unauthed",
        npm="no-npm-here",
        transport=httpx.MockTransport(rate_limited_unless_authed),
    )
    with pytest.raises(InstallError, match="GitHub answered 403"):
        await unauthed.latest("antigravity")


@pytest.mark.skipif(
    platform.system() != "Linux" or platform.machine() != "x86_64",
    reason="the release asset is chosen for linux x64",
)
async def test_release_install_sends_github_token_only_to_api(tmp_path: Path) -> None:
    archive = _archive()
    digest = hashlib.sha256(archive).hexdigest()
    seen: list[tuple[str, str | None]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.host, request.headers.get("authorization")))
        if request.url.host == "api.github.com":
            if request.headers.get("authorization") != "Bearer gh-secret":
                return httpx.Response(403, json={"message": "API rate limit exceeded"})
            return httpx.Response(
                200,
                json={
                    "tag_name": "1.5.3",
                    "assets": [
                        {
                            "name": "agy_cli_linux_x64.tar.gz",
                            "digest": f"sha256:{digest}",
                            "browser_download_url": "https://objects.githubusercontent.com/dl/agy.tgz",
                        }
                    ],
                },
            )
        return httpx.Response(200, content=archive)

    async def token() -> str:
        return "gh-secret"

    data = tmp_path / "data"
    installer = AgentInstaller(
        data,
        npm="no-npm-here",
        transport=httpx.MockTransport(answer),
        github_token=token,
    )
    done = await installer.install("antigravity")
    assert done.version == "1.5.3"
    assert seen == [
        ("api.github.com", "Bearer gh-secret"),
        ("objects.githubusercontent.com", None),
    ]


async def test_public_github_token_selects_only_public_github_forges(
    tmp_path: Path,
) -> None:
    def fake_endpoint(
        forge_id: str, kind: str, web_url: str, api_url: str, value: str
    ) -> Any:
        async def token(_repo: str | None) -> str:
            return value

        ep = MagicMock()
        ep.site = ForgeSite(
            id=forge_id,
            kind=kind,
            web_url=web_url,
            api_url=api_url,
            cli_config_dir=None,
            data_dir=tmp_path,
        )
        ep.token = token
        return ep

    # GitHub Enterprise Server and GitLab tokens must never be sent to api.github.com.
    ghes = fake_endpoint(
        "corp-gh",
        "github",
        "https://github.corp.example",
        "https://github.corp.example/api/v3",
        "ghes-tok",
    )
    gitlab = fake_endpoint(
        "gl", "gitlab", "https://gitlab.com", "https://gitlab.com/api/v4", "gl-tok"
    )
    assert _public_github_token({"corp-gh": ghes, "gl": gitlab}) is None

    # Public github.com is selected even when another forge is first.
    public = fake_endpoint(
        "github", "github", "https://github.com", "https://api.github.com/", "gh-public"
    )
    getter = _public_github_token({"gl": gitlab, "github": public})
    assert getter is not None
    assert await getter() == "gh-public"


def test_an_installed_cli_runs_in_place_from_its_read_only_folder(
    tmp_path: Path,
) -> None:
    installs = tmp_path / "agents"
    script = installs / "codex/node_modules/@openai/codex/bin/codex.js"
    script.parent.mkdir(parents=True)
    script.write_text("x")
    link = tmp_path / "bin" / "codex"
    link.parent.mkdir()
    link.symlink_to(script)
    work, run = tmp_path / "work", tmp_path / "run"
    work.mkdir()
    run.mkdir()
    sandbox = ContainerSandbox("img", installs=installs, home=tmp_path / "home")
    argv = sandbox.prepare("r1", work, run, str(link), [str(link), "exec"], {}).argv
    package = os.path.realpath(installs / "codex")
    assert f"type=bind,src={package},dst={package},readonly" in argv
    assert argv[argv.index("img") + 1] == os.path.realpath(script)


def test_scoped_opencode_cli_install_runs_in_place_inside_container(
    tmp_path: Path,
) -> None:
    """``@opencode/cli`` links ``.bin/opencode`` to ``../@opencode/cli/bin/opencode.exe``;
    the container mounts ``<data>/agents/opencode`` read-only and executes the resolved
    binary path directly."""
    installs = tmp_path / "agents"
    version_dir = installs / "opencode" / "2.4.5" / "node_modules"
    binary = version_dir / "@opencode" / "cli" / "bin" / "opencode.exe"
    binary.parent.mkdir(parents=True)
    binary.write_text("elf")
    bin_shim = version_dir / ".bin" / "opencode"
    bin_shim.parent.mkdir(parents=True)
    bin_shim.symlink_to("../@opencode/cli/bin/opencode.exe")
    link = tmp_path / "bin" / "opencode"
    link.parent.mkdir()
    link.symlink_to(bin_shim)
    work, run = tmp_path / "work", tmp_path / "run"
    work.mkdir()
    run.mkdir()
    sandbox = ContainerSandbox("img", installs=installs, home=tmp_path / "home")
    argv = sandbox.prepare("r1", work, run, str(link), [str(link), "acp"], {}).argv
    package = os.path.realpath(installs / "opencode")
    assert f"type=bind,src={package},dst={package},readonly" in argv
    assert argv[argv.index("img") + 1] == os.path.realpath(binary)


def test_dsh_runs_its_acp_profile_on_the_agents_provider(tmp_path: Path) -> None:
    runtime = DshRuntime(
        provider=ProviderBinding(
            id="ds",
            name="DeepSeek gateway",
            protocol="openai",
            base_url="https://gateway.example/v1",
            api_key="k-123",
            models=("deepseek-v4-flash",),
        )
    )
    task = AgentTask(kind=TaskKind.REVIEW, prompt="p", workdir=tmp_path, effort="xhigh")
    files = RunFiles.create(tmp_path, "r1")
    assert runtime.acp_argv(task, files, "/x/dsh") == ["/x/dsh", "--profile", "acp"]
    assert runtime.provider_env() == {
        "DEEPSEEK_API_KEY": "k-123",
        "DEEPSEEK_BASE_URL": "https://gateway.example/v1",
    }
    assert runtime.task_env(task)["DSH_HOME"].endswith("/.dsh")
    assert (
        "session/set_config_option",
        {"configId": "reasoning_effort", "value": "max"},
    ) in runtime.session_setup(task, {})
