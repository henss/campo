"""Preload a disposable guest before it has any service data or credentials."""

import argparse
import hashlib
import json
import os
import re
from collections.abc import Callable
from pathlib import Path
from subprocess import CalledProcessError, TimeoutExpired
from typing import Any, TypedDict

from control_plane.catalog.pins import read_pins
from control_plane.sandbox import paperclip_cli, settings
from control_plane.sandbox.image_pins import (
    GATEWAY_DEFAULTS_INPUT as GATEWAY_DEFAULTS_INPUT,
)
from control_plane.sandbox.image_pins import IMAGE_BUILD_PINS as IMAGE_BUILD_PINS
from control_plane.sandbox.image_pins import IMAGE_RECIPES as IMAGE_RECIPES
from control_plane.sandbox.image_pins import INPUTS as INPUTS
from control_plane.sandbox.image_pins import PAPERCLIP_CLI_INPUT as PAPERCLIP_CLI_INPUT
from control_plane.sandbox.image_pins import PATCH_SERIES as PATCH_SERIES
from control_plane.sandbox.install import (
    HOME,
    ROOT,
    prepare_guest,
    require_empty_disk,
    require_guest,
    run,
)
from control_plane.sandbox.release import PACKAGE_DIR

PREPARED = HOME / "prepared"
PAPERCLIP_NAME = "paperclip-reporting-line"
IMAGE_RECEIPT = "images.json"
UNPINNED_WARNING = "Warning: Paperclip was built without a matching image pin."
PAPERCLIP_RUNTIME_TAG = "campo-prepared/paperclip:local"
MANAGED_HERMES_TAG = "campo-prepared/hermes:managed"
STANDING_HERMES_TAG = "campo-prepared/hermes:local"
BUILD_DIR = Path("components/build")


class ImageReceipt(TypedDict):
    id: str
    source: str
    inputs: str
    pinned: bool


def patch_entries(series: bytes) -> list[list[str]]:
    return [
        line.split()
        for line in series.decode().splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]


def build_pins(root: Path) -> dict[str, str]:
    """Read the literal assignments shared with the shell build, without running it."""
    return read_pins(root)


def image_pin_key(name: str, suffix: str) -> str:
    return f"CAMPO_{name.upper().replace('-', '_')}_{suffix}"


def image_input_digest(name: str, root: Path) -> str:
    series_name, dockerfile, variant = IMAGE_RECIPES[name]
    series = Path(series_name)
    entries = (root / series).read_bytes()
    paths = [BUILD_DIR / "build.sh", series.with_name(dockerfile), series]
    if name == "hermes-managed":
        mcp_dir = series.with_name("paperclip-mcp")
        paths.extend([mcp_dir / "package.json", mcp_dir / "package-lock.json"])
    paths.extend(
        series.with_name(patch)
        for patch, *variants in patch_entries(entries)
        if variant in variants
    )
    pins = build_pins(root)
    keys = (*IMAGE_BUILD_PINS[name.split("-", 1)[0]], "SOURCE_DATE_EPOCH")
    # Separate the variants and frame each file hash. Output pins cannot feed back
    # into the input digest, and unrelated images do not share their build pins.
    manifest = {
        "image": name,
        "pins": {key: pins[key] for key in keys},
        "files": [
            (path.as_posix(), hashlib.sha256((root / path).read_bytes()).hexdigest())
            for path in paths
        ],
    }
    return hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()


def input_digest(source: Path) -> str:
    return digest_inputs(lambda path: (source / path).read_bytes())


def digest_inputs(
    read: Callable[[str], bytes],
    *,
    sandbox_directory: str = PACKAGE_DIR,
) -> str:
    digest = hashlib.sha256()
    for path in INPUTS + PATCH_SERIES:
        actual = (
            f"{sandbox_directory}/paperclip_cli.py"
            if path == PAPERCLIP_CLI_INPUT
            else path
        )
        content = read(actual)
        digest.update(hashlib.sha256(content).digest())
        if b"COPY hermes-gateway.json " in content:
            digest.update(hashlib.sha256(read(GATEWAY_DEFAULTS_INPUT)).digest())
        if path in PATCH_SERIES:
            for patch, *_ in patch_entries(content):
                patch_path = str(Path(path).with_name(patch))
                digest.update(hashlib.sha256(read(patch_path)).digest())
    return digest.hexdigest()


