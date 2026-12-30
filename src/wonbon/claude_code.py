"""Hooks for Claude Code. One command serves every event."""

from __future__ import annotations

import gc
import json
import os
import sys
import time

from . import WonbonError
from .patterns import Rules, mask
from .store import FULL, MB, Store, leave_gap

EVENTS = ("SessionStart", "PreToolUse", "PostToolUse", "PostToolUseFailure", "Stop", "SessionEnd")
LIMITS = {"SessionStart": 240}  # seconds; for every other event OTHER. Claude Code itself would wait for 300.
OTHER = 60
RECENT = 86400  # automatic pruning for size leaves the steps of the last day alone
READ_ONLY = {"Read", "Grep", "Glob", "LS", "WebFetch", "WebSearch", "TodoWrite", "ToolSearch", "AskUserQuestion"}


def me() -> str:
    """How the agent can call wonbon, also when it is not on the PATH. -P keeps Python from importing files of the project."""
    import shlex
    import shutil

    if shutil.which("wonbon"):
        return "wonbon"
    if os.name == "nt":  # Git Bash eats backslashes
        return f'"{sys.executable.replace(os.sep, "/")}" -P -m wonbon'
    return f"{shlex.quote(sys.executable)} -P -m wonbon"


def _what(d: dict, root: str) -> str:
    given = d.get("tool_input")
    given = given if isinstance(given, dict) else {}
    if isinstance(given.get("command"), str):
        return mask(given["command"][:20000])
    for key in ("file_path", "notebook_path", "path"):
        if isinstance(given.get(key), str):
            p = given[key]
            return p[len(root) + 1 :] if p.startswith(root + os.sep) else p
    return ""


def _guarded(store: Store, step: int | None, rows: list[tuple]) -> str:
    """The message for the agent when a file that must stay as it is has changed."""
    from .history import _quote, describe

    guard = Rules(store.patterns("guard"))
    hits = [r for r in rows if r[1] != "left" and any(p and guard.covers(p) for p in r[:1] + r[2:3])]
    if step is None or not hits:
        return ""
    out = [f"wonbon: a file that must stay as it is was changed. Noticed in step {step}:"]
    for r in hits[:10]:
        out.append(f"- {describe(r)}")
        name = r[2] or r[0]
        if r[3] is None:
            out.append("  It is new. Nothing was lost.")
        elif not name.isprintable():
            out.append("  The name has control characters, so no command is shown here. See: wonbon originals")
        elif r[6]:
            out.append(f"  Way back: {me()} restore {_quote(name)} --before {step} --replace")
        else:
            out.append("  There is no way back through wonbon, because its content was not kept.")
    if len(hits) > 10:
        out.append(f"- and {len(hits) - 10} more")
    out.append("Stop, tell the person which file changed and why, and offer to put it back. Do not go on working with the changed file.")
    return "\n".join(out)


def _sync(store: Store, work):
    """Run work under the lock. When the store is full, forget the oldest steps once and try again."""
    with store.locked():
        out = work()
    if store.hit_full and time.time() - float(store.get("pruned", "0")) > 600:
        store.prune(max_bytes=int(store.limit("store_mb") * MB * 0.8), spare=RECENT)
        with store.locked():
            store.catch_up("")
    return out


def start_text(store: Store) -> tuple[str, str]:
    """What the agent and the person are told at the start of a session."""
    files, kept = store.db.execute("SELECT COUNT(*),COUNT(hash) FROM file").fetchone()
    agent = [f"wonbon keeps the original of every file that changes in this folder ({kept:,} files), also when a shell command changes it."]
    agent.append(f"If a file was overwritten or deleted by mistake, do not rebuild it from memory: {me()} log, then {me()} restore FILE --before STEP.")
    guard = store.patterns("guard")
    if guard:
        agent.append("These must stay as they are: " + ", ".join(guard))
    person = ""
    if kept < files or store.partial:
        parts = [f"{n:,} {why}" for why, n in store.db.execute("SELECT note,COUNT(*) FROM file WHERE hash IS NULL GROUP BY note ORDER BY note")] + store.partial[:3]
        person = "wonbon does not keep: " + "; ".join(parts) + ". Details: wonbon status"
    return "\n".join(agent), person


def _root(d: dict) -> str:
    try:
        return os.path.realpath(os.environ.get("CLAUDE_PROJECT_DIR") or str(d.get("cwd") or "."))
    except (OSError, ValueError):  # the current folder is gone
        return os.sep


def handle(d: dict) -> dict:
    event = str(d.get("hook_event_name", ""))
    tool = str(d.get("tool_name", ""))
    if event not in EVENTS or (event in EVENTS[1:4] and tool in READ_ONLY):
        return {}
    root = _root(d)
    session, agent, call = str(d.get("session_id") or ""), str(d.get("agent_id") or ""), str(d.get("tool_use_id") or "")
    try:
        store = Store(root, create=True)
    except WonbonError as e:
        if event == "SessionStart":
            return {"systemMessage": f"wonbon is not keeping originals here. {e}"}
        leave_gap(root, f"{event}: {e}")
        return {}
    with store:
        if event == "SessionStart":
            if time.time() - float(store.get("pruned", "0")) > 86400:
                store.prune(spare=RECENT)
            _sync(store, lambda: store.catch_up(session))
            text, person = start_text(store)
            out: dict = {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}
            return out | ({"systemMessage": person} if person else {})

        def pre():
            step, rows = store.catch_up(session)
            store.new_step(session, agent, call, tool, _what(d, root))
            return step, rows

        def post():
            r = store.db.execute("SELECT id FROM step WHERE call=? AND session=? ORDER BY id DESC LIMIT 1", (call, session)).fetchone() if call else None
            step = r[0] if r else store.new_step(session, agent, call, tool, _what(d, root))
            return step, store.finish(step)

        def stop():
            found = store.catch_up(session)
            every = "" if event == "SessionEnd" else " AND agent=''"
            store.db.execute(f"UPDATE step SET ended=? WHERE session=? AND ended IS NULL{every}", (time.time(), session))
            return found

        step, rows = _sync(store, pre if event == "PreToolUse" else post if event.startswith("PostToolUse") else stop)
        text = _guarded(store, step, rows)
        person = "wonbon: a guarded file was changed. See: wonbon log" if text else ""
        if store.hit_full:
            person = f"{person} wonbon: {FULL}, so some new contents are not kept. See: wonbon status".strip()
        out = {"systemMessage": person} if person else {}
        if text and event in EVENTS[1:4]:
            out["hookSpecificOutput"] = {"hookEventName": event, "additionalContext": text}
        return out


