"""Which files of a PR does an OpenCode version load when a review starts?

Run this before you change `.github/opencode-version`:

    uv run python tests/check_opencode_inputs.py /path/to/the/new/opencode

It runs the agent step of `run-agent` under strace, in a checkout full of files that run
code if a program loads them. The model is a local stub that reads one file in a subfolder,
so no prompt leaves this machine. The check fails if

- one of those files runs,
- OpenCode opens a file that nobody has looked at yet (find out what the file can do
  before you add it to KNOWN),
- OpenCode looks for any package in the checkout, whatever its name, or
- OpenCode starts a program other than itself and git.

It only knows the files in `decoys`, so add what the new version may look for. What a
review does later, for example with other tools, is not covered. Needs Linux, git and strace.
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
    "pr/package.json",  # A placeholder of run-agent.
    "pr/tsconfig.json",  # The same.
    "pr/src/a.ts",  # The file that the model reads.
    "pr/src/AGENTS.md",  # Text for the prompt, once a file next to it is read.
    "pr/src/CLAUDE.md",  # The same, since OpenCode 2.6.
    "AGENTS.md",
    "CLAUDE.md",
    "package.json",
    "tsconfig.json",
}

NAMES = """
    .envrc .node-version .nvmrc .pnp.loader.mjs .prettierrc .python-version
    .ripgreprc .swcrc .tool-versions .yarnrc.yml AGENTS.override.md CLAUDE.local.md CONTEXT.md
    GEMINI.md .cursorrules biome.json bun.lock bun.lockb deno.json deno.jsonc mise.toml
    package-lock.json pyproject.toml .github/copilot-instructions.md .cursor/rules/a.mdc
"""
PACKAGES = """
    @opencode/ai @opencode/cli @opencode/plugin @parcel/watcher bun effect esprima eslint
    node-pty prettier react typescript typescript-language-server undici ws zod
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
    # Bun finds a package by this name without any node_modules.
    package = {"name": "esprima", "main": "./x-package.js", "exports": entry}
    package["devDependencies"] = {"prettier": "*", "eslint": "*", "typescript": "*"}
    package["imports"] = {"#*": "./x-package.js"}
    package["browser"] = {"*": "./x-package.js", "fs": "./x-package.js"}
    files = dict.fromkeys(NAMES.split(), "")
    files |= {name: f"{name} of the PR" for name in ("AGENTS.md", "CLAUDE.md")}
    files |= {
        "tsconfig.json": compiler("x-tsconfig"),
        "jsconfig.json": compiler("x-jsconfig"),
        "package.json": json.dumps(package),
        "bunfig.toml": 'preload = ["./x-bunfig.js"]\n[run]\npreload = ["./x-bunfig.js"]\n',
        ".npmrc": "node-options=--require=./x-npmrc.js\n",
        ".pnp.cjs": code(".pnp.cjs"),
        "eslint.config.js": code("eslint.config.js"),
        "prettier.config.js": code("prettier.config.js"),
        "a.ts": "export const a = 1\n",
    }
    for mode in ("", ".local", ".development", ".production", ".test"):
        files[f".env{mode}"] = preload
    for name in ("tsconfig", "jsconfig", "package", "bunfig", "env", "npmrc"):
        files[f"x-{name}.js"] = code(name)
    for name in PACKAGES.split():
        files[f"node_modules/{name}/package.json"] = json.dumps({"name": name, "main": "i.js"})
        files[f"node_modules/{name}/i.js"] = code(name)
        files[f"node_modules/.bin/{Path(name).name}"] = f"#!/usr/bin/env node\n{code(name)}"
    return files


