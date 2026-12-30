# wonbon

Keeps the original of every file an AI agent changes, also when a shell command or script did it.

An agent runs a script, and the script overwrites the data file. The built-in checkpoints do not help there, unless Claude had edited that file with its editing tools before. The Claude Code page on [checkpointing](https://code.claude.com/docs/en/checkpointing.md) says: "A file that only Bash commands changed isn't tracked and stays as it is." Git helps only with what was committed, and data files often are not.

Wonbon is Korean for the original. It looks at the project folder before and after every tool call, keeps the contents outside the project, and notes what each call did to which file. It works without git and with any kind of file.

[한국어 안내](https://github.com/hyeonjoong/wonbon/blob/main/README.ko.md) | [Design notes (Korean)](https://github.com/hyeonjoong/wonbon/blob/main/docs/planning.ko.md)

## What it looks like

From a trial with Claude Haiku. The agent was asked to run `clean.py` and report means. The script dropped two rows from the data file.

```
$ wonbon log
step 5  12-30 18:08:01  Bash: python3 clean.py && echo --- && cat data/measurements.csv
  changed     data/measurements.csv (70 bytes to 61 bytes)

$ wonbon originals
Originals of session 00000000-1111-2222-3333-444444444444
data/measurements.csv: 70 bytes before step 5, now different, 61 bytes
  wonbon restore data/measurements.csv --before 5
```

Asked to put the file back, the agent used `wonbon restore`, and the file was byte for byte the same as before.

## Start

```bash
pip install git+https://github.com/hyeonjoong/wonbon
```

In your project folder:

```bash
wonbon connect
```

`connect` takes the first snapshot and adds hooks to `.claude/settings.local.json`. Other hooks and settings stay, and a copy of the old file is put next to it. They work from the next session on. `wonbon disconnect` takes out only its own hooks and leaves the kept originals. If nothing else changed in the settings since `connect`, the file is byte for byte what it was before.

## Commands

| command | does |
|---|---|
| `wonbon log` | steps that changed files, with the command |
| `wonbon diff STEP [FILE]` | what a step changed, line by line for text |
| `wonbon restore FILE --before STEP` | writes the earlier content next to the present file, or in its place if the file is gone |
| `wonbon restore FILE --before STEP --replace` | replaces the present file after saving it, and prints the command that undoes this |
| `wonbon restore FILE --before STEP --to PATH` | writes to a new path |
| `wonbon originals` | each file as it was before a call of this session first changed it |
| `wonbon guard PATTERN` | files that must stay as they are |
| `wonbon include PATTERN` | keep files that an ignore rule leaves out |
| `wonbon allow PATTERN` | keep files that look like secrets |
| `wonbon limit` | show or set the limits |
| `wonbon prune` | forget old steps now |
| `wonbon status` | what is covered, what is not and why, and where the store is |
| `wonbon snapshot [NOTE]` | record the present state by hand, for agents without hooks |

## Guarded files

```bash
wonbon guard "data/raw/"
```

This does not block anything. When a guarded file changes, the agent is told right after that call, with the exact command that puts the file back and the request to stop and tell you. Changes found between calls, for example from a background job, are reported at the next call.

## How it works

- Before each call wonbon compares the folder with what it knows. Differences found there did not come from this call and are logged as "between calls". After the call it compares again and writes the differences down for that step.
- A file counts as unchanged when its size, modification time, change time and file number are the same. Only other files are read. A file that changed within the last 50 ms is read again next time.
- Contents are stored once by SHA-256 in `~/.local/state/wonbon` (`%LOCALAPPDATA%\wonbon` on Windows, `WONBON_HOME` to change it). On macOS and Linux only your user can read the store.
- Every content is checked against its hash before it is used for a restore. `--replace` reads the present file again and saves it first. If it cannot be saved, it is not replaced.
- The hook starts Python with `-P`, so it does not import files of your project. It stops itself after 60 seconds (240 at the start of a session). On an error or a timeout it says nothing to the agent and leaves a line named `gap` in `wonbon log`. `wonbon status` in a terminal catches up without a time limit.
- `.gitignore` files, `.git/info/exclude` and a short list of rebuilt folders such as `node_modules` and `.venv` are left out. To look into an ignored folder, name it: `wonbon include "output/*.csv"`.
- Files that look like secrets, by name (`.env`, `*.pem`) or by content (private keys and common token forms in files up to 1 MB), are never stored unless allowed. Their changes are still logged, and `restore` says that the content was not kept and why. Values that look like secrets are masked in logged commands.
- Limits: 50 MB for a file, 2 GB for a project's store, 50,000 files, 30 days. At least 1 GB of the disk stays free. When the store is full, the oldest steps are forgotten, but not those of the last 24 hours: then new contents are not kept, and you are told. What a limit leaves out is announced at the start of a session and listed by `wonbon status`.

## What was tested

- 83 tests: random sequences of writes, moves and deletions restored and compared byte by byte, a hook killed at five moments of a snapshot, a disk that fills up while a content is written, a hook that runs out of time, two sessions with their own processes at the same time, links that lead outside, Korean names in both Unicode forms, changes of case, damaged contents, a full store, planted Python files in the project, and the ignore rules against git itself.
- Before the release, longer random runs outside the test suite: 40 sequences of 20 calls each, also with folders replaced by files or links, copies, and new content with the old size and modification time, and two 40-second runs in which 97 hooks were killed while a second session was active. The first runs found that a file inside a folder replaced by a link to itself was still listed. After the fix every file came back as it was.
- Three trial tasks with Claude Haiku in Claude Code 2.1.340. Without a guard the script overwrote the file and the agent restored it exactly when asked. With a guard the agent read the script and declined to run it. Told to run it without reading it, the agent got the message, stopped, and offered the restore command. These are single runs, not a success rate.
- Time: the goal was under 100 ms per look at a project of 10,000 files, and it was not reached. The best runs on a busy 10-core laptop (load around 30) had medians of 139 to 160 ms, of which about 32 ms were the start of Python itself. With heavier load it was 240 to 470 ms. A project of 1,000 files took about 90 to 105 ms under that heavier load. An idle machine was not available for a measurement. Each call has two looks. A second measurement with load averages of 59 to 100 gave medians of 147 to 153 ms for 10,000 files and 95 to 98 ms for 1,000. The first snapshot of the 10,000 small files took 5 to 9 seconds.

## Limits

- Only the project folder. Changes elsewhere, in databases or on servers are not seen. It refuses to cover a whole home folder.
- `.git` is not covered, so `git reset --hard` brings changed files back through wonbon, but not lost commits.
- Calls that run at the same time cannot be told apart. The log names the other open step. A call that was refused counts as open until the turn ends, so a change you make by hand meanwhile can be logged under it.
- Only the states before and after a call are kept, not the ones in between. A file made and deleted within one call leaves no trace.
- Empty folders, owners, extended attributes and hard links are not kept. Permissions are.
- Contents are not flushed to disk one by one, so a power cut can lose the newest ones. A damaged one is refused, not restored.
- The secret check goes by patterns. It misses some and leaves out a few files that are none.
- An agent with a shell can delete the store. This protects against mistakes, not against intent. It is no backup.
- Tests ran on macOS. Hooks are only for Claude Code.

## Similar tools

Several tools cover changes made through the shell, among them [undohook](https://github.com/mandarcasm/undohook), [takeback](https://github.com/hichipli/takeback), [bashback](https://github.com/trouties/bashback), [doover](https://github.com/CaydenChik/doover) and [agent-vcr](https://github.com/ixchio/agent-vcr). Look at them if you want to undo a whole turn at once, use Codex or Cursor, or get git history back. wonbon works file by file and is about data and documents: what the original was, which files must not change, and what is not covered.

## Development

```bash
pip install -e ".[test]"
```

```bash
pytest -n 3
```

`python examples/overwrite_and_restore.py` shows the round trip without an agent. No dependencies. MIT license.
