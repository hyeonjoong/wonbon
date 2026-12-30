"""What a person sees after an agent changed files, checked against cases worked out by hand."""

import os
import random
import re
import shutil
import sys

import pytest

DOCX = b"PK\x03\x04" + bytes(range(256)) * 20


def test_script_overwrites_data_and_the_way_back(p):
    f = p.write("data/scores.csv", b"id,score\n1,10\n2,20\n")
    p.event("SessionStart")
    p.tool("python clean.py --token=abc123", lambda: f.write_bytes(b"id,score\n1,10\n"))
    log = p.run("log")
    assert re.fullmatch(r"step 1  \d\d-\d\d \d\d:\d\d:\d\d  Bash: python clean.py --token=\[masked\]\n  changed     data/scores.csv \(19 bytes to 14 bytes\)\n", log)
    assert p.run("diff", 1).splitlines()[1:] == ["changed     data/scores.csv (19 bytes to 14 bytes)", "  --- before", "  +++ after", "  @@ -1,3 +1,2 @@", "   id,score", "   1,10", "  -2,20"]
    assert "Wrote data/scores.before-step-1.csv (19 bytes)" in p.run("restore", "data/scores.csv", "--before", 1)
    assert (p.root / "data/scores.before-step-1.csv").read_bytes() == b"id,score\n1,10\n2,20\n"
    assert f.read_bytes() == b"id,score\n1,10\n"
    said = p.run("restore", "data/scores.csv", "--before", 1, "--replace")
    assert f.read_bytes() == b"id,score\n1,10\n2,20\n"
    undo = re.search(r"--before (\d+) --replace", said).group(1)
    p.run("restore", "data/scores.csv", "--before", undo, "--replace")
    assert f.read_bytes() == b"id,score\n1,10\n"


def test_second_copy_beside_gets_its_own_name(p):
    f = p.write("a.txt", b"one")
    p.event("SessionStart")
    p.tool("x", lambda: f.write_bytes(b"two"))
    p.run("restore", "a.txt", "--before", 1)
    p.run("restore", "a.txt", "--before", 1)
    assert sorted(x.name for x in p.root.iterdir()) == ["a.before-step-1-2.txt", "a.before-step-1.txt", "a.txt"]


def test_every_kind_of_change(p):
    p.write("moved.txt", b"content that moves")
    p.write("gone.docx", DOCX)
    p.write("edit.txt", b"a\n")
    p.write("same.txt", b"same")
    p.event("SessionStart")

    def work():
        (p.root / "sub").mkdir()
        os.rename(p.root / "moved.txt", p.root / "sub" / "new name.txt")
        (p.root / "gone.docx").unlink()
        p.write("edit.txt", b"b\n")
        p.write("made.txt", b"new")
        p.write("same.txt", b"same")

    p.tool("reorganise", work)
    assert p.run("log").splitlines()[1:] == [
        "  changed     edit.txt (2 bytes to 2 bytes)",
        "  deleted     gone.docx (5.1 kB)",
        "  created     made.txt (3 bytes)",
        "  moved       moved.txt to sub/new name.txt",
    ]
    assert "wrote gone.docx" in p.run("restore", "gone.docx", "--before", 1).lower()
    assert (p.root / "gone.docx").read_bytes() == DOCX
    p.run("restore", "moved.txt", "--before", 1)
    assert (p.root / "moved.txt").read_bytes() == b"content that moves"
    assert "did not exist before step 1" in p.run("restore", "made.txt", "--before", 1, code=1)
    assert "no text to compare (binary or large)" in p.run("diff", 1, "gone.docx")


def test_originals_go_back_to_the_first_change_of_the_session(p):
    a, b = p.write("a.txt", b"original"), p.write("b.txt", b"bbb")
    p.write("c.txt", b"ccccc")
    p.event("SessionStart")
    p.tool("one", lambda: a.write_bytes(b"first"), session="old")
    p.tool("two", lambda: a.write_bytes(b"second!"))
    p.tool("three", lambda: (a.write_bytes(b"third"), b.unlink(), p.write("new.txt", b"n")))
    p.tool("four", lambda: os.rename(p.root / "c.txt", p.root / "d.txt"))
    assert p.run("originals") == (
        "Originals of session s1\n"
        "a.txt: 5 bytes before step 2, now different, 5 bytes\n  wonbon restore a.txt --before 2\n"
        "b.txt: 3 bytes before step 3, now gone\n  wonbon restore b.txt --before 3\n"
        "c.txt: 5 bytes before step 4, now moved to d.txt in step 4\n  wonbon restore c.txt --before 4\n"
    )
    p.run("restore", "a.txt", "--before", 2, "--replace")
    assert a.read_bytes() == b"first"
    assert "a.txt: 5 bytes before step 2, now the same as the original again" in p.run("originals")
    assert "a.txt: 8 bytes before step 1" in p.run("originals", "--session", "old")


