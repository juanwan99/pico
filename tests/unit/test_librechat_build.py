"""The production image must stop at the first failed npm command (#1851)."""

import subprocess
from pathlib import Path

import pytest

DOCKERFILE = Path(__file__).resolve().parents[2] / "apps/librechat/Dockerfile.pico-fast"


@pytest.mark.parametrize("failure", ["run", "node", "prune", "cache", ""])
def test_frontend_build_propagates_failure(failure: str) -> None:
    commands = next(
        block.removeprefix("RUN ")
        for block in DOCKERFILE.read_text().split("\n\n")
        if block.startswith("RUN ") and "npm run frontend" in block
    )
    assert "node client/scripts/picoCssExpected.mjs --out client/pico-css-expected.css" in commands
    result = subprocess.run(
        [
            "sh",
            "-c",
            'npm() { echo "$1"; [ "$1" != "$fail" ] || return 19; }\n'
            'node() { echo "node"; [ "node" != "$fail" ] || return 19; }\n'
            + commands,
        ],
        env={"fail": failure, "NODE_MAX_OLD_SPACE_SIZE": "1536"},
        capture_output=True,
        text=True,
        check=False,
    )
    steps = ["run", "node", "prune", "cache"]
    assert result.stdout.splitlines() == (steps[: steps.index(failure) + 1] if failure else steps)
    assert result.returncode == (19 if failure else 0)
