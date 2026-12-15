# cloud-memory-sync

A Claude Code plugin for people who use Claude Code on more than one Mac.

Claude Code keeps its auto memory and session history on the machine where
they were written (`~/.claude/projects/…`). Work done on your laptop is
invisible on your desktop, even with the same account. This plugin fixes that
with a folder you already sync — iCloud Drive by default:

- **Shared memory.** Each project's `memory/` folder is moved to the synced
  folder and replaced by a symlink, so every machine reads and writes the same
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

## How it works

```
<sync root>/                      default: iCloud Drive/ClaudeSync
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
  symlink it is moved to `~/.claude/cloud-sync-backups/<timestamp>/`. When two
  machines have different versions of the same memory file, the second one is
  kept next to it as `<name>.<machine>.md`; `MEMORY.md` index lines are merged.

## Install

On every Mac:

```sh
claude plugin marketplace add NicoCalcagno/cloud-memory-sync
claude plugin install cloud-memory-sync@cloud-memory-sync
python3 ~/.claude/plugins/marketplaces/cloud-memory-sync/scripts/ccsync.py setup
```

**`setup` copies your whole session history to the synced folder.** To leave
some projects out, name them in that first command (see
[Excluding projects](#excluding-projects)).

`setup` writes `~/.config/cloud-memory-sync/config.json`, links memory and
copies the whole session history once. Options:

- `--root <folder>`: another synced folder (Dropbox, OneDrive, a NAS…).
- `--machine <name>`: name of this machine (default: `LocalHostName`). Every
  machine needs its own name: setup refuses a name another machine already
  uses in the sync folder.
- `--reuse-name`: accept that name anyway, when you set up the same machine
  again.
- `--exclude <folder>`: leave a project out; repeat it for more than one.

Then, in Finder, right-click the `ClaudeSync` folder in iCloud Drive and choose
**Keep Downloaded**. Otherwise macOS may evict files to free space and Claude
will not find them.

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
  user names); `~/Code/app` and `~/Projects/app` do not.
- **Resuming sessions.** The archive is for reading and searching. It does not
  make `claude --resume` show other machines' sessions.
- **Privacy.** Transcripts are copied unchanged, including whatever passed
  through them (client data, tokens printed by tools). They end up wherever
  your synced folder lives: decide whether that is acceptable for your work, and
  [exclude](#excluding-projects) the projects for which it is not.
- **Simultaneous memory edits.** Two machines editing the same memory file
  at the same moment may produce an iCloud conflict copy (`name 2.md`).
- macOS only for now (it uses `scutil` for the default machine name; the rest
  is portable).

## Uninstall

```sh
claude plugin uninstall cloud-memory-sync@cloud-memory-sync
```

Memory folders stay symlinked to the synced folder. To bring one back:
`rm <project>/memory && cp -R "<sync root>/memory/<key>" <project>/memory`.

## Development

```sh
python3 -m unittest discover -s tests
```
