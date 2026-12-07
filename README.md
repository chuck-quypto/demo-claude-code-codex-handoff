# Hand work from Claude Code to Codex without starting over

You hit a usage limit in Claude Code, open Codex, and it knows nothing about the last two hours.
This template keeps the state in the repo instead of the chat: one shared rules file both agents
read, and a `HANDOFF.md` that a Claude Code hook rewrites after every turn from the session
transcript and git, so the note already exists when the limit arrives.

Why it matters: the pieces are documented but scattered, and the moment you need them is the
moment you can no longer ask the agent to write a summary. The note here is extracted with no
model call, so it costs no usage and works after the limit.

## Run it

Needs [uv](https://docs.astral.sh/uv/) (or just Python 3.10+) and git. No API key, no network.

```bash
uv run scripts/handoff.py demo
```

This replays a bundled **synthetic** session (a half-finished retry fix in a payments client)
against a throwaway git repo and prints the `HANDOFF.md` the hook would have left (abridged here):

```
## Where it stopped

charge() now goes through with_backoff, but is_retryable() still only checks response.status.
Next: make is_retryable() also return True when the JSON body has error.code == 'rate_limited', ...

## Files edited this session

- `src/payments/client.py`
- `tests/test_client.py`

## What failed and was not fixed

- `uv run pytest tests/test_client.py -q`
  FAILED tests/test_client.py::test_retry_on_429 - AssertionError: expected 3 calls, got 1

## Git state

 M src/payments/client.py
?? tests/test_client.py
```

Tests: `uv run pytest` (12 tests). Lint: `uv run ruff check .`

## What is in the template

| File | What it does |
| --- | --- |
| `AGENTS.md` | Project rules plus the handoff protocol: read `HANDOFF.md`, check git, trust git when they disagree, keep the notes block current. Codex reads this file natively. |
| `CLAUDE.md` | One line, `@AGENTS.md`, so Claude Code loads the same rules instead of a second copy. |
| `.claude/settings.json` | `Stop`, `PreCompact` and `SessionEnd` hooks that run `scripts/handoff.py hook`. |
| `scripts/handoff.py` | Reads the transcript path the hook receives, takes the goal, the last N turns, edited files, unresolved failed commands and git state, and rewrites the generated part of `HANDOFF.md`. Standard library only. |
| `examples/session.jsonl` | The synthetic transcript the demo uses. |

`HANDOFF.md` has two parts. The **notes block** at the top is written by the agent (next step,
decisions, dead ends) and is never overwritten. The **generated block** below it is replaced on
every run. The file only changes when the content does, so it does not churn your diffs.

## Use it in your repo

1. Copy `scripts/handoff.py` and `.claude/settings.json` into your repo (merge the `hooks` key if
   you already have a settings file).
2. Copy the "Picking up work" and "Leaving work" sections of `AGENTS.md` into yours. If you only
   have a `CLAUDE.md`, move its content to `AGENTS.md` and leave `@AGENTS.md` behind.
3. Work as usual. After each Claude Code turn `HANDOFF.md` is current. Commit it with your work.
4. When the limit hits, open the repo in Codex (or anything that reads `AGENTS.md`) and say
   "continue". Coming back later, Claude Code reads the same two files.

If the hook was not installed when the limit hit, build the note after the fact. This needs no
model usage either:

```bash
python3 scripts/handoff.py latest             # newest Claude Code session for this directory
python3 scripts/handoff.py from <file.jsonl>  # a specific transcript
python3 scripts/handoff.py latest --turns 10 --stdout
```

Other documented routes, which this complements rather than replaces: `/export <file>` in Claude
Code writes a plain-text transcript, and `/import` in Codex CLI pulls Claude Code setup and
recent chats (up to 50 from the last 30 days).

## Caveats

- **This does not get around usage limits.** It touches no quota, account or meter. It writes
  down where the work stands so you can resume it, in another tool or in the same one after the
  reset.
- The note is extracted, not summarised. It is only as good as the session's last message and
  your commits; the agent-written notes block is where judgement goes, and an agent that ignores
  `AGENTS.md` will not fill it in.
- Claude Code's transcript format (`~/.claude/projects/<project>/<session>.jsonl`) is not a
  stable interface. Tested against Claude Code 2.1.337; a format change degrades the note, and
  the hook always exits 0 so it cannot block your session.
- Verified here: the hook writing `HANDOFF.md` in a real headless Claude Code session
  (`claude -p`), and `latest` on real local transcripts. **Not verified:** which hook events fire
  at the exact moment a usage limit locks input. The design does not depend on it, because the
  `Stop` hook has already written the note at the end of the previous turn; at worst it is one
  turn stale, which is why `AGENTS.md` says to trust git.
- The Codex half (reading `AGENTS.md`, `/import`) is taken from OpenAI's documentation, not run
  here. Only the Claude Code to anything direction is automated; the way back relies on the
  next agent following `AGENTS.md`.
- Secret masking is best effort (common key shapes and `NAME_TOKEN=value` pairs). `HANDOFF.md`
  quotes your prompts and command output and is meant to be committed, so read it before pushing
  to a public repo, or add it to `.gitignore` and accept that it stays on one machine.
- Subagent (sidechain) activity is skipped; file edits made through shell commands rather than
  edit tools show up under git state, not under "Files edited".

## Sources

- The complaint: <https://x.com/realreazn/status/2129679833244619011> ("Every time I hit a usage
  limit I jump from Claude Code ... to Codex, and it's like starting over").
- Open request for graceful limit handling in Claude Code:
  <https://github.com/anthropics/claude-code/issues/56978>
- Claude Code docs: [memory and `AGENTS.md`](https://code.claude.com/docs/en/memory),
  [hooks](https://code.claude.com/docs/en/hooks), [sessions](https://code.claude.com/docs/en/sessions)
- Codex docs: [AGENTS.md](https://learn.chatgpt.com/docs/agent-configuration/agents-md),
  [import](https://learn.chatgpt.com/docs/import)
- Upstream projects: [Claude Code](https://github.com/anthropics/claude-code),
  [Codex CLI](https://github.com/openai/codex)

MIT licensed. Not affiliated with Anthropic or OpenAI.
