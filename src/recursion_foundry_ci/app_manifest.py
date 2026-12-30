"""Create the Reviewer and Worker GitHub Apps with GitHub's App Manifest flow (REC-101).

`check_repo` makes sure the results can be stored, `create_app` creates one App in the
browser, and `store_app` saves its client ID and private key with `gh`.

GitHub returns the private key only once. It stays in memory, and leaves this process
only through the stdin of `gh secret set`.
https://docs.github.com/en/apps/sharing-github-apps/registering-a-github-app-from-a-manifest
"""

from __future__ import annotations

import contextlib
import hmac
import html
import http.client
import http.server
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from recursion_foundry_ci._http import DEFAULT_TIMEOUT_S, DEFAULT_USER_AGENT

# GitHub allows one hour for the whole flow.
CREATE_TIMEOUT_S = 30 * 60
MAX_NAME_LENGTH = 34
_RETRY_DELAYS_S = (1, 3)

RunGh = Callable[[list[str], str], "subprocess.CompletedProcess[str]"]


class AppManifestError(RuntimeError):
    """The App could not be created. The message tells the user what to do."""


class StoreError(AppManifestError):
    """The App exists, but `gh` did not store all its values. `store_app` can be repeated."""


@dataclass(frozen=True)
class TargetRepo:
    """The repository that gets the Apps. Its owner also has to own them."""

    full_name: str
    owner: str
    is_organization: bool
    # Names of its Actions variables and secrets, with those that its organization shares.
    existing: frozenset[str]

    @property
    def apps_url(self) -> str:
        """Settings page that lists the owner's Apps."""
        account = f"organizations/{self.owner}/" if self.is_organization else ""
        return f"https://github.com/{account}settings/apps"


@dataclass(frozen=True)
class CreatedApp:
    role: str
    # From GitHub, because the user can change the name while creating the App.
    slug: str
    client_id: str
    private_key: str = field(repr=False)

    @property
    def bot_login(self) -> str:
        """For `[bots].reviewer_login` or `worker_login`."""
        return f"{self.slug}[bot]"


def app_permissions(mode: str, *, poller: bool = False) -> dict[str, dict[str, str]]:
    """Return the permissions of each App (`reviewer`, `worker`) that a set-up needs.

    `mode` is the name of a template set in `examples/caller-workflows/`. `poller` says
    whether `tracker-intake-poll.yml` from the `full` set is used.
    """
    if mode not in ("review-only", "standalone-review", "full"):
        raise ValueError(f"unknown mode {mode!r}")
    if poller and mode != "full":
        raise ValueError("only the `full` set has the poller")
    apps = {
        "reviewer": {
            "contents": "read",
            "pull_requests": "write",
            "issues": "read",
            "checks": "read",
        }
    }
    if mode != "review-only":
        apps["worker"] = {
            "contents": "write",
            "pull_requests": "write",
            "issues": "write",
            "checks": "read",
            # W5 reads the logs of failed checks. The poller starts W1.
            "actions": "write" if poller else "read",
        }
    return apps


def default_app_name(full_name: str, role: str) -> str:
    """The name that `create_app` proposes. If the user keeps it, it is also the App's slug,
    in lower case."""
    # Names are unique across GitHub, so include the repository.
    prefix = re.sub(r"[^A-Za-z0-9]+", "-", full_name)
    prefix = prefix[: MAX_NAME_LENGTH - len(role) - 1].strip("-")
    return f"{prefix}-{role}"


def build_manifest(
    repo: TargetRepo, role: str, permissions: Mapping[str, str], redirect_url: str
) -> dict[str, Any]:
    homepage = f"https://github.com/{repo.full_name}"
    return {
        "name": default_app_name(repo.full_name, role),
        "url": homepage,
        # GitHub requires a public URL here, even for an inactive webhook.
        "hook_attributes": {"url": homepage, "active": False},
        "redirect_url": redirect_url,
        "public": False,
        "default_events": [],
        "default_permissions": dict(permissions),
    }


