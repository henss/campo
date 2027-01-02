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

   Rendered Compose files set site-scoped project names (`campo-<name>-paperclip`,
   `campo-<name>-hermes`, `campo-<name>-tls`, and `campo-<name>-hire`) so separate
   connected-host sites or disposable tests on the same Docker host never collide.
   Upgrading an existing deployment whose legacy Compose files lacked a top-level
   `name:` automatically preserves its existing `paperclip_pgdata` and
   `paperclip_paperclip` volumes and replaces that site's legacy containers without
   affecting other sites.

5. Check binaries, Paperclip health, Hermes ports, and Git host token status:

   ```bash
   ./campo host doctor ~/campo-host.yml
   ```

## Checking storage

`./campo host doctor ~/campo-host.yml` reports logical bytes per configured Hermes home.
It reads file metadata, not contents, and skips nested symbolic links. Each regular file
name counts once, so hard links and sparse files can inflate the totals. Missing or
unreadable homes, hired workers in Docker volumes, and symlinks at the Hermes home root,
`cache`, or `cache/scratch` report `not measured`, so doctor omits them from the
largest-profile list.

Direct `sessions/request_dump_*.json` files count as dumps. Doctor counts
`cache/scratch` as scratch, not cache, even for Git trees. Checkouts include
`checkouts`, `workspaces`, `repos` and otherwise unclassified Git trees. Idle scratch
counts whole top-level entries with no modification in 24 hours, not bytes guaranteed
reclaimable. The UTC modification time of `.last_prune` records an attempt, not
successful cleanup. Without that stamp the time is unknown. Doctor never prunes files.

Below 5 GiB free on the state filesystem, doctor prints `[WARN]` and names up to three
largest measured profiles. This leaves room for bursts of scratch writes without
requiring a percentage of a large disk. Warnings have `warning: true` and `ok: true` in
JSON. They leave the exit status unchanged.

### Retaining Hermes request dumps

Request dumps can contain the full request. Use `prune-dumps` to limit their age and
total logical size for each profile. Add this mapping inside an existing
`hermes.profiles` entry. Omit it to skip that profile.

```yaml
dump_retention:
  min_age_hours: 24
  max_age_hours: 168
  max_bytes: 104857600
```

Use positive integers for all three settings. Keep `min_age_hours` at or below
`max_age_hours`. Age starts at the last change to the file. This example keeps new dumps
for 24 hours for debugging. It deletes dumps older than a week, then removes the oldest
eligible dumps until at most 100 MiB remain. The age rule protects new dumps even if
they alone take up more than 100 MiB.

As the profile owner, preview the changes without `sudo`. Check the list before you use
`--apply` to scan again and delete eligible files:

```sh
./campo host prune-dumps ~/campo-host.yml
./campo host prune-dumps ~/campo-host.yml --apply
```

Neither mode reads dump contents. Both show file names, sizes, ages and reasons. The
preview estimates the space you can free. Hard links can reduce the space you get back.
The command checks regular `request_dump_*.json` files in `sessions/` and skips
subfolders. It skips workers that use Docker volumes outside the host state tree. It
refuses linked directories, including parents, and exits nonzero for unreadable or
missing directories, wrong owners or changed deletion candidates. Other profiles may
still succeed.

With `--apply`, the command moves each file into a private `sessions/.campo-retention-*`
directory and checks its identity before removing it. A file can stay there if the
command stops mid-run or if another file blocks its return. Check those directories
manually after a failure.

No timer runs by default. After checking the preview, start a daily user timer with
systemd. This transient timer lasts until stopped or the user manager exits. Use the
same checkout and absolute config path as the preview.

```sh
systemd-run --user --unit=campo-prune-dumps --on-calendar=daily \
  "$PWD/campo" host prune-dumps "$HOME/campo-host.yml" --apply
systemctl --user list-timers campo-prune-dumps.timer
```

Stop future runs with `systemctl --user stop campo-prune-dumps.timer`.

### Preview unreferenced tool results

Add this block under a `hermes.profiles` entry to opt in. Omit it to skip that profile.
These are the defaults for `archive_retention: {}`:

```yaml
archive_retention:
  min_age_hours: 24
  max_deletions: 1000
  timeout_seconds: 60
```

Run the first command to preview the counts. Use `--apply` to delete eligible files. You
can't undo deletion. If you reset a profile, restore `state.db` before you use
`--apply`. An empty database leaves every old archive eligible for deletion. Hermes
scans message `content` and `api_content`, not tool arguments. The command keeps
sessions and any archive whose path matches the start of a reference in those fields.
This can keep extra files when one path is a prefix of another.

