"""Check that runtime image pins track the files the builds use."""

import re
import shutil
from pathlib import Path
from string import Template

import pytest
import yaml
from jinja2 import Environment, StrictUndefined, select_autoescape

from control_plane.sandbox import cache

ROOT = Path(__file__).resolve().parents[1]
BUILD = Path("components/build")
PINS_FILE = BUILD / "pins.env"
DOCKERFILE = ROOT / "components/agent-runtime/hermes/image/hermes.Dockerfile"
CATALOG = ROOT / "config/catalog/components.yml"


@pytest.mark.parametrize(
    ("name", "published"),
    [
        ("paperclip-reporting-line", "1"),
        ("hermes-standing", "1"),
        ("hermes-managed", "1"),
    ],
)
def test_recorded_image_inputs(name, published):
    pins = cache.build_pins(ROOT)
    assert pins["CAMPO_IMAGE_REGISTRY"] == "ghcr.io/henss/campo"
    assert pins[cache.image_pin_key(name, "PUBLISHED")] == published
    assert pins[cache.image_pin_key(name, "INPUTS")] == cache.image_input_digest(
        name, ROOT
    )
    image = pins[cache.image_pin_key(name, "IMAGE")]
    if published == "1":
        assert re.fullmatch(r"sha256:[0-9a-f]{64}", image)
    else:
        assert not image
    assert (
        "sandbox_image_id"
        not in yaml.safe_load(CATALOG.read_text())["stack_catalog"]["paperclip"]
    )


@pytest.fixture
def image_root(tmp_path):
    shutil.copytree(ROOT / BUILD, tmp_path / BUILD)
    for path in cache.PATCH_SERIES:
        directory = Path(path).parent
        shutil.copytree(ROOT / directory, tmp_path / directory)
    return tmp_path


def digests(root):
    return {name: cache.image_input_digest(name, root) for name in cache.IMAGE_RECIPES}


def test_every_series_patch_changes_each_digest_that_uses_it(image_root):
    baseline = digests(image_root)
    for path in cache.PATCH_SERIES:
        series = image_root / path
        for patch, *variants in cache.patch_entries(series.read_bytes()):
            patch_path = series.with_name(patch)
            original = patch_path.read_bytes()
            patch_path.write_bytes(original + b"\n")
            changed = {
                name
                for name, value in digests(image_root).items()
                if baseline[name] != value
            }
            # A new patch entry must be used by at least one tracked recipe.
            expected = {
                name
                for name, (series_name, _, variant) in cache.IMAGE_RECIPES.items()
                if path == series_name and variant in variants
            }
            assert expected, patch
            assert changed == expected, patch
            patch_path.write_bytes(original)


@pytest.mark.parametrize("name", cache.IMAGE_RECIPES)
def test_digest_tracks_the_build_script_dockerfile_and_series(name, image_root):
    series, dockerfile, _ = cache.IMAGE_RECIPES[name]
    baseline = cache.image_input_digest(name, image_root)
    for path in (BUILD / "build.sh", Path(series), Path(series).with_name(dockerfile)):
        source = image_root / path
        original = source.read_bytes()
        source.write_bytes(original + b"\n")
        assert cache.image_input_digest(name, image_root) != baseline, path
        source.write_bytes(original)


def test_build_pins_affect_only_the_images_that_use_them(image_root):
    pins = image_root / PINS_FILE
    original = pins.read_text()
    baseline = digests(image_root)
    for family, keys in cache.IMAGE_BUILD_PINS.items():
        expected = {
            name for name in cache.IMAGE_RECIPES if name.split("-", 1)[0] == family
        }
        for key in keys:
            pins.write_text(original.replace(f"{key}=", f"{key}=changed-", 1))
            changed = {
                name
                for name, value in digests(image_root).items()
                if baseline[name] != value
            }
            assert changed == expected, key
    pins.write_text(
        original.replace("SOURCE_DATE_EPOCH=", "SOURCE_DATE_EPOCH=changed-", 1)
    )
    assert all(value != baseline[name] for name, value in digests(image_root).items())
    # Changing release records cannot change the inputs that produced them.
    pins.write_text(
        re.sub(r"^(CAMPO_[A-Z_]+=).*$", r"\g<1>changed", original, flags=re.M)
    )
    assert digests(image_root) == baseline


