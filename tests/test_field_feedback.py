from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from skills.field_feedback import field_feedback

ROOT = Path(__file__).resolve().parents[1]


def values_for(fields: tuple[field_feedback.FormField, ...]) -> dict[str, str]:
    attestation = next(field for field in fields if field.id == "redaction_attestation")
    assert attestation.option_label is not None
    return {
        field.id: (
            f"[x] {attestation.option_label}"
            if field.id == "redaction_attestation"
            else f"Synthetic value for {field.id}"
        )
        for field in fields
    }


def make_submission(
    scanner: field_feedback.Scanner = lambda _text: field_feedback.ScanResult(),
) -> field_feedback.PreparedSubmission:
    fields = field_feedback.load_form(
        ROOT / ".github" / "ISSUE_TEMPLATE" / "bug_report.yml"
    )
    body = field_feedback.render_body(fields, values_for(fields))
    return field_feedback.prepare_submission(
        "Synthetic field bug",
        body,
        fields,
        field_feedback.CompanyData(),
        scanner=scanner,
    )


class FakeTransport:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str]] = []

    def create_issue(self, repo: str, title: str, body: str) -> dict[str, Any]:
        self.calls.append((repo, title, body))
        return {"number": 123}


@pytest.mark.parametrize("form_name", ["bug_report.yml", "feature_request.yml"])
def test_rendered_headings_match_the_1a_form(form_name: str) -> None:
    fields = field_feedback.load_form(ROOT / ".github" / "ISSUE_TEMPLATE" / form_name)
    body = field_feedback.render_body(fields, values_for(fields))
    assert field_feedback.heading_labels(body) == tuple(field.label for field in fields)


@pytest.mark.parametrize(
    ("category", "text", "company"),
    [
        (
            "secret",
            "credential = '" + "synthetic" + "-" + "A" * 24 + "'",
            field_feedback.CompanyData(),
        ),
        (
            "customer_name",
            "Customer: Synthetic Customer Ltd",
            field_feedback.CompanyData(names=("Synthetic Customer Ltd",)),
        ),
        (
            "hostname",
            "Host: db.synthetic.internal",
            field_feedback.CompanyData(hostnames=("db.synthetic.internal",)),
        ),
        (
            "file_path",
            "Path: /home/synthetic/project/file.py",
            field_feedback.CompanyData(),
        ),
        (
            "file_path",
            "Path: src/field/file.py",
            field_feedback.CompanyData(),
        ),
        (
            "ticket_text",
            "Pasted ticket: SYN-123",
            field_feedback.CompanyData(),
        ),
        (
            "address",
            "IPv6: 2001:db8::1234",
            field_feedback.CompanyData(),
        ),
        (
            "email_address",
            "Contact: ops@customer.example",
            field_feedback.CompanyData(),
        ),
        (
            "network_share",
            "Share: \\\\files\\share",
            field_feedback.CompanyData(),
        ),
        (
            "network_share",
            "Share: //fileserver/share/x",
            field_feedback.CompanyData(),
        ),
        (
            "hostname",
            "URL: https://wiki.internal/page",
            field_feedback.CompanyData(),
        ),
        (
            "hostname",
            "URL: https://customer.example/login",
            field_feedback.CompanyData(),
        ),
        (
            "hostname",
            "URL: https://customer.example:8443/",
            field_feedback.CompanyData(),
        ),
        (
            "hostname",
            "Share URL: smb://fileserver/share",
            field_feedback.CompanyData(),
        ),
        (
            "address",
            "Log: at 2001:db8::1234: refused",
            field_feedback.CompanyData(),
        ),
        (
            "address",
            "Route: 2001:db8:12::/48 down",
            field_feedback.CompanyData(),
        ),
        (
            "address",
            "Prefix: 2001:db8:12:: down",
            field_feedback.CompanyData(),
        ),
        (
            "address",
            "Log: 2001:db8:12::: refused",
            field_feedback.CompanyData(),
        ),
        (
            "address",
            "Log: inet6 addr:2001:db8:12::7/64",
            field_feedback.CompanyData(),
        ),
        (
            "address",
            "Log: client:2001:db8:1:2:3:4:5:6",
            field_feedback.CompanyData(),
        ),
        (
            "address",
            "Log: peer:fe80::1",
            field_feedback.CompanyData(),
        ),
        (
            "address",
            "Log: error:fe80::1: refused",
            field_feedback.CompanyData(),
        ),
        (
            "address",
            "Log: node:2001:db8::5",
            field_feedback.CompanyData(),
        ),
        (
            "address",
            "Log: db:2001:db8:1:2:3:4:5:6",
            field_feedback.CompanyData(),
        ),
        (
            "address",
            "Log: feed:2001:db8:1:2:3:4:5:6",
            field_feedback.CompanyData(),
        ),
        (
            "file_path",
            "path:/srv/acme/app.log",
            field_feedback.CompanyData(),
        ),
        (
            "file_path",
            "error:/home/acme/x.py",
            field_feedback.CompanyData(),
        ),
        (
            "file_path",
            "-v data:/srv/acme/data",
            field_feedback.CompanyData(),
        ),
        (
            "file_path",
            "root@db01:/srv/acme",
            field_feedback.CompanyData(),
        ),
        (
            "secret",
            "DB_PASSWORD=synthetic-value",
            field_feedback.CompanyData(),
        ),
        (
            "secret",
            "API_TOKEN=synthetic-value",
            field_feedback.CompanyData(),
        ),
        (
            "secret",
            "AWS_SECRET_ACCESS_KEY=synthetic-value",
            field_feedback.CompanyData(),
        ),
        (
            "secret",
            '"password": "synthetic-value"',
            field_feedback.CompanyData(),
        ),
    ],
)
def test_planted_sensitive_data_is_caught(
    category: str, text: str, company: field_feedback.CompanyData
) -> None:
    result = field_feedback.scan_company_data(text, company)
    assert category in {finding.category for finding in result.findings}