```sh
./campo host prune-archives ~/campo-host.yml --duplicates
./campo host prune-archives ~/campo-host.yml --apply
```

The host sends a standalone script to the profile interpreter. Host mode needs the
pinned Hermes `mint_launcher` shell script or an absolute Python shebang on
`hermes.executable`. The host skips other wrappers. Container mode needs a running
Compose service and uses `docker exec` with the profile owner and `/opt/data`. The scan
stays in the profile home. It skips nested `profiles/` homes and hire-slot volumes. The
script refuses linked directories and unexpected owners. It lists `cache/pruned` and
`cache/spillover` before asking Hermes for references. If any file is old enough, it
checks the integrity of `state.db` and probes for a writer lock. A missing, busy or
unreadable database or failed scan prevents deletion.

Read the per-profile file and byte counts, including `kept.would_remove` in preview.
Each shared file counts once and stays on disk. Use `--duplicates` to hash files. For
each set of identical files, duplicate bytes exclude one original. Referenced duplicate
bytes count extra referenced copies beyond the first referenced copy. Hashing stops at
75% of the profile time budget to leave time for deletion. Treat partial results as
incomplete. When nothing is old enough, referenced bytes are unknown because no
reference scan runs.

Use positive integers. The 24-hour floor protects pending commits. Each run removes the
oldest eligible files first, up to the per-profile deletion cap. The worker timeout is
at most 3600 seconds to bound unattended runs. If a run stops during deletion, preview
again: the next run starts from what remains. To schedule daily after review, use the
user timer above with `prune-archives` in place of `prune-dumps` in both the unit name
and command.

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

### Container resource limits

With `hermes.runtime: container`, set optional `resources` to override the memory, PID,
and shared-memory limits Campo renders for a container:

```yaml
hermes:
  runtime: container
  resources: # fallback for every profile
    mem_limit: 4g
    pids_limit: 1024
    shm_size: 1g
  profiles:
    - id: browser
      # ... other profile fields ...
      resources: # wins per field over the hermes fallback
        shm_size: 1g
        pids_limit: 2048
hiring:
  enabled: true
  resources: # hiring slots: hiring, then hermes, then the default
    mem_limit: 4g
    shm_size: 1g
```

Each field resolves on its own. Omit a field (or `resources` entirely) and that limit
keeps today's default: host-sized `mem_limit`, `pids_limit: 512`, and no `shm_size` key.
The rendered Compose stays byte-identical and upgrading recreates nothing. Size the
default over the full container count (standing profiles plus pre-warmed hiring slots).
One override never changes the share of the other containers. Sizes use strict strings
of digits followed by `m` or `g` (`512m`, `1g`); Campo rejects bare numbers, decimals,
other units, and null, and `4g` renders the same as `4096m`. `pids_limit` is a plain
integer. Campo validates at config load: memory 512m to 64g, PIDs 128 to 4096, and
shared memory 64m to 8g and at most half of the effective `mem_limit` (without an
explicit `mem_limit`, at most 768m; set `mem_limit` to allow more). Campo rejects
unknown keys, zero, negative values (including `-1` for unlimited), booleans, and bad
units. Campo also rejects `resources` with `hermes.runtime: host`, since no container
would apply it. The container memory limit covers shared memory, and the limits add no
`ipc: host`, privilege, capability, seccomp, or mount changes. Apply refuses an explicit
`mem_limit` above what the host can contain (at most the RAM left after the reserve,
with a 1536m floor), and `campo host plan` shows the same as a warning; config load
doesn't treat it as an error.

`campo host plan` shows the effective limits for each profile and for hiring slots, and
`campo host doctor` sums the effective limits for the host-memory warning instead of
multiplying the default by the container count.

Changing a limit recreates the affected containers on apply and interrupts their active
runs; a change under `hermes` can affect every agent. To undo an override, remove the
key and apply again. Before going back to an older Campo version, remove `resources`,
because older versions reject unknown keys. If you make the VM smaller later, apply may
refuse an old override until you lower it.

#### Browser workloads

Memory and PIDs address the reported crashes. A headless browser also needs more shared
memory than Docker's 64m default. For a browser-enabled profile, set `shm_size: 1g` with
an explicit `mem_limit` of at least `2g` (the example above uses `4g`, so the
shared-memory cap reaches 2g), and raise `pids_limit` if the workload forks.

The pinned `nousresearch/hermes-agent` base ships a pinned full Chromium
(`PLAYWRIGHT_BROWSERS_PATH=/opt/hermes/tools`), revision 1248, matching
`playwright-core` 1.64.0. The image includes no headless shell, so Playwright's default
headless launch fails; use `channel: 'chromium'`. A worker container check used a
different image digest than the connected-host pin, so repeat the check on the pinned
image.

