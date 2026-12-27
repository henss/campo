"""Check that the telemetry repository in the Hermes images has repeatable bytes."""

import hashlib
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
BUILD = Path("components/build")
IMAGE = Path("components/agent-runtime/hermes/image")
TAG = "telemetry-test"
# Keep the developer's own Git settings out of the packs under test.
GIT_ENV = {
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.test",
    "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.test",
    "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z",
}
PACKINGS = {
    "deltas": ("-c", "pack.compression=9", "repack", "-adfq", "--window=50"),
    "no-deltas": ("-c", "pack.compression=1", "repack", "-adFq", "--window=0"),
}


def git(repo: Path, *args: str) -> str:
    return subprocess.run(  # noqa: S603 -- fixed Git commands on temporary repositories
        ["git", "-C", str(repo), *args],  # noqa: S607 -- the build also uses Git on PATH
        env=os.environ | GIT_ENV,
        text=True,
        capture_output=True,
        check=True,
    ).stdout.strip()


def pack_hash(repo: Path) -> str:
    (pack,) = (repo / "objects/pack").glob("*.pack")
    return hashlib.sha256(pack.read_bytes()).hexdigest()


def contents(repo: Path) -> dict[str, tuple[int, str]]:
    return {
        path.relative_to(repo).as_posix(): (
            path.stat().st_mode,
            hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else "",
        )
        for path in repo.rglob("*")
    }


@pytest.fixture
def upstream(tmp_path: Path) -> Path:
    """Create one commit that serves as the source, the adapter and the telemetry."""
    repo = tmp_path / "upstream"
    (repo / "zulip").mkdir(parents=True)
    git(repo, "init", "-q")
    (repo / "LICENSE").write_text("test license\n")
    lines = [hashlib.sha256(str(i).encode()).hexdigest() for i in range(400)]
    for number in range(12):
        # Similar files make Git store deltas when the source repository allows them.
        lines[number] = f"changed {number}"
        (repo / f"zulip/file{number}.txt").write_text("\n".join(lines))
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "Test commit")
    return repo


def build(tmp_path: Path, upstream: Path, packing: str) -> tuple[Path, str]:
    """Run the real build script with a Docker stub that keeps the build context."""
    revision = git(upstream, "rev-parse", "HEAD")
    source = tmp_path / f"{packing}.git"
    git(tmp_path, "clone", "-q", "--bare", "--no-local", str(upstream), str(source))
    git(source, *PACKINGS[packing])

    fetched = tmp_path / f"{packing}-fetched.git"
    git(tmp_path, "init", "-q", "--bare", str(fetched))
    git(fetched, "-c", "fetch.unpackLimit=1", "fetch", "-q", source.as_uri(), revision)

    root = tmp_path / f"{packing}-root"
    shutil.copytree(ROOT / BUILD, root / BUILD)
    (root / IMAGE).mkdir(parents=True)
    (root / IMAGE / "series").write_text("")
    cache = root / "control_plane/sandbox/cache.py"
    cache.parent.mkdir(parents=True)
    cache.write_text("def image_input_digest(name, root):\n    return 'test'\n")
    with (root / BUILD / "pins.env").open("a") as pins:
        for name in ("HERMES", "HERMES_ADAPTER", "HERMES_OTEL"):
            pins.write(f"{name}_SOURCE='{source.as_uri()}'\n")
            key = "HERMES_BASE" if name == "HERMES" else name
            pins.write(f"{key}_REVISION={revision}\n")
        pins.write(f"HERMES_OTEL_TAG={TAG}\n")

    kept = tmp_path / f"{packing}-context"
    docker = root / "bin/docker"
    docker.parent.mkdir()
    docker.write_text(
        """#!/bin/sh
set -eu
[ "$1" = buildx ] || exit 0
while [ "$#" -gt 1 ]; do
    [ "$1" != --metadata-file ] || echo '{}' > "$2"
    shift
done
cp -Rp "$1" "$KEEP_CONTEXT"
"""
    )
    docker.chmod(0o755)
    environment = {
        **os.environ,
        **GIT_ENV,
        # The small test commit must arrive as a pack, like the real one does.
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "fetch.unpackLimit",
        "GIT_CONFIG_VALUE_0": "1",
        "KEEP_CONTEXT": str(kept),
        "PATH": f"{docker.parent}:{os.environ['PATH']}",
    }
    result = subprocess.run(  # noqa: S603 -- tracked build script, stub Docker
        ["/bin/sh", str(root / BUILD / "build.sh"), "hermes", "baseline", "test:tag"],
        env=environment,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return kept / "hermes-otel.git", pack_hash(fetched)


def test_server_packing_does_not_change_the_vendored_repository(
    tmp_path: Path, upstream: Path
) -> None:
    results = [build(tmp_path, upstream, packing) for packing in PACKINGS]
    repositories = [repository for repository, _ in results]
    # Without two different transfers, the comparison below would prove nothing.
    assert len({transfer for _, transfer in results}) == 2
    assert contents(repositories[0]) == contents(repositories[1])

    revision = git(upstream, "rev-parse", "HEAD")
    git(repositories[0], "fsck", "--strict")
    for number, ref in enumerate((f"refs/tags/{TAG}", revision)):
        client = tmp_path / f"client-{number}"
        git(tmp_path, "init", "-q", str(client))
        git(client, "fetch", "-q", "--depth=1", repositories[0].as_uri(), ref)
        assert git(client, "rev-parse", "FETCH_HEAD") == revision
