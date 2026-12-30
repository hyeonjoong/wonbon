"""What changed in which step, and the way back."""

from __future__ import annotations

import os
import stat
import time

from . import WonbonError
from .patterns import BUILT_IN_RULES
from .store import LARGE, State, Store, _signature, same_name

KIND = {"created": "created", "changed": "changed", "mode": "permissions", "moved": "moved", "deleted": "deleted", "left": "no longer covered"}


def shown(text: str) -> str:
    """Names and commands can hold anything. Nothing in them may steer the terminal."""
    return "".join(c if c.isprintable() else (" " if c in "\n\t\r" else ascii(c)[1:-1]) for c in text)


def size(n: int | None) -> str:
    if n is None:
        return "unknown size"
    if n < 1000:
        return f"{n} byte{'' if n == 1 else 's'}"
    if n < 1_000_000:
        return f"{n / 1000:.1f} kB"
    return f"{n / 1_000_000:.1f} MB"


def step_row(store: Store, step: int):
    r = store.db.execute("SELECT id,session,agent,tool,command,started,ended,after_change,during FROM step WHERE id=?", (step,)).fetchone()
    if not r:
        lo, hi = store.db.execute("SELECT MIN(id),MAX(id) FROM step").fetchone()
        raise WonbonError(f"There is no step {step}." + (f" The kept steps are {lo} to {hi}." if lo else " No step is kept yet."))
    return r


def title(row) -> str:
    _, _, agent, tool, command, started, *_ = row
    at = time.strftime("%m-%d %H:%M:%S", time.localtime(started))
    text = " ".join(shown(command or "").split())
    text = text if len(text) <= 110 else text[:107] + "..."
    return f"step {row[0]}  {at}  {shown(tool)}" + (f": {text}" if text else "") + (f"  (agent {shown(agent)})" if agent else "")


def changes(store: Store, step: int) -> list[tuple]:
    columns = "path,kind,from_path,b_type,b_size,b_mode,b_hash,b_note,a_type,a_size,a_mode,a_hash,a_note"
    return store.db.execute(f"SELECT {columns} FROM change WHERE step=? AND kind<>'joined' ORDER BY id", (step,)).fetchall()


def describe(row: tuple) -> str:
    path, kind, src = shown(row[0]), row[1], row[2]
    b, a = State(*row[3:8]), State(*row[8:13])
    if kind == "moved":
        text = f"{shown(src)} to {path}"
    elif kind == "mode":
        text = f"{path} ({b.mode:o} to {a.mode:o})"
    elif kind == "changed":
        text = f"{path} ({size(b.size)} to {size(a.size)})"
    else:
        text = f"{path} ({size((b if kind in ('deleted', 'left') else a).size)})"
    if kind != "created" and b.hash is None:
        text += f", original not kept: {b.note}"
    return f"{KIND[kind]:<11} {text}"


def log(store: Store, session: str | None = None, count: int = 20, every: bool = False) -> str:
    where, args = ["1"], []
    if session:
        where.append("session LIKE ? || '%'")
        args.append(session)
    if not every:
        where.append("(id IN (SELECT step FROM change WHERE kind<>'joined') OR tool='gap')")
    rows = store.db.execute(f"SELECT id,session,agent,tool,command,started,ended,after_change,during FROM step WHERE {' AND '.join(where)} ORDER BY id DESC LIMIT ?", (*args, count)).fetchall()
    out = []
    for row in reversed(rows):
        out.append(title(row))
        found = changes(store, row[0])
        out += [f"  {describe(c)}" for c in found[:10]]
        if len(found) > 10:
            out.append(f"  and {len(found) - 10} more. See: wonbon diff {row[0]}")
        if row[3] == "gap":
            out.append("  Changes from around this time may be logged under a later step, and contents that existed only in between were not kept.")
        elif not found:
            out.append("  no file changed")
        elif row[8] and row[3] != "restore":
            out.append(f"  step {row[8].replace(',', ', ')} was open too (running at the same time, or refused), so a change may belong there")
    return "\n".join(out) if out else "No change is recorded yet."


