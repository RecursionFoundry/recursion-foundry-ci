"""Tests for the GitHub App Manifest flow (REC-101).

The flow runs against its real loopback server. A function stands in for the browser
and GitHub's page, one for GitHub's API, and one for `gh`.
"""

from __future__ import annotations

import http.client
import http.server
import io
import json
import os
import re
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pytest

from recursion_foundry_ci import app_manifest
from recursion_foundry_ci.app_manifest import (
    AppManifestError,
    CreatedApp,
    StoreError,
    TargetRepo,
    app_permissions,
    build_manifest,
    check_repo,
    create_app,
    store_app,
)

yaml = pytest.importorskip("yaml")

ROOT = Path(__file__).resolve().parent.parent
KEY_BODY = "c2VjcmV0LWtleS1saW5lLW9uZQ"
# In parts, so that secret scanners do not take it for a real key.
KEY = f"-----BEGIN RSA {'PRIVATE'} KEY-----\n{KEY_BODY}\nbGluZS10d28=\n-----END RSA {'PRIVATE'} KEY-----\n"
CODE = "a180b1a3d263c81bc644"
ORG_REPO = TargetRepo("acme/widgets", "acme", True, frozenset())
USER_REPO = TargetRepo("mona/widgets", "mona", False, frozenset())
REVIEWER = app_permissions("review-only")["reviewer"]


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app_manifest, "_RETRY_DELAYS_S", (0, 0))
    monkeypatch.delenv("SSH_CONNECTION", raising=False)

    def forbidden(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("a test reached the real browser or gh")

    monkeypatch.setattr(app_manifest.subprocess, "run", forbidden)


# ---------------------------------------------------------------------------
# Permissions and manifests
# ---------------------------------------------------------------------------

WORKER = {
    "contents": "write",
    "pull_requests": "write",
    "issues": "write",
    "checks": "read",
    "actions": "read",
}


@pytest.mark.parametrize(
    ("mode", "poller", "worker"),
    [
        ("review-only", False, None),
        ("standalone-review", False, WORKER),
        ("full", False, WORKER),
        ("full", True, {**WORKER, "actions": "write"}),
    ],
)
def test_permissions_are_what_the_workflows_request(
    mode: str, poller: bool, worker: dict[str, str] | None
) -> None:
    expected = {
        "reviewer": {
            "contents": "read",
            "pull_requests": "write",
            "issues": "read",
            "checks": "read",
        }
    }
    if worker:
        expected["worker"] = worker
    assert app_permissions(mode, poller=poller) == expected
    assert _requested_permissions(mode, poller) == expected


def _requested_permissions(mode: str, poller: bool) -> dict[str, dict[str, str]]:
    """Collect the `permission-*` inputs of every App token in a template set."""
    action = yaml.safe_load((ROOT / ".github/actions/run-agent/action.yml").read_text())
    defaults = {name: spec.get("default", "") for name, spec in action["inputs"].items()}
    token_step = next(s for s in action["runs"]["steps"] if s.get("id") == "app-token")
    hard_coded = [
        name
        for name, value in token_step["with"].items()
        if name.startswith("permission-") and f"inputs.{name}" not in value
    ]
    apps: dict[str, dict[str, str]] = {}
    for caller in sorted((ROOT / "examples/caller-workflows" / mode).glob("*.yml")):
        if caller.name == "tracker-intake-poll.yml" and not poller:
            continue
        for call in yaml.safe_load(caller.read_text())["jobs"].values():
            logic = ROOT / ".github/workflows" / re.search(r"reusable-[\w-]+\.yml", call["uses"])[0]
            for job in yaml.safe_load(logic.read_text())["jobs"].values():
                for step in job.get("steps", []):
                    inputs = step.get("with", {})
                    if step.get("uses", "").endswith("/run-agent"):
                        assert not hard_coded
                        inputs = defaults | inputs
                    elif "create-github-app-token@" not in step.get("uses", ""):
                        continue
                    client_id = inputs.get("client-id") or inputs["app-client-id"]
                    role = re.search(r"vars\.(\w+)_APP_CLIENT_ID", client_id)[1].lower()
                    key_secret = f"{role.upper()}_APP_PRIVATE_KEY"
                    if role == "worker" and key_secret not in call["secrets"]:
                        continue  # Review-only: these steps do not run without the key.
                    granted = apps.setdefault(role, {})
                    for name, level in inputs.items():
                        if name.startswith("permission-") and level:
                            assert level in ("read", "write")
                            name = name.removeprefix("permission-").replace("-", "_")
                            granted[name] = max(level, granted.get(name, ""))  # read < write
    return apps


@pytest.mark.parametrize(
    ("mode", "poller"), [("review_only", False), ("review-only", True), ("standalone-review", True)]
)
def test_unknown_set_ups_are_refused(mode: str, poller: bool) -> None:
    with pytest.raises(ValueError):
        app_permissions(mode, poller=poller)


def test_manifest() -> None:
    redirect_url = "http://127.0.0.1:1234/callback"
    assert build_manifest(ORG_REPO, "reviewer", REVIEWER, redirect_url) == {
        "name": "acme-widgets-reviewer",
        "url": "https://github.com/acme/widgets",
        "hook_attributes": {"url": "https://github.com/acme/widgets", "active": False},
        "redirect_url": redirect_url,
        "public": False,
        "default_events": [],
        "default_permissions": {
            "contents": "read",
            "pull_requests": "write",
            "issues": "read",
            "checks": "read",
        },
    }


@pytest.mark.parametrize(
    ("full_name", "expected"),
    [
        ("acme/my_repo.js", "acme-my-repo-js-worker"),
        ("acme/" + "x" * 60, "acme-" + "x" * 22 + "-worker"),
        ("a" * 26 + "/widgets", "a" * 26 + "-worker"),
    ],
)
def test_app_name_fits_the_limit(full_name: str, expected: str) -> None:
    repo = TargetRepo(full_name, "acme", True, frozenset())
    name = build_manifest(repo, "worker", {}, "")["name"]
    assert name == expected
    assert len(name) <= 34


# ---------------------------------------------------------------------------
# The browser flow
# ---------------------------------------------------------------------------


class _Form(HTMLParser):
    def __init__(self, text: str) -> None:
        super().__init__()
        self.action = ""
        self.manifest: dict[str, Any] = {}
        self.feed(text)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if tag == "form":
            assert values["method"] == "post"
            self.action = values["action"] or ""
        elif values.get("name") == "manifest":
            self.manifest = json.loads(values["value"] or "")


def _get(url: str, host: str | None = None) -> tuple[int, dict[str, str], str]:
    parts = urllib.parse.urlsplit(url)
    connection = http.client.HTTPConnection(parts.netloc, timeout=5)
    try:
        path = parts.path + (f"?{parts.query}" if parts.query else "")
        connection.request("GET", path, headers={"Host": host} if host else {})
        response = connection.getresponse()
        return response.status, dict(response.getheaders()), response.read().decode()
    finally:
        connection.close()


def _callback_url(form: _Form, **changes: str) -> str:
    """The URL that GitHub redirects to after the user has created the App."""
    state = urllib.parse.parse_qs(urllib.parse.urlsplit(form.action).query)["state"][0]
    return f"{form.manifest['redirect_url']}?{urllib.parse.urlencode({'code': CODE, 'state': state} | changes)}"


class Browser:
    """Stands in for the user: opens the page and creates the App on GitHub."""

    def __init__(self, visit: Callable[[str], None] | None = None) -> None:
        self.visit = visit or self.create
        self.url = ""
        self.error: BaseException | None = None
        self.done = threading.Event()

    def __call__(self, url: str) -> None:
        self.url = url
        try:
            self.visit(url)
        except BaseException as exc:
            self.error = exc
        finally:
            self.done.set()

    def create(self, url: str) -> None:
        status, _, page = _get(url)
        assert status == 200
        status, _, page = _get(_callback_url(_Form(page)))
        assert status == 200
        assert "Go back to the terminal" in page

    def check(self) -> None:
        """Fail if a step in the browser failed, or if the server is still there."""
        assert self.done.wait(5)
        if self.error:
            raise self.error
        with pytest.raises(OSError):
            _get(self.url)


def _conversion(**changes: Any) -> dict[str, Any]:
    data = {
        "slug": "renamed-by-user",
        "client_id": "Iv23abc",
        "pem": KEY,
        "owner": {"login": "Acme"},
        "client_secret": "client-secret-value",
        "webhook_secret": "webhook-secret-value",
    }
    return data | changes


class GitHub:
    """Stands in for `urlopen`. Gives one answer per request, the last one repeatedly."""

    def __init__(self, *answers: Any) -> None:
        self.answers = list(answers) or [_conversion()]
        self.requests: list[urllib.request.Request] = []

    def __call__(self, request: urllib.request.Request, timeout: float) -> Any:
        if request.get_method() == "GET":  # The check before the App is created.
            assert request.full_url == "https://api.github.com/rate_limit"
            return io.BytesIO(b"{}")
        self.requests.append(request)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, int):
            raise urllib.error.HTTPError(request.full_url, answer, "x", None, io.BytesIO(b"{}"))
        if isinstance(answer, BaseException):
            raise answer
        return io.BytesIO(answer if isinstance(answer, bytes) else json.dumps(answer).encode())