@pytest.mark.parametrize(
    "text",
    [
        "campo=0.4.2; adapter=1.2.3",
        "Python 3.12",
        "e.g.",
        "UTF-8",
        "and/or",
        "12:30:45",
        "Foo::bar",
        "Documentation: https://docs.github.com/en/",
        "Documentation: https://docs.github.com/en/foo",
    ],
)
def test_ordinary_versions_and_prose_are_clean(text: str) -> None:
    result = field_feedback.scan_company_data(text, field_feedback.CompanyData())
    assert result.clean, result


def test_private_company_values_are_not_copied_into_findings() -> None:
    result = field_feedback.scan_company_data(
        "Synthetic Customer Ltd at db.synthetic.internal",
        field_feedback.CompanyData(
            names=("Synthetic Customer Ltd",), hostnames=("db.synthetic.internal",)
        ),
    )
    assert "Synthetic Customer Ltd" not in repr(result)
    assert "db.synthetic.internal" not in repr(result)


def test_send_requires_confirmation_and_a_clean_scan() -> None:
    submission = make_submission()
    transport = FakeTransport()
    with pytest.raises(PermissionError):
        field_feedback.send_issue(
            submission, repo="synthetic/repo", confirmed=False, transport=transport
        )
    assert transport.calls == []

    rejected = replace(
        submission,
        scan=field_feedback.ScanResult(
            findings=(field_feedback.ScanFinding("secret"),)
        ),
    )
    with pytest.raises(field_feedback.ScanError):
        field_feedback.send_issue(
            rejected, repo="synthetic/repo", confirmed=True, transport=transport
        )
    with pytest.raises(ValueError, match="invalid repository"):
        field_feedback.send_issue(
            submission,
            repo="synthetic/..",
            confirmed=True,
            transport=transport,
        )
    assert transport.calls == []


def test_scan_error_stops_cli_before_confirmation_or_send(
    tmp_path: Path,
) -> None:
    values = tmp_path / "values.json"
    company = tmp_path / "company.json"
    fields = field_feedback.load_form(
        ROOT / ".github" / "ISSUE_TEMPLATE" / "bug_report.yml"
    )
    values.write_text(json.dumps(values_for(fields)), encoding="utf-8")
    company.write_text("{}", encoding="utf-8")
    transport = FakeTransport()
    output: list[str] = []

    def unexpected_input(_prompt: str) -> str:
        pytest.fail("confirmation was requested after a scanner error")

    result = field_feedback.run_cli(
        [
            "--form",
            str(ROOT / ".github" / "ISSUE_TEMPLATE" / "bug_report.yml"),
            "--values",
            str(values),
            "--company-data",
            str(company),
            "--repo",
            "synthetic/repo",
            "--title",
            "Synthetic field bug",
        ],
        input_func=unexpected_input,
        output=output.append,
        transport=transport,
        scanner=lambda _text: field_feedback.ScanResult(error="scanner unavailable"),
    )
    assert result != 0
    assert transport.calls == []


