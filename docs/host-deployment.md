# Deploying Campo on a connected Linux host

Connected host mode runs Paperclip and Hermes directly on an existing Linux VM. You
don't need a nested sandbox VM or self-hosted Forgejo. Use this mode when your VM sits
on a cloud network, holds signed-in CLI tools, and uses an external Git host like
GitHub.

## Connected host mode vs. sandbox mode

Pick the mode that fits your trust boundary:

| Aspect         | Sandbox mode (`./campo sandbox`)                                    | Connected host mode (`./campo host`)                                  |
| -------------- | ------------------------------------------------------------------- | --------------------------------------------------------------------- |
| Isolation      | Local Lima VM, private Docker networks, and outbound firewall rules | Host OS, cloud network rules, and Git host branch protection          |
| Git host       | Self-hosted Forgejo inside the sandbox                              | External Git host (`github`, `forgejo`, or a custom provider)         |
| Hermes runtime | Docker slots inside the sandbox                                     | User systemd units (`runtime: host`) or Docker (`runtime: container`) |
| Host tools     | Mounted input/output paths and allowlisted gateways                 | Inherited from your Linux user in `runtime: host` mode                |
| Best fit       | Untrusted runs, offline tests, and clean-room checks                | Developer or cloud VMs with live CLI tools, APIs, and GitHub PRs      |

> [!IMPORTANT] In `runtime: host` mode, Hermes runs under your Linux user account and
> shares that account's tools, network routes, and logins. Rely on host network rules,
> scoped tokens, and independent Git host reviews rather than container isolation.

## Prerequisites

Install these tools on the Linux host before running `./campo host apply`:

1. Docker Engine with the Docker Compose plugin.
2. Python 3.12+ with the Campo virtual environment installed.
3. The `hermes` CLI on `PATH` (or a full path in `hermes.executable`) and signed-in
   model subscriptions when using `hermes.runtime: host`.

## Quick start

1. Copy the starter file outside the repository:

   ```bash
   cp examples/host/connected-vm.yml ~/campo-host.yml
   ```

2. Edit `~/campo-host.yml` to set your `name`, `models` catalog (`default_model` and
   `hermes.profiles`), and `git_provider` repository. Each profile can pick a key from
   `models`, omit `model` to inherit `default_model`, or declare an inline
   `{provider, name}` mapping. Keep tokens in environment variables or `0600` files
   outside the YAML.

3. Preview the plan without writing files:

   ```bash
   ./campo host plan ~/campo-host.yml
   ```

4. Write Compose files, `0700` `HERMES_HOME` folders, `0600` secret files, and systemd
   user units, then start the stack:

   ```bash
   ./campo host apply ~/campo-host.yml
   ```

   Pass `--render-only` to write and inspect all files before starting Docker or
   `systemd --user`.

5. Check binaries, Paperclip health, Hermes ports, and Git host token status:

   ```bash
   ./campo host doctor ~/campo-host.yml
   ```

## Choosing a Hermes runtime

Set `hermes.runtime` in your host YAML to pick how Hermes runs:

- **`runtime: host` (default):** Writes one Linux user systemd unit per identity
  (`campo-hermes-<name>-<profile>.service`) with a private `0700` `HERMES_HOME` folder
  (`config.yaml`, `SOUL.md`, and `0600` `gateway.env`). Each identity keeps its own
  model and state while sharing host CLIs and MCP servers.
- **`runtime: container`:** Writes `hermes/compose.yaml` using the pinned
  `ghcr.io/henss/campo/hermes-managed` image, mounts each profile at `/opt/data`, maps
  the container's `hermes` UID/GID to the host profile directory owner so non-root
  operators keep access across upgrades, and applies per-container safety limits
  (`1536m` memory, `512` PIDs, and `no-new-privileges:true`). Pick this for container
  filesystem bounds and uniform image upgrades.

## Connecting Paperclip, Hermes, and subscriptions

Paperclip runs in Docker Compose with `extra_hosts: [host.docker.internal:host-gateway]`
and binds its UI to `127.0.0.1:<port>`.

