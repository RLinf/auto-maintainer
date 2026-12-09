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

"""Feishu/Lark adapter: reads Docx, Wiki, and Bitable planning sources and sends
interactive cards.

Credentials (``FEISHU_APP_ID``, ``FEISHU_APP_SECRET``, ``FEISHU_WEBHOOK_URL``) are
read dynamically from the host ``SecretStore`` and never written into the memory
repo, prompts, logs, or API responses.
"""

from __future__ import annotations

import hashlib
import json
import time
from datetime import UTC, datetime
from typing import Any

import httpx

from ..domain.clock import utc_now
from ..domain.mainlines import FeishuDocRef, FeishuFetchedDoc
from ..domain.ports import SecretStore
from ..domain.secrets import redact_secrets

FEISHU_APP_ID = "FEISHU_APP_ID"
FEISHU_APP_SECRET = "FEISHU_APP_SECRET"
FEISHU_WEBHOOK_URL = "FEISHU_WEBHOOK_URL"
FEISHU_SECRETS: tuple[str, ...] = (
    FEISHU_APP_ID,
    FEISHU_APP_SECRET,
    FEISHU_WEBHOOK_URL,
)

DEFAULT_BASE_URL = "https://open.feishu.cn/open-apis"

# Feishu Docx block_type numeric IDs (open.feishu.cn docx v1)
_HEADING_TYPES: dict[int, tuple[str, int]] = {
    3: ("heading1", 1),
    4: ("heading2", 2),
    5: ("heading3", 3),
    6: ("heading4", 4),
    7: ("heading5", 5),
    8: ("heading6", 6),
    9: ("heading7", 6),
    10: ("heading8", 6),
    11: ("heading9", 6),
}


def _extract_elements_text(elements: list[dict[str, Any]] | None) -> str:
    """Flatten Feishu docx TextElement list into inline Markdown."""
    if not elements:
        return ""
    parts: list[str] = []
    for el in elements:
        if not isinstance(el, dict):
            continue
        if "text_run" in el and isinstance(el["text_run"], dict):
            tr = el["text_run"]
            content = str(tr.get("content") or "")
            style = tr.get("text_element_style") or {}
            link = (style.get("link") or {}).get("url")
            if link and content.strip():
                parts.append(f"[{content}]({link})")
            elif style.get("inline_code") and content.strip():
                parts.append(f"`{content}`")
            elif style.get("bold") and content.strip():
                parts.append(f"**{content}**")
            else:
                parts.append(content)
        elif "mention_user" in el and isinstance(el["mention_user"], dict):
            mu = el["mention_user"]
            name = mu.get("name") or mu.get("user_id") or ""
            if name:
                parts.append(f"@{name}")
        elif "mention_doc" in el and isinstance(el["mention_doc"], dict):
            md = el["mention_doc"]
            title = md.get("title") or md.get("token") or ""
            url = md.get("url") or ""
            parts.append(f"[{title}]({url})" if url else str(title))
        elif "equation" in el and isinstance(el["equation"], dict):
            eq = el["equation"].get("content") or ""
            if eq:
                parts.append(f"${eq}$")
    return "".join(parts)


