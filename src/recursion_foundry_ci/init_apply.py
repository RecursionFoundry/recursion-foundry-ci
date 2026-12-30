"""The command `rf-ci init`: ask the open questions, and carry out the plan (REC-104).

In a terminal, it asks, shows what it will do, and changes GitHub only after a "y". With
`--apply` it never asks, and the option itself is the consent. In every other case it only
reads from GitHub, and writes the files unless there is `--dry-run`.

No value of a secret passes through this module: `gh` asks for it on the terminal, and
`app_manifest` hands the key of a new App to `gh`.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shlex
import subprocess
import threading
from collections.abc import Iterable, Mapping
from dataclasses import fields, replace
from pathlib import Path
from typing import Any, TextIO

from recursion_foundry_ci import init
from recursion_foundry_ci.app_manifest import (
    AppManifestError,
    CreatedApp,
    StoreError,
    TargetRepo,
    app_permissions,
    check_repo,
    create_app,
    default_app_name,
    open_browser,
    setting_names,
    store_app,
)
from recursion_foundry_ci.init import (
    DEFAULT_MODEL,
    MODES,
    PROVIDER,
    TRACKERS,
    UVX_HINT,
    App,
    InitError,
    Options,
    Plan,
    Question,
    Repo,
    make_plan,
    model_providers,
    variable_values,
)

# Exit codes. 2 is wrong usage, from `argparse`.
QUESTIONS_OPEN = 3
INTERRUPTED = 130
# The exit code of `gh` after Ctrl-C at its prompt.
GH_CANCELLED = 2


def run_init(args: argparse.Namespace, inp: TextIO, out: TextIO, err: TextIO) -> int:
    """Run `rf-ci init`, and return its exit code."""
    may_ask = not (args.apply or args.dry_run or args.json) and inp.isatty() and out.isatty()
    # With --json, stdout has only the JSON.
    run = _Run(inp, err if args.json else out, may_ask)
    try:
        status, code = _run_init(run, args)
    except (AppManifestError, InitError, OSError, ValueError, KeyboardInterrupt, EOFError) as exc:
        interrupted = isinstance(exc, (KeyboardInterrupt, EOFError))
        if not run.plan and not interrupted:
            if not args.json:
                raise
            _write_json(out, {"schema": 1, "status": "error", "error": str(exc)})
            return 1
        problem = "Interrupted" if interrupted else str(exc)
        _report_stop(run, problem, apply=args.apply)
        if args.json:
            details = {"schema": 1, "status": "error", "error": problem}
            if run.plan:
                plan = init.to_json(run.plan, run.written, installed=_installed(run.plan))
                command = _resume(run.plan, apply=args.apply)
                details = {**plan, **details, "next_command": command, "applied": run.applied}
            _write_json(out, details)
        return INTERRUPTED if interrupted else 1
    if args.json:
        assert run.plan
        details = init.to_json(run.plan, run.written, installed=_installed(run.plan))
        if args.apply:
            # Once all is done, the next step is to see what a person has left open.
            details["next_command"] += " --dry-run" if status == "applied" else " --apply"
        _write_json(out, {**details, "status": status, "applied": run.applied})
    return code


def _run_init(run: _Run, args: argparse.Namespace) -> tuple[str, int]:
    """Return the status for the JSON, and the exit code."""
    if args.config or args.github_output:
        raise InitError("init does not use --config and --github-output")
    values = {field.name: getattr(args, field.name) for field in fields(Options)}
    given = {k: tuple(v) if isinstance(v, list) else v for k, v in values.items() if v}
    repo = init.inspect_repo(Options(**given), Path.cwd())
    if repo.set_up_branch:
        name = shlex.quote(repo.set_up_branch.removeprefix("origin/"))
        text = (
            f"The branch {repo.set_up_branch} has a set-up that this branch does not have. To go "
            f"on with that one, run `git switch {name}`, or if it is merged, update this branch."
        )
        repo = replace(repo, notes=(*repo.notes, text))
        # Without a mode, a program would get the default one, and not that of the other set-up.
        if "mode" not in given and not run.may_ask:
            raise InitError(f"{text} To make a new set-up on this branch, pass --mode.")
        if "mode" not in given:
            run.say(text)
            if run.ask("Make a new set-up on this branch? (y = yes, Enter = stop)").lower() != "y":
                run.say("Nothing was changed.")
                return "stopped", 1
    if run.may_ask:
        if repo.existing is None:
            run.say("\n".join(repo.notes))
            if run.ask("Go on? (f = only write the files, Enter = stop)").lower() != "f":
                run.say("Nothing was changed. Once this is solved, start again.")
                return "stopped", 1
        given = _ask_mode(run, given, repo)
    given = {"mode": _present_mode(repo)} | given
    if given["mode"] == "full":
        given = {"tracker": _present_tracker(repo)} | given
    options = Options(**given)
    release = init.find_release(options.pin)
    options = init.recall_answers(options, repo, release)
    plan = make_plan(_recall_apps(options, repo), repo, release)

    can_apply = repo.existing is not None
    if args.apply:
        if not can_apply:
            raise InitError(" ".join(["Cannot create anything on GitHub.", *repo.notes]))
        # Those about the Apps to create are answered by creating them.
        if questions := init._to_answer(plan):
            run.plan = replace(plan, questions=questions)
            if not args.json:
                run.say(init.to_text(run.plan, suffix=" --apply"))
            return "questions", QUESTIONS_OPEN
    elif run.may_ask:
        run.draft = plan
        plan = _ask_questions(run, plan)
        if can_apply:
            plan = _ask_variables(run, plan)

    # From here on, `run` knows what to report if something goes wrong.
    if args.apply or (run.may_ask and can_apply and _on_github(_actions(run, plan))):
        run.plan = plan
        run.say(_summary(run, plan))
        answer = "y" if args.apply else _ask_consent(run, plan)
        if answer == "n":
            run.say(f"Nothing was changed. To come back to this, run{UVX_HINT}:\n  {_resume(plan)}")
            return "ready", 1
        if answer == "y":
            _apply(run)
            run.say(_result(run))
            return "applied", 0
    run.plan = None  # As without a terminal, an error is only a message.
    written = () if args.dry_run or plan.questions else init.write_files(plan)
    run.plan, run.written = plan, written
    if not args.json:
        run.say(init.to_text(plan, written, installed=_installed(plan), dry_run=args.dry_run))
    return ("questions", QUESTIONS_OPEN) if plan.questions else ("ready", 0)


def _write_json(out: TextIO, data: dict[str, Any]) -> None:
    out.write(json.dumps(data, indent=2) + "\n")


class _Run:
    """The conversation with the user, and a record of what was done."""

    def __init__(self, inp: TextIO, out: TextIO, may_ask: bool) -> None:
        self.inp = inp
        self.out = out
        self.may_ask = may_ask
        self.draft: Plan | None = None  # With the answers so far.
        self.plan: Plan | None = None  # Kept up to date while it is carried out.
        self.applied: list[dict[str, str]] = []
        self.written: tuple[str, ...] = ()
        self.unsure = ("", "")  # What is being changed right now.

    def say(self, text: str) -> None:
        # Names of jobs and messages of `gh` may contain control characters.
        lines = text.rstrip("\n").split("\n")
        self.out.write("".join(f"{init._escape(line)}\n" for line in lines))
        self.out.flush()

    def ask(self, prompt: str) -> str:
        self.out.write(f"{prompt} ")
        self.out.flush()
        line = self.inp.readline()
        if not line:
            raise EOFError
        return line.strip()

    def confirm(self, prompt: str) -> bool:
        """Ask a question that Enter answers with yes. Never use it for the consent."""
        while (answer := self.ask(f"{prompt} [Y/n]").lower()) not in ("", "y", "yes", "n", "no"):
            self.say("Please answer y or n.")
        return answer in ("", "y", "yes")

    def gh(self, args: list[str], stdin: str = "") -> subprocess.CompletedProcess[str]:
        """Run a `gh` command that changes GitHub, and record it. Its form: KIND VERB NAME."""
        self.unsure = (args[0], args[2])
        result = init.run_gh(args, stdin)
        self.unsure = ("", "")
        if not result.returncode:
            self.done(args[0], args[2])
        return result

    def done(self, kind: str, name: str) -> None:
        self.exists(kind, name)
        self.record(kind, name)

    def exists(self, kind: str, name: str) -> None:
        """Note in the plan that this is on GitHub now."""
        assert self.plan
        assert self.plan.repo.existing is not None and self.plan.repo.labels is not None
        repo = self.plan.repo
        if kind == "label":
            repo = replace(repo, labels=repo.labels | {name.lower()})
        else:
            repo = replace(repo, existing=repo.existing | {name})

        def updated(settings: Iterable[init.Setting]) -> tuple[init.Setting, ...]:
            return tuple(replace(s, is_set=s.name in repo.existing) for s in settings)

        self.plan = replace(
            self.plan,
            repo=repo,
            labels=tuple(
                replace(x, exists=x.name.lower() in repo.labels) if x.where == "github" else x
                for x in self.plan.labels
            ),
            variables=updated(self.plan.variables),
            secrets=updated(self.plan.secrets),
        )

    def record(self, kind: str, name: str) -> None:
        if (entry := {"kind": kind, "name": name}) not in self.applied:
            self.applied.append(entry)
            self.say(f"  Done: {kind} {name}")


# ---------------------------------------------------------------------------
# Questions
# ---------------------------------------------------------------------------


def _ask_mode(run: _Run, given: dict[str, Any], repo: Repo) -> dict[str, Any]:
    run.say("rf-ci init sets up the loop here. It changes nothing on GitHub before you agree.")
    for field, text, choices in (
        ("mode", "What should the loop do?", MODES),
        ("tracker", "Where are the issues?", TRACKERS),
    ):
        if field in given or (field == "tracker" and given["mode"] != "full"):
            continue
        run.say(f"\n{text}")
        default = _present_mode(repo) if field == "mode" else _present_tracker(repo)
        names = tuple(choices)
        for number, name in enumerate(names, 1):
            run.say(f"  {number}. {name}: {choices[name]}")
        while (answer := _pick(run.ask(f"Number (Enter = {default}):"), names)) not in names:
            if not answer:
                answer = default
                break
            run.say(f"Please enter a number from 1 to {len(names)}.")
        given = {**given, field: answer}
    return given


def _present_mode(repo: Repo) -> str:
    """The mode whose files are in the repository, for example after an earlier run."""
    present = {path.name for path in init.workflow_files(repo.root)}
    for mode in reversed(MODES):
        if init._templates(mode).keys() - {init.POLLER} <= present:
            return mode
    return Options.mode


def _present_tracker(repo: Repo) -> str:
    config = repo.root / init.DEFAULT_CONFIG_FILENAME
    text = init._read(config) if config.is_file() else ""
    return init.answers_in_config(text).get("tracker", Options.tracker)


def _pick(answer: str, candidates: tuple[str, ...]) -> str:
    """Turn the number of a candidate into the candidate. Leave everything else as it is."""
    if re.fullmatch("[0-9]{1,3}", answer) and 1 <= int(answer) <= len(candidates):
        return candidates[int(answer) - 1]
    return answer


def _ask_questions(run: _Run, plan: Plan) -> Plan:
    """Ask until nothing is open, except the logins of the Apps that init will create."""
    to_create: set[str] = set()
    while question := next((q for q in plan.questions if q.field not in to_create), None):
        app = next((a for a in plan.apps if question.field == f"{a.role}_login"), None)
        if app and app.can_create:
            title = app.role.title()
            run.say(f"\nDo you have a {title} App for this repository already?")
            answer = run.ask(
                f"Its login, such as acme-{app.role}[bot] (Enter = no, create one with me):"
            )
            if not answer:
                to_create.add(question.field)
                continue
        else:
            answer = _ask_question(run, plan, question)
        plan = _answer(run, plan, question.field, answer)
    return plan


def _ask_question(run: _Run, plan: Plan, question: Question) -> str | tuple[str, ...]:
    run.say(f"\n{question.text}")
    skipped = {check.name for check in plan.ci.checks if check.may_be_skipped}
    for number, name in enumerate(question.candidates, 1):
        is_skipped = question.field == "check" and name in skipped
        note = " (may be skipped, and then counts as green)" if is_skipped else ""
        run.say(f"  {number}. {name}{note}")
    count = len(question.candidates)
    if not isinstance(getattr(plan.options, question.field), tuple):
        hint = "Number" if count else "Answer"
        while not (answer := _pick(run.ask(f"{hint}:"), question.candidates)):
            run.say("This needs an answer.")
        return answer
    answers: list[str] = []
    hint = "Numbers, such as 1,2, or one name:" if count else "Name:"
    while True:
        answer = run.ask("One more (Enter = that is all):" if answers else hint)
        # Only numbers can be a list, because the name of a check can contain every character.
        if count and re.fullmatch("[0-9]+([ ,]+[0-9]+)*", answer):
            picked = [_pick(number, question.candidates) for number in re.split("[ ,]+", answer)]
            if set(picked) <= set(question.candidates):
                answers += picked
            else:
                run.say(f"Please enter numbers from 1 to {count}.")
        elif answer:
            answers.append(answer)
        elif answers:
            return tuple(answers)
        else:
            run.say("This needs an answer.")


def _answer(run: _Run, plan: Plan, field: str, value: str | tuple[str, ...]) -> Plan:
    """Plan again with this answer. If it is wrong, say why, and return the old plan."""
    try:
        plan = make_plan(replace(plan.options, **{field: value}), plan.repo, plan.release)
    except InitError as exc:
        run.say(f"That does not work: {exc}")
    run.draft = plan
    return plan


def _ask_variables(run: _Run, plan: Plan) -> Plan:
    new = {setting_names(app.role)[0] for app in _new_apps(plan)}
    providers = model_providers(plan.repo.root)
    prefix = f"{providers[0]}/" if len(providers) == 1 else ""
    first_model = DEFAULT_MODEL if PROVIDER in providers else ""
    for setting in plan.variables:
        if setting.is_set or setting.name in new:
            continue
        if setting.name == "AGENT_MODEL" and "REVIEWER_MODEL" in (plan.repo.existing or ()):
            first_model = _reviewer_model(plan)
        while setting.name not in (values := variable_values(plan.options)):
            is_model = setting.name.endswith("_MODEL")
            default = values.get("REVIEWER_MODEL", first_model) if is_model else ""
            hint = f"{default}, if your endpoint has it" if default else "later"
            run.say(f"\n{setting.name}: {setting.purpose}")
            answer = run.ask(f"Value (Enter = {hint}):") or default
            if not answer:
                break
            if is_model:
                answer = prefix + answer.removeprefix(prefix)
            variables = (*plan.options.variable, f"{setting.name}={answer}")
            plan = _answer(run, plan, "variable", variables)
    return plan


def _reviewer_model(plan: Plan) -> str:
    """The value on GitHub, or "" if it is unknown or init would not accept it."""
    with contextlib.suppress(AppManifestError, InitError):
        path = f"repos/{plan.repo.full_name}/actions/variables/REVIEWER_MODEL"
        model = init._gh_api(path, "--jq", ".value").strip()
        init._check_models(Options(variable=(f"AGENT_MODEL={model}",)), plan.repo)
        return model
    return ""


# ---------------------------------------------------------------------------
# What will be done
# ---------------------------------------------------------------------------


def _new_apps(plan: Plan) -> tuple[App, ...]:
    return tuple(app for app in plan.apps if app.login is None and app.can_create)


def _actions(run: _Run, plan: Plan) -> list[tuple[str, str]]:
    """What init will do, in this order, as kind and name.

    The Apps come after a few other changes, so that an App is only created once `gh` has
    shown that it can change the repository.
    """
    values = variable_values(plan.options)
    actions = [("variable", s.name) for s in plan.variables if not s.is_set and s.name in values]
    actions += [("label", x.name) for x in plan.labels if x.where == "github" and not x.exists]
    actions += [("app", app.role) for app in _new_apps(plan)]
    if run.may_ask:
        created = _created(plan)
        actions += [("permissions", role) for role in _missing_permissions(plan)]
        actions += [
            ("installation", app.role)
            for app in plan.apps
            if app in _new_apps(plan)
            or (app.role in created and not created[app.role].get("installed"))
        ]
        actions += [("secret", s.name) for s in plan.secrets if _gh_can_ask(s)]
    return actions + [("file", file.path) for file in plan.files if file.action == "create"]


def _on_github(actions: list[tuple[str, str]]) -> bool:
    return any(kind != "file" for kind, _ in actions)


def _gh_can_ask(secret: init.Setting) -> bool:
    """Whether the prompt of `gh` can take it. It takes one line, and a key has many."""
    return not secret.is_set and not secret.name.endswith("_APP_PRIVATE_KEY")


def _summary(run: _Run, plan: Plan) -> str:
    options, repo = plan.options, plan.repo
    names: dict[str, list[str]] = {}
    for kind, name in _actions(run, plan):
        names.setdefault(kind, []).append(name)
    values = variable_values(options)
    lines = [
        "",
        f"Set-up of recursion-foundry-ci v{plan.release.version} for {repo.full_name}",
        f"  Mode: {options.mode} ({MODES[options.mode]})",
    ]
    if options.mode == "full":
        lines.append(f"  Issues from: {TRACKERS[options.tracker]}")
    lines.append(f"  Checks that must be green before a review: {', '.join(plan.required_checks)}")
    if plan.notes:
        lines += ["", "Notes", *(f"  - {note}" for note in plan.notes)]
    if _on_github(_actions(run, plan)):
        lines += ["", f"On GitHub, in {repo.full_name}, init will"]
    for name in names.get("variable", ()):
        lines.append(f"  - set the variable {name} to {values[name]}")
    if labels := names.get("label"):
        lines.append(f"  - create the labels {', '.join(labels)}")
    for app in _new_apps(plan):
        permissions = ", ".join(f"{name}: {level}" for name, level in app.permissions.items())
        lines += [
            f"  - create the {app.role.title()} App {app.suggested_name} with you in the browser, "
            "and store its client ID and key",
            f"    ({permissions})",
        ]
    if roles := names.get("permissions"):
        lines.append(f"  - open the page to give the App more permissions: {', '.join(roles)}")
    if roles := names.get("installation"):
        lines.append(f"  - open the page to install the App: {', '.join(roles)}")
    if secrets := names.get("secret"):
        lines.append(f"  - let `gh` ask you for the secrets {', '.join(secrets)}")
    if files := names.get("file"):
        lines += ["", f"In {repo.root}, init will write"]
        lines += [f"  - {init.describe_file(path)}" for path in files]
    return "\n".join([*lines, "", "Nothing that exists is replaced."])


def _ask_consent(run: _Run, plan: Plan) -> str:
    """Return "y" for everything, "f" for only the files, or "n". Enter means no."""
    # Without the logins there is no config to write.
    only_files = "" if plan.questions else ", f = only write the files"
    prompt = f"Change {plan.repo.full_name} now? (y = yes{only_files}, Enter = no)"
    answers = {"y": "y", "yes": "y", "n": "n", "no": "n", "": "n"}
    if only_files:
        answers["f"] = "f"
    while (answer := run.ask(prompt).lower()) not in answers:
        run.say("Please answer with one of these.")
    return answers[answer]


# ---------------------------------------------------------------------------
# Doing it
# ---------------------------------------------------------------------------


def _apply(run: _Run) -> None:
    """Carry out the plan. What is done stays, whatever happens later."""
    plan = run.plan
    assert plan
    run.say("")
    target = check_repo(plan.repo.full_name, run_gh=init.run_gh)
    # Someone may have set more since the plan was made.
    for name in target.existing:
        run.exists("variable or secret", name)
    values = variable_values(plan.options)
    to_repo = ["--repo", f"github.com/{target.full_name}"]
    for setting in plan.variables:
        if setting.name in values and setting.name not in target.existing:
            body = ["--body", values[setting.name]]
            _change(run, ["variable", "set", setting.name, *to_repo, *body])
    for label in plan.labels:
        if label.where == "github" and not label.exists:
            details = ["--color", label.color, "--description", label.description]
            # Without --force, this never changes a label.
            _change(run, ["label", "create", label.name, *to_repo, *details])
    actions = _actions(run, plan)
    for app in plan.apps:
        if ("app", app.role) in actions:
            _create_app(run, target, app)
        if ("permissions", app.role) in actions:
            _add_permissions(run, app)
        if ("installation", app.role) in actions:
            _install_app(run, app.role)
    secrets = [s for s in plan.secrets if _gh_can_ask(s) and s.name not in target.existing]
    if run.may_ask and secrets and _gh_asks(run):
        run.say(
            "\nFor each secret, `gh` asks for the value, and init does not see it. To skip one "
            "there, press Ctrl-C.\nDo not press only Enter, because `gh` may then store an empty "
            "value."
        )
        for secret in secrets:
            _let_gh_ask(run, secret, to_repo)
    # Now with the logins of the new Apps.
    run.plan = make_plan(run.plan.options, run.plan.repo, run.plan.release)
    written = init.write_files(run.plan)
    run.written = written


def _change(run: _Run, args: list[str]) -> None:
    result = run.gh(args)
    if not result.returncode:
        return
    if args[0] == "label" and "already exists" in result.stderr:
        return run.exists(args[0], args[2])
    problem = result.stderr.strip() or f"exit code {result.returncode}"
    raise InitError(f"`gh {' '.join(args[:3])}` failed: {problem}")


def _create_app(run: _Run, target: TargetRepo, app: App) -> None:
    assert run.plan
    repo = run.plan.repo
    # Find out now whether this can be written, and not when there is an App to remember.
    _remember(repo, app.role, {})
    run.say("")
    run.unsure = ("app", app.role)
    try:
        created = create_app(
            target, app.role, app.permissions, say=run.say, open_browser=open_browser
        )
    except AppManifestError:
        run.unsure = ("", "")  # The message says what to do about the App.
        raise
    # At once, so that no later run creates this App again.
    known_app = {"login": created.bot_login, "client_id": created.client_id}
    known_app |= {"permissions": app.permissions, "installed": False}
    _remember(repo, app.role, known_app)
    options = _with_app(run.plan.options, app.role, created.bot_login, created.client_id)
    known = replace(app, login=created.bot_login, can_create=False, suggested_name="")
    run.plan = replace(
        run.plan,
        options=options,
        apps=tuple(known if a.role == app.role else a for a in run.plan.apps),
        questions=tuple(q for q in run.plan.questions if q.field != f"{app.role}_login"),
    )
    run.unsure = ("", "")
    try:
        _store_app(run, target, created)
    finally:
        # Only now, because nothing may come between the key and its place.
        run.record("app", created.slug)
        run.say(f"  Its login is {created.bot_login}")


def _store_app(run: _Run, target: TargetRepo, created: CreatedApp) -> None:
    while True:
        try:
            return store_app(target, created, run_gh=run.gh)
        except StoreError as exc:
            if not run.may_ask:
                raise
            run.say(f"\n{exc}\n")
            if not run.confirm("Try again now? init forgets the key when it ends."):
                raise InitError(
                    f"Not all settings of the App {created.slug} are stored, see above. To start "
                    "with a new App instead, delete this one."
                ) from None


def _add_permissions(run: _Run, app: App) -> None:
    """GitHub does not let anyone but the user change the permissions of an App."""
    assert run.plan and app.login
    repo = run.plan.repo
    missing = _missing_permissions(run.plan)[app.role]
    url = f"{repo.apps_url}/{app.login.removesuffix('[bot]')}/permissions"
    text = (
        f"\nThe {app.role.title()} App needs more permissions: open {url}\n"
        f"Set {', '.join(f'{name}: {level}' for name, level in missing.items())}, and save.\n"
        "If the App is installed, also accept the change there: "
        f'https://github.com/{repo.full_name}/settings/installations, then "Configure"'
    )
    if _open_page(run, url, text):
        _remember(repo, app.role, {"permissions": app.permissions})


def _install_app(run: _Run, role: str) -> None:
    assert run.plan
    repo = run.plan.repo
    login = getattr(run.plan.options, f"{role}_login")
    url = f"https://github.com/apps/{login.removesuffix('[bot]')}/installations/new"
    text = (
        f"\nInstall the {role.title()} App: open {url}\n"
        f'Choose "Only select repositories", then {repo.full_name}, and click "Install".\n'
        f"It is then listed at https://github.com/{repo.full_name}/settings/installations"
    )
    if _open_page(run, url, text):
        _remember(repo, role, {"installed": True})


def _open_page(run: _Run, url: str, text: str) -> bool:
    """Open a page of GitHub. Return whether the user has done there what `text` says."""
    run.say(text)
    # In a thread, because some browsers block until they are closed.
    threading.Thread(target=open_browser, args=(url,), daemon=True).start()
    while answer := run.ask("Press Enter when that is done (or type: later)"):
        if answer.lower() == "later":
            return False
    return True


def _gh_asks(run: _Run) -> bool:
    """Whether `gh` asks for a secret. If not, it waits for input without hiding it."""
    if init.run_gh(["config", "get", "prompt"], "").stdout.strip() != "disabled":
        return True
    run.say("\n`gh` is set not to ask. To change that: gh config set prompt enabled")
    return False


def _let_gh_ask(run: _Run, secret: init.Setting, to_repo: list[str]) -> None:
    run.say(f"\n{secret.name}: {secret.purpose}")
    # Enter means no, so that pressing it twice does not store an empty value.
    while run.ask("Set it now? (y = yes, Enter = later)").lower() in ("y", "yes"):
        run.unsure = ("secret", secret.name)
        code = gh_on_terminal(["secret", "set", secret.name, *to_repo])
        run.unsure = ("", "")
        if not code:
            return run.done("secret", secret.name)
        run.say("`gh` did not store it.")
        if code == GH_CANCELLED:
            return None
    return None


def gh_on_terminal(args: list[str]) -> int:
    """Run `gh` with the user's terminal, so that only `gh` sees what they type."""
    # With this variable, `gh` would wait for input without hiding it.
    env = {name: value for name, value in os.environ.items() if name != "GH_PROMPT_DISABLED"}
    return subprocess.run(["gh", *args], env=env, check=False).returncode


