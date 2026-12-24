---
name: piv-validate
description: Discovers and runs the actual validation commands of the codebase under test (tests, type checks, static checks), then reports a single PASS/FAIL verdict with real command output and case counts. Use when producing a test execution report or verifying zero regressions.
---

# Validate

Run the project's real validation suite and report one PASS/FAIL verdict backed by actual command output.

> **Methodology skill — no hardcoded commands.** Every codebase has its own stack and
> working directory. Discover the real commands from `package.json` scripts,
> `pyproject.toml`, `Makefile`, `pom.xml`, `build.gradle`, `go.mod`, `Cargo.toml`,
> CI workflows, or the project's README. Never invent a command that does not exist
> in the repository; if no command can be established, report `未执行` with the reason.

## 1. Discover commands from repository facts

For each bound repository, identify:

- **Test command** (prefer the project's declared test script / Makefile target / build tool);
- **Type check** (if the stack has one, e.g. `tsc --noEmit`, `mypy`, `go vet`);
- **Static check / lint** (if declared);
- **Working directory** for each command — many tools only discover config in their own
  project root, so prefix with `cd <dir> &&` when needed.

Only use commands that are present in the repository's own configuration or declared
by the user. Do not add destructive operations (`rm -rf`, `git reset --hard`, `sudo`,
`git push`, redirects outside the repository) to a validation command.

## 2. Execute in order, keep going after failure

Run test → type check → static check. Continue after a failure so the report covers
everything, and capture the command, exit code, and relevant output tail for each.

If a tool is missing or a dependency is absent, classify the step as **验不了**
(inconclusive) rather than **未通过** — an environment limitation is not a test failure.

## 3. Case-level counts when the runner provides them

When the output contains structured counts (e.g. pytest `N passed, M failed, K skipped`,
JUnit XML, surefire reports), record `passed / failed / skipped / total` explicitly
and derive the pass rate from `passed / (passed + failed)`. A denominator of 0 means
**未执行**, never `0%` and never `100%`.

Do not report a pass rate without a real execution record. Self-reported numbers are
not evidence.

## 4. Summary report

One line per check with ✅ / ❌ / ⚠️（验不了）, the command and exit code, then:

- **Overall: PASS / FAIL / 未执行**
- Case-level counts and pass rate, or `未执行` with the blocking reason
- Failed cases with error text and impact

Report only; do not modify code here — fixing is a separate step.
