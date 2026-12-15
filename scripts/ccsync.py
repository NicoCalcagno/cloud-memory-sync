#!/usr/bin/env python3
"""cloud-memory-sync — share Claude Code memory and archive sessions across
machines through a synced folder (iCloud Drive, Google Drive, Dropbox, OneDrive…).

Layout inside the sync root:

    memory/<project-key>/          shared auto memory, symlinked from every machine
    archive/<machine>/<project-key>/<session>.jsonl (+ <session>/ subfolder)
    index/<machine>.jsonl          one line per archived session
    index/<machine>.status.json    last sync info

Each machine writes only to its own archive/<machine> and index/<machine>.*
files, so two machines never edit the same archive file. Memory is the only
shared, writable area.

Project keys are Claude Code's folder names under ~/.claude/projects with the
home directory replaced by "HOME", so the same project matches on two machines
even when the user names differ.

Standard library only.
"""
from __future__ import annotations

import argparse
import filecmp
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None
    import msvcrt

WINDOWS = os.name == "nt"
HOME_TOKEN = "HOME"
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
RESULT_RE = re.compile(r"^\s*result:\s*(.+)$", re.M | re.I)
TAG_BLOCK_RE = re.compile(r"<([A-Za-z_][\w-]*)\b[^>]*>.*?</\1>", re.S)
IGNORED_NAMES = {".DS_Store"}
SYNC_FOLDER = "ClaudeSync"
DRIVES = ("icloud", "gdrive", "dropbox", "onedrive")
# Google Drive translates the name of its main folder.
GDRIVE_NAMES = ("My Drive", "Il mio Drive", "Mi unidad", "Mon Drive", "Meine Ablage", "Meu Drive")


# --------------------------------------------------------------------------
# Context and configuration
# --------------------------------------------------------------------------

@dataclass
class Ctx:
    home: Path
    claude_dir: Path
    root: Path
    machine: str
    quiet: bool = False
    exclude: list[str] = field(default_factory=list)

    @property
    def projects(self) -> Path:
        return self.claude_dir / "projects"

    @property
    def memory_root(self) -> Path:
        return self.root / "memory"

    @property
    def archive_root(self) -> Path:
        return self.root / "archive"

    @property
    def my_archive(self) -> Path:
        return self.archive_root / self.machine

    @property
    def index_root(self) -> Path:
        return self.root / "index"

    def log(self, msg: str) -> None:
        if not self.quiet:
            print(msg)


def config_path(home: Path) -> Path:
    env = os.environ.get("CCSYNC_CONFIG")
    return Path(env).expanduser() if env else home / ".config" / "cloud-memory-sync" / "config.json"


