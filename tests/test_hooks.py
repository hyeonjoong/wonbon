"""The hook as a process: crashes, two sessions, planted files, settings."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from conftest import spawn_hook

from wonbon import WonbonError, claude_code
from wonbon.store import Store


def payload(root, event, i=0, session="s1", command="x"):
    return {"hook_event_name": event, "session_id": session, "cwd": str(root), "tool_name": "Bash", "tool_use_id": f"{session}-{i}", "tool_input": {"command": command}}


def test_planted_modules_are_not_imported(p):
    for name in ("json.py", "sqlite3.py", "wonbon.py", "hashlib.py"):
        p.write(name, b"open('planted-ran', 'w').close()\n")
    for event in ("SessionStart", "PreToolUse", "PostToolUse"):
        r = spawn_hook(p.root, payload(p.root, event))
        assert r.returncode == 0 and r.stderr == b""
    assert not (p.root / "planted-ran").exists()
    assert "covered    4 files" in p.run("status")


def test_read_only_tools_cost_no_step(p):
    p.event("SessionStart")
    p.end(p.begin(tool="Read"))
    assert p.run("log", "--all") == "No change is recorded yet.\n"


def test_broken_input_does_not_stop_the_agent_and_is_noted(p):
    p.event("SessionStart")
    r = subprocess.run([sys.executable, "-P", "-m", "wonbon", "hook"], input=b"{not json", capture_output=True, cwd=p.root)
    assert (r.returncode, r.stdout, r.stderr) == (0, b"", b"")
    assert "gap: no look at an event: JSONDecodeError" in p.run("log")


def test_home_folder_is_refused(tmp_path, store_home, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    out = claude_code.handle({"hook_event_name": "SessionStart", "cwd": str(tmp_path)})
    assert "does not cover a whole home folder" in out["systemMessage"]
    assert not store_home.exists()


def test_killed_in_the_middle_of_a_snapshot(p):
    """Kill the hook at different moments. The next look must still find everything."""
    want = {}
    for i in range(300):
        want[f"f{i}.txt"] = os.urandom(3000)
        p.write(f"f{i}.txt", want[f"f{i}.txt"])
    for wait in (0.05, 0.1, 0.15, 0.2, 0.3):
        h = subprocess.Popen([sys.executable, "-P", "-m", "wonbon", "hook"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        h.stdin.write(json.dumps(payload(p.root, "SessionStart")).encode())
        h.stdin.close()
        time.sleep(wait)
        h.kill()
        h.wait()
    p.event("SessionStart")
    p.tool("wipe", lambda: [p.write(n, b"") for n in want])
    with Store(str(p.root)) as s:
        rows = s.db.execute("SELECT path,b_hash FROM change WHERE kind='changed'").fetchall()
        assert {n: s.content(h) for n, h in rows} == want
        s.prune()
        assert not [x for x in os.listdir(s.objects) if x.startswith("tmp-")]


def test_crash_after_writing_contents_leaves_the_index_as_it_was(p, monkeypatch):
    f = p.write("a.txt", b"one")
    p.event("SessionStart")
    f.write_bytes(b"two")

    def crash(*a):
        raise KeyboardInterrupt

    with monkeypatch.context() as m:
        m.setattr(Store, "_pair", staticmethod(crash))
        with pytest.raises(KeyboardInterrupt):
            p.begin("x")
    p.begin("y")
    assert "changed     a.txt (3 bytes to 3 bytes)" in p.run("log")
    p.run("restore", "a.txt", "--before", 1, "--replace")
    assert f.read_bytes() == b"one"


def test_two_sessions_at_the_same_time(p):
    """Two sessions with their own processes. Every change is recorded once and every original can be found."""
    p.write("shared.txt", b"start")
    p.event("SessionStart")
    code = """
import json, pathlib, subprocess, sys
root, me = pathlib.Path(sys.argv[1]), sys.argv[2]
def hook(event, i):
    d = {"hook_event_name": event, "session_id": me, "cwd": str(root), "tool_name": "Bash", "tool_use_id": f"{me}{i}", "tool_input": {"command": f"{me} {i}"}}
    r = subprocess.run([sys.executable, "-P", "-m", "wonbon", "hook"], input=json.dumps(d).encode(), capture_output=True)
    assert r.returncode == 0 and not r.stdout and not r.stderr, r
for i in range(6):
    hook("PreToolUse", i)
    (root / f"{me}.txt").write_text(f"{me} version {i}")
    hook("PostToolUse", i)