# ---------------------------------------------------------------------------
# What is known about the Apps from an earlier run
# ---------------------------------------------------------------------------


def _memory_file(repo: Repo) -> Path:
    # In the folder that git never commits, and that all worktrees share.
    folder = init._git(repo.root, "rev-parse", "--git-common-dir", problem="No git folder")
    return repo.root / folder / "rf-ci-init.json"


def _load_memory(repo: Repo) -> dict[str, Any]:
    path = _memory_file(repo)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        for apps in data.values():
            for app in apps.values():
                if app and not (
                    isinstance(app["login"], str) and isinstance(app["client_id"], str)
                ):
                    raise TypeError
    except FileNotFoundError:
        return {}
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise InitError(f"{path} is damaged. It has the logins of Apps that init created.") from exc
    return data


def _remembered(repo: Repo) -> dict[str, dict[str, Any]]:
    """The Apps that init created for this repository, by role."""
    return {role: app for role, app in _load_memory(repo).get(repo.full_name, {}).items() if app}


def _remember(repo: Repo, role: str, values: Mapping[str, Any]) -> None:
    path = _memory_file(repo)
    data = _load_memory(repo)
    apps = data.setdefault(repo.full_name, {})
    apps[role] = {**apps.get(role, {}), **values}
    # Replaced as a whole, so that an interruption does not damage it.
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def _created(plan: Plan) -> dict[str, dict[str, Any]]:
    """What is remembered of the Apps in this plan. The user may use others by now."""
    logins = {app.role: app.login for app in plan.apps}
    known = _remembered(plan.repo)
    return {role: app for role, app in known.items() if app["login"] == logins.get(role)}


