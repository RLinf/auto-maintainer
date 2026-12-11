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

from __future__ import annotations

from pydantic import BaseModel, Field

from auto_maintainer.agents.structured import (
    extract_json,
    has_open_object,
    prepare_strict_schema,
    repair_prompt,
    restore_strict_output,
    schema_instructions,
    strict_schema,
    validate,
    validate_strict_schema,
)


class Item(BaseModel):
    name: str
    note: str | None = None


class Answer(BaseModel):
    ok: bool
    items: list[Item] = []
    summary: str = ""


def test_extract_prefers_the_last_fenced_block() -> None:
    text = 'Draft:\n```json\n{"ok": false}\n```\nFinal:\n```json\n{"ok": true}\n```\n'
    assert extract_json(text) == {"ok": True}


def test_extract_falls_back_to_outer_braces() -> None:
    assert extract_json('Here it is: {"ok": true, "items": []} done') == {
        "ok": True,
        "items": [],
    }


def test_extract_skips_unparseable_fences_and_non_objects() -> None:
    assert extract_json('```json\n{"ok": tru\n```\n{"ok": true}') == {"ok": True}
    assert extract_json("[1, 2]") is None
    assert extract_json("no json here") is None
    assert extract_json("") is None


def test_extract_handles_code_fences_inside_json_strings() -> None:
    """A fenced JSON answer whose strings embed markdown code blocks (such as review
    suggestions) is extracted whole, even when an earlier fenced JSON block exists."""
    text = (
        "Config example:\n"
        '```json\n{"timeout": 30}\n```\n'
        "Review:\n"
        "```json\n"
        '{\n  "ok": true,\n'
        '  "summary": "Fix:\\n```python\\nx = 1\\n```\\nAnd:\\n```json\\n{\\"a\\": 1}\\n```"\n'
        "}\n"
        "```\n"
    )
    parsed = extract_json(text)
    assert parsed is not None and parsed["ok"] is True
    assert "```python" in parsed["summary"] and "```json" in parsed["summary"]

    # Closing fence of a non-JSON block must not be misread as opening a fenced JSON block.
    with_code = (
        '```python\nx = 1\n```\n{"ok": false}\n```python\ny = 2\n```\n{"ok": true}\n'
    )
    assert extract_json(with_code) == {"ok": True}


def test_validate_reports_expected_and_found() -> None:
    obj, err = validate({"ok": True, "items": [{"name": "a"}]}, Answer)
    assert err is None and obj is not None and obj.items[0].name == "a"
    obj, err = validate({"items": "nope"}, Answer)
    assert obj is None and err is not None and "ok" in err and "items" in err
    obj, err = validate(None, Answer)
    assert obj is None and "found none" in (err or "")


def test_schema_instructions_and_repair_embed_the_schema() -> None:
    schema = Answer.model_json_schema()
    assert '"ok"' in schema_instructions(schema)
    prompt = repair_prompt("missing field ok", "x" * 5000, schema)
    assert "missing field ok" in prompt and '"ok"' in prompt
    assert prompt.count("x") <= 4100


def test_a_schema_the_prompt_already_holds_is_not_sent_again() -> None:
    import json

    from auto_maintainer.playbooks.prompts import schema_hint

    schema = Answer.model_json_schema()
    again = schema_instructions(schema, "Score it.\n\n" + schema_hint(schema))
    assert '"ok"' not in again and "```json" in again and "schema given above" in again
    assert '"ok"' in schema_instructions(schema, "Score it."), "a prompt without it"
    assert json.dumps(schema, ensure_ascii=False) in schema_hint(schema)


def test_strict_schema_requires_everything() -> None:
    class WithDefaultField(BaseModel):
        default: str
        ok: bool = True

    strict = strict_schema(Answer.model_json_schema())
    assert strict["additionalProperties"] is False
    assert set(strict["required"]) == {"ok", "items", "summary"}
    assert strict["properties"]["summary"] == {"title": "Summary", "type": "string"}
    item = strict["$defs"]["Item"]
    assert item["additionalProperties"] is False and set(item["required"]) == {
        "name",
        "note",
    }
    assert {"type": "null"} in item["properties"]["note"]["anyOf"]
    # A property named "default" is kept; only the keyword is dropped.
    other = strict_schema(WithDefaultField.model_json_schema())
    assert (
        "default" in other["properties"] and "default" not in other["properties"]["ok"]
    )
    assert validate_strict_schema(strict) == []
    assert validate_strict_schema(other) == []