def _create(repo: TargetRepo = ORG_REPO, **kwargs: Any) -> CreatedApp:
    kwargs = {"open_browser": Browser(), "urlopen": GitHub(), "timeout_s": 10} | kwargs
    return create_app(repo, "reviewer", REVIEWER, **kwargs)


def _assert_no_secrets(*texts: str) -> None:
    for text in texts:
        for secret in (KEY_BODY, CODE, "client-secret-value", "webhook-secret-value"):
            assert secret not in text


def _everything_in(exc: BaseException | None) -> str:
    """The traceback, and the attributes of every exception that leads to this one."""
    parts = []
    while exc:
        parts += [*traceback.format_exception(exc), repr(exc.args), repr(vars(exc))]
        exc = exc.__cause__ or exc.__context__
    return "\n".join(parts)


@pytest.mark.parametrize(
    ("repo", "owner", "new_app_url"),
    [
        (ORG_REPO, "Acme", "https://github.com/organizations/acme/settings/apps/new"),
        (USER_REPO, "mona", "https://github.com/settings/apps/new"),
    ],
)
def test_create_app(
    repo: TargetRepo, owner: str, new_app_url: str, capfd: pytest.CaptureFixture[str]
) -> None:
    pages: list[tuple[int, dict[str, str], str]] = []

    def visit(url: str) -> None:
        pages.append(_get(url))
        pages.append(_get(_callback_url(_Form(pages[0][2]))))

    browser, github = Browser(visit), GitHub(_conversion(owner={"login": owner}))
    app = _create(repo, open_browser=browser, urlopen=github)
    browser.check()

    # The page posts the manifest to GitHub, and only the action URL has the state.
    form = _Form(pages[0][2])
    assert re.fullmatch(re.escape(new_app_url) + r"\?state=[\w-]{43}", form.action)
    assert re.fullmatch(r"http://127\.0\.0\.1:\d+/", browser.url)
    redirect_url = f"{browser.url}callback"
    assert form.manifest == build_manifest(repo, "reviewer", REVIEWER, redirect_url)
    for status, headers, _ in pages:
        assert status == 200
        assert headers["Cache-Control"] == "no-store"
        assert "default-src 'none'" in headers["Content-Security-Policy"]
        assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]
        assert not [name for name in headers if name.startswith("Access-Control")]

    (request,) = github.requests
    assert request.get_method() == "POST"
    assert request.full_url == f"https://api.github.com/app-manifests/{CODE}/conversions"
    assert not request.has_header("Authorization")

    # The slug is GitHub's, not the name in the manifest.
    assert (app.role, app.slug, app.client_id) == ("reviewer", "renamed-by-user", "Iv23abc")
    assert app.private_key == KEY
    assert app.bot_login == "renamed-by-user[bot]"

    out, err = capfd.readouterr()
    assert browser.url in out
    assert "ssh" not in out
    assert err == ""
    state = form.action.partition("state=")[2]
    assert state not in out
    _assert_no_secrets(out, repr(app), str(app))


