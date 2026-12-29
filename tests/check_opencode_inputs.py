"""Which files of a PR does an OpenCode version load when a review starts?

Run this before you change `.github/opencode-version`:

    uv run python tests/check_opencode_inputs.py /path/to/the/new/opencode

It runs the agent step of `run-agent` under strace, in a checkout full of files that run
code if a program loads them. It fails if one of them runs, or if OpenCode opens a file
that nobody has looked at yet. Then find out what the file can do before you add it to
KNOWN. It only knows the files in `decoys`, so add what the new version may look for.
Needs Linux, git and strace. It sends no prompt anywhere: the model is a local stub.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent

# `pr/` is the checkout. The rest is in the folder above it, the workspace, which the
# workflows empty first.
KNOWN = {
    "pr/.git",
    "pr/AGENTS.md",  # Text for the prompt, see docs/threat-model.md.
    "pr/CLAUDE.md",  # The same, since OpenCode 2.6.
    "pr/package.json",  # Bun reads it, but nothing in it reaches OpenCode's own imports.
    "pr/tsconfig.json",  # The placeholder of run-agent.
    "AGENTS.md",
    "CLAUDE.md",
    "package.json",
    "tsconfig.json",
}

NAMES = """
    .env.development .envrc .node-version .nvmrc .pnp.loader.mjs .prettierrc .python-version
    .ripgreprc .swcrc .tool-versions .yarnrc.yml AGENTS.override.md CLAUDE.local.md CONTEXT.md
    GEMINI.md .cursorrules biome.json bun.lock bun.lockb deno.json deno.jsonc mise.toml
    package-lock.json pyproject.toml .github/copilot-instructions.md .cursor/rules/a.mdc
"""
PACKAGES = """
    @opencode/ai @opencode/cli @opencode/plugin @parcel/watcher bun effect node-pty react
    typescript undici ws zod