def test_originals_keep_what_the_person_wrote_before_the_agent_changed_it(p):
    edited = p.write("edited.csv", b"base")
    other = p.write("other.csv", b"o")
    p.run("connect")
    new = p.write("new.csv", b"typed by hand")
    edited.write_bytes(b"base and my edit")
    p.event("SessionStart")
    p.tool("clean", lambda: (new.write_bytes(b"x"), edited.write_bytes(b"y")))
    other.write_bytes(b"oo")
    late = p.write("late.csv", b"made during the session")
    p.tool("clean again", lambda: (late.write_bytes(b"z"), new.write_bytes(b"xx")))
    assert p.run("originals") == (
        "Originals of session s1\n"
        "edited.csv: 16 bytes before step 2, now different, 1 byte\n  wonbon restore edited.csv --before 2\n"
        "new.csv: 13 bytes before step 2, now different, 2 bytes\n  wonbon restore new.csv --before 2\n"
        "late.csv: 23 bytes before step 4, now different, 1 byte\n  wonbon restore late.csv --before 4\n"
        "Changed only between calls, by you or in the background: other.csv. See: wonbon log\n"
    )
    for f, step, was in ((edited, 2, b"base and my edit"), (new, 2, b"typed by hand"), (late, 4, b"made during the session")):
        p.run("restore", f.name, "--before", step, "--replace")
        assert f.read_bytes() == was


def test_originals_follow_a_file_that_the_person_moved_after_the_agent_changed_it(p):
    a = p.write("a.txt", b"original")
    p.event("SessionStart")
    p.tool("one", lambda: a.write_bytes(b"by the agent"))
    os.rename(a, p.root / "b.txt")
    p.tool("two", lambda: p.write("b.txt", b"again"))
    out = p.run("originals")
    assert out == "Originals of session s1\na.txt: 8 bytes before step 1, now gone\n  wonbon restore a.txt --before 1\n"


def test_changes_between_calls_are_not_blamed_on_the_next_call(p):
    f = p.write("a.txt", b"1")
    p.event("SessionStart")
    f.write_bytes(b"22")
    p.tool("ls", lambda: None)
    log = p.run("log", "--all")
    assert re.search(r"step 1 .* between calls\n  changed     a.txt \(1 byte to 2 bytes\)\nstep 2 .* Bash: ls\n  no file changed", log)


def test_same_size_and_restored_times_are_still_noticed(p):
    f = p.write("a.bin", b"AAAA")
    s = os.stat(f)
    p.event("SessionStart")
    p.event("SessionStart")

    def work():
        f.write_bytes(b"BBBB")
        os.utime(f, ns=(s.st_atime_ns, s.st_mtime_ns))

    p.tool("touch -r", work)
    if os.name != "nt":  # Windows has no time that a program cannot set back
        assert "changed     a.bin (4 bytes to 4 bytes)" in p.run("log")


def test_large_file_is_noticed_but_not_kept_and_cannot_be_replaced(p):
    p.run("snapshot")
    p.run("limit", "--file-mb", 1)
    f = p.write("big.bin", b"x" * 1_000_001)
    huge = p.write("huge.bin", b"y" * 1_048_577)
    out = p.event("SessionStart")
    assert out["systemMessage"] == "wonbon does not keep: 1 larger than the limit for one file. Details: wonbon status"
    p.tool("shrink", lambda: (f.write_bytes(b"small"), huge.write_bytes(b"tiny")))
    log = p.run("log", "-n", 1)
    assert "changed     big.bin (1.0 MB to 5 bytes)\n" in log
    assert "changed     huge.bin (1.0 MB to 4 bytes), original not kept: larger than the limit for one file" in log
    step = re.search(r"step (\d+)", log).group(1)
    p.run("restore", "big.bin", "--before", step, "--replace")
    assert f.read_bytes() == b"x" * 1_000_001
    assert "was not kept: larger than the limit" in p.run("restore", "huge.bin", "--before", step, code=1)
    f.write_bytes(b"z" * 2_000_000)
    p.event("Stop")
    assert "could not be saved first" in p.run("restore", "big.bin", "--before", step, "--replace", code=1)
    assert f.read_bytes() == b"z" * 2_000_000
    p.run("limit", "--file-mb", 3)
    p.run("restore", "big.bin", "--before", step, "--replace")
    assert f.stat().st_size == 1_000_001


