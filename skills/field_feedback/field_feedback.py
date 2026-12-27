"""Prepare and optionally file a sanitized field-deployment GitHub issue.

No network request is made until ``send_issue`` receives both an exact operator
confirmation and a clean scan of the exact title and body. Test data is synthetic.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import subprocess
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from http.client import HTTPException
from pathlib import Path
from typing import Any, Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

import yaml


class FieldFeedbackError(RuntimeError):
    """An input, scan, or delivery error that must stop the operation."""


class FormError(FieldFeedbackError):
    """The issue form or rendered body does not have the required structure."""


class ScanError(FieldFeedbackError):
    """A submission did not pass every required scan."""


class DeliveryOutcomeUnknown(FieldFeedbackError):
    """The request may have created an issue, so a retry needs a manual check."""


@dataclass(frozen=True)
class FormField:
    """One identifiable field in a GitHub issue form."""

    id: str
    label: str
    required: bool = False
    option_label: str | None = None


@dataclass(frozen=True)
class CompanyData:
    """Private deployment values; never serialize this object into a report."""

    names: tuple[str, ...] = ()
    hostnames: tuple[str, ...] = ()
    addresses: tuple[str, ...] = ()
    ticket_patterns: tuple[str, ...] = ()


@dataclass(frozen=True)
class ScanFinding:
    """A safe finding description with no matched secret or company value."""

    category: str
    line: int | None = None


@dataclass(frozen=True)
class ScanResult:
    """The combined result of company-data and maintained secret scans."""

    findings: tuple[ScanFinding, ...] = ()
    error: str | None = None

    @property
    def clean(self) -> bool:
        """Only an explicit, error-free, finding-free result is clean."""
        return self.error is None and not self.findings


@dataclass(frozen=True)
class PreparedSubmission:
    """Text and the scan that applies to that exact text."""

    title: str
    body: str
    headings: tuple[str, ...]
    scan: ScanResult
    scanned_text: str = field(repr=False, compare=False)


class IssueTransport(Protocol):
    """The only external operation this skill is allowed to perform."""

    def create_issue(self, repo: str, title: str, body: str) -> Mapping[str, Any]:
        """Create one issue, without labels, assignees, or any code operation."""


Scanner = Callable[[str], ScanResult]

_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_HEADING_RE = re.compile(r"(?m)^### ([^\r\n]+)$")
_ANY_HEADING_RE = re.compile(r"(?m)^#{1,6}\s")
_HOSTNAME_RE = re.compile(
    r"(?<![A-Za-z0-9_@/\\])"
    r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\b"
)
_URL_RE = re.compile(r"(?i)(?<![A-Za-z0-9+.-])[a-z][a-z0-9+.-]*://[^\s<>\"']+")
_PATH_RE = re.compile(r"(?<![\w:./\\])(?:/[A-Za-z0-9._-]+){2,}")
# Log labels, volume options, and scp-style hosts often put a colon directly
# before an absolute path. Keep this separate from _PATH_RE so the second slash
# in an https:// URL cannot start a path match. Test an allowed URL before
# changing these lookbehinds.
_COLON_PATH_RE = re.compile(r"(?<=:)(?:/[A-Za-z0-9._-]+){2,}")
_RELATIVE_PATH_RE = re.compile(r"(?<![\w:./\\])(?:[A-Za-z0-9._-]+/)+[A-Za-z0-9._-]+")
_WINDOWS_PATH_RE = re.compile(r"(?i)(?<![\w\\])[a-z]:[\\/](?:[^\\\s/]+[\\/]?)+")
_UNC_PATH_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_])\\\\[A-Za-z0-9._-]+\\[A-Za-z0-9._-]+"
    r"(?:\\[A-Za-z0-9._-]+)*"
)
_NETWORK_SHARE_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_:/\\])//[A-Za-z0-9._-]+/[A-Za-z0-9._-]+"
    r"(?:/[A-Za-z0-9._-]+)*"
)
_IP_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_IPV6_RE = re.compile(
    # A colon can be a log-label delimiter (for example, ``peer:fe80::1``).
    # Do not start inside a word: Foo::bar must not become the valid IPv6 ::ba.
    # Allow that delimiter even when the label ends in a hex letter (``node:``).
    r"(?<![A-Za-z0-9_.])"
    r"(?:[0-9A-Fa-f]{0,4}:){2,}"
    r"[0-9A-Fa-f:.]*(?![0-9A-Fa-f:.])"
)
_EMAIL_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@"
    r"[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?![A-Za-z0-9_-])"
)
_TICKET_PATTERNS = (
    re.compile(r"\b[A-Z][A-Z0-9_]+-\d+\b"),
    re.compile(
        r"(?i)\b(?:ticket|issue|jira|zendesk|servicenow|support)\s*"
        r"(?:#|no\.?|number|id)?\s*\d+\b"
    ),
    re.compile(
        r"(?i)\b(?:pasted\s+ticket(?!\s+text)|support\s+ticket|"
        r"jira\s+ticket|zendesk\s+ticket)\b"
    ),
)
_SECRET_PATTERNS = (
    ("secret", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")),
    # The {8,} minimum is the shortest useful credential assignment here. Shorter
    # values are too easy to confuse with ordinary prose; test planted short and
    # long values before changing this threshold.
    (
        "secret",
        re.compile(
            # The boundary must allow prefixes such as DB_PASSWORD and
            # AWS_SECRET_ACCESS_KEY. Optional quotes also cover JSON assignments.
            r"(?i)(?<![A-Za-z0-9])(?:api[_-]?key|secret|password|passwd|token|credential|"
            r"access[_-]?key)\s*['\"]?\s*[:=]\s*['\"]?[^\s'\"]{8,}"
        ),
    ),
    ("secret", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    # The {20,} minimum avoids treating short GitHub-like words as tokens. Test
    # both sides of this boundary with synthetic tokens before changing it.
    (
        "secret",
        re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"),
    ),
)
_NON_TICKET_IDENTIFIERS = re.compile(r"(?i)(?:utf|ascii|iso|ansi)(?:-|\s)?\d+(?:-\d+)*")
_ORDINARY_SLASH_PHRASES = {"and/or", "or/and", "yes/no", "no/yes"}
# The 15 s Git bound stops a broken local repository from hanging filing. A
# timeout is a scan error; test a slow Git operation before changing this limit.
_GIT_TIMEOUT_SECONDS = 15


# The 30 s gitleaks bound allows large reports but must never hang the operator.
# A timeout fails closed; test a large synthetic report before changing this limit.
_GITLEAKS_TIMEOUT_SECONDS = 30


# The 15 s HTTP bound covers connection and response waits. A timeout is unknown
# outcome; test a delayed stand-in server before changing this limit.
_HTTP_TIMEOUT_SECONDS = 15.0


def _valid_repo(repo: str) -> bool:
    if not _REPO_RE.fullmatch(repo):
        return False
    owner, name = repo.split("/", 1)
    return owner not in {".", ".."} and name not in {".", ".."}


_PUBLIC_HOSTNAMES = {
    "api.github.com",
    "docs.github.com",
    "example.com",
    "example.net",
    "example.org",
    "github.com",
    "gitlab.com",
    "localhost",
    "pypi.org",
    "python.org",
    "www.github.com",
}
# These are public documentation or API endpoints, not private deployment hosts.
# Keep this allowlist small; test an internal hostname and a public URL before
# adding or removing an entry.


def _line_number(text: str, position: int) -> int:
    return text.count("\n", 0, position) + 1


def _dedupe(findings: Sequence[ScanFinding]) -> tuple[ScanFinding, ...]:
    return tuple(dict.fromkeys(findings))


def _attestation_option_label(attributes: Mapping[str, Any]) -> str:
    """Return the single required checkbox label used for exact attestation."""
    options = attributes.get("options")
    if not isinstance(options, list) or len(options) != 1:
        raise FormError("the redaction attestation must have one option")
    option = options[0]
    if not isinstance(option, dict) or option.get("required") is not True:
        raise FormError("the redaction attestation option must be required")
    raw_option_label = option.get("label")
    if (
        not isinstance(raw_option_label, str)
        or not raw_option_label.strip()
        or "\n" in raw_option_label
    ):
        raise FormError("the redaction attestation option is invalid")
    return raw_option_label.strip()


def load_form(path: Path) -> tuple[FormField, ...]:
    """Read field IDs and labels from the form file, preserving their order."""
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError) as error:
        raise FormError("could not read the issue form") from error
    if not isinstance(raw, dict) or not isinstance(raw.get("body"), list):
        raise FormError("the issue form has no valid body")

    fields: list[FormField] = []
    seen_ids: set[str] = set()
    seen_labels: set[str] = set()
    for item in raw["body"]:
        if not isinstance(item, dict) or "id" not in item:
            continue
        field_id = item["id"]
        attributes = item.get("attributes")
        if not isinstance(field_id, str) or not isinstance(attributes, dict):
            raise FormError("the issue form contains an invalid field")
        label = attributes.get("label")
        validations = item.get("validations", {})
        required = (
            validations.get("required", False)
            if isinstance(validations, dict)
            else False
        )
        option_label = (
            _attestation_option_label(attributes)
            if field_id == "redaction_attestation"
            else None
        )
        if (
            not label
            or not isinstance(label, str)
            or "\n" in label
            or label.startswith("#")
            or not isinstance(required, bool)
            or field_id in seen_ids
            or label in seen_labels
        ):
            raise FormError("the issue form contains an invalid field label")
        fields.append(FormField(field_id, label, required, option_label))
        seen_ids.add(field_id)
        seen_labels.add(label)
    if not fields:
        raise FormError("the issue form contains no identifiable fields")
    return tuple(fields)


def load_values(path: Path, fields: Sequence[FormField]) -> dict[str, str]:
    """Read a JSON object of synthetic values keyed by form field ID."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as error:
        raise FieldFeedbackError("could not read the synthetic values file") from error
    if not isinstance(raw, dict):
        raise FieldFeedbackError("the synthetic values file must contain a JSON object")
    allowed = {field.id for field in fields}
    if any(not isinstance(key, str) or key not in allowed for key in raw):
        raise FieldFeedbackError("the synthetic values contain an unknown field")
    values: dict[str, str] = {}
    for form_field in fields:
        value = raw.get(form_field.id, "")
        if not isinstance(value, str):
            raise FieldFeedbackError("every synthetic value must be a string")
        values[form_field.id] = value
    return values


