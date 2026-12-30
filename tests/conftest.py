import json
import os
import subprocess
import sys

import pytest

from wonbon import claude_code, cli


class Project:
    """A project folder with its own store, and an agent that calls tools in it."""

    def __init__(self, root, capsys):
        self.root, self.capsys, self.calls = root, capsys, 0

    def event(self, name, session="s1", **more):
        return claude_code.handle({"hook_event_name": name, "session_id": session, "cwd": str(self.root), **more})

    def begin(self, command="", session="s1", tool="Bash", agent=""):
        self.calls += 1
        d = {"tool_name": tool, "tool_use_id": f"call{self.calls}", "tool_input": {"command": command}, "agent_id": agent}
        self.last = self.event("PreToolUse", session, **d)
        return session, d

    def end(self, call, failed=False):
        return self.event("PostToolUseFailure" if failed else "PostToolUse", call[0], **call[1])

    def tool(self, command, work, session="s1"):
        call = self.begin(command, session)
        work()
        return self.end(call)

    def run(self, *args, code=0):
        got = cli.run(["--project", str(self.root), *map(str, args)])
        out = self.capsys.readouterr()
        assert got == code, out
        return out.err if code else out.out

    def write(self, name, data):
        f = self.root / name
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(data)
        return f


@pytest.fixture
def store_home(tmp_path, monkeypatch):
    monkeypatch.setenv("WONBON_HOME", str(tmp_path / "state"))
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    return tmp_path / "state"


@pytest.fixture
def p(tmp_path, store_home, monkeypatch, capsys):
    root = tmp_path / "project"
    root.mkdir()
    monkeypatch.chdir(root)
    return Project(root, capsys)


def spawn_hook(root, payload, **env):
    return subprocess.run([sys.executable, "-P", "-m", "wonbon", "hook"], input=json.dumps(payload).encode(), capture_output=True, cwd=root, env={**os.environ, **env}, timeout=60)