def docx_blocks_to_markdown(blocks: list[dict[str, Any]]) -> str:
    """Convert Feishu Docx v1 blocks into clean Markdown preserving headings and todos."""
    lines: list[str] = []
    for blk in blocks:
        if not isinstance(blk, dict):
            continue
        btype = blk.get("block_type")
        if btype == 1:
            # Page root block
            continue
        if btype in _HEADING_TYPES:
            key, level = _HEADING_TYPES[btype]
            body = blk.get(key) or {}
            text = _extract_elements_text(body.get("elements")).strip()
            if text:
                lines.append(f"\n{'#' * level} {text}")
        elif btype == 2:
            # Paragraph text
            text = _extract_elements_text(
                (blk.get("text") or {}).get("elements")
            ).strip()
            if text:
                lines.append(text)
        elif btype == 12:
            # Bullet list
            text = _extract_elements_text(
                (blk.get("bullet") or {}).get("elements")
            ).strip()
            if text:
                lines.append(f"- {text}")
        elif btype == 13:
            # Ordered list
            text = _extract_elements_text(
                (blk.get("ordered") or {}).get("elements")
            ).strip()
            if text:
                lines.append(f"1. {text}")
        elif btype == 14:
            # Code block
            text = _extract_elements_text((blk.get("code") or {}).get("elements"))
            if text.strip():
                lines.append(f"```\n{text.rstrip()}\n```")
        elif btype == 15:
            # Quote
            text = _extract_elements_text(
                (blk.get("quote") or {}).get("elements")
            ).strip()
            if text:
                lines.append(f"> {text}")
        elif btype == 17:
            # Todo checklist item
            todo = blk.get("todo") or {}
            done = bool((todo.get("style") or {}).get("done"))
            text = _extract_elements_text(todo.get("elements")).strip()
            if text:
                lines.append(f"- [{'x' if done else ' '}] {text}")
        elif btype == 22:
            lines.append("---")
        else:
            # Fallback: inspect any nested dict holding ``elements``
            for val in blk.values():
                if isinstance(val, dict) and isinstance(val.get("elements"), list):
                    text = _extract_elements_text(val["elements"]).strip()
                    if text:
                        lines.append(text)
                    break
    return "\n".join(lines).strip()


def normalize_bitable_value(value: Any) -> Any:
    """Normalize a Feishu Bitable cell value into plain JSON-friendly text/scalars."""
    if value is None or isinstance(value, (bool, float)):
        return value
    if isinstance(value, int):
        # Heuristic: 13-digit epoch milliseconds -> ISO date
        if 1_000_000_000_000 <= value <= 9_999_999_999_999:
            return datetime.fromtimestamp(value / 1000.0, tz=UTC).date().isoformat()
        return value
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        if "text" in value and "link" in value:
            return (
                f"{value['text']} ({value['link']})" if value["text"] else value["link"]
            )
        if "text" in value:
            return str(value["text"]).strip()
        if "name" in value:
            return str(value["name"]).strip()
        if "value" in value:
            return normalize_bitable_value(value["value"])
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        items: list[str] = []
        for item in value:
            norm = normalize_bitable_value(item)
            if norm not in (None, ""):
                items.append(str(norm))
        return ", ".join(items)
    return str(value)


def bitable_records_to_markdown(tables: list[tuple[str, list[dict[str, Any]]]]) -> str:
    """Render normalized Bitable tables as concise Markdown sections for agent planning."""
    sections: list[str] = []
    for table_name, records in tables:
        lines = [f"## {table_name} ({len(records)} rows)"]
        for idx, rec in enumerate(records, start=1):
            parts = [f"{k}: {v}" for k, v in rec.items() if v not in (None, "", [])]
            if parts:
                lines.append(f"{idx}. " + " | ".join(parts))
        sections.append("\n".join(lines))
    return "\n\n".join(sections).strip()


