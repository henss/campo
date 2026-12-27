---
name: field-feedback
description:
  "Prepare and, after explicit confirmation, file a sanitized GitHub issue from a field
  deployment."
version: 1.0.0
license: Apache-2.0
---

# Field feedback filing

Use this skill to turn a field report into a GitHub issue without sending code,
branches, pull requests, labels, assignees, or deployment secrets. The form file is the
source of the field labels. The script renders those labels as `###` headings, scans the
exact title and body, and shows the body before asking for confirmation.

## Non-negotiable controls

- Use synthetic data, except for the actual Campo and adapter versions requested by the
  form's `campo_adapter_version` field. Never use a real customer report as test input.
- The GitHub credential must have Issues write and Metadata read permission. It must not
  have Contents, Pull requests, Administration, or other write access. App private keys
  and client secrets stay out of deployments.
- Keep the deployment's private names and host list outside the checkout. Never commit
  it, print it, or include it in an issue.
- A finding from either scanner, a missing scanner, or any scanner error means refusal.
  Never attempt to send in those cases.
- After a clean scan, read the exact title and body. The operator must type `CONFIRM`;
  The script has no automatic confirmation flag. `--prepare-only` never sends.
- The script sends the `title` and `body` fields to the issues endpoint and no other
  fields. Triage labels are a separate maintainer action.

## Inputs

1. Choose `.github/ISSUE_TEMPLATE/bug_report.yml` or
   `.github/ISSUE_TEMPLATE/feature_request.yml`.
2. Write a JSON object keyed by the form's field IDs. Use synthetic values everywhere
   except `campo_adapter_version`, which must contain the actual Campo and adapter
   versions and no customer or host names. Required fields must be non-empty. The
   `redaction_attestation` value must use the form's required `[x]` prefix, followed by
   a space and the selected form's single required checkbox option label. Any other
   wording, an unchecked box, or added text triggers a refusal.
3. Write a private JSON company-data list. Its optional keys are `names`, `hostnames`,
   `addresses`, and `ticket_patterns`. Names, hostnames, and addresses are literal,
   case-insensitive values. Ticket patterns are regular expressions. For example, this
   entirely synthetic list has this shape:

   ```json
   {
     "names": ["Synthetic Customer Ltd"],
     "hostnames": ["db.synthetic.internal"],
     "addresses": ["192.0.2.10"],
     "ticket_patterns": ["SYN-[0-9]+"]
   }
   ```

   Replace the example with the deployment's private list. Keep that replacement private
   and out of the repository.

## Run

From a Campo checkout, with the pinned tools installed by `mise`:

```bash
mise exec -- python skills/field_feedback/field_feedback.py \
  --form .github/ISSUE_TEMPLATE/bug_report.yml \
  --values /secure/field-values.json \
  --company-data /secure/company-data.json \
  --repo OWNER/REPOSITORY \
  --title "Synthetic field bug"
```

Set `GITHUB_TOKEN` (or `GH_TOKEN`) in the operator's environment, not in the command
line. The script prints the clean title, target repository, and body, then waits for
required `CONFIRM` input. The script uses the GitHub issues API and no other API, and
rejects redirects with the credential. A timeout or unreadable success response produces
this message: `Outcome unknown: check the repository before retrying`. The script never
retries automatically.

To inspect the rendered body without any confirmation or network request, add
`--prepare-only`. The repository pins Gitleaks 8.30.1 in `mise.lock`; the script uses
the `gitleaks` command on a temporary report and discards scanner output so a finding
must not disclose the planted value. It passes `--ignore-gitleaks-allow`, which prevents
an inline `gitleaks:allow` comment from disabling the scan. The CLI rejects a substitute
scanner executable. Refusals show a finding's category and line, but not the matched
value.

## Refusal and review

Read [the redaction checklist](redaction-checklist.md) before every submission. Patterns
may miss some free text. The operator's reading is the final control, and a person must
still confirm the exact text. The scanner checks IPv4, IPv6, email addresses, Windows
UNC paths, and `//server/share` paths directly. It checks every web address host against
a small public allowlist, including single-label hosts and non-HTTP schemes such as
`smb`. It also recognizes an IPv6 address followed by a log colon. An ambiguous two-part
relative path without a file extension may need the private list or the operator's
reading. Single-label hosts outside web addresses, one-part paths such as `/etc`, and
other free text may need the private list or the operator's reading. Some ordinary
technical identifiers, including `README.md`, `pyproject.toml`, `SHA-256`, and
`CVE-2024-1234`, may still trigger a refusal. Ambiguous colon constructs such as
`list[::-1]`, `use :: here`, and `abc::def` may also trigger an address finding. Reword
them before filing; a finding always refuses submission. Qualify this skill with
synthetic tests and a stand-in transport instead of a real GitHub request.

Before filing, the operator turns a real problem into a synthetic reproduction. The
skill files the confirmed synthetic issue and no other issue.

## Existing tools and implementation choice

The review found that `gh issue create` and existing GitHub clients don't scan the exact
title and body. They also don't ask for confirmation or refuse redirects. The small HTTP
client supports a local stand-in server for synthetic tests. `_SECRET_PATTERNS` adds
deterministic checks for common credential assignments and private keys. Gitleaks
remains the secret scanner. A missing or failing scanner refuses submission.
