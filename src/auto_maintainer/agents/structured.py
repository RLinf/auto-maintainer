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

"""Structured output: extracting JSON from agent text, validating it, and asking for repairs."""

from __future__ import annotations

import copy
import json
import logging
import re
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

log = logging.getLogger(__name__)

M = TypeVar("M", bound=BaseModel)

_FENCE_OPEN_RE = re.compile(r"^[ \t]*```([^\r\n]*)\r?\n", re.MULTILINE)
_FENCE_CLOSE_RE = re.compile(r"[ \t]*```[ \t]*(?:\r?\n|$)")
_FENCE_CLOSE_LINE_RE = re.compile(r"^[ \t]*```[ \t]*(?:\r?\n|$)", re.MULTILINE)


def extract_json(text: str) -> dict[str, Any] | None:
    """Return the JSON object in an agent's final message, or ``None``.

    A fenced ``json`` block wins; the last parseable fenced block is used when there
    are several. Fenced blocks are parsed with ``JSONDecoder.raw_decode`` so triple
    backticks inside JSON string values do not end the block early. Otherwise the
    last top-level JSON object in the text is used.
    """
    if not text:
        return None
    decoder = json.JSONDecoder()
    fenced: dict[str, Any] | None = None
    pos = 0
    while True:
        match = _FENCE_OPEN_RE.search(text, pos)
        if match is None:
            break
        lang = match.group(1).strip().lower()
        if lang in ("", "json"):
            start = match.end()
            while start < len(text) and text[start] in " \t\r\n":
                start += 1
            if start < len(text) and text[start] == "{":
                try:
                    value, end = decoder.raw_decode(text, start)
                except json.JSONDecodeError:
                    pass
                else:
                    if isinstance(value, dict):
                        tail = end
                        while tail < len(text) and text[tail] in " \t\r\n":
                            tail += 1
                        close = _FENCE_CLOSE_RE.match(text, tail)
                        if close is not None:
                            fenced = value
                            pos = close.end()
                            continue
        close_in_block = _FENCE_CLOSE_LINE_RE.search(text, match.end())
        pos = close_in_block.end() if close_in_block is not None else match.end()
    if fenced is not None:
        return fenced
    found: dict[str, Any] | None = None
    pos = text.find("{")
    while pos != -1:
        try:
            value, end = decoder.raw_decode(text, pos)
        except json.JSONDecodeError:
            pos = text.find("{", pos + 1)
            continue
        if isinstance(value, dict):
            found = value
        pos = text.find("{", end)
    return found


def validate(
    data: dict[str, Any] | None, model: type[M]
) -> tuple[M | None, str | None]:
    """Validate ``data`` against ``model``.

    Returns:
        ``(instance, None)`` on success, or ``(None, error)`` where ``error`` says
        what was expected and what was found.
    """
    if data is None:
        return None, NO_JSON
    try:
        return model.model_validate(data), None
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(p) for p in err['loc']) or '<root>'}: {err['msg']}"
            for err in exc.errors()[:20]
        )
        return None, f"the JSON object does not match the schema: {problems}"


def schema_instructions(schema: dict[str, Any], prompt: str = "") -> str:
    """A prompt suffix asking for one fenced JSON object that matches ``schema``;
    without the schema itself when ``prompt`` holds it already (``schema_hint``), so
    the agent does not read it twice."""
    if prompt and json.dumps(schema, ensure_ascii=False) in prompt:
        return (
            "\n\n## Output format\n\n"
            "End your answer with exactly one JSON object in a fenced ```json block. "
            "It must validate against the JSON schema given above; put nothing after "
            "the block.\n"
        )
    return (
        "\n\n## Output format\n\n"
        "End your answer with exactly one JSON object in a fenced ```json block. "
        "It must validate against this JSON schema; put nothing after the block.\n\n"
        f"```json\n{json.dumps(schema, indent=2, ensure_ascii=False)}\n```\n"
    )


NO_JSON = "expected one JSON object in the final message, found none"
"""The error of a final message without a result: the agent stopped, perhaps before it
was done."""


def repair_prompt(error: str, previous_text: str, schema: dict[str, Any]) -> str:
    """A follow-up turn asking the agent to fix an invalid structured answer."""
    excerpt = previous_text.strip()
    if len(excerpt) > 4000:
        excerpt = excerpt[-4000:]
    return (
        "Your previous answer could not be used: "
        f"{error}.\n\n"
        "Previous answer (end of it):\n\n"
        f"<previous_answer>\n{excerpt}\n</previous_answer>\n"
        + (
            "Your turn ended without the result. If the task is not done, finish it "
            "now: wait for every command you started until it ends, and do the steps "
            "left. Then end your turn with only the JSON object."
            if error == NO_JSON
            else "Reply again with only the corrected JSON object."
        )
        + schema_instructions(schema)
    )


_SCHEMA_MAPS = ("properties", "$defs", "definitions")
_TYPED_KEYS = ("type", "anyOf", "$ref", "enum", "const")
_UNSUPPORTED_STRICT_KEYS = ("oneOf", "allOf", "not", "patternProperties")


