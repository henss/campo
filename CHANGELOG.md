# Changelog

## Unreleased

The owner must approve the first public release.

- An old provider limit error can't pause an agent again. A pause now needs a reset time
  that's still ahead. Campo dates the error from the failed run and saves that time as
  `campoLimitFailedAt` when it pauses. It clears the error of an agent whose limit has
  reset. If Paperclip leaves a resumed agent paused, Campo reports a failure.
- Install the two Ansible collections Campo uses from their GitHub repositories, pinned
  to commits. Before, setting up Campo and every pull request check failed whenever
  Ansible Galaxy was down.
- Close three ways around the limit that keeps an agent's hires within its reporting
  line. The sandbox turns this limit on. Agents under it can no longer install a team
  from the catalog, import a package that contains agents, or create a built-in agent,
  not even through their own approval requests. People still can.
- Check the pinned check image on the Runner VM in `campo sandbox doctor`, using the
  setup recorded by `runner create` for the Runner VM instead of probing the sandbox's
  Docker host, because the sandbox doesn't load the image there and probing it made a
  healthy Runner look unreachable.

- **Breaking:** the `reporting-line` Paperclip image refuses every `hermes_local` run
  and connection test. Move agents to `hermes_gateway` with the
  [migration note](docs/hermes-local-migration.md).

- Add [GitHub issue intake](docs/github-intake.md), a host timer script that creates a
  Paperclip task for each approved issue. It's off until the owner sets it up.
- A sandbox update now holds new Paperclip runs from before the snapshot until it ends,
  and both delivery timers skip their passes meanwhile. Queued work runs afterward. If
  the command dies after the snapshot, agents stay idle until `campo sandbox recover`.
  The update that installs this isn't itself protected.

- `campo sandbox recover` and a failed update's restore now cancel live Paperclip runs
  and continue, instead of waiting for them or refusing when Paperclip doesn't answer.
  They wait at most a minute for cancelled runs to stop, then apply the snapshot anyway.
  The restore still discards work written since the snapshot.

- Add `campo sandbox update NAME FILE`. It shows what applying the sandbox's merged
  Campo work would change, and refuses when a protected file differs from the host
  checkout. It applies the commit after you type its full ID.
- Send the configured HTTPS `paperclip.public_url` as the `Origin` header and replay
  Paperclip's `Secure` session cookie on loopback HTTP (`127.0.0.1`, `localhost`, `::1`)
  when `campo host apply`, `campo host doctor`, and the PR review sync timer sign in as
  the Paperclip board owner behind a reverse proxy.
- Preserve `verifying` Zulip chat endpoints with matching `siteUrl` and `botEmail`
  during `campo host apply` instead of resetting in-progress setup tests, and add
  `zulip.proxy_upstream` so container-mode hosts serve a co-located Zulip server's
  public HTTPS hostname on the internal TLS proxy (port `443`) while keeping its
  expected `Host` header.
- Fix a Paperclip change that kept every task from moving to `done` or `cancelled`: the
  request failed with an internal server error.
- Run the tests inside the Paperclip patches on every pull request that changes them.
  Before, CI built the image without running them, so a patch that broke Paperclip could
  reach `main`.
- Fix the Hermes image build, whose result changed when GitHub repacked a Git repository
  that the image contains. The image checks then failed on every pull request that
  changed an image.
- Fix the timers that merge approved pull requests and sync them with Paperclip. They
  could stay idle after `campo sandbox apply` until the next restart of the VM, although
  systemd showed them as active. The timers for the scorecard and for pull request sync
  on a connected host had the same settings.
- `campo sandbox apply` keeps these timers stopped until it finishes. Before, the VM
  restart during an update started them, so agents could get new work halfway through
  and the update stopped because it needs idle agents to change model settings.
- The Runner VM cleans up processes that tests leave behind. Before, a long
  `campo/check` could reach the process limit and fail its last tests.
- A Paperclip task drain, which holds new agent runs, now survives a Paperclip restart.
  Before, a restart ended it without notice. Work that arrives during the hold starts
  when the hold ends, and so does the recovery that Paperclip does at startup.
