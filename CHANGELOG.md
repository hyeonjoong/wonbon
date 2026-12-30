# Changelog

## 0.1.2 (2026-12-30)

- `wonbon originals` was wrong for files that you made or edited by hand before the agent changed them. A file made by hand was missing from the list, and for an edited one the printed command brought back the version before your own edit. It now names the state right before the first call that changed the file. Files that changed only between calls are named in a line of their own.
- When the store was nearly full and a file was read a second time, content that was already stored could be marked as not kept, and the next change then lost the original. Content that is stored already now stays.

## 0.1.1 (2026-12-30)

Two cases in which `restore` could write a wrong version and call it the content before a step:

- When a look did not get to every file, because of the limit for the number of files or a folder that cannot be read, changes to files already kept could go unnoticed. A later `restore` could then bring back a version older than the one asked for. Files that are known are now always followed.
- When a file over the size limit got new content with its old size and modification time, and the limit was raised afterwards, the new content was taken for the earlier one. `restore` now says that the earlier content was not kept.

Steps recorded with 0.1.0 while a limit was reached can still have this gap.

## 0.1.0 (2026-12-30)

First release: hooks for Claude Code that record which files each tool call created, changed, moved or deleted and keep the content before and after; log, diff, restore with a way to undo the restore, originals of a session, guarded files, ignore rules with exceptions, secrets left out, limits for file size, store size, number of files and age, and snapshots by hand for other agents.
