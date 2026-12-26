"""Run the Paperclip patch test command with stub Git, pnpm and Vitest.

The stub Vitest colors its summary on GitHub like the real one, unless `NO_COLOR` is set.
"""

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path("components/orchestration/paperclip/image/test-patches.sh").resolve()
CHAT = "server/src/__tests__/chat-channels.integration.test.ts"
SINGLE = "server/src/single.test.ts"

GIT = """\
case "$*" in
    "init -q "*) mkdir -p "$3" ;;
    *" checkout "*)
        mkdir -p "$2/node_modules/.bin" "$2/server/src/__tests__"
        cp "$STUBS/vitest" "$2/node_modules/.bin/vitest"
        : > "$2/$CHAT"
        : > "$2/$SINGLE"
        ;;
    *" apply --numstat "*) printf '1\\t0\\t%s\\n1\\t0\\t%s\\n' "$CHAT" "$SINGLE" ;;
esac
"""

# Two dim codes surround the label, as in Vitest's own output.
VITEST = """\
summary() {
    if [ -n "${GITHUB_ACTIONS:-}" ] && [ -z "${NO_COLOR:-}" ]; then
        printf '\\033[2m Test Files \\033[22m %s\\n\\033[2m      Tests \\033[22m %s\\n' "$@"
    else
        printf ' Test Files  %s\\n      Tests  %s\\n' "$@"
    fi
}
case "$*" in
    *--shard-index*) summary "1 passed (1)" "$CHAT_RESULT" ;;
    *) summary "$FILE_RESULT" "$TEST_RESULT" ;;
esac
"""

NODE = """\
case "$1" in
    scripts/run-vitest-stable.mjs) exec "$STUBS/vitest" "$@" ;;
esac
"""


def run(tmp_path: Path, **results: str) -> subprocess.CompletedProcess[str]:
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, body in {
        "git": GIT,
        "node": NODE,
        "vitest": VITEST,
        "corepack": "",
        "pnpm": "",
    }.items():
        (stubs / name).write_text("#!/bin/sh\nset -eu\n" + body)
        (stubs / name).chmod(0o755)
    environment = {
        "PATH": f"{stubs}:{os.environ['PATH']}",
        "TMPDIR": str(tmp_path),
        "STUBS": str(stubs),
        "CHAT": CHAT,
        "SINGLE": SINGLE,
        "CI": "true",
        "GITHUB_ACTIONS": "true",
        "FORCE_COLOR": "1",
        # Four parts of a file with eight tests.
        "CHAT_RESULT": "2 passed | 6 skipped (8)",
        "FILE_RESULT": "1 passed (1)",
        "TEST_RESULT": "3 passed (3)",
        **results,
    }
    return subprocess.run(  # noqa: S603 -- fixed local script
        [str(SCRIPT)],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


def test_passes_when_every_test_ran(tmp_path: Path) -> None:
    result = run(tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Chat tests: 8 of 8 passed in 4 parts" in result.stdout
    assert "All 2 patched test files passed" in result.stdout


@pytest.mark.parametrize(
    "results",
    [
        {"TEST_RESULT": "2 passed | 1 skipped (3)"},
        {"TEST_RESULT": "2 passed | 1 todo (3)"},
        {"FILE_RESULT": "1 skipped (1)", "TEST_RESULT": "3 skipped (3)"},
    ],
)
def test_fails_when_a_file_skips_tests(tmp_path: Path, results: dict[str, str]) -> None:
    result = run(tmp_path, **results)
    assert result.returncode != 0
    assert "Skipped tests are not allowed here" in result.stdout
    assert f"FAILED {SINGLE}" in result.stdout


@pytest.mark.parametrize(
    "chat_result", ["2 passed | 7 skipped (9)", "2 passed | 6 skipped | 1 todo (9)"]
)
def test_fails_when_no_chat_part_ran_a_test(tmp_path: Path, chat_result: str) -> None:
    result = run(tmp_path, CHAT_RESULT=chat_result)
    assert result.returncode != 0
    assert "Chat tests: 8 of 9 passed in 4 parts" in result.stdout
    assert f"Skipped tests are not allowed here: {CHAT}" in result.stderr