def _explicit_attestation(value: str, option_label: str | None) -> bool:
    """Accept only the exact checked option supplied by the form."""
    return option_label is not None and value == f"[x] {option_label}"


def render_body(fields: Sequence[FormField], values: Mapping[str, str]) -> str:
    """Render exactly one level-three heading for each form field label."""
    allowed = {form_field.id for form_field in fields}
    if any(key not in allowed for key in values):
        raise FormError("the values contain an unknown field")
    chunks: list[str] = []
    for form_field in fields:
        value = values.get(form_field.id, "")
        if not isinstance(value, str):
            raise FormError("every value must be a string")
        if form_field.required and not value.strip():
            raise FormError("a required form value is empty")
        if "\r" in value or _ANY_HEADING_RE.search(value):
            raise FormError(
                "values cannot contain Markdown headings or carriage returns"
            )
        if form_field.id == "redaction_attestation" and not _explicit_attestation(
            value, form_field.option_label
        ):
            raise FormError("the redaction attestation must be explicit")
        chunks.append(f"### {form_field.label}\n\n{value.strip()}\n")
    return "\n".join(chunks)


def heading_labels(body: str) -> tuple[str, ...]:
    """Return the level-three headings that a form body is allowed to contain."""
    return tuple(match.group(1).strip() for match in _HEADING_RE.finditer(body))