- Close gaps in the Paperclip changes that the Campo image adds:
  - An agent can no longer read documents through a task link that it made itself.
    Before, it could name any task in its project as a blocker and read its documents,
    including the comments attached to them. Its reporting key also can't move a task
    under another parent.
  - The limits on who an agent may hire, and where, now also apply when a person
    approves the agent's request. Before, a hire requested through a plain approval
    skipped them.
  - Changing the address of a Zulip connection asks for the API key again. Before,
    Paperclip sent the saved key to the new address.
  - A long Zulip reply that fails halfway continues at the part that failed. Before, a
    retry could post the first parts again.
  - A stopped or timed-out Hermes run keeps the cost, token use and model that Hermes
    reports, and a Hermes server that doesn't answer no longer blocks a stop.
  - After a Paperclip restart, pausing an agent no longer treats a recent stop request
    as proof that an interrupted run ended. Such runs from before Campo recorded that
    proof count as ended after a day.
- Add a gated `Architect` role (focused on layout, stack, schema, auth boundaries, and
  milestone checks rather than routine pull requests) and effort-tiered model defaults
  to `examples/sandbox/product-team/` and `examples/host/connected-vm.yml`.
- Show all reasoning-effort levels per model by default in the Priors role benchmark
  mixes (`config/catalog/role-mixtures.yml`), remove `var=best` from their `builder_url`
  links, and make `campo advisory priors fetch` pass `default_filters.variants` to
  Priors.

- Mount `git_provider.token_file` with no write access alongside `campo-git-askpass` and
  a `gh` wrapper in container-mode Hermes agents that opt in with `git_access: true`
  (defaults to `false`, fail closed) so private GitHub access works without putting raw
  tokens in container environment variables.

- Add optional dynamic hiring slots on container-mode connected hosts. They're off by
  default because Paperclip rejects the generated `hire-policy.json`, so hiring through
  them doesn't work yet. `hiring.enabled: true` provisions two isolated slots. If your
  host already started slots and you don't turn hiring on, stop them after the next
  `apply` with `docker compose -f <state_dir>/hire/compose.yaml down`.
- Automatically provision a private per-deployment CA and internal `nginx` TLS proxy
  (`hermes-tls-proxy`, with no published host ports) on container-mode connected hosts.
  Configure Paperclip with `NODE_EXTRA_CA_CERTS` so managed `hermes_gateway` agents
  verify over strict TLS (`https://hermes-tls-proxy:<port>`); set
  `hermes.internal_tls: false` to opt out.
- Bump bundled Claude Code CLI to `2.1.358` and the Hermes Claude Subscription DirectSDK
  plugin to `4ee5f2e9` so container-mode connected hosts support `claude-opus-5-6` and
  `claude-sonnet-5-6` with native 1M context.
- Bundle pinned GitHub CLI (`gh` `2.108.0`) and locked `@paperclipai/mcp-server`
  (`2026.1221.0`) inside the `hermes-managed` container image so fresh connected-host
  deployments need no extra runtime installs or bind mounts.
- Simplify connected-host Zulip setup: add `zulip.internal_url` (used by Paperclip
  `/setup` and `campo host doctor` to avoid external SSO proxies) and recognize
  Cloudflare Access / Google SSO responses in `campo host doctor`.
- Turn on the connected-host quality and cost scorecard timer (every 15 minutes) by
  default when your config sets a Git repository and Paperclip `company_id`. Write JSON,
  text, and escaped HTML views plus a simple landing page under `<state_dir>/web`.
  Default `--as-of` in `campo advisory scorecard` to the current UTC time.
- Enable role-scoped Paperclip MCP tools by default whenever a connected-host Hermes
  profile declares a `paperclip` block. Set `mcp_enabled: false` to opt out, or when
  defining a custom `mcp_servers.paperclip` entry.
- Turn on the connected-host pull-request review sync timer automatically when your
  config sets a Git repository, Paperclip `company_id`, and `project_id` (set
  `delivery.enabled: false` to opt out). Generate a default `routing.json`, pass
  `--git-token-file` when `git_provider.token_file` exists, and check systemd user
  linger in `campo host doctor` and `campo host apply`.