def run_gh(args: list[str], stdin: str) -> subprocess.CompletedProcess[str]:
    """Run `gh`. There is no timeout: killing it while it refreshes a token can lose the login."""
    return subprocess.run(
        ["gh", *args],
        # Either of these can make `gh` color its JSON.
        env={**os.environ, "CLICOLOR_FORCE": "", "GH_FORCE_TTY": ""},
        input=stdin,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def check_repo(full_name: str, *, run_gh: RunGh = run_gh) -> TargetRepo:
    """Check that `gh` works and that the user can store secrets. Creates nothing.

    Call this first: an App whose key cannot be stored is of no use.
    """
    if not re.fullmatch(r"[\w-]+/[\w.-]+", full_name, re.ASCII):
        raise AppManifestError(f"Not a repository in the form owner/name: {full_name!r}")

    def query(*args: str) -> str:
        result = _gh(run_gh, list(args))
        if "unknown flag" in result.stderr:
            raise AppManifestError("This `gh` is too old. Update it: https://cli.github.com")
        if result.returncode:
            raise AppManifestError(
                f"`gh {' '.join(args[:2])}` failed for {full_name}: {result.stderr.strip()}"
            )
        return result.stdout

    data = json.loads(query("api", f"repos/{full_name}", "--hostname", "github.com"))
    full_name = data["full_name"]  # The current name, if the repository was renamed.
    if not data.get("permissions", {}).get("admin"):
        raise AppManifestError(
            f"The account that `gh` uses is not an admin of {full_name}. `gh auth "
            "status` lists all accounts, and `gh auth switch` changes the active one."
        )
    if data.get("archived"):
        raise AppManifestError(f"{full_name} is archived, so it cannot get secrets.")
    existing = {
        item["name"]
        for kind in ("variable", "secret")
        for item in json.loads(
            query(kind, "list", "--repo", f"github.com/{full_name}", "--json", "name")
        )
    }
    owner = data["owner"]
    is_organization = owner["type"] == "Organization"
    # For the repository of a user, GitHub answers with an error.
    for kind in ("variables", "secrets") if is_organization else ():
        path = f"repos/{full_name}/actions/organization-{kind}"
        names = ("--paginate", "--jq", f".{kind}[].name")
        existing.update(query("api", path, "--hostname", "github.com", *names).split())
    return TargetRepo(full_name, owner["login"], is_organization, frozenset(existing))


def open_browser(url: str) -> None:
    """Open `url`, except where only a text browser in this terminal could show it."""
    has_display = sys.platform in ("darwin", "win32") or any(
        os.environ.get(name) for name in ("BROWSER", "DISPLAY", "WAYLAND_DISPLAY")
    )
    if has_display:
        # A process of its own, because a browser may write to the output that it inherits, and
        # keep it open. In its own session, because Ctrl-C in this terminal is not for the
        # browser. If it fails, the user still has the URL.
        with contextlib.suppress(OSError):
            subprocess.run(
                [sys.executable, "-I", "-m", "webbrowser", url],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                check=False,
            )


def create_app(
    repo: TargetRepo,
    role: str,
    permissions: Mapping[str, str],
    *,
    say: Callable[[str], None] = print,
    open_browser: Callable[[str], object] = open_browser,
    urlopen: Callable[..., Any] = urllib.request.urlopen,
    timeout_s: float = CREATE_TIMEOUT_S,
) -> CreatedApp:
    """Let the user create one App in the browser, and fetch its key.

    Pass the result to `store_app` at once. Ctrl-C while waiting raises
    `KeyboardInterrupt`, with the local server closed.
    """
    client_id_name, key_name = setting_names(role)
    present = sorted(repo.existing & {client_id_name, key_name})
    if present:
        raise AppManifestError(
            f"{repo.full_name} already has {' and '.join(present)}. To replace the "
            f"{role.title()} App, delete what is set first. To finish a set-up, add what is missing: "
            f"the variable {client_id_name} is the App's client ID, and the secret {key_name} is "
            f"a private key of the App. {repo.apps_url} lists your Apps."
        )
    _check_api(urlopen)
    with _CallbackServer(repo, role, permissions) as server:
        say(f"To create the {role.title()} App, open {server.url} in your browser.")
        if os.environ.get("SSH_CONNECTION"):
            port = server.server_port
            say(
                "If your browser runs on another computer, first run this there: "
                f"ssh -L {port}:127.0.0.1:{port} <this host>"
            )
        say(f"Waiting for GitHub, for up to {timeout_s / 60:.0f} minutes. Press Ctrl-C to stop.")
        # In a thread, because some browsers block until they are closed.
        threading.Thread(target=open_browser, args=(server.url,), daemon=True).start()
        deadline = time.monotonic() + timeout_s
        while server.code is None:
            if time.monotonic() >= deadline:
                raise AppManifestError(
                    f"No answer from GitHub after {timeout_s / 60:.0f} minutes. "
                    + _start_again(repo)
                )
            server.handle_request()
        code = server.code
    return _convert(repo, role, code, urlopen)


def store_app(repo: TargetRepo, app: CreatedApp, *, run_gh: RunGh = run_gh) -> None:
    """Store the App's private key and client ID in the repository.

    After a `StoreError`, call this again with the same `app` once the cause is fixed.
    When the process ends, the key is gone, and the user has to follow the message.
    """
    client_id_name, key_name = setting_names(app.role)
    target = ["--repo", f"github.com/{repo.full_name}"]
    set_key = ["secret", "set", key_name, *target]
    set_client_id = ["variable", "set", client_id_name, *target, "--body", app.client_id]

    # The key first, because it is the one that cannot be looked up again.
    if problem := _store(run_gh, set_key, app.private_key):
        raise StoreError(
            f"The App {app.slug} exists, but storing {key_name} in {repo.full_name} failed: "
            f"{problem}\n"
            "GitHub shows the key only once. If you cannot try again now, generate a new one "
            f"in the App's settings at {repo.apps_url}/{app.slug} and run:\n"
            f"  gh {' '.join(set_key)} < path/to/private-key.pem\n"
            f"  gh {' '.join(set_client_id)}\n"
            "Then delete the file, and the App's older key in its settings."
        )
    if problem := _store(run_gh, set_client_id, ""):
        raise StoreError(
            f"The key of the App {app.slug} is stored, but storing {client_id_name} in "
            f"{repo.full_name} failed: {problem}\n"
            f"If you cannot try again now, run this later:\n  gh {' '.join(set_client_id)}"
        )


def setting_names(role: str) -> tuple[str, str]:
    """Names of the variable and the secret that the workflows read."""
    return f"{role.upper()}_APP_CLIENT_ID", f"{role.upper()}_APP_PRIVATE_KEY"


def _start_again(repo: TargetRepo) -> str:
    return f"If {repo.apps_url} lists the new App, delete it there. Then start again."


def _gh(run_gh: RunGh, args: list[str], stdin: str = "") -> subprocess.CompletedProcess[str]:
    try:
        return run_gh(args, stdin)
    except OSError as exc:
        raise AppManifestError(
            f"Could not run `gh` ({exc.strerror}). Install it from https://cli.github.com, "
            "then run `gh auth login`."
        ) from exc


def _store(run_gh: RunGh, args: list[str], stdin: str) -> str:
    """Run a `gh ... set` command, with retries. Return the problem, or "" if it worked."""
    problem = ""
    try:
        for delay in (*_RETRY_DELAYS_S, None):
            result = _gh(run_gh, args, stdin)
            if not result.returncode:
                return ""
            problem = result.stderr.strip() or f"exit code {result.returncode}"
            if delay is not None:
                time.sleep(delay)
    except AppManifestError as exc:
        problem = str(exc)
    except KeyboardInterrupt:
        problem = "interrupted"
    # `gh` does not print the value. Make sure of it.
    if any(line in problem for line in stdin.splitlines()):
        problem = "gh failed"
    return problem


def _check_api(urlopen: Callable[..., Any]) -> None:
    """Fail before the App exists if this Python cannot reach the API. `gh` may still reach it."""
    # Works when the hourly limit per IP address is used up. The conversion has its own limit.
    request = urllib.request.Request(
        "https://api.github.com/rate_limit", headers={"User-Agent": DEFAULT_USER_AGENT}
    )
    try:
        with urlopen(request, timeout=DEFAULT_TIMEOUT_S):
            pass
    except (OSError, http.client.HTTPException) as exc:
        raise AppManifestError(
            f"Python cannot use https://api.github.com ({str(exc) or type(exc).__name__}). "
            "No App was created. Fix this first, for example Python's certificates or the proxy."
        ) from exc


def _convert(repo: TargetRepo, role: str, code: str, urlopen: Callable[..., Any]) -> CreatedApp:
    """Exchange the code for the App's client ID, slug and private key."""
    # The code and the response are secret. `_request_app` returns problems instead of
    # raising them, so that no exception chain leads to either.
    try:
        for delay in (*_RETRY_DELAYS_S, None):
            data, problem, retry = _request_app(code, urlopen)
            if data or not retry or delay is None:
                break
            time.sleep(delay)
    except KeyboardInterrupt:
        data, problem = {}, "interrupted"
    if not data:
        raise AppManifestError(
            f"GitHub did not return the key of the new App ({problem}). {_start_again(repo)}"
        )
    if data["owner"].lower() != repo.owner.lower():
        raise AppManifestError(
            f"The App {data['slug']} belongs to {data['owner']}, so it cannot be installed on "
            f"{repo.full_name}. Delete it at https://github.com/settings/apps/{data['slug']}, "
            f"sign in to GitHub as {repo.owner} in the browser, and start again."
        )
    return CreatedApp(role, data["slug"], data["client_id"], data["pem"])


def _request_app(code: str, urlopen: Callable[..., Any]) -> tuple[dict[str, str], str, bool]:
    """Make one request. Return the App's values, or the problem and whether to retry."""
    request = urllib.request.Request(
        f"https://api.github.com/app-manifests/{urllib.parse.quote(code, safe='')}/conversions",
        data=b"",
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": DEFAULT_USER_AGENT,
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    try:
        with urlopen(request, timeout=DEFAULT_TIMEOUT_S) as response:
            data = json.load(response)
        values = {key: data[key] for key in ("slug", "client_id", "pem")}
        values["owner"] = data["owner"]["login"]
    except urllib.error.HTTPError as exc:
        exc.close()
        return {}, f"HTTP {exc.code}", exc.code >= 500
    except urllib.error.URLError as exc:
        return {}, str(exc.reason), True
    except (OSError, http.client.HTTPException) as exc:
        return {}, type(exc).__name__, True
    except (ValueError, KeyError, TypeError):
        return {}, "unexpected response", False
    if not all(isinstance(value, str) and value for value in values.values()):
        return {}, "unexpected response", False
    return values, "", False


class _CallbackServer(http.server.ThreadingHTTPServer):
    """Serves the page that starts the flow, and accepts one callback from GitHub.

    Threads keep an idle browser connection from blocking the others.
    """

    daemon_threads = True
    # `http.server` turns this on, which on Windows lets another process take the port.
    allow_reuse_address = False
    timeout = 0.1  # Of `handle_request`.

    def __init__(self, repo: TargetRepo, role: str, permissions: Mapping[str, str]) -> None:
        super().__init__(("127.0.0.1", 0), _CallbackHandler)
        self.host = f"127.0.0.1:{self.server_port}"
        self.url = f"http://{self.host}/"
        self.state = secrets.token_urlsafe(32)
        self.code: str | None = None
        self.accepted = threading.Lock()  # Taken by the first valid callback, for good.
        manifest = build_manifest(repo, role, permissions, f"{self.url}callback")
        self.start_page = _start_page(repo, role, manifest, self.state)

    def handle_error(self, request: Any, client_address: Any) -> None:
        """Do not print a traceback, for example when the browser closes a connection."""


class _CallbackHandler(http.server.BaseHTTPRequestHandler):
    server: _CallbackServer
    timeout = 10

    def do_GET(self) -> None:
        # Another Host means a web page that points its own domain at this port.
        if self.headers.get_all("Host") != [self.server.host]:
            self._reply(403, "<p>Wrong host.</p>")
            return
        url = urllib.parse.urlsplit(self.path)
        if url.path == "/":
            self._reply(200, self.server.start_page)
        elif url.path == "/callback":
            self._callback(urllib.parse.parse_qs(url.query))
        else:
            self._reply(404, "<p>Not found.</p>")

    def _callback(self, query: dict[str, list[str]]) -> None:
        state, code = query.get("state", []), query.get("code", [])
        if len(state) != 1 or not hmac.compare_digest(
            state[0].encode(), self.server.state.encode()
        ):
            self._reply(400, "<p>This does not belong to the App you are creating.</p>")
        elif len(code) != 1:
            self._reply(400, "<p>GitHub sent no code.</p>")
        elif not self.server.accepted.acquire(blocking=False):
            self._reply(409, "<p>Already done. Go back to the terminal.</p>")
        else:
            try:
                self._reply(200, "<p>GitHub created the App. Go back to the terminal.</p>")
            finally:
                self.server.code = code[0]

    def _reply(self, status: int, body: str) -> None:
        content = f'<!doctype html><meta charset="utf-8"><title>rf-ci</title>{body}'.encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        # No `form-action`: Chrome also applies it to redirects, such as a company login.
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; base-uri 'none'; frame-ancestors 'none'",
        )
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(content)

    def log_message(self, format: str, *args: Any) -> None:
        """Log nothing: the request line contains the code and the state."""


def _start_page(repo: TargetRepo, role: str, manifest: dict[str, Any], state: str) -> str:
    # A button instead of an automatic redirect, because GitHub drops the manifest if the
    # user is not signed in, and then reports a missing "url".
    account = (
        f"an owner of the organization {repo.owner}, or someone who manages all its GitHub Apps"
        if repo.is_organization
        else repo.owner
    )
    return f"""
<h1>Create the {role.title()} App for {html.escape(repo.full_name)}</h1>
<p>First <a href="https://github.com/login" target="_blank" rel="noopener">sign in to GitHub</a>
in this browser as {html.escape(account)}. Otherwise GitHub shows "Page not found" or
"Invalid GitHub App configuration".</p>
<p>If GitHub says that the name is taken, choose another one there. Change nothing else.</p>
<form method="post" action="{html.escape(f"{repo.apps_url}/new?state={state}")}">
<input type="hidden" name="manifest" value="{html.escape(json.dumps(manifest))}">
<button>Continue on GitHub</button>
</form>
"""