def test_the_store_never_grows_past_its_limit(p, store_home):
    p.run("snapshot")
    p.run("limit", "--store-mb", 1)
    files = [p.write(f"f{i}.bin", bytes([i]) * 400_000) for i in range(4)]
    out = p.event("SessionStart")
    assert "2 the store is full" in out["systemMessage"]
    kept = sum(f.stat().st_size for f in store_home.rglob("*") if f.is_file() and len(f.name) == 62)
    assert kept == 800_000
    assert "f3.bin (400.0 kB): the store is full" in p.run("status")
    p.run("limit", "--store-mb", 100)
    p.run("prune")
    p.event("Stop")
    p.tool("wipe", lambda: [f.write_bytes(b"") for f in files])
    step = re.search(r"step (\d+)", p.run("log", "-n", 1)).group(1)
    p.run("restore", "f3.bin", "--before", step, "--replace")
    assert files[3].read_bytes() == bytes([3]) * 400_000


def test_prune_by_size_drops_the_oldest_steps_only(p):
    f = p.write("a.bin", b"0" * 400_000)
    p.event("SessionStart")
    for i in range(1, 6):
        p.tool(f"step {i}", lambda i=i: f.write_bytes(str(i).encode() * 400_000))
    assert p.run("prune", "--store-mb", 1) == "Forgot 4 steps and freed 1.6 MB. The store has 800.0 kB.\n"
    p.run("restore", "a.bin", "--before", 5, "--replace")
    assert f.read_bytes() == b"4" * 400_000
    assert "There is no step 2. The kept steps are 5 to" in p.run("restore", "a.bin", "--before", 2, code=1)


def test_prune_by_age(p):
    from wonbon.store import Store

    f = p.write("a.txt", b"first")
    p.event("SessionStart")
    p.tool("one", lambda: f.write_bytes(b"second"))
    p.tool("two", lambda: f.write_bytes(b"third"))
    with Store(str(p.root)) as s:
        s.db.execute("UPDATE step SET started=started-40*86400 WHERE id=1")
    assert p.run("prune") == "Forgot 1 step and freed 5 bytes. The store has 11 bytes.\n"
    assert f.read_bytes() == b"third"


@pytest.mark.parametrize("seed", range(4))
def test_random_sequences_come_back_byte_by_byte(p, seed):
    """Random writes, moves and deletions. Then every file at every step is restored and compared with a copy made on the side."""
    r = random.Random(seed)
    names = ["a.txt", "b b.bin", "sub/한글.csv", "sub/deep/c.xlsx", "d"]
    for n in names[:3]:
        p.write(n, r.randbytes(r.randrange(0, 3000)))
    p.event("SessionStart")
    before = {}
    for step in range(1, 16):
        before[step] = {n: (p.root / n).read_bytes() for n in names if (p.root / n).is_file()}
        call = p.begin(f"op {step}")
        for _ in range(r.randrange(1, 4)):
            n, m = r.sample(names, 2)
            f, t = p.root / n, p.root / m
            op = r.choice(["write", "append", "delete", "move"])
            if op == "write" or not f.exists():
                p.write(n, r.randbytes(r.randrange(0, 3000)))
            elif op == "append":
                f.write_bytes(f.read_bytes() + b"more")
            elif op == "delete":
                f.unlink()
            else:
                t.parent.mkdir(parents=True, exist_ok=True)
                os.replace(f, t)
        p.end(call)
    ever = set().union(*before.values())
    for step in r.sample(range(1, 16), 8):
        for n in ever:
            if n in before[step]:
                p.run("restore", n, "--before", step, "--replace")
                assert (p.root / n).read_bytes() == before[step][n], (step, n)
            else:
                p.run("restore", n, "--before", step, code=1)