def before(store: Store, path: str, step: int) -> tuple[str, State | None]:
    """The state of a file just before a step began. None: the file did not exist."""
    start = step_row(store, step)[7]
    names = [r[0] for r in store.db.execute("SELECT path FROM file UNION SELECT path FROM change UNION SELECT from_path FROM change WHERE from_path IS NOT NULL")]
    if path not in names:
        close = [n for n in names if same_name(n, path)]
        if not close and any(BUILT_IN_RULES.match(part, True) for part in path.split("/")):
            raise WonbonError(f"{shown(path)} was not kept: .git and rebuilt folders such as node_modules are not covered.")
        if not close and any(path == i.rstrip("/") or path.startswith(i.rstrip("/") + "/") for i in store.ignored):
            raise WonbonError(f"{shown(path)} is left out by an ignore rule, so nothing of it was kept. To keep it from now on: wonbon include {_quote(path)}")
        if not close:
            raise WonbonError(f"{shown(path)} is not known. wonbon log shows the names, wonbon status shows what is not covered.")
        # Two spellings of one name: take the one that changed first after the step began.
        firsts = {n: store.db.execute("SELECT MIN(id) FROM change WHERE id>? AND (path=? OR from_path=?)", (start, n, n)).fetchone()[0] for n in close}
        path = min(close, key=lambda n: (firsts[n] is None, firsts[n] or 0))
    r = store.db.execute("SELECT path,from_path,b_type,b_size,b_mode,b_hash,b_note FROM change WHERE id>? AND (path=? OR from_path=?) ORDER BY id LIMIT 1", (start, path, path)).fetchone()
    if r:
        existed = r[1] == path or (r[1] is None and r[2] is not None)
        return path, State(*r[2:]) if existed else None
    r = store.db.execute("SELECT type,size,mode,hash,note FROM file WHERE path=?", (path,)).fetchone()
    return path, State(*r) if r else None


def _inside(store: Store, path: str) -> str:
    """The full path for writing. Refuses to write through a link that leads somewhere else."""
    here = store.root
    for part in path.split("/")[:-1]:
        here = os.path.join(here, part)
        if os.path.islink(here) or (os.path.lexists(here) and not os.path.isdir(here)):
            raise WonbonError(f"{shown(os.path.relpath(here, store.root))} is now a link or a file, so nothing was written there. Use --to with another path.")
    return os.path.join(store.root, path)


def _write_new(full: str, data: bytes, state: State) -> None:
    """Write a file that must not exist yet."""
    os.makedirs(os.path.dirname(full), exist_ok=True)
    if state.type == "link":
        os.symlink(os.fsdecode(data), full)
        return
    with open(full, "xb", opener=lambda name, flags: os.open(name, flags, 0o600)) as h:  # nobody else reads it before it has its own mode
        try:
            h.write(data)
            h.flush()
            os.fsync(h.fileno())
        except BaseException:  # a full disk or Ctrl-C: do not leave half a file
            h.close()
            os.unlink(full)
            raise
    os.chmod(full, state.mode & 0o777)


