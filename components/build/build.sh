#!/bin/sh
set -eu
cd "$(dirname "$0")"
recipe=$PWD
# shellcheck source=components/build/pins.env
. ./pins.env

usage() {
    printf 'Usage: %s paperclip|hermes baseline|managed|reporting-line IMAGE_TAG\n       %s check IMAGE_TAG\n' "$0" "$0" >&2
    exit 2
}

if [ "${1:-}" = check ]; then
    [ "$#" = 2 ] || usage
    umask 077
    work=$(mktemp -d)
    trap 'rm -rf "$work"' EXIT
    root=$(cd "$recipe/../.." && pwd)
    for value in CHECK_MISE_VERSION CHECK_MISE_SHA256 CHECK_GALAXY_COMMUNITY_DOCKER_SHA256 CHECK_GALAXY_LIBRARY_INVENTORY_FILTERING_SHA256; do
        eval "[ -n \"\${$value:-}\" ]" || {
            printf 'pins.env does not pin %s; pin it before building the check image\n' "$value" >&2
            exit 1
        }
    done
    for file in mise.toml mise.lock requirements.lock requirements-sandbox.txt requirements-dev.txt requirements.yml package.json package-lock.json qualification/check/campo-check examples/repository/.vale.ini; do
        mkdir -p "$work/context/$(dirname "$file")"
        cp "$root/$file" "$work/context/$file"
    done
    cp -R "$root/examples/repository/.vale" "$work/context/examples/repository/.vale"
    docker buildx build \
        --platform linux/amd64 \
        --target check \
        --build-arg "BASE_IMAGE=$HERMES_BASE_IMAGE" \
        --build-arg "SOURCE_DATE_EPOCH=$SOURCE_DATE_EPOCH" \
        --build-arg "MISE_VERSION=$CHECK_MISE_VERSION" \
        --build-arg "MISE_SHA256=$CHECK_MISE_SHA256" \
        --build-arg "GALAXY_COMMUNITY_DOCKER_SHA256=$CHECK_GALAXY_COMMUNITY_DOCKER_SHA256" \
        --build-arg "GALAXY_LIBRARY_INVENTORY_FILTERING_SHA256=$CHECK_GALAXY_LIBRARY_INVENTORY_FILTERING_SHA256" \
        --provenance=false \
        --output "type=docker,rewrite-timestamp=true,dest=$work/image.tar" \
        --tag "$2" \
        --metadata-file "$work/image.json" \
        --file "$recipe/check.Dockerfile" "$work/context"
    docker load -i "$work/image.tar"
    cat "$work/image.json"
    exit 0
fi

[ "$#" = 3 ] || usage
component=$1
variant=$2
tag=$3
case "$variant" in baseline|managed|reporting-line) ;; *) usage ;; esac

umask 077

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
context=$work/context
mkdir "$context"

checkout() {
    git init -q "$1"
    git -C "$1" fetch -q --depth=1 "$2" "$3"
    git -C "$1" checkout -q --detach "$3"
}

