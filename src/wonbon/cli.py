"""The command line."""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys

from . import WonbonError, __version__, claude_code, history
from .patterns import Rules, mask
from .store import DEFAULTS, FULL, LARGE, MB, SECRET, Store, find_root, relative

SETTINGS = os.path.join(".claude", "settings.local.json")


def _positive(text: str) -> int:
    n = int(text)
    if n < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return n


def _step(text: str) -> int:
    return _positive(text.removeprefix("step").strip())


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="wonbon", description="Keeps the original of every file an agent changes, also when a shell command or script did it.")
    p.add_argument("--version", action="version", version=__version__)
    p.add_argument("--project", metavar="DIR", help="the project folder (default: the nearest one above the current folder that wonbon knows)")
    s = p.add_subparsers(dest="do", required=True, metavar="COMMAND")
    c = s.add_parser("connect", help="add the hooks for Claude Code to this project")
    c.add_argument("--settings", metavar="FILE", help=f"settings file (default: {SETTINGS} in the project)")
    c = s.add_parser("disconnect", help="take the hooks out again, the kept originals stay")
    c.add_argument("--settings", metavar="FILE")
    c = s.add_parser("log", help="steps that changed files, with the command")
    c.add_argument("-n", type=_positive, default=20, help="how many steps (default 20)")
    c.add_argument("--all", action="store_true", help="also steps that changed nothing")
    c.add_argument("--session", metavar="ID", help="only this session (the first letters are enough)")
    c = s.add_parser("diff", help="what a step changed")
    c.add_argument("step", type=_step)
    c.add_argument("file", nargs="?")
    c = s.add_parser("restore", help="bring back a file as it was before a step")
    c.add_argument("file")
    c.add_argument("--before", type=_step, required=True, metavar="STEP")
    g = c.add_mutually_exclusive_group()
    g.add_argument("--replace", action="store_true", help="replace the present file, after saving it")
    g.add_argument("--to", metavar="PATH", help="write to this path, which must not exist")
    c = s.add_parser("originals", help="each file as it was before this session first changed it")
    c.add_argument("--session", metavar="ID", help="default: the last session")
    for name, text in (
        ("guard", "files that must stay as they are: the agent is told at once when one changes"),
        ("include", "keep files although an ignore rule leaves them out"),
        ("allow", "keep files although they look like secrets"),
    ):
        c = s.add_parser(name, help=text)
        c.add_argument("pattern", nargs="?", help="a path or a pattern as in .gitignore; without it the list is shown")
        c.add_argument("--remove", action="store_true")
    c = s.add_parser("limit", help="show or set the limits")
    c.add_argument("--file-mb", type=_positive, help=f"largest file that is kept (default {DEFAULTS['file_mb']})")
    c.add_argument("--store-mb", type=_positive, help=f"size of the store for this project (default {DEFAULTS['store_mb']})")
    c.add_argument("--files", type=_positive, help=f"number of files looked at (default {DEFAULTS['files']})")
    c.add_argument("--days", type=_positive, help=f"how long steps are kept (default {DEFAULTS['days']})")
    c = s.add_parser("prune", help="forget old steps now")
    c.add_argument("--days", type=_positive)
    c.add_argument("--store-mb", type=_positive)
    c = s.add_parser("snapshot", help="record the present state by hand, for agents without hooks")
    c.add_argument("note", nargs="?", default="")
    s.add_parser("status", help="what is covered, what is not, and where the store is")
    s.add_parser("hook", help="used by Claude Code")
    return p


def status(store: Store) -> str:
    with store.locked():
        store.catch_up("")
    files, kept = store.db.execute("SELECT COUNT(*),COUNT(hash) FROM file").fetchone()
    steps = store.db.execute("SELECT COUNT(*) FROM step").fetchone()[0]
    out = [f"project    {history.shown(store.root)}", f"store      {store.dir}"]
    out += [f"           {history.size(store.used)} of {store.limit('store_mb'):,} MB, {steps:,} steps", f"covered    {kept:,} files"]
    rest = store.db.execute("SELECT path,size,note FROM file WHERE hash IS NULL ORDER BY note,path").fetchall()
    if rest or store.partial:
        out.append(f"not kept   {files - kept:,} files (changes are noticed, contents are not kept)")
        out += [f"           {history.shown(p)} ({history.size(n)}): {why}" for p, n, why in rest[:20]]
        out += [f"           and {len(rest) - 20} more"] if len(rest) > 20 else []
        out += [f"           not looked at: {history.shown(p)}" for p in store.partial[:20]]
    if store.ignored:
        names = sorted(store.ignored)
        out.append("ignored    " + ", ".join(map(history.shown, names[:15])) + (f" and {len(names) - 15} more" if len(names) > 15 else ""))
        out.append("           To keep one anyway: wonbon include PATTERN")
    out.append("never      anything outside this folder, .git, and rebuilt folders such as node_modules and .venv")
    for kind in ("guard", "include", "allow"):
        if store.patterns(kind):
            out.append(f"{kind:<11}" + ", ".join(store.patterns(kind)))
    return "\n".join(out)


