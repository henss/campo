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

2. Edit `~/campo-host.yml` to set your `name`, `hermes.profiles`, and `git_provider`
   repository. Keep tokens in environment variables or `0600` files outside the YAML.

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
  `ghcr.io/henss/campo/hermes-managed` image and mounts each profile at `/opt/data`.
  Pick this for container filesystem bounds and uniform image upgrades.

## Reaching native host Hermes from Docker Paperclip

Paperclip runs in Docker Compose with `extra_hosts: [host.docker.internal:host-gateway]`
and binds its UI to `127.0.0.1:<port>`.

By default, `hermes.listen_host` stays on `127.0.0.1`, so Campo opens no extra network
interface. On Linux, containers on a Docker bridge reach the host via the bridge gateway
IP, not host loopback. To let Docker Paperclip call native host Hermes:

- Set `hermes.listen_host` to your Linux Docker bridge gateway IP (such as `172.17.0.1`)
  to let bridge containers reach the port.
- Avoid `hermes.listen_host: 0.0.0.0` on a VM with a public or shared network interface.

## Connecting an external Git host

Connected hosts don't install Forgejo. Set `git_provider` to `kind: github` (or
`forgejo` for an existing server) and supply a scoped token via `GITHUB_TOKEN` or a
`0600` `token_file`.

Live scorecards and pull-request review sync use the same Git host adapter:

```bash
./campo advisory-scorecard-live \
  --paperclip-url http://127.0.0.1:3100 \
  --git-provider github \
  --company-id <company-uuid> \
  --repo your-org/your-repo
```

## Upgrades and secret preservation

To upgrade Paperclip or apply YAML edits:

1. Pull the latest Campo release.
2. Re-run `./campo host apply ~/campo-host.yml`.

Re-applying updates Compose files, `config.yaml`, `SOUL.md`, and systemd units. It keeps
existing `0600` secret files (`paperclip/.env` and each profile's `gateway.env`) and
Docker volumes intact.

## Keeping private overlays outside core Campo

Open-source Campo ships host deployment, runtime modes, and standard Git host adapters
(`forgejo` and `github`). Keep cloud templates (Terraform, Bicep, or Ansible), company
login wiring, and private Git host adapters in a separate private repo. Custom adapters
plug in via `control_plane.git_provider.register_provider()` without forking Campo.