def load_company_data(path: Path) -> CompanyData:
    """Load a private JSON list without including its values in errors."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as error:
        raise FieldFeedbackError(
            "could not read the private company-data list"
        ) from error
    allowed = {"names", "hostnames", "addresses", "ticket_patterns"}
    if not isinstance(raw, dict) or any(key not in allowed for key in raw):
        raise FieldFeedbackError("the private company-data list has an invalid schema")
    lists: dict[str, tuple[str, ...]] = {}
    for key in allowed:
        value = raw.get(key, [])
        if not isinstance(value, list) or any(
            not isinstance(item, str) or not item.strip() for item in value
        ):
            raise FieldFeedbackError(
                "the private company-data list has an invalid entry"
            )
        lists[key] = tuple(item.strip() for item in value)
    try:
        for pattern in lists["ticket_patterns"]:
            re.compile(pattern, re.IGNORECASE)
    except re.error as error:
        raise FieldFeedbackError("the private ticket pattern is invalid") from error
    return CompanyData(
        names=lists["names"],
        hostnames=lists["hostnames"],
        addresses=lists["addresses"],
        ticket_patterns=lists["ticket_patterns"],
    )


def _literal_findings(
    text: str, category: str, values: Sequence[str]
) -> list[ScanFinding]:
    findings: list[ScanFinding] = []
    for value in values:
        if not value:
            continue
        for match in re.finditer(re.escape(value), text, re.IGNORECASE):
            findings.append(ScanFinding(category, _line_number(text, match.start())))
    return findings


def _hostname_is_sensitive(value: str) -> bool:
    """Reject numeric versions and one-letter abbreviations such as ``e.g.``."""
    labels = value.rstrip(".").split(".")
    return (
        len(labels) >= 2
        and len(labels[-1]) >= 2
        and labels[-1].isalpha()
        and any(any(char.isalpha() for char in label) for label in labels[:-1])
    )


def _relative_path_is_sensitive(value: str) -> bool:
    """Avoid treating ordinary slash-separated prose as a file path."""
    if value.casefold() in _ORDINARY_SLASH_PHRASES:
        return False
    segments = value.split("/")
    return len(segments) >= 3 or any("." in segment for segment in segments)


def _hostname_findings(text: str) -> list[ScanFinding]:
    findings: list[ScanFinding] = []
    for match in _HOSTNAME_RE.finditer(text):
        value = match.group(0)
        normalized = value.rstrip(".").casefold()
        if normalized in _PUBLIC_HOSTNAMES or not _hostname_is_sensitive(value):
            continue
        findings.append(ScanFinding("hostname", _line_number(text, match.start())))
    return findings


def _url_host_findings(text: str) -> list[ScanFinding]:
    """Check every URL host, including single-label and non-HTTP hosts."""
    findings: list[ScanFinding] = []
    for match in _URL_RE.finditer(text):
        # Sentence punctuation is not part of the host. Keep IPv6's closing
        # bracket intact so urlsplit can parse the literal correctly.
        candidate = match.group(0).rstrip(".,;!?")
        while candidate.endswith((")", "}")):
            candidate = candidate[:-1]
        if candidate.endswith("]") and "[" not in candidate:
            candidate = candidate[:-1]
        try:
            parsed = urlsplit(candidate)
            hostname = parsed.hostname
            # Accessing port validates it as well as the host. An invalid URL
            # must not become an unchecked path around the redaction scan.
            _ = parsed.port
        except ValueError:
            findings.append(ScanFinding("hostname", _line_number(text, match.start())))
            continue
        normalized = hostname.rstrip(".").casefold() if hostname else ""
        if normalized not in _PUBLIC_HOSTNAMES:
            findings.append(ScanFinding("hostname", _line_number(text, match.start())))
    return findings


def _path_findings(text: str) -> list[ScanFinding]:
    findings: list[ScanFinding] = []
    for pattern in (_PATH_RE, _COLON_PATH_RE, _RELATIVE_PATH_RE, _WINDOWS_PATH_RE):
        for match in pattern.finditer(text):
            value = match.group(0)
            if pattern is _RELATIVE_PATH_RE and not _relative_path_is_sensitive(value):
                continue
            findings.append(ScanFinding("file_path", _line_number(text, match.start())))
    return findings


def _network_share_findings(text: str) -> list[ScanFinding]:
    findings: list[ScanFinding] = []
    for pattern in (_UNC_PATH_RE, _NETWORK_SHARE_RE):
        for match in pattern.finditer(text):
            findings.append(
                ScanFinding("network_share", _line_number(text, match.start()))
            )
    return findings


def _address_findings(text: str) -> list[ScanFinding]:
    findings: list[ScanFinding] = []
    for pattern in (_IP_RE, _IPV6_RE):
        for match in pattern.finditer(text):
            # The matcher can include sentence punctuation or one log colon.
            # Try the address as written first: an address ending in :: is valid
            # and must not lose its own delimiter. Only then remove one trailing
            # colon (and a sentence dot) before validation.
            value = match.group(0)
            candidates = [value]
            if value.endswith("."):
                value = value[:-1]
                candidates.append(value)
            if value.endswith(":"):
                candidates.append(value[:-1])
            # A label made only of hex digits can be consumed as the first
            # IPv6 group. If the complete match is not an address, retry after
            # removing that first group (for example, db:2001:db8:1:2:3:4:5:6).
            for candidate in tuple(candidates):
                if ":" in candidate:
                    candidates.append(candidate.split(":", 1)[1])
            for candidate in candidates:
                try:
                    ipaddress.ip_address(candidate)
                except ValueError:
                    continue
                findings.append(
                    ScanFinding("address", _line_number(text, match.start()))
                )
                break
    return findings


def _email_findings(text: str) -> list[ScanFinding]:
    return [
        ScanFinding("email_address", _line_number(text, match.start()))
        for match in _EMAIL_RE.finditer(text)
    ]


def _secret_and_ticket_findings(text: str) -> list[ScanFinding]:
    findings: list[ScanFinding] = []
    for category, pattern in _SECRET_PATTERNS:
        for match in pattern.finditer(text):
            findings.append(ScanFinding(category, _line_number(text, match.start())))
    for pattern in _TICKET_PATTERNS:
        for match in pattern.finditer(text):
            value = match.group(0)
            if _NON_TICKET_IDENTIFIERS.fullmatch(value):
                continue
            findings.append(
                ScanFinding("ticket_text", _line_number(text, match.start()))
            )
    return findings


def scan_company_data(text: str, company: CompanyData) -> ScanResult:
    """Find deployment data without publishing any matched private value."""
    findings = [
        *_literal_findings(text, "customer_name", company.names),
        *_literal_findings(text, "hostname", company.hostnames),
        *_literal_findings(text, "address", company.addresses),
        *_hostname_findings(text),
        *_url_host_findings(text),
        *_path_findings(text),
        *_network_share_findings(text),
        *_address_findings(text),
        *_email_findings(text),
        *_secret_and_ticket_findings(text),
    ]
    for private_pattern in company.ticket_patterns:
        try:
            compiled = re.compile(private_pattern, re.IGNORECASE)
        except re.error:
            return ScanResult(error="invalid private ticket pattern")
        for match in compiled.finditer(text):
            findings.append(
                ScanFinding("ticket_text", _line_number(text, match.start()))
            )
    return ScanResult(_dedupe(findings))


def _scanner_environment() -> dict[str, str]:
    """Do not inherit repository or scanner configuration for a temporary scan."""
    return {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("GIT_", "GITLEAKS_"))
    }


def _run_git(arguments: Sequence[str], cwd: Path) -> None:
    subprocess.run(  # noqa: S603 -- fixed local Git argument vector
        ["git", *arguments],  # noqa: S607 -- use the operator PATH
        cwd=cwd,
        env=_scanner_environment(),
        check=True,
        capture_output=True,
        timeout=_GIT_TIMEOUT_SECONDS,
    )


def run_gitleaks(text: str, executable: str = "gitleaks") -> ScanResult:
    """Scan a temporary staged report with the maintained gitleaks scanner.

    Scanner output is deliberately discarded: it can contain the planted value.
    Missing tools, Git errors, timeouts, and abnormal exits are scan errors.
    """
    try:
        with tempfile.TemporaryDirectory(prefix="campo-field-feedback-") as directory:
            root = Path(directory)
            (root / "report.md").write_text(text, encoding="utf-8")
            _run_git(["init", "--quiet", str(root)], root)
            _run_git(["-C", str(root), "add", "report.md"], root)
            completed = subprocess.run(  # noqa: S603 -- fixed scanner arguments
                [
                    executable,
                    "protect",
                    "--staged",
                    "--redact",
                    "--no-banner",
                    "--exit-code",
                    "1",
                    # Inline allow comments in a report must not disable scanning.
                    "--ignore-gitleaks-allow",
                ],
                cwd=root,
                env=_scanner_environment(),
                capture_output=True,
                text=True,
                timeout=_GITLEAKS_TIMEOUT_SECONDS,
                check=False,
            )
    except (OSError, subprocess.SubprocessError):
        return ScanResult(error="secret scanner could not run")
    if completed.returncode == 0:
        return ScanResult()
    if completed.returncode == 1:
        return ScanResult((ScanFinding("secret"),))
    return ScanResult(error=f"secret scanner exited with status {completed.returncode}")


def prepare_submission(  # noqa: PLR0913 -- title, body, form, and two scan controls
    title: str,
    body: str,
    fields: Sequence[FormField],
    company: CompanyData,
    *,
    scanner: Scanner | None = None,
    gitleaks_executable: str = "gitleaks",
) -> PreparedSubmission:
    """Scan the exact outgoing title and body, failing closed on any error."""
    if not title.strip() or "\r" in title or "\n" in title:
        raise FormError("the issue title must be one non-empty line")
    if not any(form_field.id == "redaction_attestation" for form_field in fields):
        raise FormError("the form must include a redaction attestation field")
    expected_headings = tuple(form_field.label for form_field in fields)
    if heading_labels(body) != expected_headings:
        raise FormError("body headings do not match the issue form")
    scanned_text = title + "\n" + body
    local = scan_company_data(scanned_text, company)
    try:
        secret = (
            scanner(scanned_text)
            if scanner is not None
            else run_gitleaks(scanned_text, gitleaks_executable)
        )
    except Exception:
        secret = ScanResult(error="secret scanner failed")
    if not isinstance(secret, ScanResult):
        secret = ScanResult(error="secret scanner returned an invalid result")
    return PreparedSubmission(
        title=title,
        body=body,
        headings=expected_headings,
        scan=ScanResult(
            _dedupe([*local.findings, *secret.findings]), local.error or secret.error
        ),
        scanned_text=scanned_text,
    )


def send_issue(
    submission: PreparedSubmission,
    *,
    repo: str,
    confirmed: bool,
    transport: IssueTransport,
) -> Mapping[str, Any]:
    """Send only the exact clean text after an explicit operator confirmation."""
    if not _valid_repo(repo):
        raise ValueError("invalid repository")
    if not confirmed:
        raise PermissionError("operator confirmation is required")
    if not submission.scan.clean:
        raise ScanError("the redaction scan did not pass")
    if submission.scanned_text != submission.title + "\n" + submission.body:
        raise ScanError("the text changed after it was scanned")
    if heading_labels(submission.body) != submission.headings:
        raise ScanError("the body headings changed after scanning")
    return transport.create_issue(repo, submission.title, submission.body)


class _NoRedirect(HTTPRedirectHandler):
    """Do not forward an Authorization header to a redirect target."""

    def redirect_request(  # noqa: PLR0913 -- urllib override
        self,
        req: Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> Request | None:
        return None


class GitHubIssueTransport:
    """A small Issues-only GitHub API client with no redirect following."""

    def __init__(
        self,
        token: str,
        api_url: str = "https://api.github.com",
        timeout: float = _HTTP_TIMEOUT_SECONDS,
    ) -> None:
        if not token:
            raise ValueError("a GitHub token is required")
        parsed = urlsplit(api_url)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.netloc
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or parsed.path not in {"", "/"}
            or (
                parsed.scheme == "http"
                and parsed.hostname not in {"localhost", "127.0.0.1", "::1"}
            )
        ):
            raise ValueError("invalid GitHub API URL")
        self.api_url = api_url.rstrip("/")
        self.timeout = timeout
        self.token = token
        self.opener = build_opener(_NoRedirect())

    def create_issue(self, repo: str, title: str, body: str) -> Mapping[str, Any]:
        """POST only title and body, distinguishing unknown delivery outcomes."""
        if not _valid_repo(repo):
            raise ValueError("invalid repository")
        request = Request(  # noqa: S310 -- scheme and repository are validated
            f"{self.api_url}/repos/{repo}/issues",
            data=json.dumps({"title": title, "body": body}).encode("utf-8"),
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            method="POST",
        )
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                status = response.getcode()
                raw = response.read()
        except HTTPError as error:
            if error.code >= 500 or error.code < 400:
                raise DeliveryOutcomeUnknown(
                    "the issue creation outcome is unknown"
                ) from error
            raise FieldFeedbackError("GitHub rejected issue creation") from error
        except (URLError, OSError, HTTPException) as error:
            # The server may have received the POST before the connection failed.
            raise DeliveryOutcomeUnknown(
                "the issue creation outcome is unknown"
            ) from error
        if status is None or not 200 <= status < 300:
            raise DeliveryOutcomeUnknown("the issue creation outcome is unknown")
        try:
            result: Any = json.loads(raw)
        except (TypeError, UnicodeError, ValueError) as error:
            raise DeliveryOutcomeUnknown(
                "GitHub returned an unreadable success response"
            ) from error
        if not isinstance(result, dict) or type(result.get("number")) is not int:
            raise DeliveryOutcomeUnknown(
                "GitHub returned an unreadable success response"
            )
        return result


def _argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--form", type=Path, required=True)
    parser.add_argument("--values", type=Path, required=True)
    parser.add_argument("--company-data", type=Path, required=True)
    parser.add_argument("--repo", default=os.environ.get("CAMPO_FIELD_REPO", ""))
    parser.add_argument("--title", required=True)
    parser.add_argument("--api-url", default="https://api.github.com")
    parser.add_argument(
        "--prepare-only",
        action="store_true",
        help="show a clean report without requesting confirmation or sending",
    )
    return parser


def _report_scan_refusal(scan: ScanResult, output: Callable[[str], None]) -> None:
    """Report only safe finding metadata and a generic refusal reason."""
    for finding in scan.findings:
        line = finding.line if finding.line is not None else "unknown"
        output(f"Redaction finding: {finding.category}; line {line}.")
    output("Refused: redaction found sensitive data or the scan could not complete.")


def _confirm_submission(
    repo: str,
    input_func: Callable[[str], str],
    output: Callable[[str], None],
) -> bool:
    """Ask for exact confirmation after the operator has seen the submission."""
    try:
        answer = input_func(
            "Type CONFIRM to send this exact title and body to "
            f"{repo or 'the target repository'}: "
        )
    except (EOFError, KeyboardInterrupt):
        output("Not sent: operator confirmation was not given.")
        return False
    if answer.strip() != "CONFIRM":
        output("Not sent: operator confirmation was not given.")
        return False
    return True


def run_cli(
    argv: Sequence[str] | None = None,
    *,
    input_func: Callable[[str], str] = input,
    output: Callable[[str], None] = print,
    transport: IssueTransport | None = None,
    scanner: Scanner | None = None,
) -> int:
    """Run the interactive, fail-closed filing workflow."""
    args = _argument_parser().parse_args(argv)
    try:
        fields = load_form(args.form)
        values = load_values(args.values, fields)
        body = render_body(fields, values)
        company = load_company_data(args.company_data)
        submission = prepare_submission(
            args.title,
            body,
            fields,
            company,
            scanner=scanner,
        )
    except (FieldFeedbackError, OSError, ValueError):
        output("Refused: the form, values, or private data list is invalid.")
        return 2
    if not submission.scan.clean:
        _report_scan_refusal(submission.scan, output)
        return 2

    output(f"Title: {submission.title}")
    output(f"Repository: {args.repo or 'not set'}")
    output(submission.body)
    if args.prepare_only:
        return 0
    if not _confirm_submission(args.repo, input_func, output):
        return 3

    try:
        if transport is None:
            token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
            if not token:
                raise FieldFeedbackError("GitHub token unavailable")
            if not args.repo:
                raise FieldFeedbackError("repository unavailable")
            transport = GitHubIssueTransport(token, args.api_url)
        result = send_issue(
            submission, repo=args.repo, confirmed=True, transport=transport
        )
    except DeliveryOutcomeUnknown:
        output("Outcome unknown: check the repository before retrying.")
        return 5
    except (FieldFeedbackError, OSError, ValueError, PermissionError):
        output("Not sent: delivery failed or the submission was not confirmed.")
        return 4
    number = result.get("number")
    output(f"Issue created: {number}" if number is not None else "Issue created.")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point."""
    return run_cli(argv)


if __name__ == "__main__":
    raise SystemExit(main())
