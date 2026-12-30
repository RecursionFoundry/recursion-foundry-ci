---
name: rf-ci-setup
description: Sets up recursion-foundry-ci (rf-ci) in a GitHub repository with `rf-ci init`, together with a person who creates the GitHub Apps and stores the secrets. Use when asked to install, set up or finish setting up rf-ci or recursion-foundry-ci, or automated pull request reviews with it.
license: MIT
compatibility: Needs git, gh (signed in), uv, internet access, and a person with a browser on this computer.
---

# Set up recursion-foundry-ci

`rf-ci init` does the work and explains every step itself. You run it, ask the person what only they can decide, and hand over what only they can do.

## Rules

- **Secrets never pass through you.** Do not ask for a key, token or `.pem` file, read one from a file or the environment, or put one in a command. If the person pastes one into the chat, do not use it. Ask them to revoke it and store a new one, even if the old one is stored already.
- **The person decides** the mode, the model and its endpoint (they cost money), whether agents get write access, and when to merge. Do not pick for them.
- **`--apply` does not ask before it changes GitHub.** Use it only after the person has agreed to the plan.
- **Remove or change existing files only if the person says so.**

## 1. Check

Work in the person's clone, on an up-to-date default branch.

```bash
gh auth status
uvx --from recursion-foundry-ci@latest rf-ci init --help
grep -rn 'recursion-foundry-ci/.github/workflows/reusable-' .github/workflows
```