@pytest.mark.skipif(os.name == "nt", reason="needs links and modes")
class TestPosix:
    def test_links_are_kept_as_links_and_never_followed(self, p, tmp_path):
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "private.txt").write_bytes(b"not ours")
        (p.root / "dir").symlink_to(outside)
        (p.root / "one").symlink_to(outside / "private.txt")
        p.write("real/data.txt", b"data")
        p.event("SessionStart")
        assert "covered    3 files" in p.run("status")
        assert "private.txt" not in p.run("log", "--all")

        def work():
            (p.root / "one").unlink()
            shutil.rmtree(p.root / "real")
            (p.root / "real").symlink_to(outside)

        p.tool("swap", work)
        step = re.search(r"step (\d+)", p.run("log")).group(1)
        p.run("restore", "one", "--before", step)
        assert os.readlink(p.root / "one") == str(outside / "private.txt")
        assert "is now a link or a file" in p.run("restore", "real/data.txt", "--before", step, code=1)
        assert [x.name for x in outside.iterdir()] == ["private.txt"]
        p.run("restore", "real/data.txt", "--before", step, "--to", p.root / "back.txt")
        assert (p.root / "back.txt").read_bytes() == b"data"
        assert "exists already" in p.run("restore", "real/data.txt", "--before", step, "--to", p.root / "back.txt", code=1)

    def test_modes_come_back(self, p):
        f = p.write("run.sh", b"#!/bin/sh\n")
        f.chmod(0o755)
        p.event("SessionStart")
        p.tool("chmod", lambda: f.chmod(0o644))
        assert "permissions run.sh (755 to 644)" in p.run("log")
        p.tool("rm", f.unlink)
        p.run("restore", "run.sh", "--before", 1)
        assert f.stat().st_mode & 0o777 == 0o755

    def test_a_pipe_does_not_block(self, p):
        os.mkfifo(p.root / "pipe")
        p.event("SessionStart")
        assert "covered    0 files" in p.run("status")

    def test_unreadable_folder_is_not_taken_for_deleted(self, p):
        if os.geteuid() == 0:
            pytest.skip("root can read everything")
        p.write("closed/a.txt", b"a")
        p.event("SessionStart")
        (p.root / "closed").chmod(0)
        try:
            p.tool("ls", lambda: None)
            assert p.run("log") == "No change is recorded yet.\n"
            assert "closed (folder cannot be read)" in p.run("status")
        finally:
            (p.root / "closed").chmod(0o755)


def test_names_with_spaces_korean_and_both_unicode_forms(p):
    import unicodedata

    nfc, nfd = "보고서 최종.xlsx", unicodedata.normalize("NFD", "보고서 최종.xlsx")
    f = p.write(nfd, b"original")
    p.write("it's \"me\" 100%.txt" if os.name != "nt" else "it's me 100%.txt", b"q")
    p.event("SessionStart")
    p.tool("overwrite", lambda: f.write_bytes(b"broken"))
    p.run("restore", nfc, "--before", 1, "--replace")
    assert f.read_bytes() == b"original"
    assert len([x for x in p.root.iterdir() if x.suffix == ".xlsx"]) == 1


def test_a_change_of_case_is_a_move(p):
    p.write("Data.csv", b"1,2")
    p.event("SessionStart")
    p.tool("mv", lambda: os.rename(p.root / "Data.csv", p.root / "data.csv"))
    assert "moved       Data.csv to data.csv" in p.run("log")
    p.tool("write", lambda: p.write("data.csv", b"3"))
    p.run("restore", "data.csv", "--before", 2, "--replace")
    assert (p.root / "data.csv").read_bytes() == b"1,2"
    if sys.platform == "darwin":
        assert len(list(p.root.iterdir())) == 1


def test_file_replaced_by_a_folder(p):
    f = p.write("x", b"file")
    p.event("SessionStart")
    p.tool("swap", lambda: (f.unlink(), p.write("x/y", b"inside")))
    assert "deleted     x (4 bytes)" in p.run("log")
    assert "is a folder now" in p.run("restore", "x", "--before", 1, "--replace", code=1)
    p.run("restore", "x", "--before", 1)
    assert (p.root / "x.before-step-1").read_bytes() == b"file"


