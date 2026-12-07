#!/usr/bin/env python3
"""Turn a Claude Code session transcript plus git state into HANDOFF.md.

Standard library only, so a hook can run it with plain `python3`. Nothing is sent anywhere and
no model is called: the note is extracted from the transcript, which is why it still works when
the usage limit has been reached.

    python3 scripts/handoff.py demo               # synthetic session in a throwaway repo
    python3 scripts/handoff.py latest             # newest session for this directory
    python3 scripts/handoff.py from <file.jsonl>  # a specific transcript
    python3 scripts/handoff.py hook               # called by Claude Code hooks (JSON on stdin)
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

GENERATED_START = "<!-- handoff:generated:start -->"
GENERATED_END = "<!-- handoff:generated:end -->"
NOTES_START = "<!-- handoff:notes:start -->"
NOTES_END = "<!-- handoff:notes:end -->"
NOTES_PLACEHOLDER = (
    "_Agents: keep this short and current. Next step, decisions made and why, things that "
    "looked right but were wrong. This block is never overwritten by the hook._"
)
EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "session.jsonl"
EXAMPLE_ROOT = "/work/shop-api"

_SECRET_PATTERNS = [
    (re.compile(r"\bsk-[A-Za-z0-9_-]{20,}"), "[redacted]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"), "[redacted]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"), "[redacted]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[redacted]"),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}"), "[redacted]"),
    (re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{16,}"), "[redacted]"),
    (
        re.compile(
            r"\b([A-Za-z0-9_]*(?:API_?KEY|TOKEN|SECRET|PASSWORD|PASSWD)[A-Za-z0-9_]*)"
            r"(\s*[=:]\s*)[\"']?(?!\[redacted\])[^\s\"']{8,}[\"']?",
            re.IGNORECASE,
        ),
        r"\1\2[redacted]",
    ),
]
_REMINDER = re.compile(r"<system-reminder>.*?</system-reminder>", re.DOTALL)
_HARNESS_PREFIXES = ("<command-", "<local-command", "<task-notification", "<bash-")


@dataclass
class Turn:
    prompt: str
    replies: list[str] = field(default_factory=list)
    tool_uses: list[dict] = field(default_factory=list)
    results: dict[str, tuple[bool, str]] = field(default_factory=dict)


@dataclass
class Failure:
    what: str
    error: str


def redact(text: str) -> str:
    """Best-effort masking of common secret shapes. Not a guarantee."""
    for pattern, replacement in _SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def _clip(text: str, limit: int) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _block_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"
        )
    return ""


def _clean_prompt(text: str) -> str:
    text = _REMINDER.sub("", text).strip()
    return "" if text.startswith(_HARNESS_PREFIXES) else text


def read_entries(path: Path):
    with open(path, encoding="utf-8", errors="replace") as handle:
        for line in handle:
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(entry, dict):
                yield entry


def parse_transcript(path: Path) -> list[Turn]:
    """Group a Claude Code jsonl transcript into turns: one human prompt and what followed."""
    turns: list[Turn] = []
    for entry in read_entries(path):
        kind = entry.get("type")
        message = entry.get("message")
        if kind not in ("user", "assistant") or not isinstance(message, dict):
            continue
        if entry.get("isSidechain") or entry.get("isMeta"):
            continue
        content = message.get("content")
        blocks = content if isinstance(content, list) else []
        if kind == "user":
            results = [b for b in blocks if isinstance(b, dict) and b.get("type") == "tool_result"]
            if results:
                if turns:
                    for block in results:
                        turns[-1].results[block.get("tool_use_id", "")] = (
                            bool(block.get("is_error")),
                            _block_text(block.get("content")),
                        )
                continue
            prompt = _clean_prompt(_block_text(content))
            if prompt:
                turns.append(Turn(prompt=prompt))
            continue
        if not turns:
            turns.append(Turn(prompt=""))
        for block in blocks:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text" and block.get("text", "").strip():
                turns[-1].replies.append(block["text"].strip())
            elif block.get("type") == "tool_use":
                turns[-1].tool_uses.append(block)
    return turns


def session_meta(path: Path) -> dict:
    meta = {"session": path.stem, "last": ""}
    for entry in read_entries(path):
        meta["session"] = entry.get("sessionId") or meta["session"]
        meta["last"] = entry.get("timestamp") or meta["last"]
    return meta


def _relative(file_path: str, root: Path) -> str:
    try:
        return Path(file_path).relative_to(root).as_posix()
    except ValueError:
        return file_path


def files_touched(turns: list[Turn], root: Path) -> list[str]:
    seen: dict[str, None] = {}
    for turn in turns:
        for use in turn.tool_uses:
            if use.get("name") not in EDIT_TOOLS:
                continue
            tool_input = use.get("input") or {}
            file_path = tool_input.get("file_path") or tool_input.get("notebook_path")
            if file_path:
                seen.setdefault(_relative(str(file_path), root))
    return list(seen)


def _describe(use: dict) -> str:
    tool_input = use.get("input") or {}
    if use.get("name") == "Bash":
        return _clip(str(tool_input.get("command", "")), 200)
    target = tool_input.get("file_path") or tool_input.get("notebook_path") or ""
    return f"{use.get('name', 'tool')} {target}".strip()


def failures(turns: list[Turn]) -> list[Failure]:
    """Tool calls that errored and were not followed by the same call succeeding."""
    open_failures: dict[str, Failure] = {}
    for turn in turns:
        for use in turn.tool_uses:
            result = turn.results.get(use.get("id", ""))
            if result is None:
                continue
            what = _describe(use)
            is_error, output = result
            if is_error:
                tail = [line for line in output.splitlines() if line.strip()][-3:]
                open_failures[what] = Failure(what, _clip("\n".join(tail), 400))
            else:
                open_failures.pop(what, None)
    return list(open_failures.values())


def _git(root: Path, *args: str) -> str | None:
    try:
        done = subprocess.run(
            ["git", "-C", str(root), *args], capture_output=True, text=True, timeout=10, check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return done.stdout.rstrip("\n") if done.returncode == 0 else None


def git_state(root: Path) -> str:
    if _git(root, "rev-parse", "--is-inside-work-tree") != "true":
        return "Not a git repository. Commit early so the next agent has something to check.\n"
    not_this_file = ["--", ".", ":(exclude)HANDOFF.md"]
    branch = _git(root, "branch", "--show-current") or "(detached)"
    status = _git(root, "status", "--short", "-uall", *not_this_file) or ""
    stat = _git(root, "diff", "HEAD", "--stat", *not_this_file) or ""
    log = _git(root, "log", "--oneline", "-5") or "(no commits yet)"
    status_lines = status.splitlines()
    if len(status_lines) > 40:
        status_lines = status_lines[:40] + [f"… {len(status_lines) - 40} more"]
    parts = [f"Branch: `{branch}`", "", "Uncommitted changes (`git status --short`):", "", "```"]
    parts += status_lines or ["(clean)"]
    parts += ["```", ""]
    if stat:
        parts += ["`git diff HEAD --stat`:", "", "```", stat, "```", ""]
    parts += ["Last commits:", "", "```", log, "```", ""]
    return "\n".join(parts)


def _quote(text: str) -> str:
    return "\n".join(f"> {line}".rstrip() for line in text.splitlines())


def render_body(path: Path, root: Path, max_turns: int = 5) -> str:
    turns = parse_transcript(path)
    meta = session_meta(path)
    recent = turns[-max_turns:] if max_turns > 0 else []
    out = [
        f"_Extracted from Claude Code session `{meta['session']}`"
        + (f", last activity {meta['last']}" if meta["last"] else "")
        + ". Not a summary: these are the session's own words and tool calls. "
        "**If this note and git disagree, trust git.**_",
        "",
        "## Goal",
        "",
    ]
    goal = next((t.prompt for t in turns if t.prompt), "")
    out += [_quote(_clip(goal, 1200)) if goal else "_No prompt found in the transcript._", ""]

    last_reply = next((t.replies[-1] for t in reversed(turns) if t.replies), "")
    out += ["## Where it stopped", ""]
    out += [_clip(last_reply, 1500) if last_reply else "_No assistant message yet._", ""]

    out += [f"## Last {len(recent)} turn(s)", ""]
    for number, turn in enumerate(recent, start=len(turns) - len(recent) + 1):
        out.append(f"{number}. **Asked:** {_clip(' '.join(turn.prompt.split()), 400) or '(continued)'}")
        if turn.replies:
            out.append(f"   **Agent:** {_clip(' '.join(turn.replies[-1].split()), 400)}")
    out.append("")

    touched = files_touched(turns, root)
    out += ["## Files edited this session", ""]
    out += [f"- `{name}`" for name in touched[:40]] or ["_None._"]
    if len(touched) > 40:
        out.append(f"- … {len(touched) - 40} more")
    out.append("")

    failed = failures(recent)
    out += ["## What failed and was not fixed", ""]
    for failure in failed[-8:]:
        out += [f"- `{failure.what}`", "", "  ```"]
        out += [f"  {line}" for line in failure.error.splitlines()]
        out += ["  ```"]
    if not failed:
        out.append("_Nothing in the recent turns._")
    out += ["", "## Git state", "", git_state(root)]
    return redact("\n".join(out)).rstrip() + "\n"


def render_shell(body: str, notes: str = NOTES_PLACEHOLDER) -> str:
    return "\n".join(
        [
            "# Handoff",
            "",
            "Read this first, then run `git status` and `git diff`. See `AGENTS.md` for the rules.",
            "",
            "## Notes from the last agent",
            "",
            NOTES_START,
            notes.strip(),
            NOTES_END,
            "",
            GENERATED_START,
            body.rstrip(),
            GENERATED_END,
            "",
        ]
    )


def build_note(path: Path, root: Path, max_turns: int = 5) -> str:
    return render_shell(render_body(path, root, max_turns))


def _existing_notes(text: str) -> str | None:
    start, end = text.find(NOTES_START), text.find(NOTES_END)
    if start == -1 or end == -1 or end < start:
        return None
    return text[start + len(NOTES_START) : end].strip() or None


def write_note(target: Path, note: str) -> bool:
    """Write the note, keeping the agent-written notes block. Returns True if the file changed."""
    old = target.read_text(encoding="utf-8") if target.exists() else ""
    kept = _existing_notes(old)
    if kept:
        default = f"{NOTES_START}\n{NOTES_PLACEHOLDER}\n{NOTES_END}"
        note = note.replace(default, f"{NOTES_START}\n{kept}\n{NOTES_END}")
    if note == old:
        return False
    target.write_text(note, encoding="utf-8", newline="\n")
    return True


def munge(project: Path) -> str:
    """Claude Code names a project's transcript folder after its path, non-alphanumerics as '-'."""
    return re.sub(r"[^A-Za-z0-9]", "-", str(project))