Playwright passes `--disable-dev-shm-usage` by default, so raising `shm_size` alone may
not help. To use the larger `/dev/shm`, also pass
`ignoreDefaultArgs: ['--disable-dev-shm-usage']` to Playwright's launch options.

### Command approvals

Set `hermes.approvals` to `manual` to ask a person about flagged commands, `smart` to
let the Hermes reviewer decide first, or `off` to skip approval prompts. Override it
with `approvals` on an individual entry in `hermes.profiles`. Omit both to keep the
Hermes default. For example, in an existing host file:

```yaml
hermes:
  runtime: container
  approvals: smart
  profiles:
    - id: reviewer
      approvals: manual
      # Keep the other required profile fields here.
```

Before you use `off`, make sure you trust the workload and limit what commands can do
with a container, restricted mounts and scoped credentials. `campo host plan` and
`campo host doctor` show each profile's mode and warn about `off` on `runtime: host`,
where commands run as your Linux user without a container boundary. Managed hires take
`approvals.mode` through their approved `profileConfig`, not the host YAML. See
[Command approvals](configuration.md#command-approvals).

### Read a host folder from one container profile

With `hermes.runtime: container`, add this to the profile that needs the files:

```yaml
readonly_mounts:
  - source: ~/snapshots
    target: /mnt/snapshots
```

The bind mount belongs to that profile, with no site default. Hired workers never
inherit it. Omit the key for native host profiles. Choose an absolute path or one
starting with `~/` and a unique `/mnt/<slug>` per mount on that profile. Use one name of
up to 63 lowercase letters, digits or hyphens, starting with a letter or digit. Absolute
symlinks and Git worktree links that refer to host paths won't resolve unless those
paths also exist in the container.

The mount protects files from edits, **not disclosure**. The agent can send what it
reads to its model provider, Paperclip, Zulip or the internet. File mode `0600` may not
protect you: the agent can run with your UID. Campo doesn't search for secrets like
`.env` inside allowed folders. Share a dedicated, trusted tree.

`plan`, `apply` and `doctor` check resolved paths. Don't mount a home, its parents,
hidden top-level home entries, system directories, state, configured secrets or the
temporary directory roots. Service account homes count too: Campo refuses `/var/www`
when an account uses it as its home. You can share visible folders under your own home,
even under `/root`. Declare each nested mount instead of its parent. Campo refuses
sockets, named pipes, device nodes, unreadable trees and more than 100,000 entries per
source. This bounds scan time on large workspaces. The scan doesn't follow symlinks
inside the folder or cross filesystems. It doesn't watch for later changes.

If you declare mounts, use a local Docker Engine 25.0+ on Linux 5.12+ and Compose with
`bind.recursive: readonly`. Don't assume the base Compose version supports it. After
local checks pass, `apply` (even `--render-only`) and `doctor` query Docker for its data
root and versions and check that `docker compose config` retains the recursive setting.
Campo rejects unsupported setups rather than allowing writable nested mounts.

A missing folder can prevent startup at boot. Restart after mounting a late disk. Have
collectors replace files inside the folder, not swap the folder: a running container can
keep the old directory. Recreate the container if you delete and recreate the folder or
change where its symlink points. For example, with the rendered state path in
`STATE_DIR` and profile ID `reader`, run `apply --render-only` first, then run
`docker compose -f "$STATE_DIR/hermes/compose.yaml" up -d --force-recreate hermes-reader`.

Remove the entry and run a live `campo host apply` to revoke access. `--render-only`
doesn't revoke it. Before deleting the profile or switching to `runtime: host`, run
`docker compose -f "$STATE_DIR/hermes/compose.yaml" rm -sf hermes-reader` using the old
file. Apply doesn't use `--remove-orphans`.

To qualify a host, use a disposable Linux machine with a local Docker daemon, mount
privileges, the Campo Python environment and `busybox:1.36` already available locally.
From the repository root, run the probe as root with the Campo virtual environment:

```sh
sudo <venv>/bin/python -m qualification.probes.readonly_mounts
```

The probe uses a temporary deployment and starts the test service, not a live Campo
stack.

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
  Dynamic hiring (`hiring:`) is off by default because Paperclip rejects the
  `hire-policy.json` that Campo generates. Setting `hiring.enabled: true` provisions two
  pre-warmed hiring slots, but hiring through them doesn't work yet. If an earlier apply
  started slots and hiring is now off, `apply` leaves their containers running. Stop
  them with `docker compose -f <state_dir>/hire/compose.yaml down`. Expose Paperclip
  alone to your reverse proxy or tunnel.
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

## Optional private Paperclip HTTPS routes

Connected hosts can publish Paperclip's landing page and API, and no other service,
through an existing private `campo-browser` Caddy instance. This is opt-in; an `access`
block in `connections.yml` by itself doesn't change a host deployment. Set
`paperclip.browser_access: true` in the host YAML and provide the access block in
`~/.config/campo/connections.yml` (or `$XDG_CONFIG_HOME/campo/connections.yml`):

```yaml
access:
  domain: example.com
  port: 443
  caddy_directory: /private/campo-browser
```

The host publishes `open-<name>.<domain>` and `paperclip-<name>.<domain>` in
`campo-host.<name>.caddy`; the addresses leave out port 443. Both sites import
`campo_browser`. The operator's `(campo_browser)` allow list is the sole network gate:
Campo doesn't check that list. Anyone the list admits can reach Paperclip's sign-in and
sign-up pages and can re-login, so keep the Caddy instance private and review that list
before enabling this option. Zulip, Forgejo, and scorecard routes aren't published by
this option.

Before the first publish, apply once with `browser_access: false`, open
`http://127.0.0.1:<port>` on the host, and claim Paperclip's first admin. Apply refuses
to publish while local `/api/health` doesn't report `bootstrapStatus: ready`. If
Paperclip isn't running, use that loopback recovery sequence rather than exposing an
unclaimed instance.

Campo stores the route record as `browser_access.json` under the host's `state_dir`.
Turn the option off and apply to withdraw the recorded route, even if you already
removed the `connections.yml` access block. Do this before stopping Paperclip or
renaming/moving the host; then rename or move it and apply again. A missing access block
while the option is on is an error, not permission to delete a route. If Caddy's admin
socket is unavailable, apply warns that the route may remain until Caddy restarts.
`campo host doctor` reports a registered route whose Paperclip upstream is down.

Campo refuses hostname collisions with sandbox routes and hand-written `sites/*.caddy`
snippets and names the conflicting file. To migrate a hand-written Paperclip snippet,
remove or move that snippet yourself, then apply; don't let two owners use the same
hostname. Changing the derived public address recreates Paperclip and may end sessions.
`plan` prints this warning but doesn't contact Caddy or write the route record;
`apply --render-only` also leaves Caddy and the record untouched.

## Connecting an external Git host

Connected hosts don't install Forgejo. Set `git_provider` to `kind: github` (or
`forgejo` for an existing server) and supply a scoped token via `GITHUB_TOKEN` or a
`0600` `token_file`. Under `hermes.runtime: container` with `kind: github` and a
`token_file`, set `git_access: true` on each profile that should access GitHub;
`./campo host apply` then mounts the token without write access at
`/run/secrets/github.token` alongside a host-scoped `campo-git-credential` helper
(invoked through `GIT_CONFIG_COUNT` and the container's interpreter so `state_dir` can
use a `noexec` mount) and a `gh` wrapper so raw tokens stay out of container environment
variables. Profiles default to `git_access: false` (fail closed). On a `noexec`
`state_dir`, Git HTTPS works for both GitHub and Forgejo; `campo host doctor` warns that
the GitHub `gh` wrapper still needs an executable mount.