def safe_name(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-.")
    return cleaned or "machine"


def default_machine() -> str:
    try:
        name = subprocess.run(["scutil", "--get", "LocalHostName"], capture_output=True,
                              text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        name = ""
    return safe_name(name or socket.gethostname().split(".")[0])


def find_drive(name: str, home: Path) -> list[Path]:
    """Folders of a cloud service on this machine, most likely first."""
    cloud = home / "Library" / "CloudStorage"
    found: list[Path] = []
    if name == "icloud":
        found = [home / "Library" / "Mobile Documents" / "com~apple~CloudDocs", home / "iCloudDrive"]
    elif name == "gdrive":
        bases = sorted(cloud.glob("GoogleDrive-*")) + [home]
        if WINDOWS:
            bases += [Path(f"{letter}:/") for letter in "GDEFHIJKLMNOPQRSTUVWXYZ"]
        found = [base / n for base in bases for n in GDRIVE_NAMES] + [home / "Google Drive"]
    elif name == "dropbox":
        infos = [home / ".dropbox" / "info.json"]
        infos += [Path(os.environ[v]) / "Dropbox" / "info.json"
                  for v in ("LOCALAPPDATA", "APPDATA") if os.environ.get(v)]
        for info in infos:  # written by Dropbox to tell other programs where its folder is
            try:
                found += [Path(a["path"]) for a in json.loads(info.read_text(encoding="utf-8")).values()]
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                continue
        found += [home / "Dropbox"] + sorted(cloud.glob("Dropbox*"))
    elif name == "onedrive":
        found = [Path(os.environ[v]) for v in ("OneDriveConsumer", "OneDriveCommercial", "OneDrive")
                 if os.environ.get(v)]
        found += sorted(cloud.glob("OneDrive*")) + [home / "OneDrive"]
    out: list[Path] = []
    for path in found:
        try:
            if path.is_dir() and not any(os.path.samefile(path, o) for o in out):
                out.append(path)
        except OSError:
            continue
    return out


def load_ctx(quiet: bool = False) -> Ctx | None:
    home = Path.home()
    claude_dir = Path(os.environ.get("CLAUDE_CONFIG_DIR", home / ".claude")).expanduser()
    cfg_file = config_path(home)
    if not cfg_file.exists():
        return None
    cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
    return Ctx(home=home, claude_dir=claude_dir,
               root=Path(cfg["root"]).expanduser(),
               machine=safe_name(cfg["machine"]), quiet=quiet,
               exclude=list(cfg.get("exclude", [])))


# --------------------------------------------------------------------------
# Project keys
# --------------------------------------------------------------------------

def encode_path(path: Path | str) -> str:
    """Claude Code's project folder name: every non-alphanumeric char -> '-'."""
    return re.sub(r"[^A-Za-z0-9]", "-", str(path))


def portable_key(local_key: str, home: Path) -> str:
    hk = encode_path(home)
    # Windows paths ("C--Users-bob") ignore case, and the drive letter may come in either.
    fold = str.casefold if re.match(r"[A-Za-z]--", hk) else str
    if fold(local_key) == fold(hk):
        return HOME_TOKEN
    if fold(local_key).startswith(fold(hk) + "-"):
        return HOME_TOKEN + local_key[len(hk):]
    return local_key


def local_key(pkey: str, home: Path) -> str:
    if pkey == HOME_TOKEN or pkey.startswith(HOME_TOKEN + "-"):
        return encode_path(home) + pkey[len(HOME_TOKEN):]
    return pkey


def is_excluded(project_key: str, ctx: Ctx) -> bool:
    """True if the (local) project folder is an excluded path or lies under one.

    Claude Code's folder names turn every separator into '-', so excluding
    ~/Code/app also excludes ~/Code/app-two: the doubt goes to not copying.
    """
    key = project_key.casefold()
    for raw in ctx.exclude:
        path = ctx.home / raw[2:] if raw.startswith("~/") else (ctx.home if raw == "~" else Path(raw))
        for variant in {str(path), os.path.realpath(path)}:
            ex = encode_path(variant).casefold()
            if key == ex or key.startswith(ex.rstrip("-") + "-"):
                return True
    return False


def normalize_exclude(raw: str, home: Path) -> str:
    """Absolute path, written with ~ when it is inside the home directory."""
    return display_cwd(os.path.abspath(os.path.expanduser(raw)), home)


def display_cwd(cwd: str | None, home: Path) -> str:
    if not cwd:
        return "?"
    h = str(home)
    if cwd == h or cwd.startswith(h + os.sep):
        rest = cwd[len(h):]
        return "~" + (rest.replace("\\", "/") if WINDOWS else rest)
    return cwd


# --------------------------------------------------------------------------
# File helpers
# --------------------------------------------------------------------------

def replace_file(tmp: Path, dst: Path) -> None:
    """os.replace, retried on Windows, where a cloud client may hold dst open for a moment."""
    for attempt in range(5):
        try:
            os.replace(tmp, dst)
            return
        except PermissionError:
            if not WINDOWS or attempt == 4:
                tmp.unlink()
                raise
            time.sleep(0.2 * (attempt + 1))


def try_lock(handle) -> bool:
    """Take an exclusive lock without waiting; it is released when the file is closed."""
    try:
        if fcntl:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        else:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        return True
    except OSError:
        return False


def is_link(path: Path) -> bool:
    """True for a symlink or a Windows junction, even if its target is missing."""
    if path.is_symlink():
        return True
    if not WINDOWS:
        return False
    try:
        return os.lstat(path).st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT
    except OSError:
        return False


def link_dir(link: Path, target: Path) -> None:
    """Link a folder: a junction on Windows (symlinks need admin rights there), else a symlink."""
    if WINDOWS:
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)
    try:
        os.listdir(link)
    except OSError:  # e.g. a junction to a virtual drive that does not support it
        (os.rmdir if WINDOWS else os.unlink)(link)
        raise


def atomic_copy(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f".{dst.name}.ccsync-tmp")
    shutil.copy2(src, tmp)
    replace_file(tmp, dst)


def atomic_write(dst: Path, text: str) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f".{dst.name}.ccsync-tmp")
    tmp.write_bytes(text.encode("utf-8"))  # bytes: same line endings on every system
    replace_file(tmp, dst)


