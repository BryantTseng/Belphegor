---
name: kb-investigation
description: >-
  Orient in an unfamiliar repository before planning: map entry points, read
  AGENTS.md/README/build files, trace the real code path, cite file:line,
  separate facts from hypotheses, and stop once the evidence is sufficient.
---

# KB Investigation

Use this skill before proposing a plan in a repo you have not already mapped.
The goal is evidence, not prose: know the shape of the code before you design.

## 1. Read the orientation files

- `AGENTS.md`, `CLAUDE.md`, `CONTRIBUTING.md`, `README.md` — conventions,
  safety rules, and how the project expects changes to be made.
- Build manifests and task runners: `pyproject.toml`, `package.json`,
  `Cargo.toml`, `go.mod`, `Makefile`, `justfile`, CI workflows.
- Configuration that changes runtime behavior (`config.example.*`, `.env.*`).

Note the commands the project already uses for test, lint, and build. Never
invent a command when the repo declares one.

## 2. Map the entry points

Find where execution begins: CLI `main`, server startup, route registration,
scheduler wiring, or the exported package surface. Follow imports inward until
you can name the modules that own the behavior in question.

Keep a short map:

```
entrypoint -> handler -> service -> data access
```

## 3. Trace the actual code path

For the feature or bug at hand, read the code that runs, not the code that
looks related. Confirm:

- Which function is the real caller (search, then read the call site).
- What input reaches it and what output leaves it.
- Where state is read or written, and which layer owns it.
- Which tests already cover this path, if any.

## 4. Cite evidence

Every claim in the plan should point at a line:

- `path/to/file.py:120` for behavior.
- `tests/test_x.py:44` for existing coverage.
- A command output line for anything you ran.

## 5. Separate fact from hypothesis

Mark each statement explicitly:

- **Fact** — observed in code or output, with a citation.
- **Hypothesis** — inferred but not yet confirmed; name the check that
  would confirm or refute it.

Do not let a hypothesis silently become a plan step.

## 6. List unknowns

Before leaving investigation, write the open questions:

- Behavior you could not confirm.
- Files you could not find or read.
- External systems you cannot observe from this repo.
- Decisions that require the user.

## 7. Stop when evidence is sufficient

Investigation is done when:

- The entry point, affected modules, and data flow are identified.
- The existing test/verification commands are known.
- Remaining gaps are listed as explicit unknowns, not guesses.

Do not keep reading for completeness. Stop, summarize the evidence map, and
hand it to planning.
