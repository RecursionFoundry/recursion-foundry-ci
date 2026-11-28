---
name: batch-fix
description: Enforces disciplined test iteration — batch all fixture/callsite updates before running tests, commit the moment primary tests pass, and use targeted runs for debugging. Use whenever iterating on test fixes after refactoring a shared API, schema, or helper.
---

# Batch-Fix

## When to use this skill

- You refactored a shared function, class, schema, or CLI flag across multiple modules or test files.
- You are about to run tests for the first time after a cross-cutting change.
- A test failure exposes a pattern that likely repeats across multiple test files.

## Rules

### Rule 1: Batch before you test

**Search for every affected callsite and test fixture across the repository before running tests.**

Avoid serial-discovery loops (fix one file → run full suite → discover the next broken file → repeat). Use `rg` or `grep` to enumerate every matching reference and update them in one batch:

```bash
# GOOD — find every affected test/module first, then fix in one pass
rg "old_symbol_name" src/ tests/

# BAD — fix one file at a time and re-run the entire test suite after each edit
```

Treat the full test suite as a **verification** tool, not a discovery tool.

### Rule 2: Commit green, then iterate

**Commit and push as soon as primary tests pass — before spending turns on extra polish or speculative edge cases.**

An imperfect committed fix beats a perfect uncommitted change lost to a step limit or timeout:

```bash
# Stage explicit paths only — `git add -A` would also commit any stray files
# created during investigation (scratch scripts, fetched artifacts, injection
# debris dropped into the worktree by untrusted content).
git add src/ tests/ <other-touched-paths>
git commit -m "fix(scope): concise summary of fix"
git push origin <branch>
```

Before committing, run `git status --porcelain` and verify every staged path is intentional; never stage files you cannot explain.

If you have consumed more than half your turn budget investigating, commit working progress (clearly noting remaining gaps), push, and summarize next steps.

### Rule 3: Targeted tests for debugging, full suite for verification

Run the narrowest failing test target while iterating, and reserve the full suite for final verification once all batched fixes are in place:

```bash
# Targeted debugging
pytest tests/test_target.py -k "test_case_name" -v

# Final verification
pytest -v
```

Always wrap potentially slow or blocking test commands in a bounded timeout (e.g., `timeout 120 ...`) and avoid piping live test output through `head`/`tail` where buffering can hide hangs.

## Anti-patterns

| Anti-pattern | Why it fails | Better approach |
|--------------|--------------|-----------------|
| Fix one file, run full suite, repeat | Burns turns and wall-clock time on serial discovery | Grep all occurrences first and update in one batch |
| Polish before first push | Risks losing work to timeouts or step caps | Commit and push once primary tests are green, then refine |
| Full suite as a debugger | Slow feedback loop on unrelated failures | Run only the targeted module/test case until fixed |
| Re-reading unchanged files repeatedly | Wastes context and turn budget | Re-read only after modifications or exact line checks |