def restore(store: Store, path: str, step: int, replace: bool = False, to: str | None = None) -> str:
    """Bring back the content a file had before a step. The present file is never lost."""
    with store.locked():
        # Read the present file again whatever its size and times say: it may be replaced now.
        store.db.executemany("UPDATE file SET again=1 WHERE path=?", [r for r in store.db.execute("SELECT path FROM file").fetchall() if same_name(r[0], path)])
        store.catch_up("")
    path, state = before(store, path, step)
    name = shown(path)
    if state is None:
        raise WonbonError(f"{name} did not exist before step {step}, so there is nothing to bring back.")
    if state.hash is None:
        raise WonbonError(f"The content of {name} before step {step} was not kept: {state.note}.")
    data = store.content(state.hash)
    with store.locked():
        me = store.new_step("", "", "", "restore", f"{path} before step {step}")
        rows = store.sync()  # whatever changed since the look above is somebody else's
        if rows:
            other = store.new_step("", "", "", "between calls", "")
            store.db.execute("UPDATE step SET ended=started WHERE id=?", (other,))
            store.record(other, rows)
            store.db.execute("UPDATE step SET after_change=? WHERE id=?", (store.last_change(), me))
        if to is not None:
            full = os.path.abspath(to)
            if os.path.lexists(full):
                raise WonbonError(f"{shown(to)} exists already. Choose a name that is free.")
            _write_new(full, data, state)
            where = shown(to)
        else:
            full = _inside(store, path)
            present = os.path.lexists(full)
            if present and not replace:
                full, where = _beside(store, path, step)
                _write_new(full, data, state)
            elif present:
                _replace(store, path, full, data, state)
                where = name
            else:
                _write_new(full, data, state)
                where = name
        store.finish(me)
    if to is None and present and replace:
        return f"{name} is again as it was before step {step} ({size(len(data))}). The version it replaced is kept. To undo: wonbon restore {_quote(path)} --before {me} --replace"
    text = f"Wrote {where} ({size(len(data))}), the content of {name} before step {step}."
    if to is None and present:
        text += " The present file was not touched. Add --replace to put the original back in its place."
    return text


def _quote(s: str) -> str:
    if os.name == "nt":
        return f'"{s}"'
    import shlex

    return shlex.quote(s)


def _beside(store: Store, path: str, step: int) -> tuple[str, str]:
    folder, _, name = path.rpartition("/")
    stem, ext = os.path.splitext(name)
    for i in range(1, 1000):
        rel = (folder + "/" if folder else "") + f"{stem}.before-step-{step}{'' if i == 1 else f'-{i}'}{ext}"
        full = os.path.join(store.root, rel)
        if not os.path.lexists(full):
            return full, shown(rel)
    raise WonbonError("There are too many copies beside this file already.")


def _replace(store: Store, path: str, full: str, data: bytes, state: State) -> None:
    now = os.lstat(full)
    if stat.S_ISDIR(now.st_mode):
        raise WonbonError(f"{shown(path)} is a folder now. Use --to with another path.")
    saved = store.db.execute("SELECT size,mtime,ctime,ino,hash,note,path FROM file").fetchall()
    signature = _signature(now)
    # The present file may be listed under another spelling (Data.csv and data.csv on a Mac), so look for the file itself.
    match = [r for r in saved if r[3] == signature[3] and same_name(r[6], path)]
    if not match:
        raise WonbonError(f"The present {shown(path)} is not covered, so it could not be saved first. It was not replaced. Run the command without --replace.")
    if match[0][4] is None:
        hint = " Raise the limit with: wonbon limit --file-mb N" if match[0][5] == LARGE else ""
        raise WonbonError(f"The present {shown(path)} could not be saved first ({match[0][5]}), so it was not replaced. Run the command without --replace.{hint}")
    tmp = os.path.join(os.path.dirname(full), ".wonbon-tmp-" + os.urandom(6).hex())
    try:
        _write_new(tmp, data, state)
        # Compare the content too: a program can set size and times back, and Windows shows no change time.
        if not _holds(full, store.content(match[0][4])) or _signature(os.lstat(full)) != match[0][:4]:
            raise WonbonError(f"{shown(path)} changed at this moment. It was not replaced. Try again.")
        os.replace(tmp, full)
    finally:
        if os.path.lexists(tmp):
            os.unlink(tmp)


def _holds(full: str, data: bytes) -> bool:
    if os.path.islink(full):
        return os.fsencode(os.readlink(full)) == data
    with open(full, "rb") as h:
        return h.read() == data


