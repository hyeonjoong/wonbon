"""The store: one folder per project outside the project, with file contents by hash and a small database."""

from __future__ import annotations

import errno
import hashlib
import os
import sqlite3
import stat
import sys
import time
from contextlib import contextmanager
from typing import NamedTuple

from . import WonbonError
from .patterns import BUILT_IN_RULES, Rules, nfc, secret_names, secret_text

MB = 1024 * 1024
DEFAULTS = {"file_mb": 50, "store_mb": 2048, "days": 30, "files": 50000}
KEEP_FREE = 1024 * MB  # never fill the disk further than this
SECRET_SCAN = 1 * MB
LARGE, SECRET, FULL, UNREADABLE = "larger than the limit for one file", "looks like a secret", "the store is full", "cannot be read"
SETTLE_NS = 50_000_000
INT63 = (1 << 63) - 1  # SQLite has signed numbers
WINDOWS = os.name == "nt"

SCHEMA = """
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE pattern(kind TEXT, pattern TEXT, PRIMARY KEY(kind, pattern));
CREATE TABLE file(path TEXT PRIMARY KEY, size INTEGER, mtime INTEGER, ctime INTEGER, ino INTEGER, mode INTEGER, type TEXT, hash TEXT, note TEXT, again INTEGER);
CREATE TABLE step(id INTEGER PRIMARY KEY AUTOINCREMENT, session TEXT, agent TEXT, call TEXT, tool TEXT, command TEXT, started REAL, ended REAL, after_change INTEGER, during TEXT);
CREATE TABLE change(id INTEGER PRIMARY KEY AUTOINCREMENT, step INTEGER, path TEXT, kind TEXT, from_path TEXT,
  b_type TEXT, b_size INTEGER, b_mode INTEGER, b_hash TEXT, b_note TEXT, a_type TEXT, a_size INTEGER, a_mode INTEGER, a_hash TEXT, a_note TEXT);
CREATE INDEX change_step ON change(step);
CREATE INDEX change_path ON change(path);
CREATE INDEX step_call ON step(call);
PRAGMA user_version=1;
"""


class Entry(NamedTuple):
    """What is known about one file. hash is None when the content was not kept, and note says why."""

    path: str
    size: int
    mtime: int
    ctime: int
    ino: int
    mode: int
    type: str  # "file" or "link"
    hash: str | None
    note: str | None
    again: int  # 1: look at the content next time even if size and times are the same


class State(NamedTuple):
    type: str
    size: int
    mode: int
    hash: str | None
    note: str | None


def state_of(e: Entry) -> State:
    return State(e.type, e.size, e.mode, e.hash, e.note)


def home() -> str:
    if p := os.environ.get("WONBON_HOME"):
        return os.path.abspath(p)
    if os.name == "nt" and (p := os.environ.get("LOCALAPPDATA")):
        return os.path.join(p, "wonbon")
    return os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state"), "wonbon")


def folder_of(root: str) -> str:
    return os.path.join(home(), hashlib.sha256(os.path.normcase(root).encode("utf-8", "surrogateescape")).hexdigest()[:20])


def leave_gap(root: str, why: str) -> None:
    """Note that a hook could not do its work. A file of its own, because the database may be what does not work."""
    folder = folder_of(root)
    try:
        if os.path.exists(os.path.join(folder, "wonbon.db")) and sum(n.startswith("gap-") for n in os.listdir(folder)) < 100:
            with open(os.path.join(folder, f"gap-{time.time_ns()}-{os.getpid()}"), "x", encoding="utf-8", errors="replace", opener=lambda n, f: os.open(n, f, 0o600)) as h:
                h.write(why)
    except OSError:
        pass


def find_root(start: str) -> str | None:
    """The nearest folder at or above start that has a store."""
    here = os.path.realpath(start)
    while True:
        if os.path.exists(os.path.join(folder_of(here), "wonbon.db")):
            return here
        up = os.path.dirname(here)
        if up == here:
            return None
        here = up


def _signature(s: os.stat_result) -> tuple[int, int, int, int]:
    return s.st_size, s.st_mtime_ns, 0 if WINDOWS else s.st_ctime_ns, s.st_ino & INT63