class FeishuClient:
    """Implements ``FeishuPort`` over Feishu/Lark Open Platform HTTP APIs."""

    def __init__(
        self,
        secrets: SecretStore | None,
        *,
        client: httpx.AsyncClient | None = None,
        base_url: str = DEFAULT_BASE_URL,
    ) -> None:
        self._secrets = secrets
        self._client = client or httpx.AsyncClient(timeout=20.0, trust_env=True)
        self._base_url = base_url.rstrip("/")
        self._token: str | None = None
        self._token_expires: float = 0.0
        self._token_key: tuple[str, str] | None = None

    async def _secret(self, name: str) -> str | None:
        if self._secrets is None:
            return None
        val = await self._secrets.get(name)
        return val.strip() if val and val.strip() else None

    async def status(self) -> dict[str, Any]:
        app_id = await self._secret(FEISHU_APP_ID)
        app_secret = await self._secret(FEISHU_APP_SECRET)
        webhook = await self._secret(FEISHU_WEBHOOK_URL)
        return {
            "app_configured": bool(app_id and app_secret),
            "webhook_configured": bool(webhook),
        }

    async def _tenant_token(self) -> str:
        app_id = await self._secret(FEISHU_APP_ID)
        app_secret = await self._secret(FEISHU_APP_SECRET)
        if not app_id or not app_secret:
            raise RuntimeError(
                "Feishu app credentials (FEISHU_APP_ID and FEISHU_APP_SECRET) are not configured"
            )
        now = time.monotonic()
        if (
            self._token
            and self._token_key == (app_id, app_secret)
            and now < self._token_expires
        ):
            return self._token
        resp = await self._client.post(
            f"{self._base_url}/auth/v3/tenant_access_token/internal",
            json={"app_id": app_id, "app_secret": app_secret},
        )
        resp.raise_for_status()
        data = resp.json()
        if data.get("code") != 0 or not data.get("tenant_access_token"):
            msg, _ = redact_secrets(str(data.get("msg") or "unknown error"))
            raise RuntimeError(f"Feishu auth failed (code {data.get('code')}): {msg}")
        self._token = str(data["tenant_access_token"])
        expire = int(data.get("expire") or 7200)
        self._token_expires = now + max(60, expire - 120)
        self._token_key = (app_id, app_secret)
        return self._token

    async def _get(
        self, path: str, *, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        token = await self._tenant_token()
        resp = await self._client.get(
            f"{self._base_url}{path}",
            headers={"Authorization": f"Bearer {token}"},
            params=params,
        )
        resp.raise_for_status()
        data = resp.json()
        if data.get("code") != 0:
            msg, _ = redact_secrets(str(data.get("msg") or "request failed"))
            raise RuntimeError(
                f"Feishu API {path} failed (code {data.get('code')}): {msg}"
            )
        return data.get("data") or {}

    async def check_connection(self) -> dict[str, Any]:
        st = await self.status()
        out: dict[str, Any] = {**st, "ok": False, "detail": ""}
        if st["app_configured"]:
            try:
                await self._tenant_token()
                out["ok"] = True
                out["detail"] = "Feishu Open Platform app authenticated"
            except Exception as exc:
                msg, _ = redact_secrets(str(exc))
                out["detail"] = msg
                return out
        elif st["webhook_configured"]:
            out["ok"] = True
            out["detail"] = "Webhook configured (app credentials not set)"
        else:
            out["detail"] = "Neither Feishu app credentials nor webhook URL is set"
        return out

    async def fetch_doc(
        self, ref: FeishuDocRef, *, source_id: str = ""
    ) -> FeishuFetchedDoc:
        if ref.kind == "wiki":
            node_data = await self._get(
                "/wiki/v2/spaces/get_node", params={"token": ref.token}
            )
            node = node_data.get("node") or {}
            obj_type = str(node.get("obj_type") or "docx").lower()
            obj_token = str(node.get("obj_token") or "")
            title_hint = str(node.get("title") or "")
            if not obj_token:
                raise RuntimeError(f"Wiki node {ref.token} has no obj_token")
            if obj_type == "bitable":
                return await self._fetch_bitable(
                    obj_token,
                    ref.table_id,
                    ref.view_id,
                    source_id=source_id,
                    title_hint=title_hint,
                    kind="wiki",
                )
            return await self._fetch_docx(
                obj_token,
                source_id=source_id,
                title_hint=title_hint,
                kind="wiki",
            )
        if ref.kind == "bitable":
            return await self._fetch_bitable(
                ref.token,
                ref.table_id,
                ref.view_id,
                source_id=source_id,
            )
        return await self._fetch_docx(ref.token, source_id=source_id)

    async def _fetch_docx(
        self,
        document_id: str,
        *,
        source_id: str = "",
        title_hint: str = "",
        kind: str = "docx",
    ) -> FeishuFetchedDoc:
        meta = await self._get(f"/docx/v1/documents/{document_id}")
        doc = meta.get("document") or {}
        title = str(doc.get("title") or title_hint or document_id)
        revision = str(doc.get("revision_id") or "")

        blocks: list[dict[str, Any]] = []
        page_token: str | None = None
        try:
            for _ in range(5):
                params: dict[str, Any] = {"page_size": 500}
                if page_token:
                    params["page_token"] = page_token
                page = await self._get(
                    f"/docx/v1/documents/{document_id}/blocks", params=params
                )
                blocks.extend(page.get("items") or [])
                if not page.get("has_more") or not page.get("page_token"):
                    break
                page_token = str(page["page_token"])
            markdown = docx_blocks_to_markdown(blocks)
        except Exception:
            raw = await self._get(f"/docx/v1/documents/{document_id}/raw_content")
            markdown = str(raw.get("content") or "").strip()

        return FeishuFetchedDoc(
            source_id=source_id,
            title=title,
            kind=kind,  # type: ignore[arg-type]
            revision=revision,
            markdown=markdown,
            fetched_at=utc_now(),
        )

    async def _fetch_bitable(
        self,
        app_token: str,
        table_id: str | None,
        view_id: str | None,
        *,
        source_id: str = "",
        title_hint: str = "",
        kind: str = "bitable",
    ) -> FeishuFetchedDoc:
        title = title_hint or app_token
        try:
            app_data = await self._get(f"/bitable/v1/apps/{app_token}")
            app_info = app_data.get("app") or {}
            title = str(app_info.get("name") or title)
        except Exception:
            pass

        table_specs: list[tuple[str, str]] = []
        if table_id:
            table_specs.append((table_id, table_id))
        else:
            tables_data = await self._get(
                f"/bitable/v1/apps/{app_token}/tables", params={"page_size": 20}
            )
            for item in (tables_data.get("items") or [])[:3]:
                tid = str(item.get("table_id") or "")
                tname = str(item.get("name") or tid)
                if tid:
                    table_specs.append((tid, tname))

        all_records: list[dict[str, Any]] = []
        rendered_tables: list[tuple[str, list[dict[str, Any]]]] = []
        for tid, tname in table_specs:
            params: dict[str, Any] = {"page_size": 200}
            if view_id and table_id and tid == table_id:
                params["view_id"] = view_id
            rec_data = await self._get(
                f"/bitable/v1/apps/{app_token}/tables/{tid}/records", params=params
            )
            norm_rows: list[dict[str, Any]] = []
            for item in rec_data.get("items") or []:
                fields = item.get("fields") or {}
                if not isinstance(fields, dict):
                    continue
                row = {
                    str(k): normalize_bitable_value(v)
                    for k, v in fields.items()
                    if v is not None
                }
                if row:
                    norm_rows.append(row)
                    all_records.append({"_table": tname, **row})
            rendered_tables.append((tname, norm_rows))

        markdown = bitable_records_to_markdown(rendered_tables)
        rev = hashlib.sha256(markdown.encode("utf-8")).hexdigest()[:16]
        return FeishuFetchedDoc(
            source_id=source_id,
            title=title,
            kind=kind,  # type: ignore[arg-type]
            revision=rev,
            markdown=markdown,
            records=all_records,
            fetched_at=utc_now(),
        )

    async def send_card(
        self, card: dict[str, Any], *, chat_id: str | None = None
    ) -> bool:
        if chat_id:
            token = await self._tenant_token()
            resp = await self._client.post(
                f"{self._base_url}/im/v1/messages",
                headers={"Authorization": f"Bearer {token}"},
                params={"receive_id_type": "chat_id"},
                json={
                    "receive_id": chat_id,
                    "msg_type": "interactive",
                    "content": json.dumps(card, ensure_ascii=False),
                },
            )
            resp.raise_for_status()
            data = resp.json()
            if data.get("code") != 0:
                msg, _ = redact_secrets(str(data.get("msg") or "send_card failed"))
                raise RuntimeError(f"Feishu send_card failed: {msg}")
            return True
        webhook = await self._secret(FEISHU_WEBHOOK_URL)
        if not webhook:
            return False
        resp = await self._client.post(
            webhook, json={"msg_type": "interactive", "card": card}
        )
        resp.raise_for_status()
        return True