def test_cli_shows_title_and_repository_before_confirmation(tmp_path: Path) -> None:
    values = tmp_path / "values.json"
    company = tmp_path / "company.json"
    fields = field_feedback.load_form(
        ROOT / ".github" / "ISSUE_TEMPLATE" / "bug_report.yml"
    )
    values.write_text(json.dumps(values_for(fields)), encoding="utf-8")
    company.write_text("{}", encoding="utf-8")
    transport = FakeTransport()
    output: list[str] = []

    def refuse_after_review(_prompt: str) -> str:
        assert "Title: Synthetic field bug" in output
        assert "Repository: synthetic/repo" in output
        assert any(line.startswith("### Symptom or problem") for line in output)
        return "NO"

    result = field_feedback.run_cli(
        [
            "--form",
            str(ROOT / ".github" / "ISSUE_TEMPLATE" / "bug_report.yml"),
            "--values",
            str(values),
            "--company-data",
            str(company),
            "--repo",
            "synthetic/repo",
            "--title",
            "Synthetic field bug",
        ],
        input_func=refuse_after_review,
        output=output.append,
        transport=transport,
        scanner=lambda _text: field_feedback.ScanResult(),
    )
    assert result != 0
    assert transport.calls == []


def test_cli_sends_only_after_exact_confirmation(tmp_path: Path) -> None:
    values = tmp_path / "values.json"
    company = tmp_path / "company.json"
    fields = field_feedback.load_form(
        ROOT / ".github" / "ISSUE_TEMPLATE" / "bug_report.yml"
    )
    values.write_text(json.dumps(values_for(fields)), encoding="utf-8")
    company.write_text("{}", encoding="utf-8")
    transport = FakeTransport()
    output: list[str] = []
    result = field_feedback.run_cli(
        [
            "--form",
            str(ROOT / ".github" / "ISSUE_TEMPLATE" / "bug_report.yml"),
            "--values",
            str(values),
            "--company-data",
            str(company),
            "--repo",
            "synthetic/repo",
            "--title",
            "Synthetic field bug",
        ],
        input_func=lambda _prompt: "CONFIRM",
        output=output.append,
        transport=transport,
        scanner=lambda _text: field_feedback.ScanResult(),
    )
    assert result == 0
    assert len(transport.calls) == 1
    assert transport.calls[0][0] == "synthetic/repo"
    assert output[-1] == "Issue created: 123"


def test_changed_text_cannot_reuse_a_clean_scan() -> None:
    submission = make_submission()
    changed = replace(submission, body=submission.body + "Unreviewed text")
    with pytest.raises(field_feedback.ScanError):
        field_feedback.send_issue(
            changed,
            repo="synthetic/repo",
            confirmed=True,
            transport=FakeTransport(),
        )


@pytest.mark.parametrize(
    "value",
    [
        "not confirmed",
        "this is untrue",
        "I have not redacted this. true",
        "not attested",
        "[ ] I attest that this is synthetic data only.",
        "[x] I attest that this is synthetic data only. extra",
    ],
)
def test_attestation_must_be_the_exact_checked_form_option(value: str) -> None:
    fields = field_feedback.load_form(
        ROOT / ".github" / "ISSUE_TEMPLATE" / "bug_report.yml"
    )
    values = values_for(fields)
    values["redaction_attestation"] = value
    with pytest.raises(field_feedback.FormError):
        field_feedback.render_body(fields, values)


def test_github_transport_posts_only_title_and_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = field_feedback.GitHubIssueTransport("synthetic-token")
    captured: dict[str, Any] = {}

    class Response:
        def __enter__(self) -> Response:
            return self

        def __exit__(self, *_args: Any) -> None:
            return None

        def getcode(self) -> int:
            return 201

        def read(self) -> bytes:
            return b'{"number": 123}'

    def fake_open(request: Any, timeout: float) -> Response:
        captured["request"] = request
        captured["timeout"] = timeout
        return Response()

    monkeypatch.setattr(transport.opener, "open", fake_open)
    result = transport.create_issue(
        "synthetic/repo", "Synthetic title", "Synthetic body"
    )
    request = captured["request"]
    assert json.loads(request.data) == {
        "title": "Synthetic title",
        "body": "Synthetic body",
    }
    assert request.full_url == "https://api.github.com/repos/synthetic/repo/issues"
    assert result["number"] == 123