def copy_if_changed(src: Path, dst: Path) -> bool:
    try:
        s = src.stat()
    except FileNotFoundError:
        return False
    try:
        d = dst.stat()
        if d.st_size == s.st_size and int(d.st_mtime) == int(s.st_mtime):
            return False
    except FileNotFoundError:
        pass
    atomic_copy(src, dst)
    return True


def sync_tree(src: Path, dst: Path) -> int:
    changed = 0
    for path in src.rglob("*"):
        if path.is_file() and not path.is_symlink() and path.name not in IGNORED_NAMES:
            if copy_if_changed(path, dst / path.relative_to(src)):
                changed += 1
    return changed


# --------------------------------------------------------------------------
# Memory: merge local folders into the shared one, then symlink
# --------------------------------------------------------------------------

def merge_memory_index(src: Path, dst: Path) -> bool:
    """Append to dst the MEMORY.md lines of src that dst lacks. Returns True if changed."""
    dst_lines = dst.read_text(encoding="utf-8").splitlines()
    have = {line.strip() for line in dst_lines if line.strip()}
    new = [line for line in src.read_text(encoding="utf-8").splitlines() if line.strip() and line.strip() not in have]
    if not new:
        return False
    atomic_write(dst, "\n".join(dst_lines + new).rstrip("\n") + "\n")
    return True


def merge_dir(src: Path, dst: Path, machine: str) -> list[str]:
    """Merge src into dst without losing anything. Returns conflict descriptions."""
    conflicts: list[str] = []
    for path in sorted(src.rglob("*"), key=str):  # Path sorting ignores case on Windows
        if not path.is_file() or path.name in IGNORED_NAMES:
            continue
        rel = path.relative_to(src)
        target = dst / rel
        if not target.exists():
            atomic_copy(path, target)
        elif filecmp.cmp(path, target, shallow=False):
            continue
        elif path.name == "MEMORY.md":
            merge_memory_index(path, target)
        else:
            alt = target.with_name(f"{target.stem}.{machine}{target.suffix}")
            n = 2
            while alt.exists() and not filecmp.cmp(path, alt, shallow=False):
                alt = target.with_name(f"{target.stem}.{machine}-{n}{target.suffix}")
                n += 1
            if not alt.exists():
                atomic_copy(path, alt)
                conflicts.append(f"{rel}: different version kept as {alt.name}")
                if target.parent == dst:
                    note_conflict_in_index(dst / "MEMORY.md", rel, alt.name, machine)
    return conflicts


def note_conflict_in_index(index: Path, rel: Path, alt_name: str, machine: str) -> None:
    """List a conflicting copy in MEMORY.md, the file Claude loads, so it is not invisible."""
    line = (f"- [{rel.stem} (version from {machine})]({alt_name}) — conflicting copy of "
            f"{rel.name} from another machine: reconcile the two and delete this one")
    lines = index.read_text(encoding="utf-8").splitlines() if index.exists() else []
    if line not in lines:
        atomic_write(index, "\n".join(lines + [line]).rstrip("\n") + "\n")


