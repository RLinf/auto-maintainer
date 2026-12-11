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
import logging
import time
from datetime import UTC, datetime
from typing import Any

import httpx

from ..domain.clock import utc_now
from ..domain.mainlines import FeishuDocRef, FeishuFetchedDoc
from ..domain.ports import SecretStore
from ..domain.scrum import normalize_date_iso
from ..domain.secrets import redact_secrets

log = logging.getLogger(__name__)

FEISHU_APP_ID = "FEISHU_APP_ID"
FEISHU_APP_SECRET = "FEISHU_APP_SECRET"
FEISHU_WEBHOOK_URL = "FEISHU_WEBHOOK_URL"
FEISHU_VERIFICATION_TOKEN = "FEISHU_VERIFICATION_TOKEN"
FEISHU_SECRETS: tuple[str, ...] = (
    FEISHU_APP_ID,
    FEISHU_APP_SECRET,
    FEISHU_WEBHOOK_URL,
    FEISHU_VERIFICATION_TOKEN,
)

DEFAULT_BASE_URL = "https://open.feishu.cn/open-apis"
SYNC_MARKER = "[AM-SYNC]"
SYNC_TABLE_NAME = "AM实时同步"
SYNC_COLUMNS: tuple[str, ...] = (
    "模块",
    "任务/PR",
    "负责人/审阅人",
    "文档状态",
    "GitHub实况",
    "联动建议",
    "更新时间",
)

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
    """Convert Feishu Docx v1 blocks into clean Markdown preserving headings,
    nested list indentation, and todos.

    Stops before any ``[AM-SYNC]`` managed feedback block so auto-maintainer never
    re-ingests its own written progress summary as human planning text.
    """
    parent_by_id: dict[str, str] = {}
    root_ids: set[str] = set()
    for blk in blocks:
        if not isinstance(blk, dict):
            continue
        bid = str(blk.get("block_id") or "")
        pid = str(blk.get("parent_id") or "")
        if bid:
            parent_by_id[bid] = pid
            if blk.get("block_type") == 1 or not pid:
                root_ids.add(bid)

    def _depth(blk: dict[str, Any]) -> int:
        d = 0
        cur = str(blk.get("parent_id") or "")
        seen: set[str] = set()
        while cur and cur not in root_ids and cur not in seen and d < 6:
            seen.add(cur)
            d += 1
            cur = parent_by_id.get(cur, "")
        return d

    lines: list[str] = []
    for blk in blocks:
        if not isinstance(blk, dict):
            continue
        btype = blk.get("block_type")
        if btype == 1:
            # Page root block
            continue
        indent = "  " * _depth(blk)
        if btype in _HEADING_TYPES:
            key, level = _HEADING_TYPES[btype]
            body = blk.get(key) or {}
            text = _extract_elements_text(body.get("elements")).strip()
            if SYNC_MARKER in text:
                break
            if text:
                lines.append(f"\n{'#' * level} {text}")
        elif btype == 2:
            # Paragraph text
            text = _extract_elements_text(
                (blk.get("text") or {}).get("elements")
            ).strip()
            if text:
                lines.append(f"{indent}{text}")
        elif btype == 12:
            # Bullet list
            text = _extract_elements_text(
                (blk.get("bullet") or {}).get("elements")
            ).strip()
            if text:
                lines.append(f"{indent}- {text}")
        elif btype == 13:
            # Ordered list
            text = _extract_elements_text(
                (blk.get("ordered") or {}).get("elements")
            ).strip()
            if text:
                lines.append(f"{indent}1. {text}")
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
                lines.append(f"{indent}- [{'x' if done else ' '}] {text}")
        elif btype == 22:
            lines.append("---")
        else:
            # Fallback: inspect any nested dict holding ``elements``
            for val in blk.values():
                if isinstance(val, dict) and isinstance(val.get("elements"), list):
                    text = _extract_elements_text(val["elements"]).strip()
                    if text:
                        lines.append(f"{indent}{text}")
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
        self._bot_info: dict[str, str] | None = None
        self._bot_info_app_id: str | None = None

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

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        token = await self._tenant_token()
        resp = await self._client.request(
            method,
            f"{self._base_url}{path}",
            headers={"Authorization": f"Bearer {token}"},
            params=params,
            json=json_body,
        )
        data: dict[str, Any] | None = None
        try:
            parsed = resp.json()
            if isinstance(parsed, dict):
                data = parsed
        except Exception:
            data = None
        if data is not None and data.get("code") not in (None, 0):
            msg, _ = redact_secrets(str(data.get("msg") or "request failed"))
            raise RuntimeError(
                f"Feishu API {path} failed (code {data.get('code')}): {msg}"
            )
        resp.raise_for_status()
        if data is None:
            data = resp.json()
        if data.get("code") != 0:
            msg, _ = redact_secrets(str(data.get("msg") or "request failed"))
            raise RuntimeError(
                f"Feishu API {path} failed (code {data.get('code')}): {msg}"
            )
        return data.get("data") or {}

    async def _get(
        self, path: str, *, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        return await self._request_json("GET", path, params=params)

    async def bot_info(self) -> dict[str, str]:
        """Return the Feishu app bot's own ``open_id`` and ``app_name`` (cached)."""
        app_id = await self._secret(FEISHU_APP_ID)
        if not app_id:
            return {}
        if self._bot_info is not None and self._bot_info_app_id == app_id:
            return dict(self._bot_info)
        try:
            token = await self._tenant_token()
            resp = await self._client.get(
                f"{self._base_url}/bot/v3/info",
                headers={"Authorization": f"Bearer {token}"},
            )
            data = resp.json()
            if data.get("code") == 0 and isinstance(data.get("bot"), dict):
                bot = data["bot"]
                info = {
                    "open_id": str(bot.get("open_id") or "").strip(),
                    "app_name": str(bot.get("app_name") or "").strip(),
                }
                self._bot_info = info
                self._bot_info_app_id = app_id
                return dict(info)
        except Exception:
            log.debug("Feishu /bot/v3/info lookup failed", exc_info=True)
        return {}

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
            if obj_type == "sheet":
                return await self._fetch_sheet(
                    obj_token,
                    ref.table_id,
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
        if ref.kind == "sheet":
            return await self._fetch_sheet(
                ref.token,
                ref.table_id,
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
            raw_lines: list[str] = []
            for line in str(raw.get("content") or "").splitlines():
                if SYNC_MARKER in line:
                    break
                raw_lines.append(line)
            markdown = "\n".join(raw_lines).strip()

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
            for item in (tables_data.get("items") or [])[:5]:
                tid = str(item.get("table_id") or "")
                tname = str(item.get("name") or tid)
                if tid and tname != SYNC_TABLE_NAME:
                    table_specs.append((tid, tname))
                if len(table_specs) >= 3:
                    break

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

    async def _fetch_sheet(
        self,
        spreadsheet_token: str,
        sheet_id: str | None,
        *,
        source_id: str = "",
        title_hint: str = "",
        kind: str = "sheet",
    ) -> FeishuFetchedDoc:
        title = title_hint or spreadsheet_token
        try:
            meta = await self._get(f"/sheets/v3/spreadsheets/{spreadsheet_token}")
            sp = meta.get("spreadsheet") or {}
            title = str(sp.get("title") or title)
        except Exception:
            pass

        sheets_data = await self._get(
            f"/sheets/v3/spreadsheets/{spreadsheet_token}/sheets/query"
        )
        sheet_specs: list[tuple[str, str]] = []
        for item in sheets_data.get("sheets") or []:
            sid = str(item.get("sheet_id") or "")
            sname = str(item.get("title") or sid)
            if not sid or sname == SYNC_TABLE_NAME:
                continue
            if sheet_id and sid != sheet_id:
                continue
            sheet_specs.append((sid, sname))
            if len(sheet_specs) >= 3:
                break

        all_records: list[dict[str, Any]] = []
        rendered_tables: list[tuple[str, list[dict[str, Any]]]] = []
        for sid, sname in sheet_specs:
            val_data = await self._get(
                f"/sheets/v2/spreadsheets/{spreadsheet_token}/values/{sid}"
            )
            vr = val_data.get("valueRange") or {}
            raw_rows = vr.get("values") or []
            headers: list[str] = []
            norm_rows: list[dict[str, Any]] = []
            for raw_row in raw_rows:
                if not isinstance(raw_row, list):
                    continue
                vals = [normalize_bitable_value(c) for c in raw_row]
                if not any(v not in (None, "") for v in vals):
                    continue
                if not headers:
                    headers = [
                        str(v) if v not in (None, "") else f"col_{i + 1}"
                        for i, v in enumerate(vals)
                    ]
                    continue
                row = {
                    headers[i]: vals[i]
                    for i in range(min(len(headers), len(vals)))
                    if vals[i] not in (None, "")
                }
                if row:
                    norm_rows.append(row)
                    all_records.append({"_table": sname, **row})
            rendered_tables.append((sname, norm_rows))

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
            return await self.send_user_card(chat_id, card)
        webhook = await self._secret(FEISHU_WEBHOOK_URL)
        if not webhook:
            return False
        resp = await self._client.post(
            webhook, json={"msg_type": "interactive", "card": card}
        )
        resp.raise_for_status()
        return True

    async def send_user_card(self, target: str, card: dict[str, Any]) -> bool:
        """Send an interactive Feishu card directly to a user (email / open_id / user_id) or chat_id."""
        dest = (target or "").strip()
        if not dest:
            return False
        if "@" in dest:
            id_type = "email"
        elif dest.startswith("ou_"):
            id_type = "open_id"
        elif dest.startswith("oc_"):
            id_type = "chat_id"
        elif dest.startswith("on_"):
            id_type = "union_id"
        else:
            id_type = "user_id"
        await self._request_json(
            "POST",
            "/im/v1/messages",
            params={"receive_id_type": id_type},
            json_body={
                "receive_id": dest,
                "msg_type": "interactive",
                "content": json.dumps(card, ensure_ascii=False),
            },
        )
        return True

    async def write_doc_feedback(
        self,
        ref: FeishuDocRef,
        *,
        title: str,
        markdown: str,
        rows: list[dict[str, str]],
        sync_block_id: str | None = None,
    ) -> dict[str, Any]:
        """Non-destructively write live GitHub progress feedback back to a Feishu Docx, Wiki, Bitable, or Sheet."""
        if ref.kind == "wiki":
            node_data = await self._get(
                "/wiki/v2/spaces/get_node", params={"token": ref.token}
            )
            node = node_data.get("node") or {}
            obj_type = str(node.get("obj_type") or "docx").lower()
            obj_token = str(node.get("obj_token") or "")
            if not obj_token:
                raise RuntimeError(f"Wiki node {ref.token} has no obj_token")
            if obj_type == "bitable":
                return await self._writeback_bitable(obj_token, rows)
            if obj_type == "sheet":
                return await self._writeback_sheet(obj_token, rows)
            return await self._writeback_docx(
                obj_token, title, markdown, rows, sync_block_id=sync_block_id
            )
        if ref.kind == "bitable":
            return await self._writeback_bitable(ref.token, rows)
        if ref.kind == "sheet":
            return await self._writeback_sheet(ref.token, rows)
        return await self._writeback_docx(
            ref.token, title, markdown, rows, sync_block_id=sync_block_id
        )

    async def _writeback_docx(
        self,
        document_id: str,
        title: str,
        markdown: str,
        rows: list[dict[str, str]],
        *,
        sync_block_id: str | None = None,
    ) -> dict[str, Any]:
        body_text = (markdown or "").strip()[:9000]
        patch_body = {
            "update_text_elements": {"elements": [{"text_run": {"content": body_text}}]}
        }
        if sync_block_id:
            try:
                await self._request_json(
                    "PATCH",
                    f"/docx/v1/documents/{document_id}/blocks/{sync_block_id}",
                    json_body=patch_body,
                )
                return {
                    "ok": True,
                    "kind": "docx",
                    "sync_block_id": sync_block_id,
                    "updated_rows": len(rows),
                }
            except Exception:
                pass

        children_data = await self._get(
            f"/docx/v1/documents/{document_id}/blocks/{document_id}/children",
            params={"page_size": 500},
        )
        items = children_data.get("items") or []
        for idx, blk in enumerate(items):
            if not isinstance(blk, dict):
                continue
            txt = ""
            for val in blk.values():
                if isinstance(val, dict) and isinstance(val.get("elements"), list):
                    txt = _extract_elements_text(val["elements"])
                    break
            if SYNC_MARKER in txt and idx + 1 < len(items):
                nxt = items[idx + 1]
                nxt_id = str(nxt.get("block_id") or "")
                if nxt_id and nxt.get("block_type") in (2, 15):
                    await self._request_json(
                        "PATCH",
                        f"/docx/v1/documents/{document_id}/blocks/{nxt_id}",
                        json_body=patch_body,
                    )
                    return {
                        "ok": True,
                        "kind": "docx",
                        "sync_block_id": nxt_id,
                        "updated_rows": len(rows),
                    }

        created = await self._request_json(
            "POST",
            f"/docx/v1/documents/{document_id}/blocks/{document_id}/children",
            json_body={
                "children": [
                    {
                        "block_type": 4,
                        "heading2": {
                            "elements": [
                                {
                                    "text_run": {
                                        "content": f"🤖 Auto-Maintainer {title or '实时进展同步'} {SYNC_MARKER}"
                                    }
                                }
                            ]
                        },
                    },
                    {
                        "block_type": 15,
                        "quote": {"elements": [{"text_run": {"content": body_text}}]},
                    },
                ]
            },
        )
        new_children = created.get("children") or []
        body_bid = (
            str(new_children[1].get("block_id") or "")
            if len(new_children) >= 2 and isinstance(new_children[1], dict)
            else None
        )
        return {
            "ok": True,
            "kind": "docx",
            "sync_block_id": body_bid,
            "updated_rows": len(rows),
        }

    async def write_scrum_sections(
        self,
        ref: FeishuDocRef,
        *,
        expected_revision: str | None = None,
        force: bool = False,
        release_lines: list[dict[str, Any]] | None = None,
        pr_lines: list[dict[str, Any]] | None = None,
        day_heading: str | None = None,
        day_lines: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Surgically update `# Release`, `# PR`, and/or `# YYYY.MM.DD` sections
        in a Feishu Docx/Wiki document with optimistic ``revision_id`` checking."""
        document_id = ref.token
        if ref.kind == "wiki":
            node_data = await self._get(
                "/wiki/v2/spaces/get_node", params={"token": ref.token}
            )
            node = node_data.get("node") or {}
            obj_type = str(node.get("obj_type") or "docx").lower()
            obj_token = str(node.get("obj_token") or "")
            if not obj_token:
                raise RuntimeError(f"Wiki node {ref.token} has no obj_token")
            if obj_type != "docx":
                return {
                    "ok": False,
                    "conflict": False,
                    "reason": f"Scrum section write-back requires a Docx/Wiki doc (got {obj_type})",
                }
            document_id = obj_token
        elif ref.kind != "docx":
            return {
                "ok": False,
                "conflict": False,
                "reason": f"Scrum section write-back requires a Docx/Wiki doc (got {ref.kind})",
            }

        meta = await self._get(f"/docx/v1/documents/{document_id}")
        doc = meta.get("document") or {}
        current_rev = str(doc.get("revision_id") or "")
        if (
            expected_revision
            and not force
            and current_rev
            and current_rev != expected_revision
        ):
            return {
                "ok": False,
                "conflict": True,
                "expected_revision": expected_revision,
                "current_revision": current_rev,
                "reason": "Feishu document changed since last sync",
            }

        children = await self._list_docx_children(document_id)
        updated_sections: list[str] = []

        def _block_text(blk: dict[str, Any]) -> str:
            for val in blk.values():
                if isinstance(val, dict) and isinstance(val.get("elements"), list):
                    return _extract_elements_text(val["elements"]).strip()
            return ""

        def _h1_spans(items: list[dict[str, Any]]) -> list[tuple[int, int, str]]:
            h1s = [
                (idx, _block_text(blk))
                for idx, blk in enumerate(items)
                if isinstance(blk, dict) and blk.get("block_type") == 3
            ]
            spans: list[tuple[int, int, str]] = []
            for pos, (start, txt) in enumerate(h1s):
                end = h1s[pos + 1][0] if pos + 1 < len(h1s) else len(items)
                spans.append((start, end, txt))
            return spans

        def _to_docx_block(spec: dict[str, Any]) -> dict[str, Any]:
            kind = str(spec.get("kind") or "text")
            elements = list(spec.get("elements") or [])
            if not elements:
                elements = [{"text_run": {"content": str(spec.get("text") or "")}}]
            if kind == "heading1":
                return {"block_type": 3, "heading1": {"elements": elements}}
            if kind == "heading2":
                return {"block_type": 4, "heading2": {"elements": elements}}
            if kind == "heading3":
                return {"block_type": 5, "heading3": {"elements": elements}}
            if kind == "heading4":
                return {"block_type": 6, "heading4": {"elements": elements}}
            if kind == "heading5":
                return {"block_type": 7, "heading5": {"elements": elements}}
            if kind == "bullet":
                return {"block_type": 12, "bullet": {"elements": elements}}
            if kind == "ordered":
                return {"block_type": 13, "ordered": {"elements": elements}}
            if kind == "todo":
                return {
                    "block_type": 17,
                    "todo": {
                        "elements": elements,
                        "style": {"done": bool(spec.get("done", False))},
                    },
                }
            return {"block_type": 2, "text": {"elements": elements}}

        async def _insert_blocks(index: int, specs: list[dict[str, Any]]) -> None:
            docx_blocks = [_to_docx_block(s) for s in specs]
            cursor = index
            for start in range(0, len(docx_blocks), 45):
                batch = docx_blocks[start : start + 45]
                await self._request_json(
                    "POST",
                    f"/docx/v1/documents/{document_id}/blocks/{document_id}/children",
                    json_body={"children": batch, "index": cursor},
                )
                cursor += len(batch)

        async def _replace_section_body(
            start: int, end: int, specs: list[dict[str, Any]]
        ) -> None:
            if end > start + 1:
                await self._request_json(
                    "DELETE",
                    f"/docx/v1/documents/{document_id}/blocks/{document_id}/children/batch_delete",
                    json_body={"start_index": start + 1, "end_index": end},
                )
            if specs:
                await _insert_blocks(start + 1, specs)

        if release_lines is not None:
            spans = _h1_spans(children)
            rel_span = next(
                (s for s in spans if "release" in s[2].lower() or "版本" in s[2]),
                None,
            )
            if rel_span is not None:
                await _replace_section_body(rel_span[0], rel_span[1], release_lines)
            else:
                await _insert_blocks(
                    0,
                    [
                        {
                            "kind": "heading1",
                            "elements": [{"text_run": {"content": "Release"}}],
                        },
                        *release_lines,
                    ],
                )
            updated_sections.append("release")
            children = await self._list_docx_children(document_id)

        if pr_lines is not None:
            spans = _h1_spans(children)
            pr_span = next(
                (
                    s
                    for s in spans
                    if s[2].strip().lower() == "pr"
                    or s[2].strip().lower().startswith("pr ")
                    or "pull request" in s[2].lower()
                ),
                None,
            )
            has_embedded_table = pr_span is not None and any(
                isinstance(b, dict) and b.get("block_type") in (18, 53)
                for b in children[pr_span[0] + 1 : pr_span[1]]
            )
            if has_embedded_table:
                # Never overwrite embedded Bitable / reference_base blocks inside `# PR`!
                pass
            elif pr_span is not None:
                await _replace_section_body(pr_span[0], pr_span[1], pr_lines)
                updated_sections.append("pr")
                children = await self._list_docx_children(document_id)
            else:
                rel_span = next(
                    (s for s in spans if "release" in s[2].lower() or "版本" in s[2]),
                    None,
                )
                insert_at = rel_span[1] if rel_span is not None else 0
                await _insert_blocks(
                    insert_at,
                    [
                        {
                            "kind": "heading1",
                            "elements": [{"text_run": {"content": "PR"}}],
                        },
                        *pr_lines,
                    ],
                )
                updated_sections.append("pr")
                children = await self._list_docx_children(document_id)

        if day_heading and day_lines is not None:
            target_iso = normalize_date_iso(day_heading)
            spans = _h1_spans(children)
            day_span = next(
                (
                    s
                    for s in spans
                    if (
                        target_iso is not None
                        and normalize_date_iso(s[2]) == target_iso
                    )
                    or s[2].strip() == day_heading.strip()
                ),
                None,
            )
            if day_span is not None:
                await _replace_section_body(day_span[0], day_span[1], day_lines)
            else:
                pr_span = next(
                    (
                        s
                        for s in spans
                        if s[2].strip().lower() == "pr"
                        or s[2].strip().lower().startswith("pr ")
                        or "pull request" in s[2].lower()
                    ),
                    None,
                )
                rel_span = next(
                    (s for s in spans if "release" in s[2].lower() or "版本" in s[2]),
                    None,
                )
                insert_at = (
                    pr_span[1]
                    if pr_span is not None
                    else (rel_span[1] if rel_span is not None else 0)
                )
                await _insert_blocks(
                    insert_at,
                    [
                        {
                            "kind": "heading1",
                            "elements": [{"text_run": {"content": day_heading}}],
                        },
                        *day_lines,
                    ],
                )
            updated_sections.append(f"day:{day_heading}")

        meta_after = await self._get(f"/docx/v1/documents/{document_id}")
        doc_after = meta_after.get("document") or {}
        new_rev = str(doc_after.get("revision_id") or current_rev)
        return {
            "ok": True,
            "conflict": False,
            "kind": "docx",
            "revision": new_rev,
            "updated_sections": updated_sections,
        }

    async def _list_docx_children(self, document_id: str) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        page_token: str | None = None
        for _ in range(5):
            params: dict[str, Any] = {"page_size": 500}
            if page_token:
                params["page_token"] = page_token
            data = await self._get(
                f"/docx/v1/documents/{document_id}/blocks/{document_id}/children",
                params=params,
            )
            items.extend(data.get("items") or [])
            if not data.get("has_more") or not data.get("page_token"):
                break
            page_token = str(data["page_token"])
        return items

    async def fetch_scrum_embedded_tables(
        self, ref: FeishuDocRef
    ) -> list[dict[str, Any]]:
        """Discover embedded ``reference_base`` (type 53) and ``bitable`` (type 18)
        blocks in a Feishu Docx/Wiki document and fetch their fields and records."""
        document_id = ref.token
        if ref.kind == "wiki":
            node_data = await self._get(
                "/wiki/v2/spaces/get_node", params={"token": ref.token}
            )
            node = node_data.get("node") or {}
            obj_type = str(node.get("obj_type") or "docx").lower()
            obj_token = str(node.get("obj_token") or "")
            if not obj_token or obj_type != "docx":
                return []
            document_id = obj_token
        elif ref.kind != "docx":
            return []

        children = await self._list_docx_children(document_id)
        results: list[dict[str, Any]] = []
        last_heading = ""
        for blk in children:
            if not isinstance(blk, dict):
                continue
            bt = blk.get("block_type")
            if bt in _HEADING_TYPES:
                key, _ = _HEADING_TYPES[bt]
                txt = _extract_elements_text(
                    (blk.get(key) or {}).get("elements")
                ).strip()
                txt = txt.strip("*").strip()
                if txt:
                    last_heading = txt
                continue
            if bt not in (18, 53):
                continue
            raw_obj = blk.get("reference_base") or blk.get("bitable") or {}
            tok = str(raw_obj.get("token") or "").strip()
            view_id = str(raw_obj.get("view_id") or "").strip() or None
            if not tok:
                continue
            parts = tok.split("_", 1)
            app_token = parts[0]
            table_id = parts[1] if len(parts) > 1 else ""
            try:
                app_title = last_heading or app_token
                try:
                    app_info = (await self._get(f"/bitable/v1/apps/{app_token}")).get(
                        "app"
                    ) or {}
                    app_title = str(app_info.get("name") or app_title)
                except Exception:
                    pass
                if not table_id:
                    tlist = (
                        await self._get(
                            f"/bitable/v1/apps/{app_token}/tables",
                            params={"page_size": 20},
                        )
                    ).get("items") or []
                    if tlist:
                        table_id = str(tlist[0].get("table_id") or "")
                if not table_id:
                    continue
                fields_data = await self._get(
                    f"/bitable/v1/apps/{app_token}/tables/{table_id}/fields",
                    params={"page_size": 100},
                )
                fields_meta = fields_data.get("items") or []
                rec_params: dict[str, Any] = {"page_size": 200}
                if view_id:
                    rec_params["view_id"] = view_id
                records: list[dict[str, Any]] = []
                pt: str | None = None
                for _ in range(3):
                    if pt:
                        rec_params["page_token"] = pt
                    rec_data = await self._get(
                        f"/bitable/v1/apps/{app_token}/tables/{table_id}/records",
                        params=rec_params,
                    )
                    records.extend(rec_data.get("items") or [])
                    if not rec_data.get("has_more") or not rec_data.get("page_token"):
                        break
                    pt = str(rec_data["page_token"])
                results.append(
                    {
                        "app_token": app_token,
                        "table_id": table_id,
                        "view_id": view_id,
                        "title": app_title,
                        "section_heading": last_heading,
                        "fields": fields_meta,
                        "records": records,
                    }
                )
            except Exception:
                log.warning(
                    "failed to fetch embedded Feishu Bitable %s (%s)",
                    tok,
                    last_heading,
                    exc_info=True,
                )
        return results

    async def upsert_bitable_record(
        self,
        app_token: str,
        table_id: str,
        fields: dict[str, Any],
        *,
        record_id: str | None = None,
    ) -> dict[str, Any]:
        """Update an existing Feishu Bitable record (preserving untouched columns) or create a new one."""
        if record_id:
            data = await self._request_json(
                "PUT",
                f"/bitable/v1/apps/{app_token}/tables/{table_id}/records/{record_id}",
                json_body={"fields": fields},
            )
            rec = data.get("record") or {}
            return {
                "ok": True,
                "record_id": str(rec.get("record_id") or record_id),
                "action": "updated",
            }
        data = await self._request_json(
            "POST",
            f"/bitable/v1/apps/{app_token}/tables/{table_id}/records",
            json_body={"fields": fields},
        )
        rec = data.get("record") or {}
        return {
            "ok": True,
            "record_id": str(rec.get("record_id") or ""),
            "action": "created",
        }

    async def _writeback_bitable(
        self, app_token: str, rows: list[dict[str, str]]
    ) -> dict[str, Any]:
        tables_data = await self._get(
            f"/bitable/v1/apps/{app_token}/tables", params={"page_size": 50}
        )
        table_id: str | None = None
        for item in tables_data.get("items") or []:
            if str(item.get("name") or "") == SYNC_TABLE_NAME:
                table_id = str(item.get("table_id") or "")
                break

        if not table_id:
            created = await self._request_json(
                "POST",
                f"/bitable/v1/apps/{app_token}/tables",
                json_body={
                    "table": {
                        "name": SYNC_TABLE_NAME,
                        "fields": [{"field_name": c, "type": 1} for c in SYNC_COLUMNS],
                    }
                },
            )
            table_id = str(created.get("table_id") or "")
            if not table_id:
                raise RuntimeError("Failed to create Feishu Bitable sync table")
        else:
            existing = await self._get(
                f"/bitable/v1/apps/{app_token}/tables/{table_id}/records",
                params={"page_size": 200},
            )
            rec_ids = [
                str(r.get("record_id"))
                for r in (existing.get("items") or [])
                if r.get("record_id")
            ]
            if rec_ids:
                await self._request_json(
                    "POST",
                    f"/bitable/v1/apps/{app_token}/tables/{table_id}/records/batch_delete",
                    json_body={"records": rec_ids},
                )

        batch = rows[:200]
        if batch:
            await self._request_json(
                "POST",
                f"/bitable/v1/apps/{app_token}/tables/{table_id}/records/batch_create",
                json_body={
                    "records": [
                        {"fields": {c: str(r.get(c, "")) for c in SYNC_COLUMNS}}
                        for r in batch
                    ]
                },
            )
        return {
            "ok": True,
            "kind": "bitable",
            "sync_block_id": table_id,
            "updated_rows": len(batch),
        }

    async def _writeback_sheet(
        self, spreadsheet_token: str, rows: list[dict[str, str]]
    ) -> dict[str, Any]:
        sheets_data = await self._get(
            f"/sheets/v3/spreadsheets/{spreadsheet_token}/sheets/query"
        )
        sheet_id: str | None = None
        for item in sheets_data.get("sheets") or []:
            if str(item.get("title") or "") == SYNC_TABLE_NAME:
                sheet_id = str(item.get("sheet_id") or "")
                break

        if not sheet_id:
            created = await self._request_json(
                "POST",
                f"/sheets/v2/spreadsheets/{spreadsheet_token}/sheets_batch_update",
                json_body={
                    "requests": [
                        {"addSheet": {"properties": {"title": SYNC_TABLE_NAME}}}
                    ]
                },
            )
            replies = created.get("replies") or []
            if replies and isinstance(replies[0], dict):
                sheet_id = str(
                    ((replies[0].get("addSheet") or {}).get("properties") or {}).get(
                        "sheetId"
                    )
                    or ""
                )
            if not sheet_id:
                raise RuntimeError("Failed to create Feishu Sheet sync tab")

        batch = rows[:300]
        values = [list(SYNC_COLUMNS)] + [
            [str(r.get(c, "")) for c in SYNC_COLUMNS] for r in batch
        ]
        await self._request_json(
            "PUT",
            f"/sheets/v2/spreadsheets/{spreadsheet_token}/values",
            json_body={
                "valueRange": {
                    "range": f"{sheet_id}!A1:G{len(values)}",
                    "values": values,
                }
            },
        )
        return {
            "ok": True,
            "kind": "sheet",
            "sync_block_id": sheet_id,
            "updated_rows": len(batch),
        }

    async def reply_message(self, message_id: str, card: dict[str, Any]) -> bool:
        """Reply to a Feishu message (DM or group) with an Interactive Card."""
        mid = (message_id or "").strip()
        if not mid:
            return False
        await self._request_json(
            "POST",
            f"/im/v1/messages/{mid}/reply",
            json_body={
                "msg_type": "interactive",
                "content": json.dumps(card, ensure_ascii=False),
            },
        )
        return True

    async def get_user_info(self, open_id: str) -> dict[str, str]:
        """Look up a Feishu user's email and display name by open_id (best-effort)."""
        oid = (open_id or "").strip()
        if not oid:
            return {}
        try:
            data = await self._get(
                f"/contact/v3/users/{oid}",
                params={"user_id_type": "open_id"},
            )
            user = data.get("user") if isinstance(data, dict) else None
            if not isinstance(user, dict):
                return {"open_id": oid}
            return {
                "open_id": oid,
                "email": str(
                    user.get("email") or user.get("enterprise_email") or ""
                ).strip(),
                "name": str(user.get("name") or "").strip(),
            }
        except Exception:
            return {"open_id": oid}

    async def list_chat_members(self, chat_id: str) -> list[dict[str, str]]:
        """List human members of a Feishu group chat (open_id, name, optional email)."""
        cid = (chat_id or "").strip()
        if not cid:
            return []
        members: list[dict[str, str]] = []
        page_token: str | None = None
        for _ in range(10):
            params: dict[str, Any] = {"member_id_type": "open_id", "page_size": 100}
            if page_token:
                params["page_token"] = page_token
            data = await self._get(f"/im/v1/chats/{cid}/members", params=params)
            for item in data.get("items") or []:
                if not isinstance(item, dict):
                    continue
                oid = str(item.get("member_id") or "").strip()
                if not oid:
                    continue
                members.append(
                    {
                        "open_id": oid,
                        "name": str(item.get("name") or "").strip(),
                    }
                )
            if not data.get("has_more") or not data.get("page_token"):
                break
            page_token = str(data["page_token"])
        return members

    async def get_message(self, message_id: str) -> list[dict[str, Any]]:
        """Fetch a Feishu message by id. For ``merge_forward`` messages, Feishu
        returns the container plus all forwarded child messages in ``items``."""
        mid = (message_id or "").strip()
        if not mid:
            return []
        try:
            data = await self._get(
                f"/im/v1/messages/{mid}",
                params={"user_id_type": "open_id"},
            )
            items = data.get("items") if isinstance(data, dict) else None
            if isinstance(items, list):
                return [it for it in items if isinstance(it, dict)]
            return []
        except Exception:
            return []

    @staticmethod
    def _sniff_image_mime(raw: bytes) -> str | None:
        if raw.startswith(b"\x89PNG\r\n\x1a\n"):
            return "image/png"
        if raw.startswith(b"\xff\xd8\xff"):
            return "image/jpeg"
        if raw.startswith((b"GIF87a", b"GIF89a")):
            return "image/gif"
        if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
            return "image/webp"
        if raw.startswith(b"BM"):
            return "image/bmp"
        return None

    @staticmethod
    def _json_error_detail(raw: bytes) -> str | None:
        if not raw or not raw.lstrip().startswith(b"{"):
            return None
        try:
            payload = json.loads(raw.decode("utf-8", errors="replace"))
        except Exception:
            return None
        if not isinstance(payload, dict) or "code" not in payload:
            return None
        code = payload.get("code")
        if not isinstance(code, int) or code == 0:
            return None
        msg, _ = redact_secrets(str(payload.get("msg") or "request failed"))
        return f"code={code} msg={msg[:200]}"

    def _read_media_response(
        self,
        resp: httpx.Response,
        *,
        rtype: str,
        max_bytes: int,
        label: str,
    ) -> tuple[bytes, str] | None:
        raw = resp.content
        if resp.status_code != 200:
            detail = self._json_error_detail(raw)
            log.debug(
                "Feishu media download %s failed (HTTP %s%s)",
                label,
                resp.status_code,
                f", {detail}" if detail else "",
            )
            return None
        if not raw or len(raw) > max_bytes:
            log.debug(
                "Feishu media download %s skipped (bytes=%s, max=%s)",
                label,
                len(raw),
                max_bytes,
            )
            return None
        ctype = resp.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if ctype == "application/json" or rtype == "image":
            err_detail = self._json_error_detail(raw)
            if err_detail is not None:
                log.debug(
                    "Feishu media download %s returned JSON error (%s)",
                    label,
                    err_detail,
                )
                return None
        if rtype == "image":
            sniffed = self._sniff_image_mime(raw)
            if sniffed and (not ctype or ctype == "application/octet-stream"):
                ctype = sniffed
            elif not ctype:
                ctype = sniffed or "image/png"
        elif not ctype:
            ctype = "application/octet-stream"
        return raw, ctype

    async def download_message_resource(
        self,
        message_id: str,
        file_key: str,
        *,
        resource_type: str = "image",
        max_bytes: int = 10 * 1024 * 1024,
    ) -> tuple[bytes, str] | None:
        """Download an image or file attachment from a Feishu message (capped at ``max_bytes``)."""
        mid = (message_id or "").strip()
        fkey = (file_key or "").strip()
        if not mid or not fkey:
            return None
        rtype = "file" if resource_type == "file" else "image"
        try:
            token = await self._tenant_token()
            resp = await self._client.get(
                f"{self._base_url}/im/v1/messages/{mid}/resources/{fkey}",
                headers={"Authorization": f"Bearer {token}"},
                params={"type": rtype},
            )
            return self._read_media_response(
                resp,
                rtype=rtype,
                max_bytes=max_bytes,
                label=f"message={mid} resource={fkey} type={rtype}",
            )
        except Exception:
            log.debug(
                "Feishu download_message_resource failed for %s/%s",
                mid,
                fkey,
                exc_info=True,
            )
            return None

    async def download_image(
        self,
        image_key: str,
        *,
        max_bytes: int = 10 * 1024 * 1024,
    ) -> tuple[bytes, str] | None:
        """Download an app-uploaded Feishu image by ``image_key`` (fallback for message resources)."""
        ikey = (image_key or "").strip()
        if not ikey:
            return None
        try:
            token = await self._tenant_token()
            resp = await self._client.get(
                f"{self._base_url}/im/v1/images/{ikey}",
                headers={"Authorization": f"Bearer {token}"},
            )
            return self._read_media_response(
                resp,
                rtype="image",
                max_bytes=max_bytes,
                label=f"image={ikey}",
            )
        except Exception:
            log.debug("Feishu download_image failed for %s", ikey, exc_info=True)
            return None