class Store:
    def __init__(self, root: str, create: bool = False):
        self.root = os.path.realpath(root)
        if self.root in (os.path.dirname(self.root), os.path.realpath(os.path.expanduser("~"))):
            raise WonbonError("wonbon does not cover a whole home folder or disk. Start the agent in a project folder.")
        self.dir = folder_of(self.root)
        self.objects = os.path.join(self.dir, "objects")
        db = os.path.join(self.dir, "wonbon.db")
        if not create and not os.path.exists(db):
            raise WonbonError(f"Nothing is kept for {self.root} yet. Run: wonbon connect")
        os.makedirs(home(), mode=0o700, exist_ok=True)
        os.makedirs(self.dir, mode=0o700, exist_ok=True)
        os.makedirs(self.objects, mode=0o700, exist_ok=True)
        if os.name != "nt":
            for d in (self.dir, self.objects):
                if stat.S_IMODE(os.stat(d).st_mode) & 0o077:
                    os.chmod(d, 0o700)
            os.close(os.open(db, os.O_CREAT | os.O_RDWR, 0o600))
        try:
            self.db = sqlite3.connect(db, timeout=60, isolation_level=None)
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=NORMAL")
            if self.db.execute("PRAGMA user_version").fetchone()[0] == 0:
                with self.locked():
                    if self.db.execute("PRAGMA user_version").fetchone()[0] == 0:
                        for sql in SCHEMA.split(";"):
                            self.db.execute(sql)
                        self.set("root", self.root)
        except sqlite3.DatabaseError as e:
            raise WonbonError(f"The store in {self.dir} cannot be used: {e}. If it is damaged, move that folder away and wonbon starts a new one.") from e
        self.used = int(self.get("bytes", "0"))
        self.partial: list[str] = []
        self.ignored: list[str] = []
        self._read_gaps()

    def _read_gaps(self) -> None:
        """Put the notes that failed hooks left behind into the log."""
        notes = sorted(n for n in os.listdir(self.dir) if n.startswith("gap-"))
        if not notes:
            return
        with self.locked():
            for name in notes:
                try:
                    with open(os.path.join(self.dir, name), encoding="utf-8", errors="replace") as h:
                        text = h.read(1000)
                    at = int(name.split("-")[1]) / 1e9
                    os.unlink(os.path.join(self.dir, name))
                except (OSError, ValueError):  # another process was faster
                    continue
                step = self.new_step("", "", "", "gap", text)
                self.db.execute("UPDATE step SET started=?,ended=? WHERE id=?", (at, at, step))

    def close(self) -> None:
        self.db.close()

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *a: object) -> None:
        self.close()

    @contextmanager
    def locked(self):
        """One writer at a time. A crash inside leaves the database as it was before."""
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        self.db.execute("COMMIT")

    def get(self, key: str, default: str = "") -> str:
        r = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return r[0] if r else default

    def set(self, key: str, value: object) -> None:
        self.db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (key, str(value)))

    def limit(self, name: str) -> int:
        return int(self.get("limit_" + name, str(DEFAULTS[name])))

    def patterns(self, kind: str) -> list[str]:
        return [r[0] for r in self.db.execute("SELECT pattern FROM pattern WHERE kind=? ORDER BY rowid", (kind,))]

    # contents

    def object_path(self, digest: str) -> str:
        return os.path.join(self.objects, digest[:2], digest[2:])

    def _room(self) -> int:
        try:
            if os.name == "nt":
                import shutil

                free = shutil.disk_usage(self.dir).free
            else:
                v = os.statvfs(self.dir)
                free = v.f_bavail * v.f_frsize
        except OSError:
            free = KEEP_FREE
        return min(self.limit("store_mb") * MB - self.used, free - KEEP_FREE)

    def _put(self, digest: str, data: bytes | None, tmp: str | None, size: int) -> None:
        final = self.object_path(digest)
        try:
            if os.stat(final).st_size == size:
                if tmp:
                    os.unlink(tmp)
                return
        except OSError:
            os.makedirs(os.path.dirname(final), mode=0o700, exist_ok=True)
        if tmp is None:
            tmp = self._tmp()
            try:
                with os.fdopen(os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0), 0o600), "wb") as h:
                    h.write(data or b"")
            except OSError:  # a full disk: do not make it fuller
                if os.path.exists(tmp):
                    os.unlink(tmp)
                raise
        os.replace(tmp, final)
        self.used += size
        self.room -= size

    def _tmp(self) -> str:
        return os.path.join(self.objects, "tmp-" + os.urandom(8).hex())

    def _keep(self, path: str, s: os.stat_result) -> Entry:
        """Read a file and store its content if the rules allow it."""
        full = os.path.join(self.root, path)
        size, mtime, ctime, ino = _signature(s)
        mode = stat.S_IMODE(s.st_mode)
        if stat.S_ISLNK(s.st_mode):
            data = os.fsencode(os.readlink(full))
            digest = hashlib.sha256(data).hexdigest()
            self._put(digest, data, None, len(data))
            return Entry(path, size, mtime, ctime, ino, mode, "link", digest, None, 0)

        def without(note: str, again: int = 0) -> Entry:
            self.hit_full = self.hit_full or note == FULL
            return Entry(path, size, mtime, ctime, ino, mode, "file", None, note, again)

        allowed = self.allow.covers(path)
        if not allowed and secret_names().covers(path):
            return without(SECRET)
        if size > self.file_limit:
            return without(LARGE)
        tmp = None
        try:
            fd = os.open(full, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
            with os.fdopen(fd, "rb") as h:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    return without(UNREADABLE, 1)
                if size <= SECRET_SCAN:
                    data = h.read(SECRET_SCAN + 1)
                    if len(data) > SECRET_SCAN:
                        return without(UNREADABLE, 1)  # it is growing while we read
                    if not allowed and secret_text().search(data):
                        return without(SECRET)
                    digest, length = hashlib.sha256(data).hexdigest(), len(data)
                    if length > self.room and not os.path.exists(self.object_path(digest)):
                        return without(FULL)
                    self._put(digest, data, None, length)
                elif size > self.room:  # it needs no room when the same content is there already
                    digest = hashlib.file_digest(h, "sha256").hexdigest()
                    if not os.path.exists(self.object_path(digest)):
                        return without(FULL)
                    length = h.tell()
                else:
                    tmp, digester, length = self._tmp(), hashlib.sha256(), 0
                    with os.fdopen(os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0), 0o600), "wb") as out:
                        while chunk := h.read(MB):
                            length += len(chunk)
                            if length > self.file_limit:
                                break
                            digester.update(chunk)
                            out.write(chunk)
                    if length > self.file_limit:
                        os.unlink(tmp)
                        return without(LARGE, 1)
                    digest = digester.hexdigest()
                    self._put(digest, None, tmp, length)
            now = os.lstat(full)
        except OSError as e:
            if tmp and os.path.exists(tmp):
                os.unlink(tmp)
            if e.errno in (errno.ENOSPC, errno.EDQUOT if hasattr(errno, "EDQUOT") else errno.ENOSPC):
                return without(FULL)
            return without(UNREADABLE, 1)
        age = time.time_ns() - (mtime if os.name == "nt" else ctime)
        coarse = mtime % 1_000_000_000 == 0 and 0 <= time.time_ns() - mtime < 3_000_000_000  # a disk that keeps whole seconds
        # A file that changed while it was read, or a moment before, is read again next time: its times may not show a further change.
        unsettled = _signature(now) != (size, mtime, ctime, ino) or abs(age) < SETTLE_NS or coarse
        return Entry(path, length, mtime, ctime, ino, mode, "file", digest, None, int(unsettled))

    def content(self, digest: str) -> bytes:
        try:
            with open(self.object_path(digest), "rb") as h:
                data = h.read()
        except OSError as e:
            raise WonbonError(f"The kept content {digest[:12]} is missing from the store: {e.strerror}") from e
        if hashlib.sha256(data).hexdigest() != digest:
            raise WonbonError(f"The kept content {digest[:12]} is damaged. It was not used.")
        return data

    # the project folder

    def _walk(self, known: dict[str, tuple], unseen: dict[str, tuple]) -> list[tuple[str, os.stat_result, tuple | None]]:
        """Find new files and files that may have changed. Takes every file it meets out of unseen. Never follows links.

        This runs over every file before and after every call, so the common case (known, same signature) is kept short.
        """
        touched = []
        skip = os.path.realpath(home())
        include = Rules(self.patterns("include") + self.patterns("guard"))
        stack: list[tuple[str, list[tuple[str, Rules]], bool]] = [("", [], False)]
        try:
            with open(os.path.join(self.root, ".git", "info", "exclude"), encoding="utf-8", errors="replace") as h:
                stack = [("", [("", Rules(h.read().splitlines()))], False)]
        except OSError:
            pass
        count, most = 0, self.limit("files")
        while stack:
            folder, rules, inside_ignored = stack.pop()
            try:
                with os.scandir(os.path.join(self.root, folder) if folder else self.root) as it:
                    entries = list(it)
            except OSError as e:
                if not isinstance(e, FileNotFoundError):
                    self.partial.append(f"{folder or '.'} (folder cannot be read)")
                continue
            for e in entries:
                if e.name == ".gitignore" and not inside_ignored and e.is_file():
                    try:
                        with open(e.path, encoding="utf-8", errors="replace") as h:
                            rules = [(folder, Rules(h.read(MB).splitlines())), *rules]
                    except OSError:
                        pass
            for e in entries:
                path = f"{folder}/{e.name}" if folder else e.name
                try:
                    is_dir = e.is_dir(follow_symlinks=False)
                    if is_dir and getattr(e, "is_junction", bool)():
                        continue
                    old = None if is_dir or self.recheck else known.get(path)
                    if old is None:
                        ignored = inside_ignored or self._ignored(path, e.name, is_dir, rules)
                        if ignored:
                            if is_dir and include.rules and (include.may_hold(path) or include.covers(path + "/x")):
                                stack.append((path, rules, True))
                                continue
                            if is_dir or not include.covers(path):
                                if not inside_ignored and not BUILT_IN_RULES.match(e.name, is_dir):
                                    self.ignored.append(path + ("/" if is_dir else ""))
                                continue
                        if not path.isascii():
                            try:
                                path.encode("utf-8")
                            except UnicodeEncodeError:
                                self.partial.append(f"{ascii(path)} (name is not valid UTF-8)")
                                continue
                    if is_dir:
                        if e.path != skip:
                            stack.append((path, rules, False))
                        continue
                    # On Windows the values that come with a folder listing can be old and have no file number.
                    s = os.lstat(e.path) if WINDOWS else e.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                except OSError:
                    self.partial.append(f"{path} (cannot be read)")
                    continue
                count += 1
                if count > most:
                    self.partial.append(f"everything after the first {most:,} files (limit)")
                    return touched
                old = unseen.pop(path, None)
                if old and not old[5] and old[4] == s.st_ino & INT63 and old[2] == s.st_mtime_ns and old[1] == s.st_size and (WINDOWS or old[3] == s.st_ctime_ns):
                    continue
                if stat.S_ISREG(s.st_mode) or stat.S_ISLNK(s.st_mode):
                    touched.append((path, s, old))
                elif old:
                    unseen[path] = old
        return touched

    def _ignored(self, path: str, name: str, is_dir: bool, rules: list[tuple[str, Rules]]) -> bool:
        if BUILT_IN_RULES.match(name, is_dir):
            return True
        for base, r in rules:
            hit = r.match(path[len(base) + 1 :] if base else path, is_dir)
            if hit is not None:
                return hit
        return False

    def sync(self, step: int | None = None) -> list[tuple]:
        """Bring the store up to date with the folder. Call it inside locked().

        Returns the changes as rows for the change table without the step. With step they are written down for that step.
        """
        self.used = int(self.get("bytes", "0"))
        self.partial, self.ignored, self.hit_full = [], [], False
        self.allow = Rules(self.patterns("allow"))
        self.file_limit = self.limit("file_mb") * MB
        self.room = self._room()
        used_before = self.used
        known = {r[0]: r for r in self.db.execute("SELECT path,size,mtime,ctime,ino,again FROM file")}
        rules_now = self._rules_signature(known)
        self.recheck = rules_now != self.get("rules")
        first = self.get("baseline") != "done"
        looked, looking = float(self.get("looked", "0")), time.time()
        # After a change of rules or limits, files turn up that were there all along. They are not new.
        may_be_old = self.recheck or self.get("partial") == "1"
        unseen = dict(known)
        touched = self._walk(known, unseen)
        replaced: dict[str, bool] = {}
        if self.partial:
            self._look_at_known(unseen, touched, replaced)
        if len(touched) > 1:
            guard = Rules(self.patterns("guard"))
            touched.sort(key=lambda t: (not guard.covers(t[0]), t[1].st_size))  # if room runs out, guarded and small files are kept first
        created: list[Entry] = []
        rows: list[tuple] = []
        inodes, born = set(), {}
        joined = []
        for path, s, raw in touched:
            old = self._entry(path) if raw else None
            try:
                new = self._keep(path, s)
            except OSError:
                if raw:
                    unseen[path] = raw
                continue
            if new != old:
                self.db.execute("INSERT OR REPLACE INTO file VALUES(?,?,?,?,?,?,?,?,?,?)", new)
            if old is None:
                created.append(new)
                inodes.add(new.ino)
                born[path] = max(s.st_ctime, s.st_mtime) if WINDOWS else s.st_ctime
            elif self._differs(old, new):
                rows.append((path, "changed", None, *state_of(old), *state_of(new)))
            elif old.mode != new.mode:
                rows.append((path, "mode", None, *state_of(old), *state_of(new)))
            if old and not old.hash and old.ctime != new.ctime and not self._differs(old, new):
                # Touched, with the old size and time, and the old content was not kept. If the content is kept later, it may be another one.
                joined.append((path, "joined", None, *state_of(old), *state_of(new)))
        gone, left = [], []
        for path in unseen:
            old = self._entry(path)
            if self._behind_link(path, replaced):
                gone.append(old)
                continue
            try:
                s = os.lstat(os.path.join(self.root, path))
                there = stat.S_ISREG(s.st_mode) or stat.S_ISLNK(s.st_mode)  # and not a folder that took its place
                if there and s.st_ino & INT63 not in inodes:
                    if not self.partial:
                        left.append(old)
                    continue
            except (FileNotFoundError, NotADirectoryError):
                pass
            except OSError:
                continue
            gone.append(old)
        self.db.executemany("DELETE FROM file WHERE path=?", [(e.path,) for e in gone + left])
        for x in self._pair(created, gone):
            if may_be_old and x[1] == "created" and born[x[0]] < looked:
                joined.append((x[0], "joined", None, x[8], None, None, None, "it was not covered then", *x[8:]))
            else:
                rows.append(x)
        self.set("looked", looking)
        self.set("partial", int(bool(self.partial)))
        rows += [(e.path, "left", None, *state_of(e), *[None] * 5) for e in left]
        rows.sort(key=lambda r: r[0])
        if self.used != used_before:
            self.set("bytes", self.used)
        if self.recheck:
            self.set("rules", rules_now)
        if first:
            self.set("baseline", "done")
            return []
        if joined:  # Not a change, but earlier steps must not take this content for the one the file had then.
            last = self.db.execute("SELECT COALESCE(MAX(id),0) FROM step").fetchone()[0]
            self.record(last, joined)
        if step is not None and rows:
            self.record(step, rows)
        return rows

    def _look_at_known(self, unseen: dict[str, tuple], touched: list, links: dict[str, bool]) -> None:
        """The walk did not get everywhere. Files that are known already are looked at one by one, so that no old content passes for a newer one."""
        fresh = {s.st_ino & INT63 for _, s, old in touched if old is None}  # may be a known file under a new name
        for path, old in list(unseen.items()):
            try:
                s = os.lstat(os.path.join(self.root, path))
            except OSError:
                continue
            if not (stat.S_ISREG(s.st_mode) or stat.S_ISLNK(s.st_mode)) or s.st_ino & INT63 in fresh or self._behind_link(path, links):
                continue
            del unseen[path]
            if old[5] or old[1:5] != _signature(s):
                touched.append((path, s, old))

    def _behind_link(self, path: str, known: dict[str, bool]) -> bool:
        """True when a folder above the file is a link now. What can be seen through it is not the file we knew."""
        parts = path.split("/")
        for i in range(1, len(parts)):
            folder = "/".join(parts[:i])
            if folder not in known:
                known[folder] = os.path.islink(os.path.join(self.root, folder))
            if known[folder]:
                return True
        return False

    def _entry(self, path: str) -> Entry:
        return Entry._make(self.db.execute("SELECT * FROM file WHERE path=?", (path,)).fetchone())

    def _rules_signature(self, known: dict[str, tuple]) -> str:
        """Changes when an ignore file or a pattern changes. Then every path is held against the rules again."""
        h = hashlib.sha256()
        for path in [".gitignore", ".git/info/exclude", *sorted(p for p in known if p.endswith("/.gitignore"))]:
            try:
                s = os.stat(os.path.join(self.root, path))
                h.update(f"{path}|{s.st_size}|{s.st_mtime_ns}|{s.st_ino}\n".encode())
            except OSError:
                pass
        for kind in ("include", "guard"):
            h.update(repr((kind, self.patterns(kind))).encode("utf-8", "replace"))
        return h.hexdigest()

    @staticmethod
    def _differs(a: Entry, b: Entry) -> bool:
        if a.type != b.type:
            return True
        if a.hash and b.hash:
            return a.hash != b.hash
        return (a.size, a.mtime) != (b.size, b.mtime)

    @staticmethod
    def _pair(created: list[Entry], gone: list[Entry]) -> list[tuple]:
        """A file that vanished while the same content turned up under another name was moved."""
        rows, by_ino, by_hash = [], {}, {}
        for e in gone:
            by_ino[e.ino] = e
            if e.hash and e.size:
                by_hash.setdefault((e.type, e.hash), []).append(e)
        taken: set[str] = set()
        found: dict[str, Entry] = {}
        for n in created:
            o = by_ino.get(n.ino)
            if o and o.path not in taken and o.type == n.type and (o.hash == n.hash if o.hash and n.hash else (o.size, o.mtime) == (n.size, n.mtime)):
                found[n.path] = o
                taken.add(o.path)
        for n in created:
            if n.path not in found and n.hash and n.size:
                same = [o for o in by_hash.get((n.type, n.hash), []) if o.path not in taken]
                if same:
                    name = n.path.rsplit("/", 1)[-1]
                    o = next((o for o in same if o.path.rsplit("/", 1)[-1] == name), same[0])
                    found[n.path] = o
                    taken.add(o.path)
        for n in created:
            o = found.get(n.path)
            rows.append((n.path, "moved", o.path, *state_of(o), *state_of(n)) if o else (n.path, "created", None, *[None] * 5, *state_of(n)))
        rows += [(o.path, "deleted", None, *state_of(o), *[None] * 5) for o in gone if o.path not in taken]
        return rows

    # steps

    def last_change(self) -> int:
        return self.db.execute("SELECT COALESCE(MAX(seq),0) FROM sqlite_sequence WHERE name='change'").fetchone()[0]

    def new_step(self, session: str, agent: str, call: str, tool: str, command: str, after: int | None = None) -> int:
        cur = self.db.execute(
            "INSERT INTO step(session,agent,call,tool,command,started,after_change) VALUES(?,?,?,?,?,?,?)",
            (session, agent, call, tool, command[:4000], time.time(), self.last_change() if after is None else after),
        )
        return int(cur.lastrowid or 0)

    def open_steps(self) -> list[int]:
        return [r[0] for r in self.db.execute("SELECT id FROM step WHERE ended IS NULL AND started>? ORDER BY id DESC", (time.time() - 6 * 3600,))]

    def record(self, step: int, rows: list[tuple]) -> None:
        self.db.executemany(f"INSERT INTO change VALUES(NULL,{step},{','.join('?' * 13)})", rows)

    def catch_up(self, session: str) -> tuple[int | None, list[tuple]]:
        """Record what changed since the last look. It belongs to the call that is running, or to nobody we know."""
        rows = self.sync()
        if not rows:
            return None, rows
        running = self.open_steps()
        if running:
            step = running[0]
            self._note_overlap(step, running[1:])
        else:
            step = self.new_step(session, "", "", "between calls", "", None)
            self.db.execute("UPDATE step SET ended=started WHERE id=?", (step,))
        self.record(step, rows)
        return step, rows

    def _note_overlap(self, step: int, others: list[int]) -> None:
        if others:
            r = self.db.execute("SELECT during FROM step WHERE id=?", (step,)).fetchone()
            ids = sorted({int(x) for x in (r[0] or "").split(",") if x} | set(others))
            self.db.execute("UPDATE step SET during=? WHERE id=?", (",".join(map(str, ids)), step))

    def finish(self, step: int) -> list[tuple]:
        rows = self.sync(step)
        if rows:
            self._note_overlap(step, [s for s in self.open_steps() if s != step])
        self.db.execute("UPDATE step SET ended=? WHERE id=?", (time.time(), step))
        return rows

    def reconsider(self, note: str) -> None:
        """Look again at the files that were left out for this reason, after a rule or a limit changed."""
        self.db.execute("UPDATE file SET again=1 WHERE note=?", (note,))

    # pruning

    def prune(self, days: float | None = None, max_bytes: int | None = None, spare: float = 0) -> tuple[int, int]:
        """Forget steps older than days, then the oldest ones until the store fits. The current state is always kept.

        Steps of the last spare seconds stay even if the store does not fit then.
        """
        days = self.limit("days") if days is None else days
        max_bytes = self.limit("store_mb") * MB if max_bytes is None else max_bytes
        with self.locked():
            before = self.db.execute("SELECT COUNT(*) FROM step").fetchone()[0]
            self._forget(self.db.execute("SELECT COALESCE(MAX(id),0) FROM step WHERE started<?", (time.time() - days * 86400,)).fetchone()[0])
            sizes = self._sizes()
            refs: dict[str, int] = {}  # content and the last step that needs it
            for step, b, a in self.db.execute("SELECT step,b_hash,a_hash FROM change ORDER BY step"):
                for x in (b, a):
                    if x:
                        refs[x] = step
            current = {r[0] for r in self.db.execute("SELECT DISTINCT hash FROM file WHERE hash IS NOT NULL")}
            total = sum(sizes.get(x, 0) for x in current | set(refs))
            drop = 0
            recent = self.db.execute("SELECT MIN(id) FROM step WHERE started>?", (time.time() - spare,)).fetchone()[0] if spare else None
            for x, step in sorted(refs.items(), key=lambda t: t[1]):
                if total <= max_bytes or (recent and step >= recent):
                    break
                drop = step
                if x not in current:
                    total -= sizes.get(x, 0)
            self._forget(drop)
            after = self.db.execute("SELECT COUNT(*) FROM step").fetchone()[0]
        with self.locked():  # contents go only after the steps that point to them are gone for good
            keep = {r[0] for r in self.db.execute("SELECT hash FROM file UNION SELECT b_hash FROM change UNION SELECT a_hash FROM change")}
            freed = left = 0
            for x, size in self._sizes().items():
                if x in keep:
                    left += size
                    continue
                try:
                    os.unlink(self.object_path(x) if len(x) == 64 else os.path.join(self.objects, x))
                    freed += size
                except OSError:
                    left += size
            self.set("bytes", left)
            self.set("pruned", time.time())
            self.reconsider(FULL)
        return before - after, freed

    def _forget(self, upto: int) -> None:
        self.db.execute("DELETE FROM change WHERE step<=?", (upto,))
        self.db.execute("DELETE FROM step WHERE id<=?", (upto,))

    def _sizes(self) -> dict[str, int]:
        out = {}
        for d in os.scandir(self.objects):
            if d.is_dir(follow_symlinks=False):
                for f in os.scandir(d.path):
                    out[d.name + f.name] = f.stat().st_size
            elif d.name.startswith("tmp-"):
                out[d.name] = d.stat().st_size
        return out


def relative(root: str, arg: str) -> str:
    """The path of a file inside the project, as wonbon writes it."""
    full = os.path.normpath(os.path.join(os.getcwd(), arg))
    for candidate in (full, os.path.join(os.path.realpath(os.path.dirname(full)), os.path.basename(full))):
        try:
            rel = os.path.relpath(candidate, root)
        except ValueError:  # another drive on Windows
            continue
        if rel != ".." and not rel.startswith(".." + os.sep) and not os.path.isabs(rel):
            return rel.replace(os.sep, "/")
    raise WonbonError(f"{arg} is not inside {root}.")


def same_name(a: str, b: str) -> bool:
    a, b = nfc(a), nfc(b)
    return a == b or (sys.platform in ("darwin", "win32") and a.casefold() == b.casefold())