def _typed_map_value(node: dict[str, Any]) -> dict[str, Any] | None:
    """Return the value schema when ``node`` is a typed map (``dict[str, T]``),
    meaning an object without ``properties`` whose ``additionalProperties`` is a
    typed schema dict; ``None`` otherwise."""
    if node.get("type") != "object" or isinstance(node.get("properties"), dict):
        return None
    ap = node.get("additionalProperties")
    if isinstance(ap, dict) and any(key in ap for key in _TYPED_KEYS):
        return ap
    return None


def has_open_object(schema: dict[str, Any]) -> bool:
    """Whether ``schema`` contains an object whose keys cannot be represented in
    strict JSON schema without dropping values (for example ``dict[str, Any]`` or a
    root object without ``properties``)."""
    found = False

    def visit(node: Any, *, is_map: bool = False, is_root: bool = False) -> None:
        nonlocal found
        if found:
            return
        if isinstance(node, list):
            for item in node:
                visit(item)
            return
        if not isinstance(node, dict):
            return
        if is_map:
            for value in node.values():
                visit(value)
            return
        if node.get("type") == "object" and not isinstance(
            node.get("properties"), dict
        ):
            ap = node.get("additionalProperties")
            if ap is False:
                return
            val_schema = None if is_root else _typed_map_value(node)
            if val_schema is None:
                found = True
                return
            visit(val_schema)
            return
        for key, value in node.items():
            visit(value, is_map=key in _SCHEMA_MAPS)

    visit(schema, is_root=True)
    return found