### Trust a private certificate authority

If your Git server uses a private certificate authority (CA), add its public
certificates to the host configuration:

```yaml
git_provider:
  kind: forgejo
  url: https://git.example.test
  repository: team/service
  ca_file: ./git-roots.pem
```

Keep your existing token settings. Use a PEM file with public certificates and no
private keys. Set its permissions to `0600` or `0644`. Relative paths start at the
configuration file. Run `./campo host doctor` to check the server certificate.

Run `./campo host apply` after you add, replace or remove `ca_file`. Campo combines the
host's system roots and your certificates in a readable `git-ca.pem` file in the state
directory. It leaves the source file and the system trust store unchanged. Delivery and
scorecards use the bundle for Git server requests, even without `git_access`. Other
requests from these services keep their usual trust settings.

Profiles need `git_access: true` to get the bundle. Native profiles use `GIT_SSL_CAINFO`
for Git. Containers mount the bundle without write access and set `GIT_SSL_CAINFO`,
`SSL_CERT_FILE` and `REQUESTS_CA_BUNDLE`. These tools use the host roots instead of the
image's list. **The private CA can impersonate any site those tools contact, including
model providers.** Choose a CA you trust for all those sites. Compose recreates affected
containers when the bundle changes. Hiring slots don't receive the bundle.