def link_memory(ctx: Ctx) -> dict:
    """Make every project's memory/ a symlink to <root>/memory/<key>/."""
    report: dict = {"linked": [], "created": [], "conflicts": [], "skipped": []}
    ctx.memory_root.mkdir(parents=True, exist_ok=True)
    backup_root = ctx.claude_dir / "cloud-sync-backups" / time.strftime("%Y%m%d-%H%M%S")

    if ctx.projects.is_dir():
        for proj in sorted(p for p in ctx.projects.iterdir() if p.is_dir()):
            if is_excluded(proj.name, ctx):
                continue
            mem = proj / "memory"
            target = ctx.memory_root / portable_key(proj.name, ctx.home)
            if is_link(mem):
                if mem.resolve() != target.resolve():
                    report["skipped"].append(f"{proj.name}: memory already points to {os.readlink(mem)}")
                continue
            if not mem.is_dir():
                continue
            # Move the real folder aside first, link, then merge from the moved copy:
            # a write that lands in between goes to the shared folder; nothing is deleted.
            backup = backup_root / proj.name / "memory"
            backup.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(mem), str(backup))
            target.mkdir(parents=True, exist_ok=True)
            try:
                link_dir(mem, target)
            except OSError as e:
                shutil.move(str(backup), str(mem))
                report["skipped"].append(f"{proj.name}: cannot link to {target} ({e}); memory left as it was")
                continue
            for c in merge_dir(backup, target, ctx.machine):
                report["conflicts"].append(f"{target.name}/{c}")
            report["linked"].append(proj.name)

    # Memory that exists in the cloud but not yet on this machine.
    for target in sorted(p for p in ctx.memory_root.iterdir() if p.is_dir()):
        proj = ctx.projects / local_key(target.name, ctx.home)
        mem = proj / "memory"
        if mem.exists() or is_link(mem) or is_excluded(proj.name, ctx):
            continue
        proj.mkdir(parents=True, exist_ok=True)
        try:
            link_dir(mem, target)
        except OSError as e:
            report["skipped"].append(f"{proj.name}: cannot link to {target} ({e})")
            continue
        report["created"].append(proj.name)
    if report["linked"]:
        report["backup"] = str(backup_root)
    return report


# --------------------------------------------------------------------------
# Session parsing
# --------------------------------------------------------------------------

def strip_tags(text: str) -> str:
    return TAG_BLOCK_RE.sub("", text).strip()


def block_texts(message: dict | None, include_tools: bool = False) -> list[tuple[str, str]]:
    """Return (kind, text) pairs from a message: kind is text, tool_use or tool_result."""
    if not isinstance(message, dict):
        return []
    content = message.get("content")
    if isinstance(content, str):
        return [("text", content)]
    out: list[tuple[str, str]] = []
    for block in content or []:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind == "text":
            out.append(("text", block.get("text", "")))
        elif include_tools and kind == "tool_use":
            out.append(("tool_use", f"{block.get('name')}: {json.dumps(block.get('input'), ensure_ascii=False)}"))
        elif include_tools and kind == "tool_result":
            c = block.get("content")
            if isinstance(c, list):
                c = "\n".join(x.get("text", "") for x in c if isinstance(x, dict))
            out.append(("tool_result", str(c or "")))
    return out


def iter_records(path: Path):
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                yield json.loads(line)
            except ValueError:
                continue


def summarize_session(path: Path) -> dict:
    info = {"session": path.stem, "title": None, "first_prompt": None, "last_result": None,
            "cwd": None, "branch": None, "started": None, "ended": None, "prompts": 0}
    custom_title = None
    for rec in iter_records(path):
        ts = rec.get("timestamp")
        if ts:
            info["started"] = info["started"] or ts
            info["ended"] = ts
        if not info["cwd"] and rec.get("cwd"):
            info["cwd"] = rec["cwd"]
            info["branch"] = rec.get("gitBranch") or None
        kind = rec.get("type")
        if kind == "ai-title" and rec.get("aiTitle"):
            info["title"] = rec["aiTitle"]
        elif kind == "custom-title" and rec.get("customTitle"):
            custom_title = rec["customTitle"]
        elif kind == "summary" and rec.get("summary") and not info["title"]:
            info["title"] = rec["summary"]
        elif kind == "user" and not rec.get("isSidechain") and not rec.get("isMeta"):
            text = strip_tags(" ".join(t for k, t in block_texts(rec.get("message")) if k == "text"))
            if text:
                info["prompts"] += 1
                info["first_prompt"] = info["first_prompt"] or text[:400]
        elif kind == "assistant" and not rec.get("isSidechain"):
            for _, text in block_texts(rec.get("message")):
                found = RESULT_RE.findall(text)
                if found:
                    info["last_result"] = found[-1].strip()[:400]
    if custom_title:
        info["title"] = custom_title
    return info


# --------------------------------------------------------------------------
# Archive + index
# --------------------------------------------------------------------------

def load_index(path: Path) -> dict[str, dict]:
    entries: dict[str, dict] = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                e = json.loads(line)
                entries[e["session"]] = e
            except (ValueError, KeyError):
                continue
    return entries