# Export only the files covered by the reviewed, release-specific overlay.
overlay() {
    source_dir=$1
    patch_file=$2
    git -C "$source_dir" apply "$component_dir/$patch_file"
    git -C "$source_dir" apply --numstat "$component_dir/$patch_file" |
        cut -f3 |
        while IFS= read -r file; do
            destination=$context/${file#server/src/}
            case "$file" in
                server/src/*) destination=$context/server/${file#server/src/} ;;
            esac
            mkdir -p "$(dirname "$destination")"
            cp "$source_dir/$file" "$destination"
        done
}

apply_series() {
    while read -r patch variants; do
        case "$patch" in ''|\#*) continue ;; esac
        case " $variants " in
            *" $variant "*) overlay "$work/source" "$patch" ;;
        esac
    done < "$component_dir/series"
}

root=$(cd "$recipe/../.." && pwd)
set --
case "$component" in
    paperclip)
        component_dir=$root/components/orchestration/paperclip/image
        base=$PAPERCLIP_BASE_IMAGE
        dockerfile=$component_dir/paperclip.Dockerfile
        target=paperclip
        checkout "$work/source" "$PAPERCLIP_SOURCE" "$PAPERCLIP_BASE_REVISION"
        case "$variant" in
            managed|reporting-line)
                dockerfile=$component_dir/paperclip-managed.Dockerfile
                cp "$root/components/agent-runtime/hermes/deploy/hermes-gateway.json" "$context/"
                if [ "$variant" = reporting-line ]; then
                    target=reporting-line
                fi
                ;;
        esac
        ;;
    hermes)
        [ "$variant" != reporting-line ] || usage
        component_dir=$root/components/agent-runtime/hermes/image
        base=$HERMES_BASE_IMAGE
        dockerfile=$component_dir/hermes.Dockerfile
        target=standing
        checkout "$work/source" "$HERMES_SOURCE" "$HERMES_BASE_REVISION"
        checkout "$work/adapter" "$HERMES_ADAPTER_SOURCE" "$HERMES_ADAPTER_REVISION"
        cp -R "$work/adapter/zulip" "$work/adapter/LICENSE" "$context/"
        if [ "$variant" = managed ]; then
            cp -R "$component_dir/paperclip-mcp" "$context/paperclip-mcp"
            set -- "$@" \
                --build-arg "PUEUE_URL=$PUEUE_URL" \
                --build-arg "PUEUE_SHA256=$PUEUE_SHA256" \
                --build-arg "PUEUED_URL=$PUEUED_URL" \
                --build-arg "PUEUED_SHA256=$PUEUED_SHA256" \
                --build-arg "UV_URL=$UV_URL" \
                --build-arg "UV_SHA256=$UV_SHA256" \
                --build-arg "GH_URL=$GH_URL" \
                --build-arg "GH_SHA256=$GH_SHA256"
            target=managed
        fi
        # Record the files actually built, not the expected digest in pins.env.
        inputs=$(cd "$root" && python3 -c '
import sys
from pathlib import Path
from control_plane.sandbox.cache import image_input_digest
print(image_input_digest(sys.argv[1], Path.cwd()))
' "hermes-$target")
        set -- "$@" --label "org.campo.inputs=$inputs" --label "org.campo.variant=$variant"
        ;;
    *) usage ;;
esac
apply_series

# COPY preserves the staged modes. Normalize only the public inputs in the
# private context to match the modes used to record the image digests.
find "$context" -type d -exec chmod 0775 {} +
find "$context" -type f -exec chmod g+rwX,o+rX {} +

if [ "$component" = hermes ]; then
    (
        # Git generates its own mix of regular and read-only files for this
        # vendored repository. Keep their recorded creation modes.
        umask 002
        git init -q --bare "$context/hermes-otel.git"
        # Store single objects instead of the pack file that GitHub sends. GitHub can pack
        # the same revision differently at any time, which would change the image digest.
        git -C "$context/hermes-otel.git" -c fetch.unpackLimit=1000000 \
            fetch -q --depth=1 --no-tags "$HERMES_OTEL_SOURCE" "$HERMES_OTEL_REVISION"
        git -C "$context/hermes-otel.git" tag "$HERMES_OTEL_TAG" "$HERMES_OTEL_REVISION"
        git -C "$context/hermes-otel.git" update-ref refs/heads/main "$HERMES_OTEL_REVISION"
        git -C "$context/hermes-otel.git" symbolic-ref HEAD refs/heads/main
        rm "$context/hermes-otel.git/FETCH_HEAD"
    )
fi

docker buildx build \
    "$@" \
    --platform linux/amd64 \
    --target "$target" \
    --build-arg "BASE_IMAGE=$base" \
    --build-arg "SOURCE_DATE_EPOCH=$SOURCE_DATE_EPOCH" \
    --build-arg "CLAUDE_CODE_URL=$CLAUDE_CODE_URL" \
    --build-arg "CLAUDE_CODE_SHA256=$CLAUDE_CODE_SHA256" \
    --build-arg "CLAUDE_PLUGIN_ARCHIVE=$CLAUDE_PLUGIN_ARCHIVE" \
    --build-arg "CLAUDE_PLUGIN_SHA256=$CLAUDE_PLUGIN_SHA256" \
    --build-arg "CLAUDE_PLUGIN_REVISION=$CLAUDE_PLUGIN_REVISION" \
    --provenance=false \
    --output "type=docker,rewrite-timestamp=true,dest=$work/image.tar" \
    --tag "$tag" \
    --metadata-file "$work/image.json" \
    --file "$dockerfile" "$context"
docker load -i "$work/image.tar"
cat "$work/image.json"