def fetch_source(spec: dict[str, Any], target: Path) -> None:
    target.mkdir(parents=True, exist_ok=True)
    git = ("git", "-C", str(target))
    run(*git, "init", "-q")
    run(*git, "fetch", "--depth", "1", spec["source"], spec["revision"])
    run(*git, "checkout", "--detach", "FETCH_HEAD")


def manifests(python: Path = HOME / "venv/bin/python") -> tuple[dict[str, Any], str]:
    raw = run(
        str(python),
        "-c",
        "import json,yaml; print(json.dumps(["
        "yaml.safe_load(open('config/catalog/components.yml'))['stack_catalog'],"
        "yaml.safe_load(open('components/orchestration/paperclip/reporting/compose.yml'))"
        "['services']['reporting']['image']]))",
        capture=True,
    )
    specs, proxy = json.loads(raw)
    return specs, proxy


def checked_image_id(result: object) -> str:
    if not isinstance(result, str) or not re.fullmatch(r"sha256:[a-f0-9]{64}", result):
        raise RuntimeError("Unexpected Docker image ID.")
    return result


def inspect_image(ref: str, template: str) -> str:
    return run(
        "docker", "image", "inspect", "--format", template, ref, capture=True
    ).strip()


def image_id(ref: str) -> str:
    return checked_image_id(inspect_image(ref, "{{.Id}}"))


def local_image_id(ref: str, *, labels: dict[str, str] | None = None) -> str | None:
    # Read the ID and labels together so a changed tag cannot mix two images.
    template = "{{.Id}}" if labels is None else "{{.Id}} {{json .Config.Labels}}"
    try:
        result = inspect_image(ref, template)
    except CalledProcessError as error:
        # A missing tag is normal on first install. Other Docker errors must surface.
        if (error.stderr or "").strip().endswith(f"No such image: {ref}"):
            return None
        raise
    if labels is None:
        return checked_image_id(result)
    identity, _, raw_labels = result.partition(" ")
    image = checked_image_id(identity)
    actual = json.loads(raw_labels)
    if isinstance(actual, dict) and all(
        actual.get(key) == value for key, value in labels.items()
    ):
        return image
    return None


def image_source(*, build_local: bool = False) -> str:
    if build_local or os.environ.get("CAMPO_BUILD_LOCAL") == "1":
        return "local"
    source = os.environ.get("CAMPO_IMAGE_SOURCE") or "auto"
    if source not in {"auto", "local", "registry"}:
        raise ValueError("CAMPO_IMAGE_SOURCE must be auto, local, or registry.")
    return source


def require_pin(actual: str, expected: str) -> None:
    if actual != expected:
        raise RuntimeError(
            f"Campo Paperclip image is {actual}; the sandbox pin is {expected}."
        )


def _pull_pinned(registry: str, name: str, expected: str, tag: str) -> str:
    ref = f"{registry}/{name}@{expected}"
    run("docker", "pull", "--platform", "linux/amd64", ref)
    # The Lima containerd store reports the single-platform manifest as .Id.
    require_pin(image_id(ref), expected)
    run("docker", "tag", ref, tag)
    require_pin(image_id(tag), expected)
    return expected


def pull_paperclip(registry: str, expected: str) -> str:
    return _pull_pinned(registry, PAPERCLIP_NAME, expected, PAPERCLIP_RUNTIME_TAG)


def paperclip_pin(pins: dict[str, str], inputs: str) -> str | None:
    pin = pins[image_pin_key(PAPERCLIP_NAME, "IMAGE")]
    if pin and inputs == pins[image_pin_key(PAPERCLIP_NAME, "INPUTS")]:
        return checked_image_id(pin)
    return None


def obtain(name: str, *, source: str = "auto") -> ImageReceipt:
    """Acquire the published runtime, or build it when the pin cannot be used."""
    if name != PAPERCLIP_NAME:
        raise ValueError(f"Unsupported published runtime: {name}")
    if source not in {"auto", "local", "registry"}:
        raise ValueError("CAMPO_IMAGE_SOURCE must be auto, local, or registry.")
    pins = build_pins(ROOT)
    inputs = image_input_digest(name, ROOT)
    expected = paperclip_pin(pins, inputs)
    if (
        expected
        and source != "registry"
        and local_image_id(PAPERCLIP_RUNTIME_TAG) == expected
    ):
        actual, origin = expected, "reused"
    else:
        actual, origin = acquire_paperclip(pins, expected, source)
    print(f"Paperclip image: {origin}", flush=True)
    return {"id": actual, "source": origin, "inputs": inputs, "pinned": bool(expected)}