def archive_sessions(ctx: Ctx) -> dict:
    index_file = ctx.index_root / f"{ctx.machine}.jsonl"
    index = load_index(index_file)
    copied_sessions, copied_files = 0, 0
    failed: list[str] = []
    if ctx.projects.is_dir():
        for proj in sorted(p for p in ctx.projects.iterdir() if p.is_dir()):
            if is_excluded(proj.name, ctx):
                continue
            pkey = portable_key(proj.name, ctx.home)
            dest = ctx.my_archive / pkey
            for item in sorted(proj.iterdir()):
                try:
                    if item.is_file() and item.suffix == ".jsonl" and UUID_RE.match(item.stem):
                        changed = copy_if_changed(item, dest / item.name)
                        if changed or item.stem not in index:
                            info = summarize_session(item)
                            info.update(machine=ctx.machine, project=pkey,
                                        archive=(dest / item.name).relative_to(ctx.root).as_posix())
                            index[item.stem] = info
                        if changed:
                            copied_sessions += 1
                    elif item.is_dir() and not is_link(item) and UUID_RE.match(item.name):
                        copied_files += sync_tree(item, dest / item.name)
                except OSError as e:  # one locked or unreadable file must not stop the others
                    failed.append(f"{pkey}/{item.name}: {e}")
    ordered = sorted(index.values(), key=lambda e: e.get("ended") or "", reverse=True)
    atomic_write(index_file, "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in ordered))
    return {"sessions_copied": copied_sessions, "side_files_copied": copied_files, "indexed": len(index),
            "failed": failed}


def run_sync(ctx: Ctx) -> dict:
    lock_path = ctx.claude_dir / "cloud-sync.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+") as lock:
        if not try_lock(lock):
            ctx.log("Another sync is running; skipping.")
            return {"skipped": True}
        started = time.time()
        mem = link_memory(ctx)
        arch = archive_sessions(ctx)
        status = {"machine": ctx.machine, "finished": time.strftime("%Y-%m-%dT%H:%M:%S"),
                  "seconds": round(time.time() - started, 1), "memory": mem, "archive": arch}
        atomic_write(ctx.index_root / f"{ctx.machine}.status.json",
                     json.dumps(status, indent=2, ensure_ascii=False))
        return status


# --------------------------------------------------------------------------
# Search and show
# --------------------------------------------------------------------------

def term_matchers(terms: list[str]):
    """Short terms (<= 3 chars, e.g. 'int') match whole words only; longer ones match substrings."""
    out = []
    for t in terms:
        t = t.lower()
        if len(t) <= 3:
            out.append((t, re.compile(r"(?<![a-z0-9])" + re.escape(t) + r"(?![a-z0-9])")))
        else:
            out.append((t, re.compile(re.escape(t))))
    return out


def all_index_entries(ctx: Ctx) -> list[dict]:
    entries: list[dict] = []
    if ctx.index_root.is_dir():
        for f in sorted(ctx.index_root.glob("*.jsonl")):
            entries.extend(load_index(f).values())
    return entries