If `git_provider.url` uses an mDNS `.local` hostname, the host may resolve it while
default Docker bridge containers can't. Use a DNS name or an IP SAN for container
profiles.

### Read across a Forgejo organization

For browsing, add a dedicated bot to a team with read access and no write access to the
organization's repositories. Give its token `read:repository` and, to list the
organization, `read:organization`. Also grant `read:user`: `./campo host doctor` needs
it to list repositories visible to the bot via `/user/repos` and check for push access.
Store the token outside profile directories in a `0600` file owned by the UID that runs
Hermes in the container. Set `git_access: true` on each trusted profile under
`hermes.profiles`, with `hermes.runtime: container`:

```yaml
git_provider:
  kind: forgejo
  url: https://git.example.org
  agent_token_file: /secure/forgejo-agent.token
delivery:
  enabled: false
scorecard:
  enabled: false
```

You can browse without setting `repository`. Campo never discovers delivery targets from
team membership. To sync pull requests, configure `repository` or `delivery.targets`
explicitly; the scorecard needs `repository`. Give those services their own `token_file`
or `token_env`. Neither is a fallback for `agent_token_file`, which must be a separate
file. Without the agent file or HTTPS, plan and apply warn you. Campo mounts no Forgejo
credential, and doctor fails for opted-in containers.

From an opted-in container, list all pages (including when the server caps page size),
then clone by HTTPS. This example uses Python 3 and Git, not `gh`:

```bash
python3 - <<'PYTHON'
import json
from itertools import count
from pathlib import Path
from urllib.request import HTTPRedirectHandler, Request, build_opener

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None

client = build_opener(NoRedirect())
token = Path("/run/secrets/forgejo.token").read_text().strip()
for page in count(1):
    url = f"https://git.example.org/api/v1/orgs/acme/repos?limit=50&page={page}"
    with client.open(Request(url, headers={"Authorization": "token " + token})) as response:
        repos = json.load(response)
    if not repos:
        break
    for repo in repos:
        print(repo["full_name"])
PYTHON
git clone https://git.example.org/acme/widgets.git
```

Git's `askpass` helper matches the HTTPS host and port (default 443). This prevents
accidental use elsewhere, not deliberate use: profiles can read the raw token at
`/run/secrets/forgejo.token`. The mount blocks writes to the file, not to repositories.
All opted-in profiles share one account and can access every repository the bot's
credentials allow. This can't separate authors from reviewers or grant different
profiles different rights. Doctor warns about push rights reported for the account, not
the token's scope. After replacing the token, restart the affected containers (recreate
them after an atomic replacement); Compose contains no token digest. Hiring slots
receive neither the Forgejo token nor custom Git CA trust.

### Host reporting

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

## Optional platform feedback bridge

Set top-level `feedback:` to let selected Hermes profiles file generalized platform
friction reports through a service on the host. The safe default is review mode:

```yaml
feedback:
  repository: your-org/your-repo
  token_file: /secure/campo-feedback.github-token
  mode: review
  profiles: [lead] # or roles: [lead, architect], or ["*"]
  daily_limit: 4
```

The PAT file must be a regular `0600` file on the host and is never mounted into Hermes.
Install `gitleaks` on the host feedback service's `PATH`; `campo host apply` records the
resolved executable in the private runtime manifest so the service doesn't depend on a
different systemd user `PATH`, and `campo host doctor` checks that exact path. If the
scanner is missing or fails, the report isn't sent and the response asks the operator to
fix the scanner rather than asking the agent to rewrite text and retry. Disabling
feedback or removing its block makes the next apply run `systemctl --user disable --now`
for the old unit and removes the unit and runtime manifest, while preserving
`state.json` and queued reviews for a later re-enable. Using `--render-only` never
removes those old assets, so a later live apply can still disable the running bridge.
The service derives a tenant denylist from host configuration, scans the exact draft,
deduplicates local and open-issue fingerprints, and enforces the daily limit before any
GitHub write. Both confirmed and uncertain writes consume the daily limit because an
uncertain write may already have created an issue. The review queue holds at most 100
pending drafts; distinct drafts beyond that limit return `review_queue_full`. An
operator can discard a queued draft, and publishing one that matches an open GitHub
issue also closes it. Both actions remove the review file and free a queue slot without
recording a GitHub write. `mode: publish` skips the review queue; keep `mode: review`
unless an operator explicitly chooses automatic publication. Container profiles use the
private Docker gateway configured by `hermes.listen_host`. The per-profile
`CAMPO_FEEDBACK_CAPABILITY` in `gateway.env` authorizes this loopback tool; it isn't a
GitHub credential. The private runtime manifest contains its hash.