def test_state_is_new_every_time() -> None:
    states = set()

    def visit(url: str) -> None:
        form = _Form(_get(url)[2])
        states.add(form.action)
        _get(_callback_url(form))

    _create(open_browser=Browser(visit))
    _create(open_browser=Browser(visit))
    assert len(states) == 2


def test_bad_requests_do_not_end_the_flow(capfd: pytest.CaptureFixture[str]) -> None:
    statuses = {}

    def visit(url: str) -> None:
        form = _Form(_get(url)[2])
        good = _callback_url(form)
        host = urllib.parse.urlsplit(url).netloc
        port = host.partition(":")[2]
        state = good.partition("state=")[2]
        for name, target, header in [
            ("wrong state", _callback_url(form, state="wrong", code="evil"), None),
            ("non-ASCII state", _callback_url(form, state="é", code="evil"), None),
            ("no state", f"{url}callback?code=evil", None),
            ("bad and good state", f"{url}callback?code=evil&state=x&state={state}", None),
            ("good and bad state", f"{url}callback?code=evil&state={state}&state=x", None),
            ("no code", f"{url}callback?state={state}", None),
            ("two codes", f"{good}&code=evil", None),
            ("rebound host", good, f"evil.example:{port}"),
            ("rebound page", url, f"evil.example:{port}"),
            ("other port", good, "127.0.0.1:1"),
            ("other path", f"{url}favicon.ico", None),
        ]:
            statuses[name] = _get(target, header)[0]
        # A request that makes the handler fail must not print a traceback.
        broken = http.client.HTTPConnection(host, timeout=5)
        broken.request("GET", f"http://[?{state}", headers={"Host": host})
        with pytest.raises(http.client.RemoteDisconnected):
            broken.getresponse()
        # A browser that opens a connection early and closes it, or leaves it idle.
        idle = http.client.HTTPConnection(host)
        idle.connect()
        http.client.HTTPConnection(host).connect()
        statuses["good"] = _get(good)[0]
        idle.close()

    browser, github = Browser(visit), GitHub()
    assert _create(open_browser=browser, urlopen=github).private_key == KEY
    browser.check()
    assert statuses == {
        "wrong state": 400,
        "non-ASCII state": 400,
        "no state": 400,
        "bad and good state": 400,
        "good and bad state": 400,
        "no code": 400,
        "two codes": 400,
        "rebound host": 403,
        "rebound page": 403,
        "other port": 403,
        "other path": 404,
        "good": 200,
    }
    assert [CODE in request.full_url for request in github.requests] == [True]
    out, err = capfd.readouterr()
    assert err == ""
    _assert_no_secrets(out)
    assert "evil" not in out