def _give_up(root: str, event: str, seconds: float) -> None:
    """Called when the time is over. What this look had not finished is rolled back by the database."""
    leave_gap(root, f"no look at {event}: not done after {seconds:g} seconds. wonbon status in a terminal looks without a time limit")
    os._exit(0)


def hook() -> int:
    """Never stops the agent: on an error or after the time limit it says nothing and leaves a note for the log."""
    import threading

    gc.disable()  # a short process that makes many small objects: looking for garbage only costs time
    d: dict = {}
    timer = None
    try:
        got = json.loads(sys.stdin.buffer.read().decode("utf-8"))
        d = got if isinstance(got, dict) else {}
        event = str(d.get("hook_event_name", ""))
        seconds = LIMITS.get(event, OTHER)
        timer = threading.Timer(seconds, _give_up, (_root(d), event, seconds))
        timer.daemon = True
        timer.start()
        out = handle(d)
    except Exception as e:
        out = {}
        leave_gap(_root(d), f"no look at {d.get('hook_event_name', 'an event')}: {type(e).__name__}: {e}")
    if timer:
        timer.cancel()
    if out:
        sys.stdout.buffer.write((json.dumps(out, ensure_ascii=False) + "\n").encode("utf-8", "backslashreplace"))
    return 0


def _ours(h: object) -> bool:
    return isinstance(h, dict) and h.get("args") == ["-P", "-m", "wonbon", "hook"]


def _load(file: str) -> dict:
    try:
        with open(file, encoding="utf-8-sig") as h:
            text = h.read()
        data = json.loads(text) if text.strip() else {}
        hooks = data.get("hooks", {})
        if not isinstance(hooks, dict) or not all(isinstance(v, list) for v in hooks.values()):
            raise ValueError("hooks has an unexpected form")
        return data
    except FileNotFoundError:
        return {}
    except (ValueError, AttributeError, OSError) as e:
        raise WonbonError(f"{file} was not changed because it cannot be read: {e}") from e


def _save(file: str, data: dict) -> None:
    """Write the settings, after putting a copy of the old file next to it."""
    full = os.path.realpath(file)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    mode = None
    if os.path.exists(full):
        mode = os.stat(full).st_mode & 0o777
        with open(full, "rb") as h:
            old = h.read()
        i = 1
        while os.path.lexists(copy := f"{full}.before-wonbon-{i}"):
            i += 1
        with open(copy, "xb") as h:
            h.write(old)
        os.chmod(copy, mode)
    tmp = f"{full}.{os.getpid()}.tmp"
    with open(tmp, "x", encoding="utf-8", newline="\n") as h:
        h.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    if mode is not None:
        os.chmod(tmp, mode)
    os.replace(tmp, full)


def connect(file: str) -> bool:
    """Add the hooks. Returns False when nothing had to change."""
    data = _load(file)
    before = json.dumps(data)
    _remove(data)
    hooks = data.setdefault("hooks", {})
    for event in EVENTS:
        # Started without a shell, and with -P so that Python does not import files of the project, such as a planted json.py.
        entry: dict = {"matcher": "*"} if event in EVENTS[1:4] else {}
        entry["hooks"] = [{"type": "command", "command": sys.executable, "args": ["-P", "-m", "wonbon", "hook"], "timeout": 300}]
        hooks.setdefault(event, []).append(entry)
    if json.dumps(data) == before:
        return False
    _save(file, data)
    return True


def disconnect(file: str) -> bool:
    """Take the hooks out. If nothing else changed since connect, the file is again what it was, byte for byte."""
    data = _load(file)
    if not _remove(data):
        return False
    full = os.path.realpath(file)
    if not data.get("hooks"):
        data.pop("hooks", None)
    i = 1
    while os.path.lexists(f"{full}.before-wonbon-{i}"):
        i += 1
    for n in range(i - 1, 0, -1):
        copy = f"{full}.before-wonbon-{n}"
        try:
            old = _load(copy)
        except WonbonError:
            continue
        if not old.get("hooks"):
            old.pop("hooks", None)
        if json.dumps(old) == json.dumps(data):
            os.replace(copy, full)
            return True
    if not data and i == 1:  # connect made this file
        os.unlink(full)
        return True
    _save(file, data)
    return True


def _remove(data: dict) -> bool:
    hooks, found = data.get("hooks", {}), False
    for event in list(hooks):
        kept = []
        for entry in hooks[event]:
            inner = entry.get("hooks") if isinstance(entry, dict) else None
            if isinstance(inner, list) and any(map(_ours, inner)):
                found = True
                rest = [h for h in inner if not _ours(h)]
                if rest:
                    kept.append(entry | {"hooks": rest})
            else:
                kept.append(entry)
        if kept or not hooks[event]:
            hooks[event] = kept
        else:
            del hooks[event]
    if found and not hooks:
        del data["hooks"]
    return found