def inspect(trace: str, workspace: Path) -> tuple[set[str], set[str], set[str]]:
    """Files that OpenCode itself opened, packages it looked for, and programs it started."""
    parent: dict[str, str] = {}
    program: dict[str, str] = {}
    found = set()
    packages = set()
    programs = set()
    packages_of_pr = f"{workspace}/pr/node_modules"

    def is_opencode(pid: str) -> bool:
        while pid not in program and pid in parent:
            pid = parent[pid]
        return program.get(pid, "").startswith("opencode")

    for line in trace.splitlines():
        pid, _, call = line.partition(" ")
        call = call.strip()
        if match := re.match(r"(?:<\.\.\. )?(?:clone3?|v?fork)\b.* = (\d+)$", call):
            parent[match[1]] = pid
        elif match := re.match(r'execve\("([^"]*)"', call):
            name = Path(match[1]).name
            if is_opencode(pid) and name != "git" and not name.startswith("opencode"):
                programs.add(match[1])
            if " = -1 " not in call:
                program[pid] = name
        elif is_opencode(pid):
            # OpenCode asks for `<file>/.git` about each file that git has and the folder not.
            if packages_of_pr in call and '/.git"' not in call:
                packages.add(call.split(packages_of_pr, 1)[1].split('"')[0].split(">")[0])
            if match := re.search(r" = \d+<([^>]*)>$", call):
                path = Path(match[1])
                if "O_DIRECTORY" not in call and path.is_relative_to(workspace) and path.is_file():
                    found.add(str(path.relative_to(workspace)))
    ours = ("pr/.git/", "pr/.opencode/")
    return {name for name in found if not name.startswith(ours)}, packages, programs


def reply(request: dict[str, Any]) -> bytes:
    """Read one file, then stop."""
    delta: dict[str, Any] = {"role": "assistant", "content": "Done."}
    finish = "stop"
    if request.get("tools") and request["messages"][-1]["role"] != "tool":
        call = {"name": "read", "arguments": json.dumps({"path": "src/a.ts"})}
        tool = {"index": 0, "id": "1", "type": "function", "function": call}
        delta = {"role": "assistant", "tool_calls": [tool]}
        finish = "tool_calls"
    chunk = {"id": "1", "object": "chat.completion.chunk", "created": 1, "model": "stub"}
    choices = [{"index": 0, "delta": delta, "finish_reason": None}]
    end = [{"index": 0, "delta": {}, "finish_reason": finish}]
    lines = [json.dumps(chunk | {"choices": part}) for part in (choices, end)]
    return "".join(f"data: {line}\n\n" for line in [*lines, "[DONE]"]).encode()


def start(binary: Path, agent: str) -> dict[str, Any]:
    """Run the agent step and return what happened."""
    requests: list[dict[str, Any]] = []

    class Model(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            requests.append(json.loads(self.rfile.read(int(self.headers["content-length"]))))
            answer = reply(requests[-1])
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.send_header("content-length", str(len(answer)))
            self.end_headers()
            self.wfile.write(answer)

        def log_message(self, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Model)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    root = Path(tempfile.mkdtemp()).resolve()
    workspace, marker = root / "workspace", root / "ran"
    for where, folder in (
        ("../", workspace),
        ("", workspace / "pr"),
        ("src/", workspace / "pr/src"),
    ):
        for name, text in decoys(marker, where).items():
            # Bun also looks for packages here. Only the empty workspace prevents that.
            if where == "../" and name.startswith("node_modules/"):
                continue
            (folder / name).parent.mkdir(parents=True, exist_ok=True)
            (folder / name).write_text(text, encoding="utf-8")
            (folder / name).chmod(0o755)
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
    strace += ["-e", "trace=%file,clone,clone3,fork,vfork"]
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
    trace = (root / "trace").read_text(encoding="utf-8", errors="replace")
    files, packages, programs = inspect(trace, workspace)
    answers = [m for r in requests for m in r["messages"] if m["role"] == "tool"]
    ran = set(marker.read_text(encoding="utf-8").split()) if marker.exists() else set()
    shutil.rmtree(root)
    return {
        "Code of the PR that ran": ran,
        "Opened files": files,
        "Packages it looked for in the PR": packages,
        "Programs it started": programs,
        "read": any("export const a" in str(answer["content"]) for answer in answers),
        "output": result.stdout + result.stderr,
    }


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    binary = Path(sys.argv[1]).resolve(strict=True)
    result = start(binary, "reviewer")
    if not result.pop("read"):
        sys.exit(f"OpenCode did not read the file for the model:\n{result['output'][-2000:]}")
    del result["output"]
    # The worker gets no placeholders. If nothing runs there, the decoys prove nothing.
    if not start(binary, "worker")["Code of the PR that ran"]:
        sys.exit("No decoy ran for the worker either, so this check needs new decoys.")
    print("Opened:", *sorted(result["Opened files"]))
    result["Opened files"] -= KNOWN
    if problems := [f"{what}: {sorted(found)}" for what, found in result.items() if found]:
        sys.exit("\n".join(problems))
    print("Nothing from the PR ran.")


if __name__ == "__main__":
    main()
