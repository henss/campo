---
name: field-feedback-redaction-checklist
description: "Mandatory secret and company-data review before field issue submission."
version: 1.0.0
license: Apache-2.0
---

# Field deployment redaction checklist

Complete every item before sending a field-deployment issue. If an item is incomplete,
the operator must refuse submission.

## Prepare

- [ ] Use synthetic data, except for the actual Campo and adapter versions in
      `campo_adapter_version`. Remove all other real customer information from the
      report and from every test fixture.
- [ ] Remove credentials, API keys, tokens, private keys, passwords, and connection
      strings.
- [ ] Remove customer names, internal hostnames, IP addresses, file paths, and pasted
      ticket text.
- [ ] Load the deployment's private names and host list from a file outside the
      checkout. Keep that file private and never publish it.
- [ ] Check that the selected form is the 1a form and that every required field is
      present.

## Scan

- [ ] Run the script with the pinned Gitleaks scanner and the private company-data list.
      The script checks the title and body fields.
- [ ] Treat every finding as a refusal. Keep the finding and matched value out of
      tickets and chat.
- [ ] Treat a missing Gitleaks executable, a Git error, a timeout, malformed private
      data, or any other scanner error as a refusal. Require a clean result before
      submission.
- [ ] Check the rendered `###` headings against the form labels. Adding headings or
      pasting unreviewed text after the scan triggers a refusal.
- [ ] Require the exact checked redaction attestation option from the form. Refuse
      refusal wording, an unchecked box, or any added text.
- [ ] Confirm that the CLI rejects attempts to disable the scan with inline
      `gitleaks:allow` comments.

## Operator confirmation

- [ ] Read the exact title, target repository, and body after the clean scan. Patterns
      may miss some free text, so look for customer details, internal addresses, paths,
      email addresses, network shares, and ticket excerpts manually. Refusals show
      category and line without the matched value.
- [ ] Confirm that the report contains synthetic data, apart from the actual Campo and
      adapter versions in `campo_adapter_version`, and that the redaction attestation is
      true.
- [ ] Read that exact text before typing `CONFIRM`. Any other answer, an EOF, or a
      changed body means not sent.
- [ ] If anything changes, return to the scan step. Never reuse an old clean result for
      edited text.

## After sending

- [ ] Verify the created issue and its body. If delivery times out or the success
      response is unreadable, the outcome is unknown. Check the repository before
      retrying. Never retry automatically. Adding labels, assignees, or issue type
      triggers a refusal. An authorized maintainer handles triage in a separate action.
- [ ] Keep the private company-data list and any credentials in their approved private
      stores. Keep these values out of the repository.

Owner setup stays with the authorized owner. GitHub App creation and repository settings
remain owner actions. Webhooks, secrets, ingress, live cutover, and upstream pull
requests also remain owner actions. This checklist leaves those actions to the owner.
