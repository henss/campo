#!/bin/sh
# Run every Paperclip test file that the reporting-line patches add or change, in the
# patched source tree. See components/build/README.md.
set -eu
image=$(cd "$(dirname "$0")" && pwd)
# shellcheck source=components/build/pins.env
. "$image/../../../build/pins.env"

work=$(mktemp -d)
cleanup() {
    status=$?
    trap - EXIT
    # Paperclip's splitter for the chat tests leaves its folders in /tmp. Remove only
    # those that name this run's source tree.
    grep -Fls "${work##*/}/" /tmp/pv-*/*.json | sed 's|/[^/]*$||' | sort -u > "$work/split" || :
    while IFS= read -r directory; do
        chmod -R u+w "$directory" || :
        rm -rf "${directory:?}"
    done < "$work/split"
    # Some tests write read-only folders, which rm cannot empty.
    chmod -R u+w "$work" || :
    rm -rf "${work:?}"
    exit "$status"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM
source=$work/source
mkdir "$work/logs" "$work/tmp"

git init -q "$source"
git -C "$source" fetch -q --depth=1 "$PAPERCLIP_SOURCE" "$PAPERCLIP_BASE_REVISION"
git -C "$source" checkout -q --detach "$PAPERCLIP_BASE_REVISION"
while read -r patch variants; do
    case "$patch" in ''|\#*) continue ;; esac
    case " $variants " in
        *" reporting-line "*)
            git -C "$source" apply "$image/$patch"
            git -C "$source" apply --numstat "$image/$patch" | cut -f3 >> "$work/changed"
            ;;
    esac
done < "$image/series"

cd "$source"
# Start the largest files first so that no slow one is left running alone at the end.
sort -u "$work/changed" | grep -E '\.(test|spec)\.[cm]?[jt]sx?$' |
    while IFS= read -r file; do
        [ ! -f "$file" ] || printf '%s %s\n' "$(wc -c < "$file")" "$file"
    done | sort -rn | awk '{print $2}' > "$work/files"
[ -s "$work/files" ] || {
    echo 'No test files found in the Paperclip patches' >&2
    exit 1
}

# Corepack ships with the pinned Node 24 and selects the pnpm version that Paperclip pins.
export COREPACK_ENABLE_DOWNLOAD_PROMPT=0
mkdir "$work/bin"
corepack enable --install-directory "$work/bin" pnpm
export PATH="$work/bin:$PATH"
if ! {
    pnpm install --frozen-lockfile --reporter=append-only &&
        pnpm --filter @paperclipai/plugin-sdk ensure-build-deps
} > "$work/logs/install" 2>&1; then
    cat "$work/logs/install" >&2
    exit 1
fi

# TMPDIR stays inside the work folder so that the test files reuse the PostgreSQL data
# folder this check prepares, and cleanup finds everything they leave.
export WORK="$work" TMPDIR="$work/tmp"
# Paperclip skips its database tests where embedded PostgreSQL cannot start. That would
# hide the errors this command exists to find, so stop here instead.
cat > "$work/postgres.mts" <<EOF
import { getEmbeddedPostgresTestSupport } from "$source/packages/db/src/test-embedded-postgres.ts";
const { supported, reason } = await getEmbeddedPostgresTestSupport();
if (!supported) {
  console.error("Embedded PostgreSQL cannot start here:", reason);
  process.exit(1);
}
EOF
node cli/node_modules/tsx/dist/cli.mjs "$work/postgres.mts"

# One chat test file takes longer than all others together. Paperclip's own test runner
# can split it, and checks that the parts cover every test. Four parts match the four
# processors of a GitHub runner; each part adds about 30 seconds of loading.
chat=server/src/__tests__/chat-channels.integration.test.ts
parts=4
while IFS= read -r file; do
    if [ "$file" = "$chat" ]; then
        part=0
        while [ "$part" -lt "$parts" ]; do
            echo "$file#$part"
            part=$((part + 1))
        done
    else
        echo "$file"
    fi
done < "$work/files" > "$work/tests"

# Paperclip limits its server tests to one worker because a process shares state between
# files. Separate processes with their own Paperclip home are safe to run side by side.
export PARTS="$parts"
# Vitest colors its summary on GitHub even in a file, and the checks below read that text.
unset FORCE_COLOR
export NO_COLOR=1
# The first test in a file also pays for loading the server modules. On a GitHub runner
# that takes just over the 15 seconds that Paperclip allows for a test, so the command
# below allows 60. A test that hangs still fails.
# shellcheck disable=SC2016 # The inner shell expands these.
xargs -P "${TEST_JOBS:-$(getconf _NPROCESSORS_ONLN)}" -n 1 sh -c '
    name=$(printf %s "$1" | tr -c "[:alnum:]" -)
    log=$WORK/logs/$name
    start=$(date +%s)
    run() {
        case $1 in
            *"#"*)
                # Tests that belong to the other parts count as skipped, so the check
                # after all runs compares the totals instead.
                skipped="^ *Test Files .*skipped"
                node scripts/run-vitest-stable.mjs --mode general --group general-chat \
                    --shard-index "${1##*#}" --shard-count "$PARTS" > "$log" 2>&1 || return 1
                ;;
            *)
                skipped="^ *(Test Files|Tests) .*(skipped|todo)"
                PAPERCLIP_HOME=$WORK/home/$name \
                    PAPERCLIP_CONFIG=$WORK/home/$name/config.json \
                    PAPERCLIP_INSTANCE_ID=patch-tests \
                    node_modules/.bin/vitest run --testTimeout=60000 "$1" \
                    > "$log" 2>&1 || return 1
                ;;
        esac
        if grep -Eq "$skipped" "$log"; then
            echo "Skipped tests are not allowed here" >> "$log"
            return 1
        fi
    }
    # Some tests fail now and then: chat tests miss real time limits as short as 200 ms on
    # a busy machine, and the blocked-dependency monitor test can deadlock while it empties
    # its tables. Repeat a failure once: an error in a patch fails both times.
    status=0
    result=ok
    if ! run "$1"; then
        cat "$log"
        echo "Repeating $1 once after the failure above"
        result="ok on the second try:"
        if ! run "$1"; then
            cat "$log"
            result=FAILED
            status=1
        fi
    fi
    printf "%s %s (%ss)\n" "$result" "$1" "$(($(date +%s) - start))"
    exit "$status"
' sh < "$work/tests"
# Each chat part reports "<passed> passed | <skipped> skipped (<all tests in the file>)".
# Without skipped or todo tests, the passed tests of all parts add up to the whole file.
if grep -Fqx "$chat" "$work/files"; then
    chat_logs=$work/logs/$(printf %s "$chat" | tr -c '[:alnum:]' -)
    cat "$chat_logs"-[0-9]* | awk '
        /^ *Tests / {
            parts++
            for (i = 2; i <= NF; i++) if ($i ~ /^passed/) passed += $(i - 1)
            all = $NF
            gsub(/[()]/, "", all)
        }
        END {
            printf "Chat tests: %d of %d passed in %d parts\n", passed, all, parts
            exit !(all > 0 && passed == all && parts == ENVIRON["PARTS"])
        }' || {
        echo "Skipped tests are not allowed here: $chat" >&2
        exit 1
    }
fi
printf 'All %s patched test files passed\n' "$(wc -l < "$work/files" | tr -d ' ')"
