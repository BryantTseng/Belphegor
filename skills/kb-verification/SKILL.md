---
name: kb-verification
description: >-
  Produce bullet-proof verification evidence: pick exact commands, run tests,
  build, lint, type-check, and security greps, record pass/fail counts, publish
  a Check | Result table, reproduce failures, and state what was not verified.
---

# KB Verification

Use this skill whenever you are about to claim that work is correct. A claim
without command output is a guess, not verification.

## 0. Reuse valid evidence

A verification receipt is the `VERIFICATION:` JSON block emitted after a green
run. It carries the tree sha that was verified plus the `Check | Result` rows
from that run. One receipt is valid evidence for exactly one tree:

1. Read the receipt's tree sha and confirm `git status --porcelain` is empty.
2. Compute the current tree identity: `git rev-parse HEAD^{tree}` plus a hash
   of `git status --porcelain` (empty status leaves the plain tree sha).
3. If the two match, the bytes are identical: reuse the receipt unchanged and
   do not re-run the checks.

Re-run only when:

- files changed since the receipt (tree identity differs or status is dirty);
- a check you need is missing from the receipt;
- a failure needs reproduction, narrowing, or post-fix confirmation.

Never carry a receipt across different bytes. Never invent, edit, or quote a
receipt you did not see printed. "Never claim a build works because it worked
before your change" (§6) is about a *changed* tree: identical bytes covered by
a matching receipt are not "before your change", they are the same tree.

## 1. Choose the exact commands

Take commands from the repo, not from memory:

- Test: `pytest`, `python -m unittest`, `npm test`, `cargo test`, `go test ./...`.
- Build: `npm run build`, `cargo build`, `go build ./...`, packaging steps.
- Lint/format: the configured linter or formatter in check mode.
- Types: `tsc --noEmit`, `mypy`, `pyright`, or the project's equivalent.
- Security grep: scan the diff for secrets, keys, tokens, and unsafe logging.

Write down the command before running it. Run it from the repo root (or the
directory the project expects) with the project's own environment.

## 2. Run and capture real output

- Run the full relevant suite, not a single convenient test.
- Keep the summary lines (pass/fail/skip counts, exit codes).
- If a command cannot run in this environment, say so and explain why.

Never paste invented output. Only report what the terminal printed.

## 3. Reproduce failures

When something fails:

1. Re-run the failing command to confirm it is deterministic.
2. Narrow to the smallest failing case.
3. Capture the error message and the line that produced it.
4. Fix the cause, then re-run the same command.
5. Confirm the full suite still passes after the fix.

A flaky or environment-bound failure is still a failure to report.

## 4. Report a Check | Result table

End with a compact table:

| Check | Result |
| --- | --- |
| unit tests | 142 passed, 0 failed (`pytest -q`) |
| type check | clean (`tsc --noEmit`) |
| lint | clean (`ruff check .`) |
| build | success (`npm run build`) |
| secret scan | no findings in diff |

Use the real counts and the real command names. Failures get their own row,
with the reproduced error summarized.

## 5. State what was not verified

Be explicit about gaps:

- Tests that were skipped and why.
- Platforms or providers you could not exercise.
- Manual steps still required from the user.
- Behavior that has no automated coverage.

## 6. Rules of evidence

- Never say "tests pass" without the command and its output.
- Never claim a build works because it worked before your change.
- Never hide a failing check to make the report look clean.
- If verification is incomplete, the status is incomplete, not green.

Verification is finished only when every claim in your report maps to a
command you ran or an explicit statement of what remains unverified.