### Let containers reach the bridge through a host firewall

Under `runtime: container`, Hermes calls the bridge at
`host.docker.internal:<feedback.port>` (port 8765 by default). A Linux firewall that
drops incoming traffic by default, such as UFW or an `nftables` drop policy, also drops
these requests from the `campo-host-<name>` network, and the agents' calls time out.

To catch this, `campo host doctor` requests the bridge's `/health` from inside a running
Hermes container that may use feedback. This check,
`bridge reachable from Hermes container`, is separate from the `gitleaks` check and
fails with one of these causes:

- **`could not check`:** Docker is unavailable, no such container is running, or `curl`
  didn't run in it. This counts as a failure because doctor tested nothing.
- **`bridge service is not listening on the host`:** check
  `systemctl --user status campo-feedback-<name>.service`.
- **`cannot reach host.docker.internal`:** the bridge listens on the host, but the
  container can't connect. Doctor prints the listen address, port, network interface and
  subnet, with an example rule.

If the container gets an answer that isn't the bridge's, or can't resolve
`host.docker.internal`, doctor says so instead.

Campo never changes firewall rules, because that needs root and is your decision. For
UFW, with `172.17.0.1` as the listen address, allow the traffic with:

```bash
sudo ufw allow in on br-+ to 172.17.0.1 port 8765 proto tcp
```

For `nftables`, add the same rule to your own input chain, before any rule that drops
the traffic. Here the table is `inet filter` and the chain is `input`:

```bash
sudo nft insert rule inet filter input iifname "br-*" ip daddr 172.17.0.1 tcp dport 8765 accept
```

Save the `nftables` rule in your ruleset file too, or it's gone after a reboot.

Docker names the interface `br-` plus part of the network ID, so recreating the network
changes the name and can change the subnet. The `br-` wildcard keeps working. It also
lets containers on your other Docker networks connect to this one port, but filing a
report still needs a profile's `CAMPO_FEEDBACK_CAPABILITY`. A rule for the exact
interface or subnet is narrower, but check it again after you recreate the network.

`host.docker.internal` points to the default Docker gateway (`172.17.0.1` unless you
changed it), not to the gateway of `campo-host-<name>`. The bridge must listen on that
address: set `hermes.listen_host` to it and leave `feedback.listen_host` out, or set
both to the same value. With any other listen address the check fails even when the
firewall allows the traffic.

### Review queued drafts

Inspect and publish queued drafts with the host Python module:

```bash
python -m control_plane.host.feedback review --runtime <state_dir>/feedback/runtime.json
python -m control_plane.host.feedback review --runtime <state_dir>/feedback/runtime.json --show <review-id>
python -m control_plane.host.feedback publish --runtime <state_dir>/feedback/runtime.json --review-id <review-id> --confirm CONFIRM
python -m control_plane.host.feedback discard --runtime <state_dir>/feedback/runtime.json --review-id <review-id>
```

## Built-in Campo rules, skills, and review sync

By default (`hermes.include_campo_rules: true`), `./campo host apply` brings the Campo
operating discipline onto the VM alongside Paperclip and Hermes:

- **Profile rules (`SOUL.md`):** Combines each profile's custom instructions with the
  Campo reuse-first rule, plain-English writing rule, and role brief (including the
  four-lens checklist for `role: reviewer`).
- **Native Hermes skills (`skills.external_dirs`):** Writes `campo-paperclip` (native
  Paperclip REST API reporting with `X-Paperclip-Run-Id`) and `campo-quality` (reuse and
  pull-request checklist) into `<state_dir>/skills` and mounts them as `:ro` in
  `runtime: container`. It also writes `campo-fact-check`, described next.
- **Fact check for rewritten documents:** When an agent rewrites a proposal, report or
  summary, the `campo-fact-check` skill compares two saved Paperclip revisions of the
  document. It lists missing, added and changed numbers, dates, limits and conditions.
  For example, it reports when `below 1%` becomes `1% or less`. The agent then reads
  both versions for what the script misses and posts a short note on the task. The
  script misses changed names and meaning, two amounts that swap places, and some number
  formats, such as `half` or `a dozen`. A clean result doesn't prove the facts match.
  `./campo host apply` installs `campo-fact-check` automatically on connected hosts
  (there is no opt-in switch). Agent use stays voluntary and advisory, and it never
  blocks a sign-off. Sandbox workers don't get this skill yet.