- **Under `runtime: container`:** `./campo host apply` creates a shared internal Docker
  bridge network (`campo-host-<name>`) joining the Paperclip server (aliased as
  `paperclip`) and each Hermes container (`hermes-<id>`). Paperclip's PostgreSQL
  database stays on Paperclip's private `default` network so agents can't reach it.
  Hermes calls `http://paperclip:<port>`. By default (`hermes.internal_tls: true`),
  Campo also starts an internal `nginx` TLS proxy (`hermes-tls-proxy`, no host ports
  published) backed by a private per-deployment CA mounted into Paperclip via
  `NODE_EXTRA_CA_CERTS`, so Paperclip verifies each gateway over strict TLS at
  `https://hermes-tls-proxy:<port>`. Set `hermes.internal_tls: false` to opt out.
  Container mode also provisions two pre-warmed dynamic hiring slots (`hiring:`) with
  subpath volumes, per-slot `0600` Dashboard tokens, HAProxy `Host` header rewriting,
  internal TLS routes, and `hire-policy.json` mounted into Paperclip. Set
  `hiring.enabled: false` to opt out. Expose Paperclip alone to your reverse proxy or
  tunnel.
- **Under `runtime: host`:** `hermes.listen_host` stays on `127.0.0.1` by default, so
  Campo opens no extra network interface. On Linux, containers on a Docker bridge reach
  the host via the bridge gateway IP, not host loopback. To let Docker Paperclip call
  native host Hermes, set `hermes.listen_host` to your Linux Docker bridge gateway IP
  (such as `172.17.0.1`) rather than `0.0.0.0` on a shared or public VM.

For subscription-backed agents in `runtime: container`:

- **Claude subscription:** use `provider: claude-subscription-directsdk-experimental`
  and put `CLAUDE_CODE_OAUTH_TOKEN=<token>` inside that profile's `0600` `env_file`. The
  pinned `hermes-managed` image bundles the Claude Code CLI and DirectSDK plugin.
- **OpenAI Codex subscription:** use `provider: openai-codex` and sign in inside that
  profile's private `0700` `HERMES_HOME` directory (its `auth.json` stays isolated from
  every other agent).
- **Per-agent Git identity:** set `git: { name: "...", email: "..." }` on a profile to
  inject `GIT_AUTHOR_*` and `GIT_COMMITTER_*` into both host systemd units and container
  Compose services.

`./campo host doctor` checks that every configured profile `env_file` exists with mode
`0600`, and verifies `CLAUDE_CODE_OAUTH_TOKEN` exists for Claude subscription profiles
without printing secret values.

## Connecting an external Git host

Connected hosts don't install Forgejo. Set `git_provider` to `kind: github` (or
`forgejo` for an existing server) and supply a scoped token via `GITHUB_TOKEN` or a
`0600` `token_file`.

Live scorecards and pull-request review sync use the same Git host adapter:

```bash
./campo advisory collect \
  --paperclip-url http://127.0.0.1:3100 \
  --git-provider github \
  --company-id <company-uuid> \
  --repository your-org/your-repo \
  --check-name <your-check>
```

