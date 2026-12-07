import io
import json
import subprocess
from pathlib import Path

import handoff

EXAMPLE = Path(__file__).parent.parent / "examples" / "session.jsonl"


def user(text, **extra):
    return {"type": "user", "message": {"role": "user", "content": text}, **extra}


def assistant(*blocks):
    return {"type": "assistant", "message": {"role": "assistant", "content": list(blocks)}}


def text(value):
    return {"type": "text", "text": value}


def tool_use(tool_id, name, **tool_input):
    return {"type": "tool_use", "id": tool_id, "name": name, "input": tool_input}


def tool_result(tool_id, content, is_error=False):
    block = {"type": "tool_result", "tool_use_id": tool_id, "content": content}
    if is_error:
        block["is_error"] = True
    return {"type": "user", "message": {"role": "user", "content": [block]}}


def write_jsonl(path, entries):
    path.write_text("".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8")
    return path


def git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def make_repo(path):
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q", "-b", "main")
    git(path, "config", "user.name", "Test")
    git(path, "config", "user.email", "test@example.com")
    (path / "app.py").write_text("print('hi')\n", encoding="utf-8")
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", "initial commit")
    return path


def test_parse_groups_entries_into_turns(tmp_path):
    path = write_jsonl(
        tmp_path / "s.jsonl",
        [
            user("Add retries to the client"),
            assistant(text("Looking at the client."), tool_use("t1", "Read", file_path="/r/c.py")),
            tool_result("t1", "contents"),
            assistant(text("Done with step one.")),
            user("Now add a test"),
            assistant(text("Added the test.")),
        ],
    )
    turns = handoff.parse_transcript(path)
    assert [t.prompt for t in turns] == ["Add retries to the client", "Now add a test"]
    assert turns[0].replies == ["Looking at the client.", "Done with step one."]
    assert turns[1].replies == ["Added the test."]


def test_parse_skips_noise_and_bad_lines(tmp_path):
    path = tmp_path / "s.jsonl"
    lines = [
        json.dumps({"type": "attachment", "attachment": {}}),
        "{not json",
        json.dumps(user("subagent prompt", isSidechain=True)),
        json.dumps(user("injected", isMeta=True)),
        json.dumps(user("<command-name>/clear</command-name>")),
        json.dumps(user("<system-reminder>hidden</system-reminder>\nFix the bug")),
        json.dumps(assistant(text("On it."))),
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    turns = handoff.parse_transcript(path)
    assert [t.prompt for t in turns] == ["Fix the bug"]


def test_files_touched_are_relative_and_deduplicated(tmp_path):
    path = write_jsonl(
        tmp_path / "s.jsonl",
        [
            user("go"),
            assistant(
                tool_use("t1", "Edit", file_path="/repo/src/a.py", old_string="x", new_string="y"),
                tool_use("t2", "Write", file_path="/repo/src/b.py", content="z"),
                tool_use("t3", "Edit", file_path="/repo/src/a.py", old_string="y", new_string="w"),
                tool_use("t4", "Read", file_path="/repo/src/c.py"),
                tool_use("t5", "Write", file_path="/elsewhere/d.py", content="z"),
            ),
        ],
    )
    turns = handoff.parse_transcript(path)
    assert handoff.files_touched(turns, Path("/repo")) == [
        "src/a.py",
        "src/b.py",
        "/elsewhere/d.py",
    ]


def test_failures_pair_error_results_with_their_command(tmp_path):
    path = write_jsonl(
        tmp_path / "s.jsonl",
        [
            user("run the tests"),
            assistant(tool_use("t1", "Bash", command="pytest -q")),
            tool_result("t1", "E   AssertionError: 3 != 4\n1 failed", is_error=True),
            assistant(tool_use("t2", "Bash", command="ls")),
            tool_result("t2", [{"type": "text", "text": "a.py"}]),
        ],
    )
    turns = handoff.parse_transcript(path)
    failures = handoff.failures(turns)
    assert len(failures) == 1
    assert failures[0].what == "pytest -q"
    assert "AssertionError" in failures[0].error


def test_redact_masks_common_secret_shapes():
    raw = (
        "key sk-"
        + "ant-api03-abcdefghijklmnopqrstuvwxyz012345 and ghp"
        + "_abcdefghijklmnopqrstuvwxyz0123456789 "
        "AWS AKIA" + "IOSFODNN7EXAMPLE header Authorization: Bearer abcdefghijklmnopqrstuvwxyz "
        "API_TOKEN=supersecretvalue123"
    )
    clean = handoff.redact(raw)
    for leaked in (
        "abcdefghijklmnopqrstuvwxyz012345",
        "ghp_abc",
        "AKIAIOSFODNN7EXAMPLE",
        "Bearer abcdef",
        "supersecretvalue123",
    ):
        assert leaked not in clean
    assert clean.count("[redacted]") == 5


def test_render_contains_every_section(tmp_path):
    repo = make_repo(tmp_path / "repo")
    (repo / "app.py").write_text("print('changed')\n", encoding="utf-8")
    path = write_jsonl(
        tmp_path / "s.jsonl",
        [
            user("Add retries to the client"),
            assistant(tool_use("t1", "Edit", file_path=str(repo / "app.py"), old_string="a", new_string="b")),
            tool_result("t1", "ok"),
            assistant(tool_use("t2", "Bash", command="pytest -q")),
            tool_result("t2", "1 failed", is_error=True),
            assistant(text("The retry test still fails on the 429 case.")),
        ],
    )
    note = handoff.build_note(path, repo, max_turns=5)
    assert "Add retries to the client" in note
    assert "- `app.py`" in note
    assert "`pytest -q`" in note
    assert "The retry test still fails on the 429 case." in note
    assert "M app.py" in note
    assert "initial commit" in note
    assert handoff.NOTES_START in note and handoff.NOTES_END in note


def test_last_n_turns_keeps_the_original_goal(tmp_path):
    entries = []
    for i in range(6):
        entries += [user(f"prompt {i}"), assistant(text(f"reply {i}"))]
    path = write_jsonl(tmp_path / "s.jsonl", entries)
    note = handoff.build_note(path, tmp_path, max_turns=2)
    assert "prompt 0" in note  # the goal
    assert "prompt 5" in note and "prompt 4" in note
    assert "prompt 2" not in note


def test_write_preserves_agent_notes(tmp_path):
    target = tmp_path / "HANDOFF.md"
    handoff.write_note(target, handoff.render_shell("first body"))
    edited = target.read_text(encoding="utf-8").replace(
        handoff.NOTES_PLACEHOLDER, "Next: fix the 429 branch in client.py"
    )
    target.write_text(edited, encoding="utf-8")
    handoff.write_note(target, handoff.render_shell("second body"))
    result = target.read_text(encoding="utf-8")
    assert "second body" in result and "first body" not in result
    assert "Next: fix the 429 branch in client.py" in result


def test_hook_writes_handoff_and_never_fails(tmp_path, monkeypatch):
    repo = make_repo(tmp_path / "repo")
    transcript = write_jsonl(tmp_path / "s.jsonl", [user("Ship it"), assistant(text("Shipped."))])
    payload = {
        "session_id": "abc",
        "transcript_path": str(transcript),
        "cwd": str(repo),
        "hook_event_name": "Stop",
    }
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    assert handoff.run_hook(io.StringIO(json.dumps(payload))) == 0
    assert "Ship it" in (repo / "HANDOFF.md").read_text(encoding="utf-8")
    # Broken input must not block the agent.
    assert handoff.run_hook(io.StringIO("not json")) == 0
    assert handoff.run_hook(io.StringIO(json.dumps({"transcript_path": "/nope.jsonl"}))) == 0


def test_find_latest_transcript_uses_the_munged_project_dir(tmp_path):
    project = tmp_path / "work" / "my.repo"
    project.mkdir(parents=True)
    store = tmp_path / "claude" / "projects" / handoff.munge(project)
    store.mkdir(parents=True)
    old = write_jsonl(store / "old.jsonl", [user("old")])
    new = write_jsonl(store / "new.jsonl", [user("new")])
    import os

    os.utime(old, (1, 1))
    assert handoff.find_latest_transcript(project, tmp_path / "claude") == new
    assert handoff.find_latest_transcript(tmp_path / "other", tmp_path / "claude") is None


def test_bundled_example_parses():
    turns = handoff.parse_transcript(EXAMPLE)
    assert len(turns) >= 3
    assert handoff.failures(turns)
    assert handoff.files_touched(turns, Path("/work/shop-api"))


def test_demo_runs_end_to_end(capsys):
    assert handoff.main(["demo"]) == 0
    out = capsys.readouterr().out
    assert "# Handoff" in out
    assert "## Git state" in out
