# Glossary

Plain-English definitions for Campo terms. Prefer everyday words over shorthand in code,
docs, comments, and pull request titles. When a project term is unavoidable, explain
what it does on first use and define it here.

## Advisory

Analysis tools under `control_plane/advisory/` that read past run logs and pull
requests. They build score snapshots and delivery reports without changing live state.

## Board

The private decision channel in Zulip and its companion service
(`components/governance/board/`). Teammates debate proposals there and turn approved
decisions into Paperclip tasks.

## Check image (`campo-check`)

The pinned offline container image (`components/build/check.Dockerfile`) that runs
linters, type checks, and tests in the same environment on laptops, sandboxes, and CI.

## Control plane

The Python packages under `control_plane/` that manage sandboxes, staffing, task
routing, pull-request syncing, and reporting.

## Delivery reconciler (`campo-delivery-reconcile`)

The background timer that runs every two minutes inside a sandbox to sync open Forgejo
pull requests with Paperclip tasks. It assigns open tasks to role pools, wakes reviewers
on new commits, wakes authors when reviewers request changes, and alerts the lead when a
pull request has approval.

## Forge

Legacy configuration term for the Git host (such as `components/forge/` or a sandbox
`forge:` section). New code and host configs use `git_provider` and plain-English "Git
host" wording.

## Git host (`git_provider`)

The service that hosts repositories, pull requests, reviews, and commit checks: Forgejo
by default inside sandboxes, or GitHub (and pluggable custom providers) on connected
hosts.

## Head task

A Paperclip review or landing task tied to one pull-request commit SHA. Tying the task
to one commit stops an old approval from carrying over to a new push.

## Identity

An agent's lasting persona: its human name, memory, workspace, and track record. Campo
keeps identity separate from organizational role and from the underlying LLM model.

## Review-wake

The stateless pull-request sync logic (`control_plane/review_wake/`) inside the delivery
reconciler. It checks Forgejo pull-request state and wakes the right reviewer or author
in Paperclip.

## Role pool

A Paperclip label group (such as `pool:engineer` or `pool:qa`) shared by teammates who
fill the same role. The router picks an available teammate from the matching pool
instead of hardcoding one agent per task.

## Sandbox

A disposable local VM managed by `./campo sandbox` that runs the full Campo stack
(Paperclip, Hermes, Forgejo, Zulip, and optional memory) for development or testing.

## Slot

One isolated Hermes agent container and its companion Dashboard service running a single
agent profile inside a sandbox.
