from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
FORM_DIR = ROOT / ".github" / "ISSUE_TEMPLATE"
FORM_FILES = ("bug_report.yml", "feature_request.yml")
REQUIRED_FIELDS = {
    "symptom",
    "campo_adapter_version",
    "synthetic_reproduction",
    "expected_behaviour",
    "actual_behaviour",
    "redaction_attestation",
}


def load_form(filename: str) -> dict[str, Any]:
    form = yaml.safe_load((FORM_DIR / filename).read_text(encoding="utf-8"))
    assert isinstance(form, dict)
    return form


def fields_by_id(form: dict[str, Any]) -> dict[str, Any]:
    return {field["id"]: field for field in form["body"] if "id" in field}


def test_field_forms_have_required_field_ids() -> None:
    for filename in FORM_FILES:
        fields = fields_by_id(load_form(filename))
        assert REQUIRED_FIELDS <= fields.keys()


def test_field_forms_require_redaction_attestation_option() -> None:
    for filename in FORM_FILES:
        fields = fields_by_id(load_form(filename))
        attestation = fields["redaction_attestation"]["attributes"]
        assert any(option.get("required") is True for option in attestation["options"])


def test_field_forms_do_not_set_approval_labels() -> None:
    for filename in FORM_FILES:
        form = load_form(filename)
        labels = form.get("labels", [])
        assert not any("approv" in str(label).lower() for label in labels)