def _missing_permissions(plan: Plan) -> dict[str, dict[str, str]]:
    """What the Apps lack, by role, for example since the mode is another one."""
    missing = {}
    created = _created(plan)
    for app in plan.apps:
        has = created.get(app.role, {}).get("permissions", app.permissions)
        lacks = {k: v for k, v in app.permissions.items() if has.get(k) not in (v, "write")}
        if lacks:
            missing[app.role] = lacks
    return missing


def _installed(plan: Plan) -> frozenset[str]:
    """The Apps that need nothing more from the user."""
    installed = {role for role, app in _created(plan).items() if app.get("installed")}
    return frozenset(installed - _missing_permissions(plan).keys())


def _recall_apps(options: Options, repo: Repo) -> Options:
    """Add the logins of Apps that exist already, as far as they can be found."""
    known = _remembered(repo)
    for role in app_permissions(options.mode):
        login = getattr(options, f"{role}_login")
        app = known.get(role, {})
        name = setting_names(role)[0]
        if repo.existing is not None and name in repo.existing:
            if not login and (found := _find_login(repo, role, app)):
                options = replace(options, **{f"{role}_login": found})
        elif app and login in ("", app["login"]):
            if _is_gone(repo, role, app["login"]):  # The config may still have it.
                options = replace(options, **{f"{role}_login": ""})
            else:
                options = _with_app(options, role, app["login"], app["client_id"])
    return options


