# Agent instructions

This file is read by every coding agent that works here. Codex and most other agents read
`AGENTS.md` directly; Claude Code reads it through the one-line import in `CLAUDE.md`. Keep
project rules in this file only, so no agent works from a stale copy.

## Picking up work

Another agent, or an earlier session of you, may have stopped mid-task (usage limit, crash,
closed laptop). Before doing anything else:

1. Read `HANDOFF.md` if it exists. "Notes from the last agent" is the intent; the generated part
   below it is the last session's own prompts, edits and failures.
2. Run `git status` and `git diff`. **If the note and git disagree, trust git.** The note can be
   one turn stale; the working tree cannot.
3. Say in one or two lines what you understand the next step to be, then continue. Do not redo
   finished work and do not ask the user to re-explain what the note already covers.

## Leaving work

- Commit at every working checkpoint with a message that says what now works.
- When you finish a step or change direction, update the block between
  `<!-- handoff:notes:start -->` and `<!-- handoff:notes:end -->` in `HANDOFF.md`: the next
  step, decisions made and why, and anything that looked right but was wrong. Five lines is
  plenty. Edit nothing else in that file; the rest is regenerated.
- Never put keys, tokens or customer data in `HANDOFF.md`. It is committed.

## Project

<!-- Replace this section with your own: what the project is, how to build and test it,
     conventions, and anything an agent keeps getting wrong. -->

- Test: `uv run pytest`
- Lint: `uv run ruff check . && uv run ruff format --check .`
- `scripts/handoff.py` is standard library only. Keep it that way so hooks can run it with
  plain `python3`.