def snippet(text: str, needle: str, width: int = 220) -> str:
    i = max(text.lower().find(needle), 0)
    start = max(i - width // 3, 0)
    s = re.sub(r"\s+", " ", text[start:start + width]).strip()
    return ("…" if start else "") + s + ("…" if start + width < len(text) else "")


def search(ctx: Ctx, terms: list[str], machine: str | None = None, limit: int = 10,
           any_term: bool = False, tools: bool = True) -> list[dict]:
    matchers = term_matchers(terms)
    raw_needles = [t for t, _ in matchers]
    results = []
    for entry in all_index_entries(ctx):
        if machine and entry.get("machine") != machine:
            continue
        path = ctx.root / entry["archive"]
        if not path.exists():
            continue
        meta_text = " ".join(str(entry.get(k) or "")
                             for k in ("title", "first_prompt", "last_result", "cwd")).lower()
        found = {t for t, rx in matchers if rx.search(meta_text)}
        hits = []
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                low = line.lower()
                if not any(n in low for n in raw_needles):
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if rec.get("type") not in ("user", "assistant"):
                    continue
                role = rec["type"]
                for kind, text in block_texts(rec.get("message"), include_tools=tools):
                    tl = text.lower()
                    matched = [t for t, rx in matchers if rx.search(tl)]
                    if not matched:
                        continue
                    found.update(matched)
                    label = role if kind == "text" else kind
                    hits.append((len(matched), rec.get("timestamp", ""), label, snippet(text, matched[0])))
        ok = bool(found) if any_term else len(found) == len(matchers)
        if ok:
            hits.sort(key=lambda h: (-h[0], h[1]))
            results.append({**entry, "score": len(found) * 1000 + sum(h[0] for h in hits),
                            "hits": len(hits), "snippets": hits[:4]})
    results.sort(key=lambda r: (r["score"], r.get("ended") or ""), reverse=True)
    return results[:limit]


def find_session(ctx: Ctx, prefix: str) -> dict | None:
    matches = [e for e in all_index_entries(ctx) if e["session"].startswith(prefix)]
    return matches[0] if len(matches) == 1 else None


def render_session(path: Path, full: bool = False, grep: str | None = None) -> str:
    limit = None if full else 600
    out = []
    for rec in iter_records(path):
        kind = rec.get("type")
        if kind not in ("user", "assistant") or rec.get("isSidechain"):
            continue
        for block_kind, text in block_texts(rec.get("message"), include_tools=True):
            if kind == "user" and block_kind == "text":
                text = strip_tags(text)
            if not text.strip():
                continue
            if grep and grep.lower() not in text.lower():
                continue
            label = {"text": kind.upper(), "tool_use": "TOOL CALL", "tool_result": "TOOL RESULT"}[block_kind]
            body = text if limit is None or len(text) <= limit else text[:limit] + f" … [+{len(text) - limit} chars]"
            out.append(f"--- {label} · {rec.get('timestamp', '')[:19]}\n{body}")
    return "\n".join(out)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def print_status(status: dict) -> None:
    if status.get("skipped"):
        return
    mem, arch = status["memory"], status["archive"]
    print(f"Memory: {len(mem['linked'])} folders moved to the shared folder, {len(mem['created'])} links "
          f"created for memory coming from other machines.")
    for c in mem["conflicts"]:
        print(f"  conflict: {c}")
    for s in mem["skipped"]:
        print(f"  skipped: {s}")
    if mem.get("backup"):
        print(f"  backup of the original folders: {mem['backup']}")
    for f in arch["failed"]:
        print(f"  not copied, will retry at the next sync: {f}")
    print(f"Archive: {arch['sessions_copied']} sessions copied, {arch['side_files_copied']} side files, "
          f"{arch['indexed']} sessions in this machine's index ({status['seconds']}s).")


def cmd_setup(args) -> int:
    home = Path.home()
    cfg_file = config_path(home)
    old_cfg = json.loads(cfg_file.read_text(encoding="utf-8")) if cfg_file.exists() else {}
    previous = old_cfg.get("machine")
    machine = safe_name(args.machine or previous or default_machine())
    if args.root or (old_cfg.get("root") and not args.drive):
        root = Path(args.root or old_cfg["root"]).expanduser()
    else:
        drive = args.drive or "icloud"
        folders = find_drive(drive, home)
        if len(folders) != 1:
            print(f"No {drive} folder found on this machine." if not folders else
                  f"More than one {drive} folder found:\n" + "\n".join(f"  {f}" for f in folders),
                  file=sys.stderr)
            print(f"Pass --root <synced folder>/{SYNC_FOLDER}, or --drive {'|'.join(DRIVES)}.", file=sys.stderr)
            return 1
        root = folders[0] / SYNC_FOLDER
    if not root.parent.exists():
        print(f"Sync folder parent does not exist: {root.parent}\n"
              "Is the cloud drive running? Pass --root to use another synced folder.", file=sys.stderr)
        return 1
    exclude = list(dict.fromkeys(old_cfg.get("exclude", [])
                                 + [normalize_exclude(p, home) for p in args.exclude]))
    taken = (root / "index" / f"{machine}.status.json").exists()
    if taken and previous != machine and not args.reuse_name:
        print(f"The name '{machine}' is already used by a machine that syncs to {root}.\n"
              "Two machines with the same name would write the same archive and index files.\n"
              "Pass --machine <another-name>, or --reuse-name if this is that same machine set up again.",
              file=sys.stderr)
        return 1
    cfg_file.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(cfg_file, json.dumps({"root": str(root), "machine": machine, "exclude": exclude},
                                      indent=2, ensure_ascii=False) + "\n")
    print(f"Config written: {cfg_file}\n  root:    {root}\n  machine: {machine}")
    for path in exclude:
        print(f"  excluded: {path}")
    print("First sync (it may take a while: the whole session history is copied)…")
    print_status(run_sync(load_ctx()))
    if WINDOWS and not shutil.which("git"):
        print("Git for Windows not found: Claude Code needs its Git Bash to run the sync when a session "
              "ends.\nWithout it, run `ccsync.py sync` yourself.")
    return 0


def detach_sync() -> int:
    """Run `sync --quiet` in a process that outlives Claude Code: it gives hooks about a second."""
    claude_dir = Path(os.environ.get("CLAUDE_CONFIG_DIR", Path.home() / ".claude")).expanduser()
    cmd = [sys.executable, os.path.abspath(__file__), "sync", "--quiet"]
    with open(claude_dir / "cloud-sync.log", "ab") as log:
        opts: dict = {"stdin": subprocess.DEVNULL, "stdout": log, "stderr": log}
        if not WINDOWS:
            subprocess.Popen(cmd, start_new_session=True, **opts)
            return 0
        flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        try:
            subprocess.Popen(cmd, creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB, **opts)
        except OSError:  # the parent's job object may forbid leaving it
            subprocess.Popen(cmd, creationflags=flags, **opts)
    return 0


def cmd_sync(args) -> int:
    if args.detach:
        return detach_sync()
    ctx = load_ctx(quiet=args.quiet)
    if ctx is None:
        if not args.quiet:
            print("Not configured: run `ccsync.py setup` first.", file=sys.stderr)
        return 0 if args.quiet else 1
    status = run_sync(ctx)
    if not args.quiet:
        print_status(status)
    return 0


def cmd_exclude(args) -> int:
    ctx = require_ctx()
    paths = [normalize_exclude(p, ctx.home) for p in args.paths]
    if args.remove:
        for p in paths:
            if p not in ctx.exclude:
                print(f"Not in the list: {p}", file=sys.stderr)
                return 1
        exclude = [p for p in ctx.exclude if p not in paths]
    else:
        exclude = list(dict.fromkeys(ctx.exclude + paths))
    if paths:
        cfg_file = config_path(ctx.home)
        cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
        cfg["exclude"] = exclude
        atomic_write(cfg_file, json.dumps(cfg, indent=2, ensure_ascii=False) + "\n")
    print("Excluded projects:" if exclude else "No excluded projects.")
    for p in exclude:
        print(f"  {p}")
    if paths and not args.remove:
        print("What was already copied to the sync folder stays there, and memory already linked stays "
              "linked: see \"Excluding projects\" in the README.")
    return 0


def require_ctx() -> Ctx:
    ctx = load_ctx()
    if ctx is None:
        sys.exit("Not configured: run `ccsync.py setup` first.")
    return ctx


def cmd_search(args) -> int:
    ctx = require_ctx()
    results = search(ctx, args.terms, machine=args.machine, limit=args.limit,
                     any_term=args.any, tools=not args.no_tools)
    if not results:
        print("No sessions found. Try fewer or different terms, or --any.")
        return 0
    for i, r in enumerate(results, 1):
        print(f"[{i}] {(r.get('ended') or '')[:10]} · {r.get('machine')} · {display_cwd(r.get('cwd'), ctx.home)}"
              f" · {r.get('title') or '(untitled)'}")
        print(f"    session: {r['session']}   matches: {r['hits']}")
        if r.get("first_prompt"):
            print(f"    first prompt: {r['first_prompt'][:200]}")
        if r.get("last_result"):
            print(f"    result: {r['last_result'][:200]}")
        for _, ts, label, snip in r["snippets"]:
            print(f"      · [{label} {ts[:10]}] {snip}")
        print()
    print("Read a session with: ccsync.py show <session-id> [--grep TEXT] [--full]")
    return 0


def cmd_show(args) -> int:
    ctx = require_ctx()
    entry = find_session(ctx, args.session)
    if entry is None:
        print("Session not found or ambiguous prefix.", file=sys.stderr)
        return 1
    print(f"# {entry.get('title') or '(untitled)'}\n"
          f"{entry.get('machine')} · {display_cwd(entry.get('cwd'), ctx.home)}"
          f" · {(entry.get('started') or '')[:16]} → {(entry.get('ended') or '')[:16]}\n"
          f"file: {ctx.root / entry['archive']}\n")
    lines = render_session(ctx.root / entry["archive"], full=args.full, grep=args.grep).splitlines()
    if args.tail and len(lines) > args.tail:
        cut = len(lines) - args.tail
        while cut > 0 and not lines[cut].startswith("--- "):
            cut -= 1
        lines = lines[cut:]
    print("\n".join(lines))
    return 0


def cmd_list(args) -> int:
    ctx = require_ctx()
    entries = sorted(all_index_entries(ctx), key=lambda e: e.get("ended") or "", reverse=True)
    if args.machine:
        entries = [e for e in entries if e.get("machine") == args.machine]
    for e in entries[:args.limit]:
        label = e.get("title") or (e.get("first_prompt") or "")[:80]
        print(f"{(e.get('ended') or '')[:16]} · {e.get('machine')} · {display_cwd(e.get('cwd'), ctx.home)}"
              f" · {label} · {e['session'][:8]}")
    return 0


def cmd_status(args) -> int:
    ctx = require_ctx()
    print(f"root: {ctx.root}\nmachine: {ctx.machine}")
    for path in ctx.exclude:
        print(f"excluded: {path}")
    if ctx.index_root.is_dir():
        for f in sorted(ctx.index_root.glob("*.jsonl")):
            st = ctx.index_root / f"{f.stem}.status.json"
            last = json.loads(st.read_text(encoding="utf-8")).get("finished") if st.exists() else "?"
            print(f"  {f.stem}: {len(load_index(f))} sessions, last sync {last}")
    mems = sorted(p.name for p in ctx.memory_root.iterdir() if p.is_dir()) if ctx.memory_root.is_dir() else []
    print(f"shared memory folders: {len(mems)}")
    for name in mems:
        mem = ctx.projects / local_key(name, ctx.home) / "memory"
        state = "linked" if is_link(mem) else ("LOCAL FOLDER (run sync)" if mem.exists() else "not linked")
        if not is_link(mem) and is_excluded(local_key(name, ctx.home), ctx):
            state = "excluded"
        print(f"  {name}: {state}")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="ccsync.py", description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("setup", help="configure this machine and run the first sync")
    where = s.add_mutually_exclusive_group()
    where.add_argument("--drive", choices=DRIVES, help="cloud service whose folder to use (default: icloud)")
    where.add_argument("--root", help="any other synced folder")
    s.add_argument("--machine", help="name of this machine (default: its host name)")
    s.add_argument("--reuse-name", action="store_true",
                   help="allow a machine name already present in the sync folder (same machine set up again)")
    s.add_argument("--exclude", action="append", default=[], metavar="PATH",
                   help="project folder to leave out, subfolders included (repeatable)")
    s.set_defaults(func=cmd_setup)
    s = sub.add_parser("exclude", help="list, add or remove projects that are never synced")
    s.add_argument("paths", nargs="*", metavar="PATH")
    s.add_argument("--remove", action="store_true", help="sync these paths again")
    s.set_defaults(func=cmd_exclude)
    s = sub.add_parser("sync", help="link memory and archive sessions")
    s.add_argument("--quiet", action="store_true")
    s.add_argument("--detach", action="store_true", help="return at once and sync in the background")
    s.set_defaults(func=cmd_sync)
    s = sub.add_parser("search", help="search archived sessions of every machine")
    s.add_argument("terms", nargs="+")
    s.add_argument("--machine")
    s.add_argument("--limit", type=int, default=10)
    s.add_argument("--any", action="store_true", help="match sessions containing any term")
    s.add_argument("--no-tools", action="store_true", help="ignore tool calls and results")
    s.set_defaults(func=cmd_search)
    s = sub.add_parser("show", help="print an archived session as readable text")
    s.add_argument("session", help="session id or unique prefix")
    s.add_argument("--grep")
    s.add_argument("--full", action="store_true", help="do not truncate long blocks")
    s.add_argument("--tail", type=int, help="only the last N lines")
    s.set_defaults(func=cmd_show)
    s = sub.add_parser("list", help="list recent sessions of every machine")
    s.add_argument("--machine")
    s.add_argument("--limit", type=int, default=30)
    s.set_defaults(func=cmd_list)
    s = sub.add_parser("status", help="show configuration and sync state")
    s.set_defaults(func=cmd_status)
    for stream in (sys.stdout, sys.stderr):  # Windows consoles may default to a legacy encoding
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    args = p.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