def test_damaged_content_is_refused(p, store_home):
    f = p.write("a.txt", b"original")
    p.event("SessionStart")
    p.tool("x", lambda: f.write_bytes(b"changed!"))
    for o in store_home.rglob("*"):
        if o.is_file() and len(o.name) == 62:
            o.write_bytes(b"XXXXXXXX")
    assert "is damaged. It was not used." in p.run("restore", "a.txt", "--before", 1, "--replace", code=1)
    assert f.read_bytes() == b"changed!"


def test_names_cannot_steer_the_terminal():
    from wonbon.history import shown

    assert shown("a\x1b[2Jb\nc") == "a\\x1b[2Jb c"


def test_a_file_covered_later_is_not_passed_off_as_the_earlier_content(p):
    p.write(".gitignore", b"out/\n")
    f = p.write("out/r.csv", b"original")
    p.event("SessionStart")
    p.tool("overwrite", lambda: f.write_bytes(b"broken"))
    assert "is left out by an ignore rule, so nothing of it was kept. To keep it from now on: wonbon include out/r.csv" in p.run("restore", "out/r.csv", "--before", 1, code=1)
    p.run("include", "out/")
    assert "before step 1 was not kept: it was not covered then" in p.run("restore", "out/r.csv", "--before", 1, code=1)
    assert p.run("log") == "No change is recorded yet.\n"
    p.tool("again", lambda: f.write_bytes(b"x"))
    p.run("restore", "out/r.csv", "--before", 2, "--replace")
    assert f.read_bytes() == b"broken"


def test_a_full_store_does_not_forget_the_original_of_the_call_that_filled_it(p):
    from wonbon.store import Store

    p.run("snapshot")
    p.run("limit", "--store-mb", 1)
    f = p.write("a.bin", b"0" * 900_000)
    p.event("SessionStart")
    p.run("prune")
    with Store(str(p.root)) as s:
        s.set("pruned", 0)  # long ago, so that a full store is pruned at once
    p.tool("overwrite", lambda: f.write_bytes(b"1" * 900_000))
    step = p.run("log", "-n", 1).split()[1]
    p.run("restore", "a.bin", "--before", step, "--to", p.root / "back.bin")
    assert (p.root / "back.bin").read_bytes() == b"0" * 900_000


@pytest.mark.parametrize("size", [900_000, 1_100_000])
def test_a_full_store_keeps_what_it_has_when_a_file_is_read_again(p, size):
    """A file that was written a moment before a look is read again at the next one."""
    from wonbon.store import Store

    f = p.write("a.bin", b"0" * size)
    p.event("SessionStart")
    p.run("limit", "--store-mb", 1)
    with Store(str(p.root)) as s:
        s.db.execute("UPDATE file SET again=1")
    p.tool("overwrite", lambda: f.write_bytes(b"1" * size))
    p.run("restore", "a.bin", "--before", 1, "--to", p.root / "back.bin")
    assert (p.root / "back.bin").read_bytes() == b"0" * size


def test_replace_reads_the_present_file_again_whatever_its_times_say(p, monkeypatch):
    """As on Windows, where a program can set size and all times back."""
    from wonbon import history, store

    monkeypatch.setattr(store, "WINDOWS", True)
    monkeypatch.setattr(store, "SETTLE_NS", 0)
    assert history._signature is store._signature
    f = p.write("a.txt", b"one")
    p.event("SessionStart")
    p.tool("x", lambda: f.write_bytes(b"two"))
    s = os.stat(f)
    p.event("Stop")
    f.write_bytes(b"new")
    os.utime(f, ns=(s.st_atime_ns, s.st_mtime_ns))
    said = p.run("restore", "a.txt", "--before", 1, "--replace")
    assert f.read_bytes() == b"one"
    p.run("restore", "a.txt", "--before", re.search(r"--before (\d+) --replace", said).group(1), "--replace")
    assert f.read_bytes() == b"new"