def test_only_the_first_callback_counts() -> None:
    with app_manifest._CallbackServer(ORG_REPO, "reviewer", REVIEWER) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        try:
            form = _Form(_get(server.url)[2])
            assert _get(_callback_url(form, code="first"))[0] == 200
            assert _get(_callback_url(form, code="second"))[0] == 409
            assert server.code == "first"
        finally:
            server.shutdown()
            thread.join()


def test_state_is_compared_in_constant_time(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []
    real = app_manifest.hmac.compare_digest
    monkeypatch.setattr(
        app_manifest.hmac, "compare_digest", lambda a, b: calls.append((a, b)) or real(a, b)
    )
    _create()
    assert len(calls) == 1


def test_page_escapes_the_manifest() -> None:
    page = app_manifest._start_page(ORG_REPO, "reviewer", {"name": "\"'><script>&amp;"}, "s")
    assert "<script" not in page
    assert _Form(page).manifest == {"name": "\"'><script>&amp;"}


def test_only_loopback_is_bound() -> None:
    with app_manifest._CallbackServer(ORG_REPO, "reviewer", REVIEWER) as server:
        assert server.socket.getsockname()[0] == "127.0.0.1"
        assert not server.allow_reuse_address


def test_timeout_closes_the_server() -> None:
    browser = Browser(lambda url: None)
    start = time.monotonic()
    with pytest.raises(
        AppManifestError, match=r"github\.com/organizations/acme/settings/apps lists"
    ):
        _create(open_browser=browser, timeout_s=0.05)
    assert time.monotonic() - start < 3
    browser.check()


def test_ctrl_c_closes_the_server(monkeypatch: pytest.MonkeyPatch) -> None:
    def interrupted(self: Any) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(app_manifest._CallbackServer, "handle_request", interrupted)
    browser = Browser(lambda url: None)
    with pytest.raises(KeyboardInterrupt):
        _create(open_browser=browser)
    browser.check()


def test_a_browser_that_blocks_does_not_block_the_flow() -> None:
    closed = threading.Event()

    def visit(url: str) -> None:
        browser.create(url)
        closed.wait(5)

    browser = Browser(visit)
    assert _create(open_browser=browser).slug == "renamed-by-user"
    assert not browser.done.is_set()
    closed.set()
    browser.check()


def test_ssh_hint(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("SSH_CONNECTION", "192.0.2.1 1 192.0.2.2 22")
    browser = Browser()
    _create(open_browser=browser)
    port = urllib.parse.urlsplit(browser.url).port
    assert f"ssh -L {port}:127.0.0.1:{port} " in capsys.readouterr().out


@pytest.mark.parametrize("name", ["REVIEWER_APP_CLIENT_ID", "REVIEWER_APP_PRIVATE_KEY"])
def test_existing_app_is_not_replaced(name: str) -> None:
    repo = TargetRepo("acme/widgets", "acme", True, frozenset({name, "WORKER_APP_CLIENT_ID"}))
    browser = Browser()
    with pytest.raises(AppManifestError, match=f"already has {name}\\."):
        _create(repo, open_browser=browser)
    assert browser.url == ""


def test_open_browser(monkeypatch: pytest.MonkeyPatch) -> None:
    opened: list[str] = []
    monkeypatch.setattr(app_manifest.subprocess, "run", lambda args, **_: opened.append(args[-1]))
    for name in ("BROWSER", "DISPLAY", "WAYLAND_DISPLAY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(app_manifest.sys, "platform", "linux")
    app_manifest.open_browser("no display")
    monkeypatch.setenv("DISPLAY", ":0")
    app_manifest.open_browser("display")
    monkeypatch.delenv("DISPLAY")
    monkeypatch.setattr(app_manifest.sys, "platform", "darwin")
    app_manifest.open_browser("mac")
    assert opened == ["display", "mac"]


@pytest.mark.skipif(sys.platform == "win32", reason="needs a script as the browser")
def test_browser_does_not_get_the_output(tmp_path: Path) -> None:
    """With `--json`, stdout has only the JSON, and it ends when init ends."""
    browser, log = tmp_path / "browser", tmp_path / "log"
    browser.write_text(
        f"#!{sys.executable}\nimport os, sys\nprint('noise')\nprint('noise', file=sys.stderr)\n"
        f"open({str(log)!r}, 'a').write(f'{{sys.argv[1]}} {{os.getsid(0)}}')\n"
    )
    browser.chmod(0o755)
    # Python must not run a file from the user's repository.
    (tmp_path / "webbrowser.py").write_text(f"open({str(log)!r}, 'a').write('planted')")
    code = "from recursion_foundry_ci import app_manifest as a; a.open_browser('http://x.invalid/')"
    source = str(Path(app_manifest.__file__).parent.parent)
    with subprocess.Popen(
        [sys.executable, "-c", f"import sys; sys.path[0] = {source!r}; {code}"],
        env={**os.environ, "BROWSER": f"{browser} %s"},
        cwd=tmp_path,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    ) as process:
        assert process.communicate(timeout=60)[0] == b""
    url, session = log.read_text().split()
    # Ctrl-C in the terminal does not reach it.
    assert url == "http://x.invalid/" and int(session) != os.getsid(0)


# ---------------------------------------------------------------------------
# The conversion
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("answer", "problem", "requests"),
    [
        (404, "HTTP 404", 1),
        (422, "HTTP 422", 1),
        (403, "HTTP 403", 1),
        (502, "HTTP 502", 3),
        (urllib.error.URLError("no route"), "no route", 3),
        (TimeoutError(), "TimeoutError", 3),
        (http.client.IncompleteRead(KEY.encode()), "IncompleteRead", 3),
        (KEY.encode(), "unexpected response", 1),
        (_conversion(pem=None), "unexpected response", 1),
        (_conversion(slug=""), "unexpected response", 1),
        ({"pem": KEY}, "unexpected response", 1),
        ([KEY], "unexpected response", 1),
        (KeyboardInterrupt(), "interrupted", 1),
    ],
)
def test_conversion_errors(
    answer: Any, problem: str, requests: int, capfd: pytest.CaptureFixture[str]
) -> None:
    github = GitHub(answer)
    with pytest.raises(AppManifestError) as info:
        _create(urlopen=github)
    assert f"({problem})" in str(info.value)
    assert "https://github.com/organizations/acme/settings/apps" in str(info.value)
    assert len(github.requests) == requests
    _assert_no_secrets(_everything_in(info.value), *capfd.readouterr())


@pytest.mark.parametrize(
    ("error", "problem"),
    [
        (urllib.error.URLError("CERTIFICATE_VERIFY_FAILED"), "CERTIFICATE_VERIFY_FAILED"),
        (urllib.error.HTTPError("", 503, "Service Unavailable", None, None), "503"),
        (TimeoutError(), "TimeoutError"),
    ],
)
def test_unreachable_api_stops_before_the_browser(error: Exception, problem: str) -> None:
    def urlopen(request: urllib.request.Request, timeout: float) -> Any:
        raise error

    browser = Browser()
    with pytest.raises(AppManifestError, match=problem):
        _create(open_browser=browser, urlopen=urlopen)
    assert browser.url == ""


def test_conversion_is_retried() -> None:
    assert _create(urlopen=GitHub(502, TimeoutError(), _conversion())).private_key == KEY


def test_app_in_another_account_is_refused() -> None:
    with pytest.raises(AppManifestError, match="belongs to mallory") as info:
        _create(USER_REPO, urlopen=GitHub(_conversion(owner={"login": "mallory"})))
    assert "https://github.com/settings/apps/renamed-by-user" in str(info.value)
    _assert_no_secrets(_everything_in(info.value))


def test_conversion_over_http() -> None:
    """The same request, sent by the real `urlopen` to a local server."""
    received = []

    class Api(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            received.append((self.path, self.headers["Content-Length"], self.headers["Accept"]))
            self.send_response(201)
            self.end_headers()
            self.wfile.write(json.dumps(_conversion()).encode())

        def log_message(self, *args: Any) -> None:
            pass

    with http.server.HTTPServer(("127.0.0.1", 0), Api) as api:
        thread = threading.Thread(target=api.handle_request, daemon=True)
        thread.start()

        def urlopen(request: urllib.request.Request, timeout: float) -> Any:
            if request.get_method() == "GET":
                return io.BytesIO(b"{}")
            local = f"http://127.0.0.1:{api.server_port}"
            request.full_url = request.full_url.replace("https://api.github.com", local)
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            return opener.open(request, timeout=5)

        assert _create(urlopen=urlopen).private_key == KEY
        thread.join(5)
    assert received == [(f"/app-manifests/{CODE}/conversions", "0", "application/vnd.github+json")]


# ---------------------------------------------------------------------------
# gh
# ---------------------------------------------------------------------------


class Gh:
    """Stands in for `run_gh`. `failures` maps the first two arguments to results."""

    def __init__(self, *, repo: dict[str, Any] | None = None, **names: list[str]) -> None:
        self.repo = {
            "full_name": "acme/widgets",
            "owner": {"login": "acme", "type": "Organization"},
            "permissions": {"admin": True},
            "archived": False,
        } | (repo or {})
        self.names = names
        self.failures: dict[str, list[Any]] = {}
        self.calls: list[tuple[list[str], str]] = []

    def __call__(self, args: list[str], stdin: str) -> subprocess.CompletedProcess[str]:
        self.calls.append((args, stdin))
        command = " ".join(args[:2])
        if self.failures.get(command):
            failure = self.failures[command].pop(0)
            if isinstance(failure, BaseException):
                raise failure
            return subprocess.CompletedProcess(args, 1, "", failure)
        out = ""
        if "/actions/organization-" in args[1]:
            kind = args[1].rpartition("-")[2]
            assert args[2:] == ["--hostname", "github.com", "--paginate", "--jq", f".{kind}[].name"]
            out = "".join(f"{name}\n" for name in self.names.get(f"shared_{kind}", []))
        elif args[0] == "api":
            out = json.dumps(self.repo)
        elif args[1] == "list":
            out = json.dumps([{"name": name} for name in self.names.get(args[0], [])])
        return subprocess.CompletedProcess(args, 0, out, "")


def test_check_repo() -> None:
    gh = Gh(
        variable=["REVIEWER_APP_CLIENT_ID"],
        secret=["REVIEWER_APP_PRIVATE_KEY"],
        shared_variables=["LLM_BASE_URL", "REVIEWER_MODEL"],
        shared_secrets=["LLM_API_KEY"],
    )
    repo = check_repo("acme/old-name", run_gh=gh)
    names = {"REVIEWER_APP_CLIENT_ID", "REVIEWER_APP_PRIVATE_KEY", "LLM_BASE_URL"}
    names |= {"REVIEWER_MODEL", "LLM_API_KEY"}
    assert repo == TargetRepo("acme/widgets", "acme", True, frozenset(names))
    target = ["--repo", "github.com/acme/widgets", "--json", "name"]
    assert gh.calls[:3] == [
        (["api", "repos/acme/old-name", "--hostname", "github.com"], ""),
        (["variable", "list", *target], ""),
        (["secret", "list", *target], ""),
    ]


def test_check_repo_of_a_user() -> None:
    owner = {"login": "mona", "type": "User"}
    gh = Gh(repo={"owner": owner})
    repo = check_repo("mona/widgets", run_gh=gh)
    assert not repo.is_organization
    # GitHub answers them with HTTP 422 if there is no organization.
    assert not any("organization-" in args[1] for args, _ in gh.calls)
    assert repo.apps_url == "https://github.com/settings/apps"


@pytest.mark.parametrize(
    ("repo", "message"),
    [
        ({"permissions": {"admin": False, "push": True}}, "not an admin of acme/widgets"),
        ({"permissions": {}}, "not an admin"),
        ({"archived": True}, "archived"),
    ],
)
def test_check_repo_refuses(repo: dict[str, Any], message: str) -> None:
    with pytest.raises(AppManifestError, match=message):
        check_repo("acme/widgets", run_gh=Gh(repo=repo))


@pytest.mark.parametrize("command", ["api repos/acme/widgets", "variable list", "secret list"])
@pytest.mark.parametrize(
    ("failure", "message"),
    [
        ("please run: gh auth login\n", "please run: gh auth login"),
        (FileNotFoundError(2, "No such file or directory"), r"Install it from https://cli\."),
        ("unknown flag: --json\n\nUsage:  gh variable list [flags]\n", r"too old\. Update it"),
    ],
)
def test_check_repo_gh_problems(command: str, failure: Any, message: str) -> None:
    gh = Gh()
    gh.failures[command] = [failure]
    with pytest.raises(AppManifestError, match=message):
        check_repo("acme/widgets", run_gh=gh)


@pytest.mark.parametrize("name", ["widgets", "a/b/c", "acme/", "--help/x y", "acme/widgets\n"])
def test_check_repo_wants_owner_and_name(name: str) -> None:
    gh = Gh()
    with pytest.raises(AppManifestError, match="owner/name"):
        check_repo(name, run_gh=gh)
    assert gh.calls == []


APP = CreatedApp("worker", "acme-worker", "Iv23abc", KEY)
SET_KEY = ["secret", "set", "WORKER_APP_PRIVATE_KEY", "--repo", "github.com/acme/widgets"]
SET_ID = ["variable", "set", "WORKER_APP_CLIENT_ID", "--repo", "github.com/acme/widgets"]
SET_ID += ["--body", "Iv23abc"]


def test_store_app(capfd: pytest.CaptureFixture[str]) -> None:
    gh = Gh()
    store_app(ORG_REPO, APP, run_gh=gh)
    assert gh.calls == [(SET_KEY, KEY), (SET_ID, "")]
    assert capfd.readouterr() == ("", "")


def test_store_app_retries() -> None:
    gh = Gh()
    gh.failures = {"secret set": ["HTTP 502"], "variable set": ["HTTP 502", "HTTP 502"]}
    store_app(ORG_REPO, APP, run_gh=gh)
    assert [args for args, _ in gh.calls] == [SET_KEY] * 2 + [SET_ID] * 3


@pytest.mark.parametrize(
    ("failures", "problem"),
    [
        (['HTTP 403: cannot set "WORKER_APP_PRIVATE_KEY"\n'] * 3, 'cannot set "WORKER_APP_PR'),
        (["", "", ""], "exit code 1"),
        ([f"bad value {KEY_BODY}!"] * 3, "gh failed"),
        ([FileNotFoundError(2, "No such file or directory")], "Could not run `gh`"),
        ([KeyboardInterrupt()], "interrupted"),
    ],
)
def test_key_that_cannot_be_stored(
    failures: list[Any], problem: str, capfd: pytest.CaptureFixture[str]
) -> None:
    gh = Gh()
    gh.failures["secret set"] = failures
    with pytest.raises(StoreError) as info:
        store_app(ORG_REPO, APP, run_gh=gh)
    message = str(info.value)
    assert problem in message
    assert "https://github.com/organizations/acme/settings/apps/acme-worker " in message
    assert f"gh {' '.join(SET_KEY)} < path/to/private-key.pem\n" in message
    assert f"gh {' '.join(SET_ID)}\n" in message
    _assert_no_secrets(_everything_in(info.value), *capfd.readouterr())
    assert all(KEY_BODY not in " ".join(args) for args, _ in gh.calls)
    assert SET_ID not in [args for args, _ in gh.calls]

    # The caller still has the key, so a second try can work.
    gh.calls.clear()
    store_app(ORG_REPO, APP, run_gh=gh)
    assert gh.calls == [(SET_KEY, KEY), (SET_ID, "")]


def test_client_id_that_cannot_be_stored() -> None:
    gh = Gh()
    gh.failures["variable set"] = ["HTTP 403"] * 3
    with pytest.raises(StoreError, match="is stored, but") as info:
        store_app(ORG_REPO, APP, run_gh=gh)
    assert str(info.value).endswith(f"  gh {' '.join(SET_ID)}")
    assert "secret set" not in str(info.value)


def test_run_gh_passes_the_key_on_stdin(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Run a real process in place of `gh`."""
    monkeypatch.undo()
    fake = tmp_path / "gh"
    fake.write_text('#!/bin/sh\necho "$@$CLICOLOR_FORCE$GH_FORCE_TTY"\ncat >&2\nexit 3\n')
    monkeypatch.setenv("CLICOLOR_FORCE", "1")
    monkeypatch.setenv("GH_FORCE_TTY", "1")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=":")
    result = app_manifest.run_gh(["secret", "set"], KEY)
    assert (result.returncode, result.stdout, result.stderr) == (3, "secret set\n", KEY)

    monkeypatch.setenv("PATH", str(tmp_path / "missing"))
    with pytest.raises(AppManifestError, match="Could not run `gh`"):
        check_repo("acme/widgets")