def claude_home() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def find_latest_transcript(project: Path, home: Path | None = None) -> Path | None:
    store = (home or claude_home()) / "projects" / munge(project)
    candidates = list(store.glob("*.jsonl")) if store.is_dir() else []
    return max(candidates, key=lambda p: p.stat().st_mtime, default=None)


def run_hook(stdin=sys.stdin) -> int:
    """Claude Code hook entry point. Always returns 0: a handoff note must never block work."""
    try:
        payload = json.load(stdin)
        transcript = Path(payload["transcript_path"]).expanduser()
        root = Path(os.environ.get("CLAUDE_PROJECT_DIR") or payload.get("cwd") or ".")
        if transcript.is_file() and root.is_dir():
            turns = int(os.environ.get("HANDOFF_TURNS", "5"))
            write_note(root / "HANDOFF.md", build_note(transcript, root, turns))
    except Exception as error:  # noqa: BLE001 - never fail the agent's turn
        print(f"handoff hook skipped: {error}", file=sys.stderr)
    return 0


def run_demo() -> int:
    """Replay the bundled synthetic session against a throwaway git repo."""
    with tempfile.TemporaryDirectory(prefix="handoff-demo-") as tmp:
        repo = Path(tmp) / "shop-api"
        (repo / "src" / "payments").mkdir(parents=True)
        (repo / "tests").mkdir()
        (repo / "src" / "payments" / "client.py").write_text(
            "def charge(amount):\n    return post('/charges', amount)\n", encoding="utf-8"
        )
        git = ["git", "-C", str(repo), "-c", "user.name=demo", "-c", "user.email=demo@example.com"]
        for args in (
            ["init", "-q", "-b", "main"],
            ["add", "-A"],
            ["commit", "-q", "-m", "payments: charge endpoint"],
        ):
            subprocess.run([*git, *args], check=True, capture_output=True)
        # The state the "session" left behind: one edited file, one new untracked test.
        (repo / "src" / "payments" / "client.py").write_text(
            "def charge(amount, retries=3):\n    return with_backoff(post, '/charges', amount, retries)\n",
            encoding="utf-8",
        )
        (repo / "tests" / "test_client.py").write_text(
            "def test_retry_on_429():\n    ...\n", encoding="utf-8"
        )
        transcript = Path(tmp) / "session.jsonl"
        transcript.write_text(
            EXAMPLE.read_text(encoding="utf-8").replace(EXAMPLE_ROOT, repo.as_posix()),
            encoding="utf-8",
        )
        print("Claude Code hit its limit mid-task. This is what the hook left in HANDOFF.md,")
        print("built from the session transcript and git, with no model call:\n")
        print("-" * 78)
        write_note(repo / "HANDOFF.md", build_note(transcript, repo))
        print((repo / "HANDOFF.md").read_text(encoding="utf-8").replace(repo.as_posix(), EXAMPLE_ROOT))
        print("-" * 78)
        print("Codex reads AGENTS.md, which says: read HANDOFF.md, then check git. Same file,")
        print("same rules, no re-explaining. (Synthetic session; see README to use your own.)")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("demo", help="run on the bundled synthetic session")
    commands.add_parser("hook", help="Claude Code hook entry point (reads JSON on stdin)")
    for name, text in (("latest", "newest session for a project"), ("from", "a specific transcript")):
        sub = commands.add_parser(name, help=f"write HANDOFF.md from {text}")
        if name == "from":
            sub.add_argument("transcript", type=Path)
        sub.add_argument("--project", type=Path, default=Path.cwd(), help="repo root (default: cwd)")
        sub.add_argument("--turns", type=int, default=5, help="recent turns to include (default 5)")
        sub.add_argument("--stdout", action="store_true", help="print instead of writing HANDOFF.md")
    args = parser.parse_args(argv)

    if args.command == "demo":
        return run_demo()
    if args.command == "hook":
        return run_hook()
    project = args.project.resolve()
    transcript = args.transcript if args.command == "from" else find_latest_transcript(project)
    if transcript is None or not transcript.is_file():
        print(
            f"No Claude Code transcript found for {project} under {claude_home() / 'projects'}.",
            file=sys.stderr,
        )
        return 1
    note = build_note(transcript, project, args.turns)
    if args.stdout:
        print(note, end="")
    else:
        changed = write_note(project / "HANDOFF.md", note)
        print(f"{'Wrote' if changed else 'Unchanged:'} {project / 'HANDOFF.md'} (from {transcript.name})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
