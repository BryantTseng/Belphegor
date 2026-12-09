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
run. **The bridge, never you, computes and stamps the tree hash.** It hashes the
committed tree plus the working-tree state (`git status --porcelain`,
`git diff HEAD --binary`, and untracked file contents) down to a short
`sha256[:12]` digest, and records that digest together with a clean/dirty marker
and the `Check | Result` rows from the run. Never compute, guess, or quote a
tree hash yourself; only the bridge-stamped value counts.

A receipt is valid evidence only when all of these hold:

1. The bridge stamped it — you did not write a tree hash into it.
2. It is marked clean.
3. It is for the current tree, i.e. the injector handed it to you for this
   turn's working tree and the tree has not changed since.

A dirty or provisional receipt means the checks ran against bytes that no longer
match the tree. Do not claim green from it: re-run the affected checks and
re-emit a `VERIFICATION:` line so the bridge stamps the current tree.

Re-run only when:

- files changed since the receipt (the bridge marks the tree different or dirty);
- a check you need is missing from the receipt;
- a failure needs reproduction, narrowing, or post-fix confirmation.

Never carry a receipt across different bytes. Never invent, edit, or quote a
receipt you did not see printed. "Never claim a build works because it worked
before your change" (§6) is about a *changed* tree: identical bytes covered by
a matching, clean receipt are not "before your change", they are the same tree.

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