[Use it with Paperclip Cloud and GitHub](advisory.md#use-it-with-paperclip-cloud-and-github)
explains how the scorecard finds authors and reviews on GitHub.

## Built-in Campo rules, skills, and review sync

By default (`hermes.include_campo_rules: true`), `./campo host apply` brings the Campo
operating discipline onto the VM alongside Paperclip and Hermes:

- **Profile rules (`SOUL.md`):** Combines each profile's custom instructions with the
  Campo reuse-first rule, plain-English writing rule, and role brief (including the
  four-lens checklist for `role: reviewer`).
- **Native Hermes skills (`skills.external_dirs`):** Writes `campo-paperclip` (native
  Paperclip REST API reporting with `X-Paperclip-Run-Id`) and `campo-quality` (reuse and
  pull-request checklist) into `<state_dir>/skills` and mounts them as `:ro` in
  `runtime: container`.
- **Pull-request review sync timer (`delivery:`):** Enable `delivery:` with your
  Paperclip `company_id`, `project_id`, `reviewer_pool`, and a `0600` `env_file` to
  install `campo-delivery-<name>.timer` (every two minutes by default). It runs
  pull-request review sync and role-pool routing against your configured `git_provider`.
- **Target repositories:** Copy `examples/repository/` (`AGENTS.md`, `GLOSSARY.md`,
  `.vale.ini`, `.github/pull_request_template.md`, and `.github/workflows/`) into the
  project repositories your VM team works on.

## Optional MCP servers

Add `mcp_servers` to any entry under `hermes.profiles` to register Streamable HTTP MCP
endpoints inside that identity's generated `config.yaml`. Campo accepts remote
`https://` endpoints or loopback `http://` endpoints without embedded credentials, and
supports Hermes's native `tools.include` / `tools.exclude` allowlists and `resources` /
`prompts` toggles.

For example, to let a Lead or Architecture profile query your role benchmark mixes in
`config/catalog/role-mixtures.yml` during hiring or model reviews without write access:

```yaml
hermes:
  profiles:
    - id: lead
      name: Lead Engineer
      role: lead
      port: 8642
      model: codex
      mcp_servers:
        priors:
          url: https://mypriors.com/mcp
          tools:
            include:
              - data_status
              - list_benchmarks
              - get_benchmark
              - list_models
              - get_model
              - rank_models
              - pareto_frontier
              - compare_models
              - get_mix
              - index_link
            resources: false
            prompts: false
```

Running `./campo host apply` writes `mcp_servers` into each profile's `config.yaml` and
keeps it across upgrades.

## Connecting Zulip channels

Enable `zulip:` in your host YAML to connect agents to an existing Zulip workspace for
human-to-agent direct messages and mixed human-and-agent channels:

```yaml
zulip:
  enabled: true
  ingress: paperclip
  url: https://zulip.example.internal
  chatmode: oncall
  dm_policy: allowlist
```

Add `zulip: { email: <bot-email>, env_file: <host-zulip-env> }` under each participating
entry in `hermes.profiles`. Under `ingress: paperclip`, each profile keeps
`ZULIP_API_KEY=...` in its own `0600` `zulip.env_file`, separate from the Hermes runtime
`env_file`, so Paperclip registers the bot without exposing `ZULIP_API_KEY` to the agent
process. Under `ingress: hermes`, place `ZULIP_API_KEY=...` inside `profile.env_file`
instead of putting secrets in YAML:

- **`ingress: paperclip` (default):** Paperclip owns the Zulip bot connection using its
  event-queue listener (`POST /api/v1/register` and `GET /api/v1/events`). It needs no
  public webhook address. Each profile under this mode needs `paperclip.agent_id` and
  `company_id` (or top-level `paperclip.company_id`). Paperclip starts a tracked run
  (`X-Paperclip-Run-Id`) for each turn and links the Zulip topic on the task. It also
  keeps Hermes's direct Zulip plugin off so two clients never compete for messages.
  `dm_policy: allowlist` keeps 1:1 DMs restricted to Paperclip-linked accounts, while
  `allowUnlinkedPeople` and `allowGroupChats` stay off by default in Paperclip. By
  default (`allow_agent_mentions: true`), Paperclip admits explicit peer `@mentions`
  between active registered bots in the same company and Zulip server, bounded by a
  rolling per-topic handoff limit (`max_agent_handoffs: 12` per
  `agent_handoff_window_minutes: 15`). Topics recover automatically as the window rolls,
  and any linked human message resets the counter. Profiles may override these three
  settings. Manage stream subscriptions, enabled channels, and group DM access in Zulip
  and Paperclip; `streams`, `allowed_users`, and `home_channel` apply to
  `ingress: hermes` (rejected under `ingress: paperclip`), while `max_agent_handoffs`
  and `agent_handoff_window_minutes` apply under `ingress: paperclip` (rejected under
  `ingress: hermes`). When you set `PAPERCLIP_OWNER_EMAIL` and
  `PAPERCLIP_OWNER_PASSWORD` (in the shell or a `0600` `delivery.env_file`),
  `./campo host apply` enables chat connectors and registers each bot in Paperclip.
- **`ingress: hermes`:** Hermes connects to Zulip directly through its Zulip plugin.
  `./campo host apply` sets quiet Zulip defaults and per-topic sessions. It sets
  `ZULIP_REQUIRE_MENTION=true` for `oncall` mode and adds peer bot addresses to
  `ZULIP_GROUP_ALLOW_FROM` when `allow_agent_mentions` stays true. Direct messages stay
  limited to `allowed_users`. Under `hermes.runtime: host`, install
  `niyazmft/zulip-hermes-integration` into `~/.hermes/plugins/platforms/zulip` (or the
  profile's `plugins/platforms/zulip` folder); `hermes.runtime: container` bundles that
  adapter. Because `ingress: hermes` runs outside Paperclip heartbeats, Paperclip blocks
  direct agent issue writes (`POST` and `PATCH`) unless the caller is a board owner.

Run `./campo host doctor ~/campo-host.yml` to check `ZULIP_API_KEY` file permissions,
Zulip server reachability, and Paperclip Zulip endpoint status.

### Acting on Paperclip from Zulip

To let Hermes identities inspect or update Paperclip issues directly during Zulip
conversations, configure shared workspace identifiers under `paperclip:` and enable
role-scoped Paperclip MCP access on each participating profile:

```yaml
paperclip:
  company_id: "00000000-0000-4000-8000-000000000001"
  project_id: "00000000-0000-4000-8000-000000000002"

hermes:
  profiles:
    - id: lead
      role: lead
      port: 8642
      model: codex
      env_file: ~/.config/campo/lead.env
      paperclip:
        agent_id: "00000000-0000-4000-8000-000000000011"
        mcp_enabled: true
      zulip:
        email: lead-bot@zulip.example.internal
        env_file: ~/.config/campo/lead-zulip.env
```

Each profile uses its own persistent `PAPERCLIP_API_KEY=...` stored inside its `0600`
`env_file`, never inline in YAML. `./campo host apply` wires the native stdio
`@paperclipai/mcp-server` (`paperclip-mcp-server`) into each enabled profile's
`config.yaml` with a role-scoped `tools.include` allowlist (`lead`, `engineer`,
`reviewer`, `secretary`, or `readonly` for unrecognized roles). Every preset omits raw
`/api` pass-through requests (`paperclipApiRequest`) and approval decisions
(`paperclipApprovalDecision`) so chat turns keep Paperclip governance and role
boundaries intact.

When `hermes.include_campo_rules` stays enabled, Campo also writes collaboration
guardrails into each profile's `SOUL.md` and `campo-paperclip` skill:

- Separate brainstorming from action: treat open questions in Zulip as discussion until
  someone confirms a task plan or asks the agent to act.
- Record and deduplicate `Origin:` links: include
  `Origin: Zulip #<stream> > <topic> (msg <id>, <url>)` on issues created from chat,
  check open issues for that marker before creating another task, and report status back
  to the same Zulip topic.
- Guard boundaries and run tracking: pass the active `runId` (`$PAPERCLIP_RUN_ID`) on
  every mutating `paperclip` MCP call and `X-Paperclip-Run-Id` on REST writes, including
  on Paperclip Zulip turns. Act directly on explicit task requests within your role
  without extra prompts. Keep bot-to-bot follow-ups short, and ask an operator before
  changing budgets, access, or security rules.

Operators still do three manual steps once per deployment:

1. Create a persistent agent API key in Paperclip for each profile and save
   `PAPERCLIP_API_KEY=...` in that profile's `0600` `env_file`.
2. Install `@paperclipai/mcp-server` with per-call `runId` support (matching the pinned
   Paperclip image) for `paperclip-mcp-server` on `hermes.runtime: host`, or bundle it
   in `hermes.image` for `runtime: container`. You can also point
   `paperclip.mcp_command` and `mcp_args` at the Paperclip container's
   `packages/mcp-server/src/stdio.ts`.
3. Under `zulip.ingress: paperclip`, link each human operator's Zulip user in Paperclip
   and send one test thread in Zulip so each bot endpoint moves from `verifying` to
   `active`. If you ran `./campo host apply` without owner credentials, add each Zulip
   bot in the Paperclip UI.

## Upgrades and secret preservation

To upgrade Paperclip or apply YAML edits:

1. Pull the latest Campo release.
2. Re-run `./campo host apply ~/campo-host.yml`.

Re-applying updates Compose files, `config.yaml`, `SOUL.md`, and systemd units. It keeps
existing `0600` secret files (`paperclip/.env` and each profile's `gateway.env`) and
Docker volumes intact.

When `state_dir` isn't set in your YAML file, Campo places runtime state under
`$XDG_STATE_HOME/campo/hosts/<name>` (typically `~/.local/state/campo/hosts/<name>`). If
an earlier install stored its files under `~/.local/share/campo/hosts/<name>`, move that
folder to `~/.local/state/campo/hosts/<name>` or set `state_dir` explicitly before
running `./campo host apply` so the upgrade keeps existing secrets and services instead
of initializing an empty directory.

## Keeping private overlays outside core Campo

Open-source Campo ships host deployment, runtime modes, and standard Git host adapters
(`forgejo` and `github`). Keep cloud templates (Terraform, Bicep, or Ansible), company
login wiring, and private Git host adapters in a separate private repo. Custom adapters
plug in via `control_plane.git_provider.register_provider()` without forking Campo.