- **Pull-request review sync timer (`delivery:`):** Campo turns on
  `campo-delivery-<name>.timer` (every two minutes) automatically when
  `git_provider.repository`, `paperclip.company_id`, and `paperclip.project_id` are
  present (set `delivery.enabled: false` to opt out). Without `delivery.routing_file`,
  `./campo host apply` generates `<state_dir>/delivery/routing.json` from the configured
  Hermes profiles so `--reviewer-pool` works without extra setup, and passes
  `--git-token-file` automatically when `git_provider.token_file` exists. On Linux,
  enable user linger (`sudo loginctl enable-linger <user>`) so the timer keeps running
  after SSH disconnects; `./campo host doctor` checks this automatically.
- **Quality and cost scorecard timer (`scorecard:`):** Campo turns on
  `campo-scorecard-<name>.timer` (every 15 minutes) automatically when your config sets
  `git_provider.repository` and `paperclip.company_id` (set `scorecard.enabled: false`
  to opt out). The timer uses the delivery environment file unless you set
  `scorecard.env_file`. It needs `PAPERCLIP_API_KEY` and the Git credential. The landing
  page in `<state_dir>/web` links to `scorecard/` and `scorecard.json`. Static servers
  with directory indexes resolve `/scorecard` to `/scorecard/`. Each run also updates
  `scorecard.txt` and keeps `scorecard.html` for old links. Campo opens no port. Keep
  the entire web directory behind the same access control as the landing page. Never
  serve the parent state directory. When collection produces a snapshot, Campo saves it
  in `<state_dir>/score-snapshot.json` for manual inspection. The router reads a
  separate file in `<state_dir>/delivery`. If collection skips the snapshot, Campo still
  updates the public pages and keeps the last private snapshot. On upgrade,
  `campo host apply` removes the old snapshot, its lock and any temporary snapshot files
  from the web directory.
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
  # internal_url: https://zulip.internal.local  # skip external SSO proxy
  # proxy_upstream: http://zulip:80  # terminate public zulip.url hostname on internal TLS proxy port 443
  chatmode: oncall
  dm_policy: allowlist
```

For the Zulip server check, `campo host doctor` tries `zulip.internal_url` first, then
`zulip.discussions.zulip_api_url` if set, even when you turn off discussions. It uses
the first configured address, sends the public `Host` if the host or port differs, and
requires HTTP 200 with JSON `result: "success"`. A redirect or failure stops the check
without a retry at the public address. With neither address set, doctor uses `zulip.url`
and accepts recognized SSO challenges for Paperclip ingress.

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

### Moderated group discussions

Enable `zulip.discussions:` when you want multi-agent strategy, product, architecture,
or design topics to run as structured debates instead of ad-hoc `@mention` chains:

```yaml
zulip:
  enabled: true
  ingress: paperclip
  url: https://zulip.example.internal
  discussions:
    enabled: true
    moderator_model: claude-sonnet-low
    streams: [strategy, architecture]
    allowed_users: [you@example.com]
    # paperclip_env_file: ~/.config/campo/delivery.env  # defaults to delivery.env_file
    default_mode: handoff
    default_min_rounds: 2
    default_max_turns: 12
    hard_max_turns: 20
    round_one_timeout_seconds: 180
```

`./campo host apply` writes a secret-free `runtime.json` (`0600`) and enables a
`campo-discussions-<host>.service` user systemd unit that watches the configured
streams. Set `zulip.discussions.streams` explicitly under `ingress: paperclip` (where
Campo rejects `zulip.streams`). Set `zulip.discussions.allowed_users` to the operator
email addresses permitted to start discussions and send `pause`, `stop`, or `wrap up`;
when omitted (and `zulip.allowed_users` is empty), human controls fail closed. Paperclip
issue cross-posting uses `paperclip_env_file` (falling back to `delivery.env_file` when
omitted) and prints a warning in Zulip if a topic requests `issue=` without credentials.
After upgrading, restart the watcher with
`systemctl --user restart campo-discussions-<host>.service`. Replace `<host>` with your
host name. `./campo host apply` enables the watcher but doesn't restart a running one.
The service still runs `python -m control_plane.host.discussions_cli`.

Start a group discussion by posting
`[roundtable mode=explore min_rounds=2 max_turns=12 participants=Name1,Name2 issue=KEY]`
in a Zulip topic or by running `./campo discuss start`. Routine topics stay in fast
`handoff` mode.

When possible, choose a challenger from a different model family than the proposer. They
may spot assumptions the proposer missed. If all participants use the same model family,
proceed with the discussion.

Each discussion runs a parallel blind opening round first, then sequential turns
controlled by a swappable moderator service (a `models:` key already assigned to a
Hermes profile, or `moderator_profile`, or an external OpenAI-compatible address via
`moderator_url`, which accepts either a base address such as `http://127.0.0.1:8645` or
a `/v1` address such as `http://127.0.0.1:8000/v1`).