def _text(store: Store, state: State) -> list[str] | None:
    if state.type is None:
        return []
    if state.hash is None or (state.size or 0) > 2_000_000:
        return None
    data = store.content(state.hash)
    if b"\0" in data:
        return None
    try:
        return data.decode("utf-8").splitlines()
    except UnicodeDecodeError:
        return None


def diff(store: Store, step: int, only: str | None = None) -> str:
    import difflib

    row = step_row(store, step)
    out = [title(row)]
    found = [c for c in changes(store, step) if only is None or same_name(c[0], only) or same_name(c[2] or "", only)]
    if not found:
        return out[0] + "\n" + ("No file changed in this step." if only is None else f"{shown(only)} did not change in this step.")
    for c in found:
        out.append(describe(c))
        b, a = State(*c[3:8]), State(*c[8:13])
        if c[1] in ("moved", "mode", "left"):
            continue
        old, new = _text(store, b), _text(store, a)
        if old is None or new is None:
            note = " and ".join(sorted({s.note for s in (b, a) if s.type and s.hash is None and s.note}))
            out.append(f"  no text to compare ({note or 'binary or large'})")
            continue
        lines = list(difflib.unified_diff(old, new, "before", "after", lineterm="", n=2))
        out += ["  " + shown(x) for x in lines[:400]]
        if len(lines) > 400:
            out.append(f"  and {len(lines) - 400} more lines")
        if not lines:
            out.append("  the lines are the same, only line ends differ" if c[1] == "changed" else "  empty file")
    return "\n".join(out)


def last_session(store: Store) -> str:
    r = store.db.execute("SELECT session FROM step WHERE session<>'' ORDER BY id DESC LIMIT 1").fetchone()
    return r[0] if r else ""


def originals(store: Store, session: str | None = None) -> str:
    """Every file that existed when a call of the session first changed it, and how it is now."""
    session = session or last_session(store)
    rows = store.db.execute(
        "SELECT c.path,c.from_path,c.kind,c.step,c.b_type,c.b_size,c.b_mode,c.b_hash,c.b_note,s.tool FROM change c JOIN step s ON s.id=c.step"
        " WHERE c.kind<>'joined' AND s.session LIKE ? || '%' ORDER BY c.id",
        (session,),
    ).fetchall()
    out, seen, between = [], set(), {}
    now = {r[0]: State(*r[1:]) for r in store.db.execute("SELECT path,type,size,mode,hash,note FROM file")}
    for path, src, kind, step, *rest in rows:
        state, name = State(*rest[:5]), src or path
        if rest[5] == "between calls":  # by the person or something in the background, not by a call: what the next call finds is the original
            if src in seen:
                seen.add(path)
            elif kind != "created":
                between[name] = path
            continue
        new = src and path not in seen
        if name in seen:
            seen.update([path] if new else [])
            continue
        seen.update((name, path))
        if state.type is None:
            continue
        present = now.get(name)
        if present is None:
            is_now = f"moved to {shown(path)} in step {step}" if src else "gone"
        elif present.hash and present.hash == state.hash:
            is_now = "the same as the original again"
        else:
            is_now = f"different, {size(present.size)}"
        out.append(f"{shown(name)}: {size(state.size)} before step {step}, now {is_now}")
        if state.hash is None:
            out.append(f"  the original was not kept: {state.note}")
        elif present is None or present.hash != state.hash:
            out.append(f"  wonbon restore {_quote(name)} --before {step}" if name.isprintable() else "  the name has control characters, so no command is shown")
    head = f"Originals of session {shown(session) or '(none)'}"
    text = head + "\n" + ("\n".join(out) if out else "No file that existed before was changed.")
    rest = [name for name, path in between.items() if name not in seen and path not in seen]
    if rest:
        text += f"\nChanged only between calls, by you or in the background: {', '.join(map(shown, rest[:10]))}{f' and {len(rest) - 10} more' if len(rest) > 10 else ''}. See: wonbon log"
    return text
