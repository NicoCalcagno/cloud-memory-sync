# cloud-memory-sync

[![tests](https://github.com/NicoCalcagno/cloud-memory-sync/actions/workflows/tests.yml/badge.svg)](https://github.com/NicoCalcagno/cloud-memory-sync/actions/workflows/tests.yml)

**Different computers, different accounts, the same memory.** A Claude Code
plugin that keeps Claude's memory and your past sessions in a cloud folder you
own.

![Illustrative demo: a fix made on a Windows PC with a work account is found again on a Mac with a personal account](assets/demo.gif)

Claude Code keeps its auto memory and session history on the machine where
they were written (`~/.claude/projects/…`). Change computer and Claude starts
from zero. This plugin puts them in a folder you already sync: iCloud Drive,
Google Drive, Dropbox, OneDrive or any other.

It works on local files only, so it does not matter which Claude account each
computer is signed in to. What the computers must share is the cloud folder.

- **Shared memory.** Each project's `memory/` folder is moved to the synced
  folder and replaced by a link, so every machine reads and writes the same
  memory files.
- **Session archive.** When a session ends, every new or changed session
  transcript (with its subagent and tool-result files) is copied, unchanged,
  to `archive/<machine>/`. An index records title, first prompt, final result,
  working directory and dates.
- **Recall.** A `recall` skill lets Claude search and read the archived
  sessions of all your machines when you ask about earlier work
  ("do you remember the test data we created last week?").

No server, no account, no dependency: Python 3 standard library and a synced
folder.

This is an independent project, not affiliated with Anthropic.

## What has been tested

| | State |
|---|---|
| macOS + iCloud Drive | In daily use |
| Windows | **Beta.** Automated tests pass on real Windows machines; not yet used day to day |
| Linux | Automated tests pass; not yet used day to day |
| Google Drive, Dropbox, OneDrive | The folder is found for you, but not yet tried with the real services |

If you try one of the last three rows, please
[open an issue](https://github.com/NicoCalcagno/cloud-memory-sync/issues) and
say how it went.

## How it works

```
<sync root>/                      a ClaudeSync folder in your cloud drive
├── memory/<project-key>/         shared; ~/.claude/projects/<key>/memory → here
├── archive/<machine>/<project-key>/<session>.jsonl  (+ <session>/ folder)
└── index/<machine>.jsonl         one line per archived session
```

- **Only memory is shared and writable from every machine.** Each machine
  writes only its own `archive/<machine>/` and `index/<machine>.*`, so the
  sync service never has two writers on the same archive file.
- **Sessions are copied after they end, never synced live.** A live session
  file is appended to on every turn; syncing it as it changes would produce
  conflict copies. The copy is atomic (temp file + rename), and a sweep picks
  up anything missed (crash, killed terminal) at the next session end.
- **Project keys** are Claude Code's folder names with your home directory
  replaced by `HOME`: `-Users-alice-Code-app` becomes `HOME-Code-app`, which
  maps to `-Users-bob-Code-app` on a machine where you are `bob`.
- **Nothing is deleted.** Before a local memory folder is replaced by a
  link it is moved to `~/.claude/cloud-sync-backups/<timestamp>/`. When two
  machines have different versions of the same memory file, the second one is
  kept next to it as `<name>.<machine>.md`; `MEMORY.md` index lines are merged.

## Install

You need Python 3.9 or later and, on Windows,
[Git for Windows](https://git-scm.com/downloads/win): Claude Code uses its Git
Bash to run the sync when a session ends.

On every computer:

```sh
claude plugin marketplace add NicoCalcagno/cloud-memory-sync
claude plugin install cloud-memory-sync@cloud-memory-sync
```

Then run the setup once. macOS and Linux:

```sh
python3 ~/.claude/plugins/marketplaces/cloud-memory-sync/scripts/ccsync.py setup --drive icloud
```

Windows (PowerShell):

```powershell
py -3 "$HOME\.claude\plugins\marketplaces\cloud-memory-sync\scripts\ccsync.py" setup --drive onedrive
```

**`setup` copies your whole session history to the synced folder.** To leave
some projects out, name them in that first command (see
[Excluding projects](#excluding-projects)).

Options:

- `--drive icloud|gdrive|dropbox|onedrive`: finds that service's folder and
  uses `ClaudeSync` inside it. Default: `icloud`.
- `--root <folder>`: any other synced folder (a NAS, Syncthing…), or when
  `--drive` finds none or more than one.
- `--machine <name>`: name of this machine (default: its host name). Every
  machine needs its own name: setup refuses a name another machine already
  uses in the sync folder.
- `--reuse-name`: accept that name anyway, when you set up the same machine
  again.
- `--exclude <folder>`: leave a project out; repeat it for more than one.

The settings are saved in `~/.config/cloud-memory-sync/config.json`.

**Keep the `ClaudeSync` folder available offline**, or Claude may not find the
files:

- iCloud Drive: right-click the folder, **Keep Downloaded** (macOS) or
  **Always keep on this device** (Windows).
- OneDrive: **Always keep on this device**. Dropbox: **Make available offline**.
- Google Drive: **Available offline**. On Windows its default virtual drive
  (`G:`) may not accept the memory link: setup then leaves your memory as it
  was and says so. Switch Google Drive to **Mirror files** and run setup again.

## Use

Just ask Claude about earlier work; the `recall` skill searches the archive.
The script also works on its own:

```sh
ccsync.py search sandbox "test data"     # all terms must appear in a session
ccsync.py search invoice --any           # any term
ccsync.py show 1a2b3c4d --grep sandbox   # read a session (id prefix is enough)
ccsync.py list --machine MacBook-Air     # recent sessions
ccsync.py status                         # machines, last sync, memory links
ccsync.py sync                           # sync now (also runs at session end)
```

Sync log: `~/.claude/cloud-sync.log`.

`ccsync.py` is in `~/.claude/plugins/marketplaces/cloud-memory-sync/scripts/`.

## Excluding projects

An excluded project keeps its memory and sessions on this machine only.
Subfolders are excluded too.

```sh
ccsync.py setup --exclude ~/Clients/acme      # before the first copy
ccsync.py exclude ~/Clients/acme              # later
ccsync.py exclude                             # show the list
ccsync.py exclude --remove ~/Clients/acme     # sync it again
```

- The list belongs to one machine: repeat it on the others.
- Excluding a project later stops new copies. It does not delete sessions
  already archived, and memory that is already linked stays shared. Remove
  those by hand from the sync folder if you need to.
- Claude Code names project folders by turning every separator into `-`, so
  excluding `~/Code/app` also excludes `~/Code/app-two`.
- A session belongs to the folder where it was started. If you start Claude in
  your home folder and work on an excluded project from there, that session is
  archived.

## Limits

- **Project paths must match.** Claude Code names project folders after the
  absolute path. `~/Code/app` matches across machines (even with different
  user names, or between Windows and macOS); `~/Code/app` and `~/Projects/app`
  do not.
- **Resuming sessions.** The archive is for reading and searching. It does not
  make `claude --resume` show other machines' sessions.
- **Privacy.** Transcripts are copied unchanged, including whatever passed
  through them (client data, tokens printed by tools). They end up wherever
  your synced folder lives: decide whether that is acceptable for your work, and
  [exclude](#excluding-projects) the projects for which it is not.
- **Simultaneous memory edits.** Two machines editing the same memory file
  at the same moment may produce a conflict copy made by the cloud service (`name 2.md`).
- **Work and personal accounts.** With different accounts on different
  computers, what Claude learned under one is read under the other. If they
  must stay apart, exclude those projects.
- **Changing cloud drive.** Memory already linked keeps pointing to the old
  folder. Put the memory folders back first (see [Uninstall](#uninstall)), then
  run setup with the new drive.
- **Windows without Git for Windows.** The sync does not run when a session
  ends: run `ccsync.py sync` yourself.

## Uninstall

```sh
claude plugin uninstall cloud-memory-sync@cloud-memory-sync
```

Memory folders stay linked to the synced folder. To bring one back, remove the
link and copy the files:

```sh
# macOS, Linux
rm <project>/memory && cp -R "<sync root>/memory/<key>" <project>/memory
```

```powershell
# Windows: rmdir removes the link, not the files it points to
cmd /c rmdir "<project>\memory"
Copy-Item -Recurse "<sync root>\memory\<key>" "<project>\memory"
```

## Development

```sh
python3 -m unittest discover -s tests
```