- Get a scorecard for a team on Paperclip Cloud that works on GitHub.
  `campo advisory collect` no longer needs Campo labels on the agents or a Git account
  for each agent. It reads names, models, authors and review decisions from Paperclip.
  Set `--check-name` to the name of your project's check.
  [The guide](docs/advisory.md#use-it-with-paperclip-cloud-and-github) lists the steps.
- Fix the scorecard for teams with more than 100 finished tasks or 100 runs. Before, it
  left out the rest without saying so. It also counts each pull request once and no
  longer counts the estimated price of a subscription run as money spent.
- Connect containerized connected-host Hermes agents (`hermes.runtime: container`) to
  Paperclip over a private Docker network (`campo-host-<name>`) while keeping
  Paperclip's PostgreSQL database isolated. Added default memory (`1536m`), PID (`512`),
  and `no-new-privileges` limits, optional per-profile `git` author/committer settings,
  and `campo host doctor` checks for `0600` profile credential files (including
  `CLAUDE_CODE_OAUTH_TOKEN` for Claude subscriptions).
- Compare models for a designer and a usability reviewer with
  `campo advisory priors show SNAPSHOT --role designer` or `--role usability-reviewer`.
  Fetch a new snapshot first; older ones don't have these roles. The
  [product team example](examples/sandbox/product-team/README.md#choose-the-models)
  shows how to choose models for all five roles.
- Rank models for the engineering, architecture, operations and research roles on
  benchmarks that still test new models. Four older benchmarks had no results for the
  newest top models, so their weight added estimates instead of evidence. Run
  `campo advisory priors fetch` again to get the new rankings; don't compare scores with
  older snapshots.
- Check JavaScript and TypeScript projects as well as Python ones. Set `LOCK` to your
  `package-lock.json` in the project workflow. Every package must come from the npm
  registry with a SHA-512 hash. The check starts no database server; the project starter
  explains how tests can use PostgreSQL. To use it, copy the new `check.yml` from
  `examples/project/` into your project, rebuild the check image and the Runner's base
  image, and run `campo sandbox runner create` again. Python projects need no change to
  their lock or command.
- Tell the Runner's network lane where the package proxy is. Before, a project check
  tried the public registries, which the Runner VM can't reach. This needs the
  `packages` block, the new project workflow, a rebuilt check image and a new Runner VM.
- Load a sandbox team from a folder with `organization.package`. The folder uses the
  Agent Companies format that Paperclip imports. The new
  [product team example](examples/sandbox/product-team/README.md) has a lead, a
  designer, an engineer, a code reviewer and a usability reviewer.
- Fix new sandboxes with `internet_access: true` or `network_zones`. Without a prepared
  disk, setup closed the VM's network before it downloaded Hermes and stopped with
  `Failed to connect to github.com`.
- Send the final chat reply when a task continues after its last blocker closed. Before,
  the result stayed in the task, and the person who asked saw old progress until they
  asked again. The answer to a comment written on the Board stays out of the chat.
- Tell a lead when a subtask finishes during the lead's own turn. Before, Paperclip
  merged that news into the running turn, which never saw it, so the task could stop
  without an answer. The extra turn doesn't start if the lead has closed the task. If a
  Board comment joins that turn, the answer stays out of the chat.
- Send replies that finish during a pause of the chat connection as soon as it resumes.
  Before, Paperclip kept them on the task and never sent them.
- Answer a waiting direct message even if the task has finished or a newer message
  started the next task. `/new` and `/close` still end the conversation.
- Close the Paperclip tasks of a pull request after `campo-merge` merges it. Before,
  tasks with a pending review stage went back to `in_review` and stayed open. When a
  person merges, someone still has to close the tracker.
- Correct a teammate's model on every `campo sandbox apply` when it differs from the one
  Paperclip records. Before, this needed a change to the model settings, and one
  teammate that wasn't ready stopped the update for all others.
- Let `campo sandbox repo sync` join rewritten history. When work merged in the sandbox
  comes back as new commits, it lists the sandbox changes the new content lacks and
  proposes a commit with both histories as parents. It never forces `main`.
- Create the Runner VM again at the end of `campo sandbox apply`, from the inputs of
  your last `runner create`. A release apply now stops before it removes a Runner VM
  that it can't create again. If your Runner VM predates this change, run
  `runner create` once before the next release apply.
- Show agents whether their own Zulip reports arrived. When an agent reads its own task
  comments, Paperclip adds `chatDelivery` with the status, message ID and link. Before,
  agents couldn't check this and left tasks blocked. Other agents don't see it.
- List tasks in about a second again in organizations with a long history. Paperclip
  read the whole activity log to sort each task; it now uses an index that newer
  Paperclip versions also have. The first start after the upgrade builds the index,
  which took about four seconds for two million rows.
- Stop the timer that syncs pull requests with Paperclip from rewriting the review stage
  of every task on every run. It added about 250,000 activity rows a day in a busy
  sandbox. It now skips closed tasks and tasks that already have a usable review stage.
  Rows that already exist stay in the database.
- Start the agent that a blocked task names as the one who can help. Before, Paperclip
  cancelled the request with `issue_assignee_changed`, because the task belongs to
  another agent.
- Let an authorized retry of a failed Zulip message start on a task that waits for
  another one, as a new message can. Before, Paperclip queued the retry and then
  cancelled it.
- Park idle managed Hermes workers by default when approvals are off. Keep 2, 4 or 6
  workers warm based on VM memory. Set `worker_parking.enabled` to `false` and run
  `campo sandbox apply` before you downgrade Campo or Paperclip.
- Park idle workers of paused agents too, without using a place in the warm pool.
  Before, they kept running and using memory during the whole pause.
- Park idle workers whose wake-up requests are all still waiting. Before, a request that
  never started a turn kept its worker running for good.
- Fix `campo sandbox apply` for sandboxes with parked workers. Before, the update
  stopped with `store-1 exited (0)` and Campo restored the previous sandbox.
- Start a sandbox worker's Dashboard when Campo needs it to change a profile, and stop
  it after two idle minutes, when `agent_approvals` is `off`. With `manual` or `smart`,
  Dashboards stay on. The first upgrade replaces the Dashboard tokens of existing
  workers.
- Name a model catalog key that needs quotes when the sandbox also uses `routing`,
  instead of reporting a faulty routing pool.
- Wait for Zulip to become healthy before recreating workers during sandbox upgrades.
- Limit each sandbox worker to 1536 MiB and 512 tasks by default. Wait for workers to
  finish their runs before you run `campo sandbox apply`. The first apply after this
  upgrade recreates every worker once. Later applies leave unchanged workers alone.
- Make `campo sandbox staff remove` tear down a retired worker slot instead of leaving
  its containers idle. After the teammate reaches `terminated`, Campo removes the
  `slot-<uid>`, `slot-<uid>-dashboard`, `slot-<uid>-store` and relay containers, drops
  their Compose entries, deletes their `supervisor` and `relay-sockets` volumes, token
  files and relay configs, and keeps the `slot-<uid>-store` profile archive for audit
  (remove it manually with `docker volume rm campo-sandbox-paperclip_slot-<uid>-store`
  after exporting if no longer needed). Later hires can reuse the freed ports, never the
  slot UID, and re-running `staff remove` is safe. Campo stops offering the slot before
  it deletes anything. If a new hire already claimed the slot, Campo keeps it and says
  so. If a removal fails halfway, no new hire gets the slot, and running `staff remove`
  again finishes the removal.
- Stop `campo sandbox staff add` from holding the deployment lock while Paperclip
  prepares the new worker. Before, a hire waited five minutes and then failed because
  the capacity service needed the same lock.
- Hire seeded peers during the first `campo sandbox repo add` without holding the
  deployment lock. Before, the import of a new team's first repository waited five
  minutes and then failed.
- Keep workers trusting the sandbox Zulip certificate without a package proxy. Before,
  board setup failed because the Board Secretary couldn't connect to Zulip.
- Undo a new worker slot when its Dashboard can't start with `agent_approvals` set to
  `manual` or `smart`, so no Compose file or container of a worker that Campo never
  registered stays.
- Continue sandbox setup when cloud-init 26.1 exits with code 2 because Lima's guest
  settings use deprecated fields. Any error, any other warning type or an unfinished
  status still stops the setup.
- Wait for active Dashboard requests to finish before tearing down a retired slot, and
  stop idle Dashboard cleanup cleanly once the slot's Compose entry no longer exists.
- Use the sandbox capacity wait budget (`PAPERCLIP_HERMES_CAPACITY_TIMEOUT_MS`, 300
  seconds by default) for Forgejo agent-access `--refresh` Dashboard lease requests
  while keeping the 25-second limit for `lifecycle.mjs` events.
- Add `qualification/probes/dashboard_loopback.py` to check shared-loopback Dashboard
  exposure and confirm Dashboards stay idle when `agent_approvals` is `off`.
- Space Paperclip's automatic database backups twelve hours apart instead of every hour
  to stop dumps from filling sandbox disks before upgrades.
- Keep Forgejo pull-request approval checks working when hidden draft reviews or open
  review requests make `X-Total-Count` larger than the visible review list, by checking
  published reviews against the issue timeline.
- Let paused board peers keep their seats for open motions and vote counts during board
  setup instead of failing apply, while still rejecting unconfirmed transitional states.
- Restore the lead agent's Forgejo access after board setup even when deployment fails.
- Check model catalog keys against the shared 63-character DNS slug rule during
  preflight and report clear rename or quoting fixes.
- Treat SSH exit code `255` from `systemctl poweroff --no-block` as an expected
  disconnect while still waiting for the VM to stop.
- Allow the guest-side delivery timer to probe configured keyless local model endpoints
  without opening paid gateways or container traffic, and rewrite the firewall when
  those probe routes change.
- Scale the Forgejo access `--refresh` timeout with the number of enrolled agents so
  sequential on-demand Dashboard starts don't time out.
- Bump `wcmatch` from `12.0.4` to `13.0` in `requirements.lock` for `CVE-2026-141598`
  and refresh the pinned check image digests.
- Update the Paperclip image with on-demand Dashboard leasing, worker parking hooks, and
  blocked-dependency recovery checks so scheduled follow-ups and status-update recovery
  turns still wake when dependencies block normal work, alert the board if Paperclip
  skips a wake request, and confirm recorded wake provenance before posting a
  consolidated report to Zulip.
- Add `forge.access` rules for teams that work in more than one Forgejo repository. Give
  agents developer or reviewer access by staffing role or identity. Campo checks and
  saves one credential for the approved repositories before it removes the old one.
  Without rules, the first team repository keeps its default access.
- Stop opening `Land PR` tasks. When a reviewed commit passes its check, the tracker
  shows `campo:ready-to-export` and a command for the owner. If automatic merging is on,
  the timer lands changes that don't need the owner and reports the result on the
  tracker. The first delivery pass closes old landing tasks.

- Give every managed agent a default rule to use existing tools before writing custom
  code. Agents check the platform and proven libraries first, record why when they still
  write their own polling, retry or ordering code, and ask their lead for a missing
  package. The lead's default instructions add a rule: a second fix to the same
  workaround within a week starts a task to simplify it. The starter `AGENTS.md`, the
  example review and design roles and the pull request template for Campo ask the same
  questions. The lead gets the rule at the next apply. Teammates hired before the
  upgrade keep their current instructions; add the rule to them by hand if they should
  follow it.
- Give every managed agent a default plain-English writing rule. Peers get it in the
  manager brief, the lead in its instructions, and the lead copies it to the teammates
  it hires. Agents also read their checkout's `AGENTS.md` for project writing rules. The
  lead gets the rule at the next apply. Teammates hired before the upgrade keep their
  current instructions; add the rule to them by hand if they should follow it.
- Add a repository starter (`examples/repository/`): `AGENTS.md` writing rules, a
  glossary and an offline Vale check that finds unknown words, rejected terms, listed
  jargon and acronyms used before their full words.
- Run that check for any repository admitted to Forgejo Actions. The check image's new
  `campo-check docs` command runs Vale on the exact commit with the repository's own
  `.vale.ini`, or the starter's settings when it has none. The Campo check workflow and
  the starter's `.forgejo/workflows/docs.yml` post the result as an advisory
  `campo/docs` status, which never changes `campo/check`. The sandbox YAML's
  `actions.docs_check` (default `true`) turns it off. Upgrade: rebuild the check image,
  record its new pin, and recreate the Runner VM.
- Let a sandbox opt in to internet access with a top-level `internet_access: true`
  (default `false`). The guest firewall then lets the lead and worker containers reach
  public addresses while keeping private, link-local and cloud-metadata addresses
  blocked, and keeping the guest itself, Paperclip, Forgejo, Zulip and the memory
  containers closed. When the sandbox sets `packages:`, agents keep using the shared
  package repository as the sole package index; when the sandbox omits `packages:`,
  agents install straight from public registries (PyPI and npm) with a default three-day
  release-age delay and npm install scripts off. A host install refuses the setting, and
  `campo sandbox status` and `campo sandbox doctor` report it.
- Share large files with sandbox agents without growing a repository: a sandbox may
  declare a `files:` block with an `inputs` folder the agents read and an `outputs`
  folder they write. Campo mounts each folder once for both the virtual machine and the
  workers, blocks writes to inputs at the mount and the container bind, refuses to let
  two sandboxes write one folder, and leaves a sandbox with no `files:` block untouched.
  `campo sandbox files <name>` reports each folder with warnings for a missing folder,
  wrong permissions or low free space, and `campo sandbox doctor` probes both
  directions. Host deployments use `stack_files_inputs` and `stack_files_outputs`.
- Let `campo sandbox doctor` check the timer that syncs pull requests with Paperclip: an
  enabled `delivery:` block makes doctor verify `campo-delivery-reconcile.timer` is
  active and `private/delivery/delivery.env` is mode `0600`, and a sandbox with no
  enabled block prints `SKIP`.
- Route work through role pools: a sandbox may declare a `routing:` block that names its
  pools, the models they draw on and the cooldown policy. A pooled model may not fall
  back, and a second run creates no label twice.
- Staff a teammate with everything it needs in one call, including from
  `./campo sandbox staff <sandbox> list|add|remove`: a hire can name the native
  Paperclip role its Forgejo access maps to, the sandbox catalog model it runs on and
  its seniority. Campo records the model as `campoModel` once, and refuses a model the
  catalog doesn't carry.
- Backport Paperclip's `v2026.1207.0` (`89c6e38ad1`) self-blocked wake-loop fix into the
  Paperclip runtime image
  (`components/orchestration/paperclip/image/paperclip-self-blocked-no-rewake.patch`).
  When an assignee agent moves its own issue to `blocked` while linked blockers are
  already `done`, Paperclip no longer fires `issue_blockers_resolved` either on the
  issue route or during periodic recovery sweeps, closing the server-side loop even when
  agents call the Paperclip REST API directly.
- List Forgejo collections through one shared client, `campo_app/clients`. It never ends
  a listing on a short page, because Forgejo clamps `limit` to 50 by default. It stops
  with an error after 200 pages instead of truncating. The sandbox repository sync reads
  its pull requests, reviews and check statuses this way, and the access check shares
  the client's no-redirect, no-proxy HTTP layer.
- Give sandbox agents a stable `campoIdentity` and a `campoRole`, and let `agent_models`
  set a model per role pool or per agent. One staffing function creates seeded peers and
  the Board Secretary through Paperclip's native hire route. Saved sandbox state now has
  a `state_version`; the first apply after upgrading keeps a `.v1.bak` copy.
- Stop a wake loop in the Paperclip report tool. Paperclip wakes an agent each time an
  issue enters `blocked` while every linked blocker is already done, so a rejected
  `in_review` followed by a `blocked` report re-woke it 130+ times on CAM-22. The tool
  now declines that report. The reporting route allows `GET` on one issue for the check.
- Raise the default Hermes Gateway run timeout (`stack_hermes_gateway_timeout_seconds`)
  from 3,600 seconds (1 hour) to 14,400 seconds (4 hours) so longer engineering tasks
  finish without timing out.
- Opt a sandbox repository in to Forgejo Actions with `actions.repositories`. The
  default stays off. An opted-in sync requires a passing `campo/check` on the exact head
  commit before merging.
- Ship the offline check workflow an admitted repository runs at
  `.forgejo/workflows/check.yml`: no remote actions, restricted to Campo runner labels,
  and a `campo/check` status posted for the exact head commit.
- Let a project repository carry its own check as well as the default Campo check. A
  greenfield project's command and lock run in the same offline gate, and both come from
  the default-branch workflow, never from the commit under test. A missing lock, an
  empty wheel cache or an empty command exits 3, so `autonomous_merge` never merges on a
  check it couldn't prove. The network lane accepts hash-pinned version pins, in the
  multi-line form `pip-compile --generate-hashes` and `uv pip compile` emit (an optional
  PEP 508 environment marker may stand on either side of the hashes), and refuses a lock
  that uses a direct reference, remote address, VCS, path or pip option line, so it
  never builds a source distribution there. A comment line is never a continuation,
  matching pip's parser, so a comment ending in a backslash can't hide the line after
  it. The first check on a fresh `main` runs by a `workflow_dispatch` that every job
  restricts to the default branch, so every job refuses a hand dispatch on any other
  ref. Two behaviors changed: `credentials()` now raises when a sandbox has no lead to
  wake, and `_require_actions()` refuses `autonomous_merge` when `actions.repositories`
  is unset.
- Describe the long-term direction in the Campo vision.
- Summarize a real task run with `./campo advisory-trace`.
- Check a sandbox with `campo sandbox doctor`. It reads each role's Forgejo access, the
  review gate and the check environment, and changes nothing.
- Group advisory traces per `campoIdentity` with `./campo advisory-aggregate`: review
  rounds, rework rate, elapsed time, defect escapes and tokens by task type.
- Give the sandbox team a task or a comment as the owner with `campo sandbox task`.
- Drive every open pull request head to its next action with `campo_app.review_wake`: a
  review task for a new head, the author woken when a reviewer requests changes, the
  lead woken for an approved head, and one chase when a head goes quiet. It stays in
  review mode without merging, and a second run over the same facts writes nothing.
- Stamp the Paperclip review stage on issues that need it. Paperclip has no
  project-level default, so `in_review` answered 422 until the issue named a reviewer;
  the reconciler backfills the open ones.
- Run the reconciler from a guest timer (`campo-delivery-reconcile.service` and
  `.timer`) configured by the sandbox YAML `delivery:` block. It acts as its own process
  agent, "Campo Delivery Service," with a read-scoped Forgejo token; `enabled: false`
  stops and removes the timer on the next apply.
- **Upgrade note:** the sandbox agent Forgejo token now asks for `write:issue` alongside
  `write:repository` (Forgejo forbids `read:user` on repository-scoped tokens), and
  enrollment checks scopes for an exact match, so the agent's next lifecycle event
  revokes and reissues every enrolled agent token. A run still holding the old token
  gets 401 until then.
- Run a second sandbox next to an existing one. New sandboxes avoid loopback ports saved
  by stopped sandboxes. Campo refuses a notes directory or test SSH port that another
  sandbox already uses.
- Open a reviewer task for every new pull request head with `campo_app.review_wake`. See
  [pull-request delivery](docs/delivery.md).

- Use Paperclip's native hire and retirement paths for managed Hermes profiles.
- Run Forgejo checks, independent review and protected merges through native branch
  rules. The hosting recipe supports PostgreSQL.
- Give each Hermes profile its own Hindsight bank. See the bank in Desktop.
- Add a starter inventory for one host. Document the tools and setup it needs.
- Remove the retired staffing controller and its proxy route. Keep the Paperclip task
  reporting route and native lifecycle tests.
- Start a Lima sandbox with an empty task list. Choose a local model to run an agent.
  Import Git repositories into sandbox Forgejo and export tested commits.
- Sandbox examples use the checked-out commit on first apply. Existing sandboxes keep
  their applied commit unless the YAML selects a different one.
- Share model connections across sandboxes. Set the default model, per-agent choices,
  thinking level and context size in each sandbox.
- Give project teams a shared disposable test environment with its own Docker daemon.
- Run Hermes agents on the operator's own Claude subscription through the pinned
  DirectSDK plugin, Claude Code CLI and a host CONNECT proxy. A Claude model can name
  another as its fallback.
- Choose the Board Secretary's model with `board-secretary` under `agent_models`.
- Remove superseded releases, untagged images, build cache and the used upgrade bundle
  after each successful sandbox apply, so updates don't fill the disk.
- Record the served model and the cache reads and writes of each Hermes task run in
  Paperclip's cost records, for the sandbox lead and every managed profile.
- Let a local model without a key fall back to a gateway model, so an agent keeps
  working while the local server is busy. The gateway key never reaches the local
  server.
- Apply a sandbox while a local model with a fallback is down. Campo warns and the agent
  uses the fallback until the local server returns.
- Choose one Hermes approval mode for every role with
  `stack_components.hermes.approvals`. Sandbox agents run without approvals by default,
  because Paperclip runs can't answer an approval request. Set `agent_approvals` to
  bring them back. A changed profile configuration now restarts its Hermes role.
- Finish a repository sync from the command line. The first run asks the Paperclip lead
  to have the sync reviewed. The next run merges the approved pull request and records
  the new base. When `main` has diverged, the sync lists the commits that exist in the
  sandbox alone.
- Keep repeatable source checks separate from the full install, recovery, and real-model
  checks used to qualify a release.

See the [qualification record](docs/qualification.md) for the tested configurations and
remaining work.