def acquire_paperclip(
    pins: dict[str, str], expected: str | None, source: str
) -> tuple[str, str]:
    # Pull only when pins.env sets _PUBLISHED=1 (maintained alongside images.yml;
    # missing/0 builds locally). Falling back on pull errors trades build time for
    # availability during registry outages (use CAMPO_IMAGE_SOURCE=registry to fail).
    published = pins.get(image_pin_key(PAPERCLIP_NAME, "PUBLISHED")) == "1"
    if expected and published and source != "local":
        try:
            return pull_paperclip(pins["CAMPO_IMAGE_REGISTRY"], expected), "registry"
        except (CalledProcessError, TimeoutExpired, RuntimeError) as error:
            if source == "registry":
                raise
            print(
                f"Paperclip registry pull failed ({error}); building locally.",
                flush=True,
            )
    elif source == "registry":
        raise RuntimeError("No published Paperclip digest matches these build inputs.")
    run(
        "components/build/build.sh",
        "paperclip",
        "reporting-line",
        PAPERCLIP_RUNTIME_TAG,
    )
    actual = image_id(PAPERCLIP_RUNTIME_TAG)
    if expected is not None:
        require_pin(actual, expected)
    else:
        print(UNPINNED_WARNING, flush=True)
    return actual, "built"


def paperclip_runtime(*, cached: bool = False, receipt_id: str | None = None) -> str:
    if not cached:
        return obtain(PAPERCLIP_NAME)["id"]
    expected = paperclip_pin(build_pins(ROOT), image_input_digest(PAPERCLIP_NAME, ROOT))
    if expected is None:
        # Offline admission binds an unpinned build to the builder's exact ID.
        if receipt_id is None:
            raise RuntimeError("An unpinned Paperclip image needs a builder receipt.")
        expected = checked_image_id(receipt_id)
    actual = image_id(PAPERCLIP_RUNTIME_TAG)
    require_pin(actual, expected)
    return actual


def prepare_paperclip(private: Path, *, prepared: bool, source: str) -> str:
    if not prepared:
        receipt = obtain(PAPERCLIP_NAME, source=source)
        runtime = receipt["id"]
        receipts = {PAPERCLIP_NAME: receipt}
    else:
        metadata = json.loads((PREPARED / "manifest.json").read_text())
        expected = metadata.get("paperclip_image")
        runtime = paperclip_runtime(cached=True, receipt_id=expected)
        if expected is not None and runtime != expected:
            raise RuntimeError(
                "Prepared Paperclip does not match the builder manifest."
            )
        receipts = metadata.get("image_receipts", {})
    if receipts:
        save_image_receipt(private, receipts)
    return runtime


def save_image_receipt(directory: Path, images: dict[str, Any]) -> None:
    settings.atomic_json(directory / IMAGE_RECEIPT, images)


def show_image_receipt(directory: Path) -> None:
    try:
        record = json.loads((directory / IMAGE_RECEIPT).read_text())[PAPERCLIP_NAME]
        source, pinned = record["source"], record["pinned"]
        if source not in ("reused", "registry", "built") or not isinstance(
            pinned, bool
        ):
            raise ValueError("Invalid image source or pin state")
    except FileNotFoundError:
        return  # Older installs have no record.
    except (OSError, ValueError, KeyError, TypeError):
        print("Warning: could not read the Paperclip image receipt.", flush=True)
        return
    print(f"Paperclip image: {source}", flush=True)
    if not pinned:
        print(UNPINNED_WARNING, flush=True)


def managed_hermes(*, cached: bool = False) -> str:
    return hermes_image("managed", MANAGED_HERMES_TAG, cached=cached)


