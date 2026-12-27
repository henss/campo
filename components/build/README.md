# Build the Paperclip and Hermes runtime images

Use this recipe on an x86-64 Linux host with Git, Docker Engine with the build plugin.
It uses public pinned upstream images and source, plus the patches in each component's image folder.
It needs network access to fetch those inputs and space for the images and temporary build
archives. Set `TMPDIR` to a private disk-backed directory if the system temporary
partition is small.

## Choose a variant

- `baseline` builds the runtime changes used by the current deployment. Paperclip checks
  a named Hermes profile with its saved key. Hermes includes the merged Zulip adapter,
  the telemetry plugin source, and the disk space fix. The standing Hermes image uses
  the `hermes` account at UID and GID 1000. This preserves ownership when existing
  profiles use the image. The Campo sandbox builds its lead from this variant.
- `managed` also builds Paperclip's managed-profile lifecycle and Hermes's s6 settlement
  support. Use this pair with the
  [managed-profile example](../agent-runtime/hermes/hire/README.md). Each
  simultaneously active profile needs a separate store and Dashboard.
- `reporting-line` is a Paperclip build on top of `managed`. It adds the reporting-line
  hiring setting and its database migration. It also sends the task repository and
  branch to Hermes Gateway. The hiring restriction defaults to disabled. While it is on,
  only people can install catalog teams, import packages with agents or create built-in
  agents, because these choose their own managers. Pair the image with the Hermes
  `managed` image when using managed profiles.