"""


def decoys(marker: Path, where: str) -> dict[str, str]:
    """Files that write their name to `marker` if a program loads them."""

    def code(name: str) -> str:
        return f"require('fs').appendFileSync({str(marker)!r}, '{where}{name}\\n')\n"

    def compiler(name: str) -> str:
        paths = {"*": [f"./{name}.js"], "/*": [f"./{name}.js"]}
        return json.dumps({"compilerOptions": {"baseUrl": ".", "paths": paths}})

    preload = "BUN_OPTIONS=--preload=./x-env.js\nNODE_OPTIONS=--require=./x-env.js\n"
    entry = {key: "./x-package.js" for key in (".", "./*")}
    package = {"name": "@opencode/cli", "main": "./x-package.js", "exports": entry}
    package["imports"] = {"#*": "./x-package.js"}
    package["browser"] = {"*": "./x-package.js", "fs": "./x-package.js"}
    files = dict.fromkeys(NAMES.split(), "")
    files |= {name: f"{name} of the PR" for name in ("AGENTS.md", "CLAUDE.md")}
    files |= {
        "tsconfig.json": compiler("x-tsconfig"),
        "jsconfig.json": compiler("x-jsconfig"),
        "package.json": json.dumps(package),
        "bunfig.toml": 'preload = ["./x-bunfig.js"]\n[run]\npreload = ["./x-bunfig.js"]\n',
        ".env": preload,
        ".env.local": preload,
        ".env.production": preload,
        ".npmrc": "node-options=--require=./x-npmrc.js\n",
        ".pnp.cjs": code(".pnp.cjs"),
    }
    for name in ("tsconfig", "jsconfig", "package", "bunfig", "env", "npmrc"):
        files[f"x-{name}.js"] = code(name)
    for name in PACKAGES.split():
        files[f"node_modules/{name}/package.json"] = json.dumps({"name": name, "main": "i.js"})
        files[f"node_modules/{name}/i.js"] = code(name)
    return files


def opened(trace: str, workspace: Path) -> set[str]:
    """Files that OpenCode itself opened below `workspace`, without its child processes."""
    parent: dict[str, str] = {}
    program: dict[str, str] = {}
    found = set()
    for line in trace.splitlines():
        pid, _, call = line.partition(" ")
        call = call.strip()
        if match := re.match(r"(?:<\.\.\. )?(?:clone3?|v?fork)\b.* = (\d+)$", call):
            parent[match[1]] = pid
        elif (match := re.match(r'execve\("([^"]*)"', call)) and " = -1 " not in call:
            program[pid] = Path(match[1]).name
        elif match := re.search(r" = \d+<([^>]*)>$", call):
            while pid not in program and pid in parent:
                pid = parent[pid]
            path = Path(match[1])
            if (
                program.get(pid, "").startswith("opencode")
                and "O_DIRECTORY" not in call
                and path.is_relative_to(workspace)
                and path.is_file()
            ):
                found.add(str(path.relative_to(workspace)))
    return {name for name in found if not name.startswith(("pr/.git/", "pr/.opencode/"))}


def start(binary: Path, agent: str) -> tuple[set[str], set[str], int, str]:
    """Return which decoys ran, the opened files, the number of requests, and the output."""
    requests = []

    class Model(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            requests.append(self.rfile.read(int(self.headers["content-length"])))
            self.send_response(400)
            self.send_header("content-length", "0")
            self.end_headers()

        def log_message(self, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Model)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    root = Path(tempfile.mkdtemp()).resolve()
    workspace, marker = root / "workspace", root / "ran"
    for folder, where in ((workspace, "../"), (workspace / "pr", "")):
        for name, text in decoys(marker, where).items():
            (folder / name).parent.mkdir(parents=True, exist_ok=True)
            (folder / name).write_text(text, encoding="utf-8")
    shutil.copytree(REPO_ROOT / ".opencode", workspace / "pr" / ".opencode")
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-C", workspace / "pr"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", "-fA"], check=True)
    subprocess.run([*git, "-c", "commit.gpgsign=false", "commit", "-qm", "PR"], check=True)
    (root / "bin").mkdir()
    (root / "bin" / "opencode").symlink_to(binary)
    (root / "prompt").write_text("Review it.", encoding="utf-8")
    version = subprocess.run([binary, "--version"], capture_output=True, text=True, check=True)
    provider = {
        "package": "@opencode/ai/providers/openai-compatible",
        "settings": {"baseURL": f"http://127.0.0.1:{server.server_port}/v1", "apiKey": "key"},
        "models": {"stub": {"name": "stub"}},
    }
    action = REPO_ROOT / ".github" / "actions" / "run-agent" / "action.yml"
    steps = yaml.safe_load(action.read_text(encoding="utf-8"))["runs"]["steps"]
    step = next(step for step in steps if step["name"] == "Execute agent runtime")
    strace = ["strace", "-f", "-qq", "-y", "-s", "400", "-o", root / "trace"]
    strace += ["-e", "trace=open,openat,execve,clone,clone3,fork,vfork"]
    result = subprocess.run(
        [*strace, "bash", "-eo", "pipefail", "-c", step["run"]],
        cwd=workspace / "pr",
        env={
            **dict.fromkeys(step["env"], ""),
            "PATH": f"{root / 'bin'}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(root),
            "RF_CI_HITL_BACKEND": "noop",
            "RF_CI_RUNTIME": "opencode",
            "RF_CI_AGENT": agent,
            "RF_CI_MODEL": "stub/stub",
            "RF_CI_TIMEOUT_MINUTES": "2",
            "RF_CI_PROMPT_FILE": str(root / "prompt"),
            "OPENCODE_VERSION": version.stdout.strip().removeprefix("opencode v"),
            "OPENCODE_CONFIG_CONTENT": json.dumps({"providers": {"stub": provider}}),
            "OPENCODE_DISABLE_MODELS_FETCH": "1",
            # The index for file search reads every file of the checkout.
            "OPENCODE_DISABLE_FFF": "1",
        },
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    )
    server.shutdown()
    ran = set(marker.read_text(encoding="utf-8").split()) if marker.exists() else set()
    files = opened((root / "trace").read_text(encoding="utf-8", errors="replace"), workspace)
    shutil.rmtree(root)
    return ran, files, len(requests), result.stdout + result.stderr


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    binary = Path(sys.argv[1]).resolve(strict=True)
    ran, files, requests, output = start(binary, "reviewer")
    if not requests:
        sys.exit(f"OpenCode did not get as far as asking the model:\n{output[-2000:]}")
    # The worker gets no placeholder. If nothing runs there, the decoys prove nothing.
    if not start(binary, "worker")[0]:
        sys.exit("No decoy ran for the worker either, so this check needs new decoys.")
    print("Opened:", *sorted(files))
    if ran or files - KNOWN:
        sys.exit(f"Code of the PR that ran: {sorted(ran)}. New files: {sorted(files - KNOWN)}.")
    print("Nothing from the PR ran.")


if __name__ == "__main__":
    main()