def _is_gone(repo: Repo, role: str, login: str) -> bool:
    """Whether the user has deleted this App, for example because its key was not stored."""
    if repo.existing is None or setting_names(role)[1] in repo.existing:
        return False
    try:
        init._gh_api(f"apps/{login.removesuffix('[bot]')}", "--jq", ".client_id")
    except AppManifestError as exc:
        return "HTTP 404" in str(exc)
    return False


def _with_app(options: Options, role: str, login: str, client_id: str) -> Options:
    name = setting_names(role)[0]
    others = tuple(item for item in options.variable if not item.startswith(f"{name}="))
    return replace(options, **{f"{role}_login": login}, variable=(*others, f"{name}={client_id}"))


def _find_login(repo: Repo, role: str, app: Mapping[str, Any]) -> str:
    """Return the login of the App that the client ID on GitHub belongs to, or "".

    GitHub cannot look up an App by its client ID, but it shows the client ID of an App.
    """
    with contextlib.suppress(AppManifestError):
        name = setting_names(role)[0]
        path = f"repos/{repo.full_name}/actions/variables/{name}"
        client_id = init._gh_api(path, "--jq", ".value").strip()
        if app and app["client_id"] == client_id:
            return app["login"]
        slug = default_app_name(repo.full_name, role).lower()
        if init._gh_api(f"apps/{slug}", "--jq", ".client_id").strip() == client_id:
            return f"{slug}[bot]"
    return ""