@pytest.mark.parametrize("tool", ["pueue", "pueued", "uv", "gh"])
def test_data_science_downloads_are_checksum_pinned_and_managed_only(tool):
    pins = cache.build_pins(ROOT)
    defaults, managed = DOCKERFILE.read_text().split("FROM base AS managed\n", 1)
    build = (ROOT / BUILD / "build.sh").read_text()
    managed_args = build.split('if [ "$variant" = managed ]; then\n', 1)[1].split(
        "\n        fi", 1
    )[0]
    url_key, sha_key = f"{tool.upper()}_URL", f"{tool.upper()}_SHA256"
    url, digest = pins[url_key], pins[sha_key]
    if tool == "uv":
        upstream = (
            f"https://github.com/astral-sh/uv/releases/download/{pins['UV_VERSION']}"
        )
        asset = "uv-x86_64-unknown-linux-musl.tar.gz"
        destination = "/opt/campo-uv.tar.gz"
        mode = ""
        assert (
            "install -m 0755 /opt/uv-x86_64-unknown-linux-musl/uv /usr/local/bin/uv"
            in managed
        )
    elif tool == "gh":
        upstream = f"https://github.com/cli/cli/releases/download/v{pins['GH_VERSION']}"
        asset = f"gh_{pins['GH_VERSION']}_linux_amd64.tar.gz"
        destination = "/opt/campo-gh.tar.gz"
        mode = ""
        assert "install -m 0755 /opt/gh /usr/local/bin/gh" in managed
        assert "paperclip-mcp-server" in managed
        assert "paperclip-mcp-server" not in defaults
    else:
        upstream = f"https://github.com/Nukesor/pueue/releases/download/v{pins['PUEUE_VERSION']}"
        asset = f"{tool}-x86_64-unknown-linux-musl"
        destination = f"/usr/local/bin/{tool}"
        mode = " --chmod=755"
    assert url == f"{upstream}/{asset}"
    assert re.fullmatch(r"[a-f0-9]{64}", digest)
    for key in (sha_key, url_key):
        assert key not in defaults
        assert f"ARG {key}" in managed.splitlines()
        assert f'--build-arg "{key}=${key}"' in managed_args
    assert not re.search(rf"/usr/local/bin/{tool}\b", defaults)
    assert f"ADD --checksum=sha256:{digest}{mode} {url} {destination}" in (
        Template(managed).substitute(pins).splitlines()
    )


def test_hermes_standing_installs_the_same_pins_as_ansible():
    pins = cache.build_pins(ROOT)
    spec = yaml.safe_load(CATALOG.read_text())["stack_catalog"]["hermes"]
    # The role clones the adapter before building, so it is not in Ansible's Dockerfile.
    assert (spec["source"], spec["revision"]) == (
        pins["HERMES_ADAPTER_SOURCE"],
        pins["HERMES_ADAPTER_REVISION"],
    )
    template = (
        ROOT / "components/agent-runtime/hermes/deploy/templates/hermes.Dockerfile.j2"
    ).read_text()
    rendered = (
        Environment(
            undefined=StrictUndefined,
            autoescape=select_autoescape(default_for_string=False),
        )
        .from_string(template)
        .render(
            component_spec=spec,
            component_hermes_runtime_gid=1000,
            component_hermes_runtime_uid=1000,
        )
    )
    base, standing = DOCKERFILE.read_text().split("FROM base AS standing\n", 1)
    assert "groupmod" in standing.split("FROM base AS managed", 1)[0]
    recipe = Template(base).safe_substitute(
        pins | {"BASE_IMAGE": pins["HERMES_BASE_IMAGE"]}
    )

    # Compare the consumed base image, locked wheel, downloads, and plugin revision.
    def installed_pins(text):
        base_image = re.search(r"^FROM (\S+)", text, re.M)
        wheel = re.search(r"zulip==[\d.]+ --hash=sha256:[a-f0-9]{64}", text)
        plugin = re.search(r"hermes-official-plugins-([a-f0-9]{40})/", text)
        assert base_image
        assert wheel
        assert plugin
        downloads = re.findall(r"^ADD --checksum=sha256:[a-f0-9]{64} .+$", text, re.M)
        assert len(downloads) == 2
        assert "--require-hashes" in text
        assert "--only-binary=:all:" in text
        return base_image[1], wheel[0], plugin[1], downloads

    assert installed_pins(rendered) == installed_pins(recipe)