For a Hermes moderator, `./campo host apply` adds the `campo-moderator` plugin to that
profile. The plugin serves a route that sends the moderator prompt and the discussion
snapshot to the profile's model, without its persona or tools. The model credential
stays in the profile. Restart that profile's gateway after the first apply. Until the
route exists, the moderator uses the full Hermes route, which uses more tokens, and logs
a warning.

Routine turn picks stay private to the next speaker; visible `[Moderator]` notes appear
when opening, challenging premature agreement, pivoting, requesting research, or
closing. Linked human operators can reply `pause`, `stop`, or `wrap up` at any time. If
debate about invented scores or approval steps crowds out the question, the moderator
asks for evidence about buyers, competing products or a useful demo.

To compare product ideas, post `[roundtable mode=ideate participants=Name1,Name2]` and
add your question, or pass `--mode ideate` to `./campo discuss start`. The summary keeps
three or four distinct options open. For each, it names the product and buyer, compares
rivals, explains where the team's skills help, estimates the business potential, and
lists open questions and a demo to show. Other modes summarize the agreed direction,
dissent, untested assumptions and cheapest next test. Pass `issue=` in the topic to post
the summary to Paperclip.

Campo writes logged moderator decisions to `turns.jsonl` under
`<state_dir>/discussions/<id>/` so you can compare alternative models offline with
`./campo discuss replay`.

### Acting on Paperclip from Zulip

To let Hermes identities inspect or update Paperclip issues directly during Zulip
conversations, configure shared workspace identifiers under `paperclip:` and add a
`paperclip:` block to each participating profile. Declaring `paperclip:` turns on
role-scoped Paperclip MCP access automatically; set `mcp_enabled: false` to opt out:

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
- Guard boundaries and run tracking: pass the run ID from the current turn's wake prompt
  (shown as "Run ID") as `runId` on every mutating `paperclip` MCP call and
  `X-Paperclip-Run-Id` on REST writes, including on Paperclip Zulip turns. Never reuse a
  run ID from an earlier turn; the `$PAPERCLIP_RUN_ID` shell variable may be unset in a
  long-lived gateway, so fill the header from the wake prompt instead. Act directly on
  explicit task requests within your role without extra prompts. Keep bot-to-bot
  follow-ups short, and ask an operator before changing budgets, access, or security
  rules.

Operators still do three manual steps once per deployment:

1. Create a persistent agent API key in Paperclip for each profile and save
   `PAPERCLIP_API_KEY=...` in that profile's `0600` `env_file`.
2. For `hermes.runtime: host`, install Node and `@paperclipai/mcp-server@2026.1221.0`
   with npm on the host. Keep `node` and `paperclip-mcp-server` on the gateway `PATH` on
   the host. On the host, doctor checks the configured server command
   (`paperclip-mcp-server` by default) and reports it when missing. Run
   `command -v node` on the gateway `PATH` as a separate check: doctor doesn't check
   Node. For `hermes.runtime: container` with a custom `hermes.image`, install Node and
   the pinned `@paperclipai/mcp-server` inside the image and place both commands on
   `PATH` inside the image. Check presence inside the image with a command such as
   `docker run --rm --entrypoint sh <image> -c 'command -v node && command -v paperclip-mcp-server'`.
   A host install doesn't reach the container: Campo mounts the profile directory, and
   `doctor` checks command lookup for `runtime: host` but not for containers. The
   default `hermes-managed` image bundles both commands, so container deployments on
   that image need no npm install and no Compose override. Apply the host configuration
   again and restart the gateway. Campo places `paperclip.mjs` in each enabled profile.
   The npm command reads one run ID at startup, so the script uses the package's server
   factory to give each write its own client with the current `runId`. It keeps the
   profile key private and rejects conflicts with a fixed process run. Custom commands
   or arguments must provide their own per-call support. For REST calls, use `/api`
   once, even if `PAPERCLIP_API_URL` ends in `/api`.
3. Under `zulip.ingress: paperclip`, link each human operator's Zulip user in Paperclip
   and send one test thread in Zulip so each bot endpoint moves from `verifying` to
   `active`. If you ran `./campo host apply` without owner credentials, add each Zulip
   bot in the Paperclip UI.

## Optional incident routing

For routing signed incident events into Paperclip pipelines with one leased responder
per episode, see [Route incident events](incident-routing.md) and the offline replay
example in [`examples/host/incident-routing/`](../examples/host/incident-routing/).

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
