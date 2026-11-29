"""Smoke test for the `rf-ci` CLI entry point: importable and `--help` exits 0."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from recursion_foundry_ci import cli


def test_cli_module_is_importable_with_entry_callable() -> None:
    """The CLI package imports successfully and exposes its entry callable."""
    assert callable(cli.main)
    assert callable(cli.run_cli)


def test_cli_help_exits_zero() -> None:
    """Running `rf-ci --help` as a subprocess exits 0 and prints usage."""
    src_dir = str(Path(cli.__file__).resolve().parent.parent)
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join([src_dir, env.get("PYTHONPATH", "")]).rstrip(os.pathsep)
    proc = subprocess.run(  # noqa: S603 - fixed argv, no shell
        [sys.executable, "-m", "recursion_foundry_ci.cli", "--help"],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    assert "usage:" in proc.stdout