def test_full_disk_in_the_middle_leaves_nothing_behind_and_heals(p, store_home, monkeypatch):
    import errno

    from wonbon import store

    f = p.write("a.txt", b"one")
    p.event("SessionStart")
    real = os.fdopen

    class Full:
        def __init__(self, fd, mode):
            self.h = real(fd, mode)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            self.h.close()

        def write(self, data):
            self.h.write(data[:1])
            raise OSError(errno.ENOSPC, "No space left on device")

    call = p.begin("write")
    f.write_bytes(b"second")
    with monkeypatch.context() as m:
        m.setattr(store.os, "fdopen", lambda fd, mode: Full(fd, mode) if mode == "wb" else real(fd, mode))
        assert "the store is full" in p.end(call)["systemMessage"]
    assert not list(store_home.rglob("tmp-*"))
    p.run("restore", "a.txt", "--before", 1)
    assert (p.root / "a.before-step-1.txt").read_bytes() == b"one"


@pytest.mark.skipif(os.name == "nt", reason="needs links")
def test_folder_replaced_by_a_link(p, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "x").write_bytes(b"other")
    p.write("d/x", b"ours")
    p.write("e/x", b"mine")
    p.event("SessionStart")

    def work():
        for n, target in (("d", outside), ("e", "e")):  # e leads to itself
            shutil.rmtree(p.root / n)
            (p.root / n).symlink_to(target)

    p.tool("swap", work)
    p.tool("ls", lambda: None)
    log = p.run("log")
    assert "deleted     d/x (4 bytes)" in log and "deleted     e/x (4 bytes)" in log
    assert "e/x did not exist before step 2" in p.run("restore", "e/x", "--before", 2, code=1)
    p.run("restore", "d/x", "--before", 1, "--to", p.root / "back")
    assert (p.root / "back").read_bytes() == b"ours"
    assert (outside / "x").read_bytes() == b"other"


def test_known_files_past_the_file_limit_are_still_followed(p):
    names = ["f0", "f1", "f2", "sub/f3"]
    for n in names:
        p.write(n, b"v1")
    p.event("SessionStart")
    p.run("limit", "--files", 1)
    p.tool("one", lambda: [p.write(n, b"v2 longer") for n in names])
    p.tool("two", lambda: [p.write(n, b"v3") for n in names])
    for i, n in enumerate(names):
        p.run("restore", n, "--before", 1, "--to", p.root.parent / f"one{i}")
        p.run("restore", n, "--before", 2, "--to", p.root.parent / f"two{i}")
        assert (p.root.parent / f"one{i}").read_bytes() == b"v1"
        assert (p.root.parent / f"two{i}").read_bytes() == b"v2 longer"
    p.tool("three", lambda: (p.root / "f0").unlink())
    assert p.run("log", "-n", 1).splitlines()[1:] == ["  deleted     f0 (2 bytes)"]


@pytest.mark.skipif(sys.platform == "win32", reason="Windows shows no change time")
def test_large_file_kept_later_is_not_passed_off_as_the_earlier_content(p):
    f = p.write("big.bin", b"y" * 2_000_000)
    p.event("SessionStart")
    p.run("limit", "--file-mb", 1)
    p.tool("grow", lambda: f.write_bytes(b"x" * 2_000_001))
    s = f.stat()

    def same_stamp():
        f.write_bytes(b"z" * 2_000_001)
        os.utime(f, ns=(s.st_atime_ns, s.st_mtime_ns))

    p.tool("swap", same_stamp)
    p.run("limit", "--file-mb", 9)
    assert "was not kept: larger than the limit for one file" in p.run("restore", "big.bin", "--before", 2, code=1)
    assert f.read_bytes() == b"z" * 2_000_001
    p.tool("later", lambda: f.write_bytes(b"w"))
    p.run("restore", "big.bin", "--before", 3, "--replace")
    assert f.read_bytes() == b"z" * 2_000_001


def test_large_file_that_nobody_touched_can_come_back_after_the_limit_is_raised(p):
    f = p.write("big.bin", b"y" * 2_000_000)
    p.event("SessionStart")
    p.run("limit", "--file-mb", 1)
    p.tool("grow", lambda: f.write_bytes(b"x" * 2_000_001))
    p.tool("nothing", lambda: None)
    p.run("limit", "--file-mb", 9)
    p.run("restore", "big.bin", "--before", 2, "--to", p.root.parent / "out")
    assert (p.root.parent / "out").read_bytes() == b"x" * 2_000_001