# ---------------------------------------------------------------------------
# What was done
# ---------------------------------------------------------------------------


def _resume(plan: Plan, *, apply: bool = False) -> str:
    # In a terminal, init asks the open questions again, and --apply creates the Apps.
    return init.next_command(replace(plan, questions=())) + (" --apply" if apply else "")


def _result(run: _Run) -> str:
    assert run.plan
    lines = ["", f"{run.plan.repo.full_name} is set up as far as init can do it."]
    lines += [f"  Written: {init.describe_file(path)}" for path in run.written]
    lines += ["", "What is left to do"]
    lines += init.step_lines(init.steps_left(run.plan, _installed(run.plan)))
    return "\n".join(lines)


def _report_stop(run: _Run, problem: str, *, apply: bool) -> None:
    lines = ["", f"Stopped: {problem}"]
    if not run.plan:
        lines.append("Nothing was changed.")
        if run.draft:
            lines += [f"To go on with your answers, run{UVX_HINT}:", f"  {_resume(run.draft)}"]
        run.say("\n".join(lines))
        return

    def listed(items: Iterable[tuple[str, str]]) -> str:
        return ", ".join(f"{kind} {name}" for kind, name in items)

    done = [(entry["kind"], entry["name"]) for entry in run.applied]
    lines.append(f"Done, and it stays: {listed(done) or 'nothing'}")
    kind, name = run.unsure
    if kind == "app":
        lines.append(
            f"If {run.plan.repo.apps_url} lists a new {name.title()} App, delete it there first. "
            "Its key is lost."
        )
    elif kind:
        lines.append(f"Perhaps done: {kind} {name}. The next run finds out.")
    not_done = _actions(run, run.plan)
    for app in run.plan.apps:
        key = setting_names(app.role)[1]
        if app.login and key not in (run.plan.repo.existing or ()):
            not_done.insert(0, ("secret", key))
    if not_done := [action for action in not_done if action != run.unsure]:
        lines.append(f"Not done: {listed(not_done)}")
    lines += [f"To go on, run{UVX_HINT}:", f"  {_resume(run.plan, apply=apply)}"]
    run.say("\n".join(lines))