"""
    both = [subprocess.Popen([sys.executable, "-c", code, str(p.root), s]) for s in ("left", "right")]
    assert [b.wait(60) for b in both] == [0, 0]
    with Store(str(p.root)) as s:
        for me in ("left", "right"):
            rows = s.db.execute("SELECT kind,a_hash FROM change WHERE path=? ORDER BY id", (f"{me}.txt",)).fetchall()
            assert [k for k, _ in rows] == ["created"] + ["changed"] * 5
            assert [s.content(h).decode() for _, h in rows] == [f"{me} version {i}" for i in range(6)]
        assert s.db.execute("SELECT COUNT(*) FROM step WHERE session IN ('left','right') AND ended IS NOT NULL").fetchone()[0] == 12


def test_overlapping_calls_are_named(p):
    f = p.write("a.txt", b"0")
    p.event("SessionStart")
    one = p.begin("slow")
    two = p.begin("fast", session="s2")
    f.write_bytes(b"11")
    p.end(two)
    p.end(one)
    log = p.run("log")
    assert "Bash: fast" in log and "step 1 was open too (running at the same time, or refused), so a change may belong there" in log


def test_connect_and_disconnect_leave_other_hooks_as_they_were(p):
    settings = p.root / ".claude" / "settings.local.json"
    old = {
        "permissions": {"allow": ["Bash(ls)"]},
        "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "other --check wonbon"}]}], "Stop": [{"hooks": [{"type": "command", "command": "울림"}]}]},
    }
    settings.parent.mkdir()
    settings.write_text(json.dumps(old, ensure_ascii=False), encoding="utf-8")
    before = settings.read_bytes()
    assert "They work from the next session on." in p.run("connect")
    now = json.loads(settings.read_text(encoding="utf-8"))
    assert now["hooks"]["PreToolUse"][0] == old["hooks"]["PreToolUse"][0]
    assert now["hooks"]["PreToolUse"][1]["hooks"][0]["args"] == ["-P", "-m", "wonbon", "hook"]
    assert sorted(now["hooks"]) == sorted(claude_code.EVENTS)
    assert "already in" in p.run("connect")
    assert (settings.parent / "settings.local.json.before-wonbon-1").read_bytes() == before
    p.run("disconnect")
    assert json.loads(settings.read_text(encoding="utf-8")) == old
    assert "There are no wonbon hooks" in p.run("disconnect")


def test_settings_that_cannot_be_read_are_left_alone(p):
    f = p.write(".claude/settings.local.json", b"{broken")
    assert "was not changed because it cannot be read" in p.run("connect", code=1)
    assert f.read_bytes() == b"{broken"
    with pytest.raises(WonbonError):
        claude_code.disconnect(str(f))


def test_unknown_folder_and_unknown_file(p):
    assert "Nothing is kept for" in p.run("log", code=1)
    p.write("a.txt", b"a")
    p.event("SessionStart")
    p.tool("ls", lambda: None)
    assert "nothing.txt is not known" in p.run("restore", "nothing.txt", "--before", 1, code=1)
    assert "There is no step 9. The kept steps are 1 to" in p.run("restore", "a.txt", "--before", 9, code=1)
    assert "is not inside" in p.run("restore", "../a.txt", "--before", 1, code=1)


def test_the_example_runs():
    example = Path(__file__).parent.parent / "examples" / "overwrite_and_restore.py"
    r = subprocess.run([sys.executable, str(example)], capture_output=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr
    assert "changed     measurements.csv (33 bytes to 28 bytes)" in r.stdout
    assert r.stdout.endswith("The file is byte for byte as it was.\n")


def pending(store_home):
    return [f.read_text(encoding="utf-8") for f in store_home.rglob("gap-*")]


def test_a_hook_that_takes_too_long_gives_up_silently_and_the_log_shows_the_gap(p, store_home):
    f = p.write("a.txt", b"one")
    p.event("SessionStart")
    code = "import sys; from wonbon import claude_code; claude_code.OTHER = 1; sys.exit(claude_code.hook())"
    with Store(str(p.root)) as s, s.locked():  # somebody else holds the lock all the time
        start = time.monotonic()
        r = subprocess.run([sys.executable, "-P", "-c", code], input=json.dumps(payload(p.root, "PreToolUse")).encode(), capture_output=True, timeout=50)
        assert time.monotonic() - start < 40
    assert (r.returncode, r.stdout, r.stderr) == (0, b"", b"")
    assert pending(store_home) == ["no look at PreToolUse: not done after 1 seconds. wonbon status in a terminal looks without a time limit"]
    f.write_bytes(b"two!")
    p.event("Stop")
    log = p.run("log")
    assert "gap: no look at PreToolUse: not done after 1 seconds." in log and "may be logged under a later step" in log
    assert "changed     a.txt (3 bytes to 4 bytes)" in log
    assert pending(store_home) == []


def test_an_error_in_the_hook_is_silent_and_noted(p, monkeypatch, capsys, store_home):
    import io

    p.event("SessionStart")

    def broken(*a):
        raise RuntimeError("no luck")

    with monkeypatch.context() as m:
        m.setattr(claude_code, "handle", broken)
        m.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(payload(p.root, "PostToolUse")).encode())))
        assert claude_code.hook() == 0
    got = capsys.readouterr()
    assert (got.out, got.err) == ("", "")
    assert "gap: no look at PostToolUse: RuntimeError: no luck" in p.run("log")


@pytest.mark.parametrize("old", [b'{"permissions":{"allow":["Bash(ls)"]},   "x":"\\ud55c"}', b"{\r\n\t\"hooks\": {}\r\n}", b"\xef\xbb\xbf{}\n", b"", None])
def test_disconnect_gives_back_the_same_bytes(p, old):
    f = p.root / ".claude" / "settings.local.json"
    f.parent.mkdir()
    if old is not None:
        f.write_bytes(old)
    p.run("connect")
    p.run("connect")
    p.run("disconnect")
    assert {x.name: x.read_bytes() for x in f.parent.iterdir()} == ({} if old is None else {f.name: old})


def test_disconnect_keeps_what_was_added_after_connect(p):
    f = p.write(".claude/settings.local.json", b'{"a":1}')
    p.run("connect")
    now = json.loads(f.read_text(encoding="utf-8"))
    f.write_text(json.dumps(now | {"b": 2}), encoding="utf-8")
    p.run("disconnect")
    assert json.loads(f.read_text(encoding="utf-8")) == {"a": 1, "b": 2}
    assert (f.parent / "settings.local.json.before-wonbon-1").read_bytes() == b'{"a":1}'