def pattern(store: Store, kind: str, text: str | None, remove: bool) -> str:
    if text is None:
        return "\n".join(store.patterns(kind)) or f"No {kind} pattern yet."
    if os.path.isabs(text):
        text = "/" + relative(store.root, text) + ("/" if text.endswith(("/", os.sep)) else "")
    text = text.removeprefix("./")
    if not Rules([text]).rules or text.startswith("!"):
        raise WonbonError(f"{text!r} is not a pattern that can match a file.")
    with store.locked():
        if remove:
            if not store.db.execute("DELETE FROM pattern WHERE kind=? AND pattern=?", (kind, text)).rowcount:
                raise WonbonError(f"{text} is not in the {kind} list. It has: {', '.join(store.patterns(kind)) or 'nothing'}")
        else:
            store.catch_up("")
            store.db.execute("INSERT OR IGNORE INTO pattern VALUES(?,?)", (kind, text))
            if kind == "allow":
                store.reconsider(SECRET)
        store.catch_up("")
        rules = Rules([text])
        hits = [(p, h, n) for p, h, n in store.db.execute("SELECT path,hash,note FROM file") if rules.covers(p)]
    if remove:
        return f"Removed {text} from the {kind} list. Contents that are already kept stay until they are pruned."
    lost = [f"{history.shown(p)} ({n})" for p, h, n in hits if h is None]
    out = f"Added {text} to the {kind} list. It matches {len(hits):,} covered {'file' if len(hits) == 1 else 'files'} now."
    if not hits:
        out += " Check the spelling, or name the folder if it is an ignored one (output/*.csv)."
    if lost:
        out += f"\nThe content of {len(lost):,} of them is not kept: {', '.join(lost[:5])}{' and more' if len(lost) > 5 else ''}"
    return out


def limits(store: Store, a: argparse.Namespace) -> str:
    with store.locked():
        for name in DEFAULTS:
            if getattr(a, name):
                store.set("limit_" + name, getattr(a, name))
        if a.file_mb:
            store.reconsider(LARGE)
        if a.store_mb:
            store.reconsider(FULL)
    names = {"file_mb": "largest file, MB", "store_mb": "whole store, MB", "days": "days kept", "files": "number of files"}
    return "\n".join(f"{text:<17} {store.limit(k):,}" for k, text in names.items())


def act(a: argparse.Namespace) -> str:
    if a.do in ("connect", "disconnect"):
        root = os.path.realpath(a.project or os.getcwd())
        file = a.settings or os.path.join(root, SETTINGS)
        if a.do == "disconnect":
            done = claude_code.disconnect(file)
            return f"Took the hooks out of {file}. The kept originals stay: wonbon log" if done else f"There are no wonbon hooks in {file}."
        with Store(root, create=True) as store:
            changed = claude_code.connect(file)
            with store.locked():
                store.catch_up("")
            text, person = claude_code.start_text(store)
            head = f"Added hooks to {file}. They work from the next session on." if changed else f"The hooks are already in {file}."
            left = sorted(store.ignored)
            names = ", ".join(map(history.shown, left[:10])) + (f" and {len(left) - 10} more" if len(left) > 10 else "")
            ignored = f"Left out by ignore rules: {names}. To keep one anyway: wonbon include PATTERN" if left else ""
            return "\n".join(x for x in (head, text.split("\n")[0], person, ignored) if x)
    if a.project and not os.path.isdir(a.project):
        raise WonbonError(f"There is no folder {a.project}.")
    root = os.path.realpath(a.project) if a.project else find_root(os.getcwd())
    if root is None and a.do != "snapshot":
        raise WonbonError("wonbon does not know this folder. Go to the project folder and run: wonbon connect")
    with Store(root or os.getcwd(), create=a.do == "snapshot") as store:
        if a.do == "log":
            return history.log(store, a.session, a.n, a.all)
        if a.do == "diff":
            return history.diff(store, a.step, relative(store.root, a.file) if a.file else None)
        if a.do == "restore":
            return history.restore(store, relative(store.root, a.file), a.before, a.replace, a.to)
        if a.do == "originals":
            return history.originals(store, a.session)
        if a.do in ("guard", "include", "allow"):
            return pattern(store, a.do, a.pattern, a.remove)
        if a.do == "limit":
            return limits(store, a)
        if a.do == "prune":
            steps, freed = store.prune(a.days, a.store_mb and a.store_mb * MB)
            return f"Forgot {steps:,} step{'' if steps == 1 else 's'} and freed {history.size(freed)}. The store has {history.size(int(store.get('bytes', '0')))}."
        if a.do == "snapshot":
            with store.locked():
                step = store.new_step("", "", "", "snapshot", mask(a.note))
                rows = store.finish(step)
            return f"Step {step}: {len(rows):,} {'change' if len(rows) == 1 else 'changes'} since the last look."
        return status(store)


def run(argv: list[str]) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    a = parser().parse_args(argv)
    if a.do == "hook":
        return claude_code.hook()
    try:
        print(act(a))
        return 0
    except WonbonError as e:
        print(f"wonbon: {e}", file=sys.stderr)
    except (OSError, sqlite3.Error) as e:
        print(f"wonbon: {type(e).__name__}: {e}", file=sys.stderr)
    return 1