def strict_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Convert a Pydantic JSON schema to the strict form OpenAI/Codex requires.

    Every ``type: "object"`` node gets ``properties``, ``required`` listing every
    property, and ``additionalProperties: false``; ``default`` keywords and ``$ref``
    siblings are removed. Non-root typed maps (``dict[str, T]``, an object without
    ``properties`` and with a typed ``additionalProperties`` schema) become arrays of
    strict ``{key, value}`` objects so dynamic keys remain expressible and can be
    restored with :func:`restore_strict_output`.
    """
    out = copy.deepcopy(schema)

    def visit(node: Any, *, is_map: bool = False, is_root: bool = False) -> None:
        if isinstance(node, list):
            for item in node:
                visit(item)
            return
        if not isinstance(node, dict):
            return
        if is_map:
            for value in node.values():
                visit(value)
            return
        node.pop("default", None)
        if "$ref" in node:
            ref = node["$ref"]
            node.clear()
            node["$ref"] = ref
            return
        if node.get("type") == "object":
            val_schema = None if is_root else _typed_map_value(node)
            if val_schema is not None:
                strict_val = copy.deepcopy(val_schema)
                visit(strict_val)
                meta = {k: node[k] for k in ("title", "description") if k in node}
                node.clear()
                node.update(meta)
                node["type"] = "array"
                node["items"] = {
                    "type": "object",
                    "properties": {
                        "key": {"type": "string"},
                        "value": strict_val,
                    },
                    "required": ["key", "value"],
                    "additionalProperties": False,
                }
                return
            props = node.get("properties")
            if not isinstance(props, dict):
                props = {}
                node["properties"] = props
            node["required"] = list(props)
            node["additionalProperties"] = False
        for key, value in node.items():
            visit(value, is_map=key in _SCHEMA_MAPS)

    visit(out, is_root=True)
    return out


def _resolve_ref(
    node: dict[str, Any], root: dict[str, Any]
) -> tuple[dict[str, Any], bool]:
    """Follow local ``#/...`` ``$ref`` pointers in ``root``.

    Returns:
        ``(resolved_node, ok)`` where ``ok`` is ``False`` if a local ``$ref`` target
        is missing or cycles back to itself.
    """
    seen: set[str] = set()
    cur = node
    while isinstance(cur, dict) and isinstance(cur.get("$ref"), str):
        ref = cur["$ref"]
        if not ref.startswith("#/"):
            return cur, True
        if ref in seen:
            return cur, False
        seen.add(ref)
        target: Any = root
        for part in ref[2:].split("/"):
            part = part.replace("~1", "/").replace("~0", "~")
            if isinstance(target, dict) and part in target:
                target = target[part]
            else:
                return cur, False
        if not isinstance(target, dict):
            return cur, False
        cur = target
    return cur, True


def validate_strict_schema(schema: dict[str, Any]) -> list[str]:
    """Validate that ``schema`` satisfies OpenAI/Codex strict JSON schema rules.

    Returns a list of error strings; an empty list means the schema is valid.
    """
    if not isinstance(schema, dict):
        return ["schema: must be a JSON object"]
    errors: list[str] = []
    if schema.get("type") != "object":
        errors.append("schema: root schema must have type 'object'")

    def visit(node: Any, path: str, *, is_map: bool = False) -> None:
        if isinstance(node, list):
            for idx, item in enumerate(node):
                visit(item, f"{path}[{idx}]")
            return
        if not isinstance(node, dict):
            return
        if is_map:
            for key, value in node.items():
                visit(value, f"{path}.{key}")
            return
        if "default" in node:
            errors.append(f"{path}: 'default' is not allowed in strict schemas")
        if "$ref" in node:
            if set(node) != {"$ref"}:
                siblings = sorted(k for k in node if k != "$ref")
                errors.append(f"{path}: '$ref' cannot have sibling keys {siblings}")
            _, ok = _resolve_ref(node, schema)
            if not ok:
                errors.append(f"{path}: unresolved '$ref' {node['$ref']!r}")
            return
        for bad in _UNSUPPORTED_STRICT_KEYS:
            if bad in node:
                errors.append(f"{path}: '{bad}' is not supported in strict schemas")
        if not any(key in node for key in _TYPED_KEYS):
            errors.append(
                f"{path}: schema node must define type, anyOf, $ref, enum, or const"
            )
        if node.get("type") == "object":
            props = node.get("properties")
            if not isinstance(props, dict):
                errors.append(f"{path}.properties: is required for object schemas")
            if node.get("additionalProperties") is not False:
                errors.append(
                    f"{path}: 'additionalProperties' must be false for object schemas"
                )
            if isinstance(props, dict):
                req = node.get("required")
                if (
                    not isinstance(req, list)
                    or not all(isinstance(k, str) for k in req)
                    or len(req) != len(props)
                    or set(req) != set(props)
                ):
                    errors.append(
                        f"{path}: 'required' must list every property of the object"
                    )
        if node.get("type") == "array" and not isinstance(node.get("items"), dict):
            errors.append(f"{path}: 'items' schema is required for array schemas")
        for key, value in node.items():
            if key in _SCHEMA_MAPS:
                visit(value, f"{path}.{key}", is_map=True)
            elif key in ("items", "anyOf"):
                visit(value, f"{path}.{key}")

    visit(schema, "schema")
    return errors


def prepare_strict_schema(schema: dict[str, Any]) -> dict[str, Any] | None:
    """Build and validate a strict schema for CLIs like Codex before submission.

    Returns ``None`` when ``schema`` contains an open untyped object (such as
    ``dict[str, Any]``) that strict mode cannot express without losing keys, or when
    the generated schema fails :func:`validate_strict_schema`.
    """
    if has_open_object(schema):
        return None
    strict = strict_schema(schema)
    errors = validate_strict_schema(strict)
    if errors:
        log.warning(
            "strict output schema failed validation; falling back to prompt instructions: %s",
            "; ".join(errors),
        )
        return None
    return strict


def _is_entry_list(value: Any) -> bool:
    return isinstance(value, list) and all(
        isinstance(item, dict)
        and set(item) == {"key", "value"}
        and isinstance(item["key"], str)
        for item in value
    )


def restore_strict_output(
    data: dict[str, Any], schema: dict[str, Any]
) -> dict[str, Any]:
    """Decode ``data`` produced against ``strict_schema(schema)`` back to the shape
    ``schema`` expects, turning ``{key, value}`` lists back into dicts for typed map
    fields."""

    def restore(value: Any, node: dict[str, Any], *, is_root: bool = False) -> Any:
        resolved, ok = _resolve_ref(node, schema)
        if not ok:
            return value
        if "anyOf" in resolved and isinstance(resolved["anyOf"], list):
            if value is None:
                return None
            branches = [
                _resolve_ref(b, schema)[0]
                for b in resolved["anyOf"]
                if isinstance(b, dict)
            ]
            if _is_entry_list(value):
                for branch in branches:
                    if _typed_map_value(branch) is not None:
                        return restore(value, branch)
            if isinstance(value, dict):
                obj_branches = [
                    b
                    for b in branches
                    if b.get("type") == "object"
                    and isinstance(b.get("properties"), dict)
                ]
                for branch in obj_branches:
                    if set(value) == set(branch["properties"]):
                        return restore(value, branch)
                for branch in obj_branches:
                    if set(value) <= set(branch["properties"]):
                        return restore(value, branch)
                if obj_branches:
                    return restore(value, obj_branches[0])
                for branch in branches:
                    if _typed_map_value(branch) is not None:
                        return restore(value, branch)
            if isinstance(value, list):
                for branch in branches:
                    if branch.get("type") == "array":
                        return restore(value, branch)
            return value
        val_schema = None if is_root else _typed_map_value(resolved)
        if val_schema is not None:
            if _is_entry_list(value):
                return {
                    item["key"]: restore(item["value"], val_schema) for item in value
                }
            if isinstance(value, dict):
                return {k: restore(v, val_schema) for k, v in value.items()}
            return value
        if (
            resolved.get("type") == "object"
            and isinstance(resolved.get("properties"), dict)
            and isinstance(value, dict)
        ):
            props = resolved["properties"]
            return {
                k: restore(v, props[k])
                if k in props and isinstance(props[k], dict)
                else v
                for k, v in value.items()
            }
        if (
            resolved.get("type") == "array"
            and isinstance(resolved.get("items"), dict)
            and isinstance(value, list)
        ):
            return [restore(item, resolved["items"]) for item in value]
        return value

    restored = restore(data, schema, is_root=True)
    return restored if isinstance(restored, dict) else data