- `gh` is not signed in: the person runs `gh auth login` in their own terminal.
- The help does not list `--apply`: this version is too old for this skill. Stop.
- `grep` finds something: there is a set-up already. `init` can finish one, but not update it. If it pins a version older than v0.4.1, stop: it has a security hole. Update it first with the [notes of v0.5.0](https://github.com/RecursionFoundry/recursion-foundry-ci/releases/tag/v0.5.0).
- You run in the cloud or in a container, so the person's browser cannot open `127.0.0.1` here: ask them to run `uvx --from recursion-foundry-ci@latest rf-ci init` in a terminal on their computer instead. It asks them everything. Go on with step 6.

## 2. Ask

Ask all of this at once:

1. **Which mode?**
   - `review-only`: an agent reviews pull requests. It cannot push. Good to start with.
   - `standalone-review`: a second agent also fixes failing CI and review comments. It gets write access to the code.
   - `full`: that agent also turns issues into pull requests. Are the issues in GitHub, Linear or Jira?
2. **Which model, at which OpenAI-compatible endpoint?** You need the URL, the model's name there, and how many tokens of context and of output it allows. A second agent needs one too, which can be the same. You do not need the key, but it should have a spending limit: [what a set-up costs](https://github.com/RecursionFoundry/recursion-foundry-ci#choose-a-set-up).
3. **Are there GitHub Apps for this already?** Usually not. Then `init` creates them. If there are, ask for the login and client ID of each. The person stores its private key in step 5.

## 3. Plan

```bash
uvx --from recursion-foundry-ci@latest rf-ci init --dry-run --json --mode <mode> \
  --variable LLM_BASE_URL=<url> --variable REVIEWER_MODEL=litellm/<model>
```

Except for `review-only`, add `--variable AGENT_MODEL=litellm/<model>`. For `full`, add `--tracker`.

- **`questions`** (exit code 3): answer each with its `option`, and run this again. Ask the person if the repository does not settle it, above all which checks must be green (`--check`).
- **`--reviewer-login` and `--worker-login` stay open** if the Apps do not exist yet. That is fine: go on when only these are left.
- **A question mentions `LINEAR_API_KEY` or `JIRA_API_TOKEN`:** do not ask for them. Ask the person for the account ID and the state.
- **`notes`:** read all. If one of them, or `error`, says that GitHub could not be asked, or that the account is not an admin, stop until the person has solved it. Do not work around it with other options.
- **`error` says that files are in the way:** show the person which, and what they do. They decide.
- **`purpose`** in `variables` and `secrets`: tell the person now what concerns them. If the model's limits are too low, declare them in `.opencode/opencode.ci.template.json`, as the linked section shows, and run this again: `init` adds the agents that the folder needs.
- **`left`:** ignore it for now. It also lists what `--apply` will do.

Then show the person the plan in short: mode, required checks, variables, labels, Apps with their `suggested_name` and permissions, files, and the notes. Ask whether you may change GitHub now.

## 4. Apply

Run the same command with `--apply` instead of `--dry-run`, **in the background**. It waits up to 30 minutes for each App, so no time limit of your tools may stop it.

```bash
log=$(mktemp -d); echo "$log"
nohup uvx --from recursion-foundry-ci@latest rf-ci init --apply --json <options> \
  > "$log/result.json" 2> "$log/progress.txt" < /dev/null &
```

Remember the printed path. Within seconds, `progress.txt` there shows an address on `http://127.0.0.1`. Send it to the person, and say:

- Open it in a browser on this computer. It may have opened by itself.
- Sign in to GitHub as the owner of the repository, or as an owner of its organization.
- Create the App there. Change nothing but the name, and that only if it is taken. Then tell you.

Do not open the page yourself. Read on every few seconds or, if you must end your turn to talk, when the person answers. **Every mode but `review-only` has two Apps:** the second address appears after the first App is created.

It has ended when `result.json` has content, or the process is gone. Do not stop it before: the key of a new App would be lost.

- `"status": "applied"`: go on.
- `"status": "questions"`: nothing was changed. Go back to step 3.
- `"status": "error"`: what is done stays. Solve what `error` says, or let the person do it if it is about a key. Then run the same command again, or `next_command` if there is one (after `uvx --from recursion-foundry-ci@latest`, and with `--json`). It goes on where it stopped. If the last lines of `progress.txt` say to delete an App, the person does that first.
- `result.json` is empty: `progress.txt` may say why. If something stopped the process, run the same command again. If the person had created an App, but `progress.txt` has no `Done: app` for it, they delete that App first.

## 5. Hand over

`left` in `result.json` has the open steps, with commands and links. Give the person theirs in one list, with the text of each step:

- **`app`:** install the App, on this repository only.
- **`secret`:** they run the command in their own terminal, not through you. `gh` asks for the value there. Pressing only Enter can store an empty one, and step 6 would not notice. The keys of Apps that `init` created are stored already. For other Apps, the command reads a `.pem` file, which they delete afterwards.
- **`repository-setting`:** they check it on GitHub. Without `allow-pull-request-target`, no review starts in a public repository.

You can do `variable`, `files`, and `label` if it has a command. `init` never changes a variable that is set: to change one later, use `gh variable set`. For `files`, pass on what the text says about the person's own agents, commit on a new branch, and open a pull request if they agree. **They merge it, after the check in step 6.** If `.opencode/` has plugins, their packages must be in `.opencode/node_modules/`.

## 6. Check

When the person has done the rest, run the command of step 3 again. In `left`, no `secret` or `variable` may remain, and no `label` with a command. The others can stay, because `init` cannot see whether they are done: ask the person.

Once the files are merged, do what `after_merge` says with one pull request, if the person agrees. If none is open, offer to make a small one. With a second agent, give it a failing test and only the label `ai-pr`, to see both at work. Then look at it:

```bash
gh run list
gh pr view <number> --json labels,reviews,comments
```

- **Which run?** PR Auto Review (W2) is the review. With a second agent, CI Review Gate (W5) comes first, when CI has ended. A `skipped` W2 is normal, because every label starts it.
- **No run, one that waits for long, `needs-human`, or a comment about checks:** see [If Something Goes Wrong](https://github.com/RecursionFoundry/recursion-foundry-ci#if-something-goes-wrong).

You are done when the App has reviewed the pull request. Until then, tell the person what is still open. At the end, tell them that `ai-pr` starts a review, `ai-approved` means ready to merge, `needs-human` means that it is their turn, and only they merge.