def hermes_image(variant: str, tag: str, *, cached: bool = False) -> str:
    name = "hermes-standing" if variant == "baseline" else "hermes-managed"
    pins = build_pins(ROOT)
    expected = pins[image_pin_key(name, "INPUTS")]
    if image_input_digest(name, ROOT) != expected:
        raise RuntimeError(f"Hermes {variant} build inputs do not match pins.env.")
    labels = {"org.campo.inputs": expected, "org.campo.variant": variant}
    if actual := local_image_id(tag, labels=labels):
        print(f"Hermes {variant} image matches build inputs; reusing", flush=True)
        return actual
    if not cached:
        pin = pins.get(image_pin_key(name, "IMAGE"), "")
        published = pins.get(image_pin_key(name, "PUBLISHED")) == "1"
        # Default `auto` mode trades build time for availability by falling back
        # to local `build.sh` during registry outages; `CAMPO_IMAGE_SOURCE=registry`
        # fails closed so operators testing registry-only installs never silently
        # trigger a long local compile. On an air-gapped host without a cached
        # image, both pull and local build fail because upstream downloads are
        # unreachable; pre-seed the guest cache before going offline.
        if pin and published and image_source() != "local":
            try:
                _pull_pinned(
                    pins["CAMPO_IMAGE_REGISTRY"], name, checked_image_id(pin), tag
                )
                if actual := local_image_id(tag, labels=labels):
                    print(f"Hermes {variant} image: registry", flush=True)
                    return actual
            except (CalledProcessError, TimeoutExpired, RuntimeError) as error:
                if image_source() == "registry":
                    raise
                print(
                    f"Hermes {variant} registry pull failed ({error}); building locally.",
                    flush=True,
                )
        run("components/build/build.sh", "hermes", variant, tag)
        if actual := local_image_id(tag, labels=labels):
            return actual
    raise RuntimeError(
        f"Hermes {variant} image does not match the pinned build inputs."
    )


def standing_hermes(*, cached: bool = False) -> str:
    # The lead runs the same patched gateway as the team, so its runs report usage alike.
    return hermes_image("baseline", STANDING_HERMES_TAG, cached=cached)


def verify_prepared_hermes(expected: str | None) -> None:
    # The receipt binds the checked tag to the image that the lead will start.
    if expected is not None and standing_hermes(cached=True) != expected:
        raise RuntimeError("Prepared Hermes does not match the builder manifest.")


def main(*, source: str = "auto") -> None:
    require_guest()
    require_empty_disk(prepared=True)
    prepare_guest()
    specs, proxy = manifests()
    images = {
        specs["paperclip"]["database_image"],
        specs["forgejo"]["image"],
        specs["hermes"]["image"],
        *specs["zulip"]["images"].values(),
        proxy,
    }
    for image in sorted(images):
        run("docker", "pull", image)
    for name in ("paperclip", "zulip"):
        fetch_source(specs[name], PREPARED / name)
    paperclip = obtain(PAPERCLIP_NAME, source=source)
    receipts = {PAPERCLIP_NAME: paperclip}
    metadata: dict[str, Any] = {
        "inputs": input_digest(ROOT),
        "hermes_image": standing_hermes(),
        "managed_hermes_image": managed_hermes(),
        "paperclip_image": paperclip["id"],
        "image_receipts": receipts,
    }
    paperclip_cli.build(paperclip["id"], PREPARED / paperclip_cli.NAME)
    save_image_receipt(PREPARED, receipts)
    settings.atomic_json(PREPARED / "manifest.json", metadata)
    print(json.dumps(metadata))


def seal() -> None:
    require_guest()
    require_empty_disk(prepared=True)
    if not (PREPARED / "manifest.json").is_file():
        raise RuntimeError("Prepare the cache before sealing this guest.")
    if (HOME / "instance-id").exists():
        raise RuntimeError("Seal a new builder before starting a Campo sandbox.")
    run("sudo", "cloud-init", "clean", "--logs", "--machine-id", "--seed")
    run(
        "sudo",
        "python3",
        "-c",
        "from pathlib import Path\n"
        "for p in (*Path('/etc/ssh').glob('ssh_host_*_key*'),"
        " Path('/home/campo.guest/.ssh/authorized_keys'),"
        " Path('/root/.ssh/authorized_keys')):\n"
        "    p.unlink(missing_ok=True)\n",
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--seal", action="store_true", help="reset the builder's machine identity"
    )
    parser.add_argument(
        "--build-local", action="store_true", help="skip the Paperclip registry pull"
    )
    args = parser.parse_args()
    if args.seal:
        seal()
    else:
        main(source=image_source(build_local=args.build_local))