def test_strict_schema_converts_typed_maps_and_restores_output() -> None:
    from auto_maintainer.domain.review import (
        FollowupResult,
        QualityVerdict,
        ReviewResult,
    )
    from auto_maintainer.playbooks.calibrate import CalibrationResult
    from auto_maintainer.playbooks.evaluate import EvalAnswer
    from auto_maintainer.playbooks.issue_diagnose import IssueDiagnosisAnswer
    from auto_maintainer.playbooks.issue_evaluate import IssueEvalAnswer
    from auto_maintainer.playbooks.review import REVIEW_FORM_MODEL
    from auto_maintainer.playbooks.review_revise import (
        FollowupRevision,
        ReviewRevision,
    )

    for model in (
        REVIEW_FORM_MODEL,
        ReviewResult,
        FollowupResult,
        QualityVerdict,
        ReviewRevision,
        FollowupRevision,
        EvalAnswer,
        IssueEvalAnswer,
        IssueDiagnosisAnswer,
        CalibrationResult,
    ):
        raw = model.model_json_schema()
        strict = prepare_strict_schema(raw)
        assert strict is not None, model.__name__
        assert validate_strict_schema(strict) == [], model.__name__

    raw_form = REVIEW_FORM_MODEL.model_json_schema()
    strict_form = strict_schema(raw_form)
    sections_node = strict_form["properties"]["sections"]
    assert sections_node["type"] == "array"
    assert sections_node["items"]["type"] == "object"
    assert set(sections_node["items"]["properties"]) == {"key", "value"}
    assert sections_node["items"]["required"] == ["key", "value"]
    assert sections_node["items"]["additionalProperties"] is False

    wire_payload = {
        "summary": "Looks good.",
        "findings": [],
        "dismissed": [],
        "tests_run": [],
        "sections": [
            {"key": "Overview", "value": "Clean change."},
            {"key": "Tests", "value": "Covered."},
        ],
        "recommendation": "approve",
        "remaining_actions": [],
        "labels": [],
        "quality": {
            "score": 90,
            "reason": "Solid.",
            "reasons": [
                {"key": "en", "value": "Solid."},
                {"key": "zh", "value": "扎实。"},
            ],
            "checks": [
                {"key": "requirements", "value": True},
                {"key": "docs", "value": None},
            ],
        },
    }
    restored = restore_strict_output(wire_payload, raw_form)
    obj, err = validate(restored, REVIEW_FORM_MODEL)
    assert err is None and obj is not None
    assert list(restored["sections"].items()) == [
        ("Overview", "Clean change."),
        ("Tests", "Covered."),
    ]
    assert restored["quality"]["reasons"] == {"en": "Solid.", "zh": "扎实。"}
    assert restored["quality"]["checks"] == {"requirements": True, "docs": None}


def test_strict_schema_handles_nested_and_optional_maps() -> None:
    class Nested(BaseModel):
        grid: dict[str, dict[str, int]] = Field(default_factory=dict)
        maybe: dict[str, str] | None = None
        child: Item = Field(description="A child item.")

    raw = Nested.model_json_schema()
    strict = prepare_strict_schema(raw)
    assert strict is not None
    assert validate_strict_schema(strict) == []
    assert strict["properties"]["child"] == {"$ref": "#/$defs/Item"}

    decoded = restore_strict_output(
        {
            "grid": [
                {
                    "key": "row1",
                    "value": [{"key": "a", "value": 1}, {"key": "b", "value": 2}],
                }
            ],
            "maybe": [{"key": "k", "value": "v"}],
            "child": {"name": "x", "note": None},
        },
        raw,
    )
    obj, err = validate(decoded, Nested)
    assert err is None and obj is not None
    assert obj.grid == {"row1": {"a": 1, "b": 2}}
    assert obj.maybe == {"k": "v"}

    decoded_none = restore_strict_output(
        {"grid": [], "maybe": None, "child": {"name": "x", "note": None}}, raw
    )
    obj2, err2 = validate(decoded_none, Nested)
    assert err2 is None and obj2 is not None and obj2.maybe is None


def test_strict_schema_closes_bare_and_open_objects() -> None:
    from auto_maintainer.playbooks.onboard import OnboardAnswer

    for raw in (
        {"type": "object"},
        {"type": "object", "additionalProperties": True},
        {"type": "object", "additionalProperties": False},
        OnboardAnswer.model_json_schema(),
    ):
        strict = strict_schema(raw)
        assert validate_strict_schema(strict) == []

    assert has_open_object(OnboardAnswer.model_json_schema()) is True
    assert prepare_strict_schema(OnboardAnswer.model_json_schema()) is None
    assert has_open_object({"type": "object"}) is True
    assert prepare_strict_schema({"type": "object"}) is None
    assert has_open_object({"type": "object", "additionalProperties": False}) is False
    assert prepare_strict_schema({"type": "object", "additionalProperties": False}) == {
        "type": "object",
        "properties": {},
        "required": [],
        "additionalProperties": False,
    }


def test_validate_strict_schema_catches_invalid_object_and_ref_schemas() -> None:
    missing_props = {
        "type": "object",
        "properties": {
            "sections": {"type": "object", "additionalProperties": False},
        },
        "required": ["sections"],
        "additionalProperties": False,
    }
    errors = validate_strict_schema(missing_props)
    assert any("schema.properties.sections.properties" in e for e in errors)

    bad_required = {
        "type": "object",
        "properties": {"ok": {"type": "boolean"}},
        "required": [],
        "additionalProperties": False,
    }
    assert any("required" in e for e in validate_strict_schema(bad_required))

    bad_ref = {
        "type": "object",
        "properties": {"x": {"$ref": "#/$defs/Missing", "description": "nope"}},
        "required": ["x"],
        "additionalProperties": False,
    }
    ref_errors = validate_strict_schema(bad_ref)
    assert any("sibling" in e for e in ref_errors)
    assert any("unresolved" in e for e in ref_errors)

    assert any("root" in e for e in validate_strict_schema({"type": "array"}))