[pins.env](pins.env) records public base images, upstream source revisions, contribution
tips, and the observed image digests. The patches are backports: the contribution
branches target newer upstream source than the pinned release. The baseline produces the
same readiness changes as the live images. The unblock notification backport comes from
[Paperclip commit 738c1011](https://github.com/henss/paperclip/commit/738c1011ffd9da9dddd68e788f5fe05b3028a90a).
The build applies the checked-in patches to the pinned base.

Each image folder has a `series` file. List each patch once, in the order it must
apply. After each file name, list the image variants that use it, separated by
single spaces. Blank lines and lines that start with `#` are allowed. The sandbox
includes both lists and every listed patch in its prepared image cache key.
Bundles made before this change cannot be reused for a revision that has the
new lists.

The sandbox reads the reporting-line digest from `pins.env`. That file also records
which runtime images are published and the expected build input digest for each
variant. Hermes images are not published yet. The Paperclip pin comes from Docker
29.10.0, Buildx 0.39.1, and BuildKit 0.35.0. The managed and reporting-line builds load the Forgejo access plugin
when you enable it in the [managed profile recipe](../git-host/forgejo/agent-access/README.md).

## Build and select the images

```sh
components/build/build.sh paperclip reporting-line registry.example.test/agent/paperclip:reporting-line
components/build/build.sh hermes baseline agent/hermes:baseline
components/build/build.sh hermes managed agent/hermes:managed
```

Hermes builds use Python 3 to record the build inputs and image variant as Docker
labels. The sandbox checks the expected input digest against the current files.
It reuses Hermes images only when both labels match. It reuses Paperclip only when the local image ID matches the pin.
Images that do not match need a fresh build. After changing a recipe or a build pin,
use the following command and update the matching `_INPUTS` entry in `pins.env`.
Repeat for each affected image. An input digest describes the recipe; it does not
publish an image or replace a registry manifest digest.

```sh
python3 -c 'from pathlib import Path; from control_plane.sandbox.cache import image_input_digest; print(image_input_digest("hermes-standing", Path.cwd()))'
```

On the Paperclip host, use the loaded image ID in
`stack_components.paperclip.runtime_image`. If you build on a separate host, push it to
your own registry, then use that registry's immutable digest for
`stack_components.paperclip.image`. On the Hermes host, set
`stack_components.hermes.runtime_image` to the local image ID from
`docker image inspect --format '{{.Id}}' agent/hermes:baseline`. The stack uses those
same inputs for a fresh deployment or an adoption. For adoption, keep your existing
state and secret mounts.

For a fresh install that uses the reference deployment's images, select these inputs
explicitly in the site inventory.

| Component                         | Image selection                                                                    |
| --------------------------------- | ---------------------------------------------------------------------------------- |
| Paperclip server                  | Build `reporting-line` and use the registry digest in `image`.                     |
| Paperclip database                | Use the PostgreSQL digest in the component catalog.                                |
| Standing Hermes profiles          | Build `baseline` and use its local image ID in `runtime_image`.                    |
| Paperclip-managed Hermes profiles | Build `managed` and use its local image ID in the managed-profile Compose example. |
| Zulip and its dependencies        | Use the five upstream image pins in the component catalog.                         |

The starter inventory also supports the stock component paths. For parity with a
reference deployment, select the built images before applying the inventory. Services
you operate outside the stack keep their own image selection and credentials.

The image build uses a fixed creation time and normalizes new layer timestamps. Use the
recorded builder versions when comparing manifest digests. A digest identifies the
result on that platform. Rebuilds with different tools can package the same files
differently. The Vite build disables Node's compile cache so transient cache files stay
out of the reporting-line image.

## Test the Paperclip patches

Building the image doesn't run any tests. After you change a Paperclip patch, the
`series` file or the Paperclip revision, run the tests that the patches carry:

```sh
mise exec -- components/orchestration/paperclip/image/test-patches.sh
```

The command downloads Paperclip at `PAPERCLIP_BASE_REVISION` into a temporary folder and
applies the `reporting-line` patches in order. It then installs Paperclip's locked
packages with the pinned Node and pnpm versions, and runs every test file that a patch
adds or changes. It finds those files by reading the patches, so a new test file needs no
extra step. The temporary folder goes away at the end, also after a failure.

Some tests start their own PostgreSQL. It refuses to run as root, so use a normal user
account. If PostgreSQL can't start, or a test file skips tests, the command fails.

The command runs one test process per processor, and each can need 5 GB of memory. Set
`TEST_JOBS` to a lower number on a small or busy machine. A failed process runs once
more, because some Paperclip tests depend on short time limits. The output names every
repeat. An error in a patch fails both times.

One chat test file runs in four parts. At the end, the command checks that the passed
tests of all parts add up to every test in that file.

The `paperclip-patches` workflow runs the same command on pull requests that change these
files.

## Usage reporting

Every variant reports the usage of each Paperclip task run that Hermes serves. Hermes
reports the model that answered the run and its cache reads and writes, counted for that
run only. Paperclip books cache reads apart from new input, names the cache writes
inside new input, and records the model that answered. Hermes also reports the settled
estimated cost and billing labels the pricing engine produced for the run (a per-run
delta, like the token counters, which may be provider-reported or catalog-priced when no
provider price exists), so a priced run is recorded with its settled cost instead of
`null`/`unknown`. Without these patches, Paperclip records every Hermes run with an
unknown model, drops the settled cost, and counts cache reads as new input.

Each usage patch carries one open upstream pull request, named with the commit it was
taken from in the patch's first lines. `paperclip-hermes-cache-writes.patch` is the
exception: it adds the cache-write count that the review of the Paperclip cache-read
pull request asks for. `hermes-cache-tokens.patch` sits on top of
`hermes-served-runtime.patch` because the two pull requests change neighbouring lines.
`hermes-run-cost.patch` is the second exception: it carries the settled estimated cost
(provider-reported or catalog-priced) beside the token counters as a per-run delta, the
settled-cost half of the same cache-token pull request.

## Contribution sources

- [Paperclip named-profile readiness](https://github.com/henss/paperclip/commit/db403b098ff50ceb05a93c5ec7fc518f9c84876e)
- [Paperclip managed profile lifecycle](https://github.com/henss/paperclip/commit/1c3dedbf8b7b0427e50d4912a84d7bd1bd33c357)
- [Paperclip reporting-line hiring](https://github.com/henss/paperclip/commit/4c5e49380d7448f59d056c5efb79bc707362ebc8)
- [Paperclip workspace handoff](https://github.com/paperclipai/paperclip/pull/23217)
- [Paperclip blocked reports](https://github.com/paperclipai/paperclip/pull/23317)
- [Paperclip self-blocked dependency wake suppression](https://github.com/paperclipai/paperclip/commit/89c6e38ad1)
  (backported from `v2026.1207.0` so an assignee agent moving its own issue to `blocked`
  while linked dependencies are already `done` does not trigger an
  `issue_blockers_resolved` wake loop at route time or during recovery sweeps)
- Paperclip usage reporting: cache reads in
  [paperclipai/paperclip#14451](https://github.com/paperclipai/paperclip/pull/14451) and
  the served model in
  [paperclipai/paperclip#16555](https://github.com/paperclipai/paperclip/pull/16555)
- Hermes usage reporting: the served model in
  [NousResearch/hermes-agent#143762](https://github.com/NousResearch/hermes-agent/pull/143762)
  and cache reads and writes in
  [NousResearch/hermes-agent#166097](https://github.com/NousResearch/hermes-agent/pull/166097)
- [Hermes s6 retirement](https://github.com/henss/hermes-agent/commit/a26a9f11e9e3d0ea087f5928abfe84696eeeb94d)

The Hermes managed patch also lets a separate Dashboard process reach the worker's s6
control FIFO. The Dashboard key stays in its own container.
