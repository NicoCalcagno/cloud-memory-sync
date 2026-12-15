import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path, PureWindowsPath
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import ccsync  # noqa: E402

SID = "11111111-2222-3333-4444-555555555555"
SID2 = "66666666-7777-8888-9999-000000000000"


def rec(kind, content, ts, **extra):
    return json.dumps({"type": kind, "timestamp": ts, "cwd": extra.pop("cwd", "/Users/alice/Work"),
                       "message": {"role": kind, "content": content}, **extra})


def write_session(path: Path, lines: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


class Machine:
    """A fake machine: its own home and ~/.claude, sharing one sync root."""

    def __init__(self, base: Path, user: str, machine: str, root: Path):
        self.home = base / user
        self.ctx = ccsync.Ctx(home=self.home, claude_dir=self.home / ".claude", root=root,
                              machine=machine, quiet=True)

    def project(self, rel: str) -> Path:
        p = self.ctx.projects / ccsync.encode_path(self.home / rel if rel else self.home)
        p.mkdir(parents=True, exist_ok=True)
        return p


class KeyTests(unittest.TestCase):
    def test_portable_key_round_trip_across_user_names(self):
        a, b = Path("/Users/alice"), Path("/Users/bob")
        key = ccsync.encode_path(a / "PythonProjects/Solvo")
        pk = ccsync.portable_key(key, a)
        self.assertEqual(pk, "HOME-PythonProjects-Solvo")
        self.assertEqual(ccsync.local_key(pk, b), "-Users-bob-PythonProjects-Solvo")
        self.assertEqual(ccsync.portable_key("-Users-alice", a), "HOME")
        self.assertEqual(ccsync.portable_key("-Users-alice2-x", a), "-Users-alice2-x")
        self.assertEqual(ccsync.local_key("-opt-x", b), "-opt-x")

    def test_windows_home_matches_the_same_project_on_a_mac(self):
        home = PureWindowsPath(r"C:\Users\bob")
        key = ccsync.encode_path(home / "Code" / "app")
        self.assertEqual(key, "C--Users-bob-Code-app")
        self.assertEqual(ccsync.portable_key(key, home), "HOME-Code-app")
        self.assertEqual(ccsync.portable_key("c--Users-bob-Code-app", home), "HOME-Code-app")
        self.assertEqual(ccsync.local_key("HOME-Code-app", home), key)

    def test_safe_name(self):
        self.assertEqual(ccsync.safe_name("MacBook Pro di Zoé"), "MacBook-Pro-di-Zo")


class SyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.root = base / "cloud" / "ClaudeSync"
        self.a = Machine(base, "alice", "mac-a", self.root)
        self.b = Machine(base, "bob", "mac-b", self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def test_memory_is_moved_linked_and_shared(self):
        mem = self.a.project("") / "memory"
        mem.mkdir()
        (mem / "MEMORY.md").write_text("- [A](a.md) — fact a\n", encoding="utf-8")
        (mem / "a.md").write_text("fact a\n", encoding="utf-8")
        report = ccsync.link_memory(self.a.ctx)
        self.assertTrue(ccsync.is_link(mem))
        shared = self.root / "memory" / "HOME"
        self.assertEqual((shared / "a.md").read_text(encoding="utf-8"), "fact a\n")
        self.assertTrue(Path(report["backup"]).exists())

        # Machine B already has its own memory for the same project: it is merged.
        mem_b = self.b.project("") / "memory"
        mem_b.mkdir()
        (mem_b / "MEMORY.md").write_text("- [B](b.md) — fact b\n- [A](a.md) — fact a\n", encoding="utf-8")
        (mem_b / "b.md").write_text("fact b\n", encoding="utf-8")
        (mem_b / "a.md").write_text("fact a, other version\n", encoding="utf-8")
        report = ccsync.link_memory(self.b.ctx)
        self.assertTrue(ccsync.is_link(mem_b))
        index_lines = (shared / "MEMORY.md").read_text(encoding="utf-8").splitlines()
        self.assertEqual(index_lines[:2], ["- [A](a.md) — fact a", "- [B](b.md) — fact b"])
        self.assertEqual(len(index_lines), 3)
        self.assertIn("(a.mac-b.md)", index_lines[2])
        self.assertIn("version from mac-b", index_lines[2])
        self.assertEqual((shared / "a.md").read_text(encoding="utf-8"), "fact a\n")
        self.assertEqual((shared / "a.mac-b.md").read_text(encoding="utf-8"), "fact a, other version\n")
        self.assertEqual(len(report["conflicts"]), 1)
        # Both machines now read the same files.
        self.assertEqual(sorted(p.name for p in mem.iterdir()), sorted(p.name for p in mem_b.iterdir()))

    def test_memory_from_other_machine_gets_linked(self):
        (self.root / "memory" / "HOME-Projects-x").mkdir(parents=True)
        report = ccsync.link_memory(self.b.ctx)
        key = ccsync.encode_path(self.b.home / "Projects" / "x")
        link = self.b.ctx.projects / key / "memory"
        self.assertTrue(ccsync.is_link(link))
        self.assertEqual(report["created"], [key])

    def test_link_memory_is_idempotent(self):
        (self.a.project("") / "memory").mkdir()
        ccsync.link_memory(self.a.ctx)
        report = ccsync.link_memory(self.a.ctx)
        self.assertEqual(report["linked"], [])
        self.assertEqual(report["created"], [])

    def test_archive_index_search_show(self):
        proj = self.a.project("Work")
        write_session(proj / f"{SID}.jsonl", [
            json.dumps({"type": "ai-title", "aiTitle": "Test data in INT org"}),
            rec("user", "<system-reminder>noise</system-reminder>create test data in the INT sandbox",
                "2026-11-20T10:00:00Z"),
            rec("assistant", [{"type": "tool_use", "name": "Bash", "input": {"command": "sf data create -o be-int"}}],
                "2026-11-20T10:01:00Z"),
            rec("assistant", [{"type": "text", "text": "Done.\nresult: 31 test cases created in be-int"}],
                "2026-11-20T10:02:00Z"),
        ])
        (proj / SID / "subagents").mkdir(parents=True)
        (proj / SID / "subagents" / "agent-x.jsonl").write_text("{}\n", encoding="utf-8")
        write_session(proj / f"{SID2}.jsonl", [rec("user", "unrelated: interface design", "2026-11-21T09:00:00Z")])

        stats = ccsync.archive_sessions(self.a.ctx)
        self.assertEqual(stats["sessions_copied"], 2)
        self.assertEqual(stats["side_files_copied"], 1)
        archived = self.root / "archive" / "mac-a" / "HOME-Work" / f"{SID}.jsonl"
        self.assertTrue(archived.exists())
        self.assertTrue((archived.parent / SID / "subagents" / "agent-x.jsonl").exists())

        index = ccsync.load_index(self.root / "index" / "mac-a.jsonl")
        e = index[SID]
        self.assertEqual(e["title"], "Test data in INT org")
        self.assertEqual(e["first_prompt"], "create test data in the INT sandbox")
        self.assertEqual(e["last_result"], "31 test cases created in be-int")
        self.assertEqual(e["machine"], "mac-a")

        # Unchanged files are not copied again.
        self.assertEqual(ccsync.archive_sessions(self.a.ctx)["sessions_copied"], 0)

        # Machine B searches A's archive. "int" must not match "interface".
        res = ccsync.search(self.b.ctx, ["int", "test"])
        self.assertEqual([r["session"] for r in res], [SID])
        self.assertTrue(any(label == "tool_use" for _, _, label, _ in res[0]["snippets"]))
        self.assertEqual(ccsync.search(self.b.ctx, ["int", "nothing-like-this"]), [])
        self.assertEqual(len(ccsync.search(self.b.ctx, ["int", "interface"], any_term=True)), 2)

        text = ccsync.render_session(self.root / e["archive"])
        self.assertIn("TOOL CALL", text)
        self.assertNotIn("noise", text)
        self.assertEqual(ccsync.find_session(self.b.ctx, SID[:8])["session"], SID)

    def test_setup_refuses_a_machine_name_already_in_use(self):
        (self.root / "index").mkdir(parents=True)
        (self.root / "index" / "mac-a.status.json").write_text("{}", encoding="utf-8")
        cfg = Path(self.tmp.name) / "config.json"
        old = os.environ.get("CCSYNC_CONFIG")
        os.environ["CCSYNC_CONFIG"] = str(cfg)
        try:
            with contextlib.redirect_stderr(io.StringIO()) as err:
                code = ccsync.main(["setup", "--root", str(self.root), "--machine", "mac-a"])
            self.assertEqual(code, 1)
            self.assertIn("already used", err.getvalue())
            self.assertFalse(cfg.exists())
        finally:
            if old is None:
                os.environ.pop("CCSYNC_CONFIG", None)
            else:
                os.environ["CCSYNC_CONFIG"] = old

    def test_excluded_projects_are_neither_linked_nor_archived(self):
        self.a.ctx.exclude = ["~/Clients/acme"]
        for rel, sid in (("Clients/acme", SID), ("Clients/acme/api", SID), ("Clients/other", SID2)):
            proj = self.a.project(rel)
            write_session(proj / f"{sid}.jsonl", [rec("user", "hello", "2026-11-20T10:00:00Z")])
            (proj / "memory").mkdir()
        # Memory another machine shared for an excluded project is not linked here.
        (self.root / "memory" / "HOME-Clients-acme-web").mkdir(parents=True)

        report = ccsync.link_memory(self.a.ctx)
        self.assertEqual(report["linked"], [self.a.project("Clients/other").name])
        self.assertEqual(report["created"], [])
        self.assertFalse(ccsync.is_link(self.a.project("Clients/acme") / "memory"))
        self.assertEqual(ccsync.archive_sessions(self.a.ctx)["sessions_copied"], 1)
        self.assertEqual([p.name for p in (self.root / "archive" / "mac-a").iterdir()], ["HOME-Clients-other"])

    def test_exclusions_are_saved_before_the_first_sync_and_kept_by_setup(self):
        cfg = Path(self.tmp.name) / "config.json"
        proj = self.a.project("Secret")
        write_session(proj / f"{SID}.jsonl", [rec("user", "hello", "2026-11-20T10:00:00Z")])
        env = {"CCSYNC_CONFIG": str(cfg), "HOME": str(self.a.home), "USERPROFILE": str(self.a.home),
               "CLAUDE_CONFIG_DIR": str(self.a.ctx.claude_dir)}
        self.root.parent.mkdir(parents=True)
        setup = ["setup", "--root", str(self.root), "--machine", "mac-a"]
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(ccsync.main(setup + ["--exclude", str(self.a.home / "Secret")]), 0)
            self.assertFalse((self.root / "archive").exists())
            self.assertEqual(ccsync.main(setup), 0)
            self.assertEqual(json.loads(cfg.read_text(encoding="utf-8"))["exclude"], ["~/Secret"])
            self.assertFalse((self.root / "archive").exists())
            self.assertEqual(ccsync.main(["exclude", "~/Other"]), 0)
            self.assertEqual(json.loads(cfg.read_text(encoding="utf-8"))["exclude"], ["~/Secret", "~/Other"])
            self.assertEqual(ccsync.main(["exclude", "--remove", "~/Secret"]), 0)
            self.assertEqual(json.loads(cfg.read_text(encoding="utf-8"))["exclude"], ["~/Other"])
            self.assertEqual(ccsync.main(["sync"]), 0)
        self.assertTrue((self.root / "archive" / "mac-a" / "HOME-Secret" / f"{SID}.jsonl").exists())

    def env(self, cfg: Path) -> dict:
        return {"CCSYNC_CONFIG": str(cfg), "HOME": str(self.a.home), "USERPROFILE": str(self.a.home),
                "CLAUDE_CONFIG_DIR": str(self.a.ctx.claude_dir)}

    def test_memory_is_restored_when_linking_fails(self):
        mem = self.a.project("Work") / "memory"
        mem.mkdir()
        (mem / "a.md").write_text("fact è\n", encoding="utf-8")
        with mock.patch.object(ccsync, "link_dir", side_effect=OSError("not supported")):
            report = ccsync.link_memory(self.a.ctx)
        self.assertFalse(ccsync.is_link(mem))
        self.assertEqual((mem / "a.md").read_text(encoding="utf-8"), "fact è\n")
        self.assertEqual(report["linked"], [])
        self.assertIn("not supported", report["skipped"][0])

    def test_one_failing_session_does_not_stop_the_others(self):
        proj = self.a.project("Work")
        for sid in (SID, SID2):
            write_session(proj / f"{sid}.jsonl", [rec("user", "hello", "2026-11-20T10:00:00Z")])
        real = ccsync.copy_if_changed

        def flaky(src, dst):
            if src.stem == SID:
                raise PermissionError("in use")
            return real(src, dst)
        with mock.patch.object(ccsync, "copy_if_changed", flaky):
            stats = ccsync.archive_sessions(self.a.ctx)
        self.assertEqual((stats["sessions_copied"], len(stats["failed"])), (1, 1))
        self.assertEqual(ccsync.archive_sessions(self.a.ctx)["sessions_copied"], 1)

    def test_second_sync_is_skipped_while_one_runs(self):
        self.a.ctx.claude_dir.mkdir(parents=True)
        with open(self.a.ctx.claude_dir / "cloud-sync.lock", "a+") as lock:
            self.assertTrue(ccsync.try_lock(lock))
            self.assertEqual(ccsync.run_sync(self.a.ctx), {"skipped": True})
        self.assertNotIn("skipped", ccsync.run_sync(self.a.ctx))

    def test_setup_finds_the_drive_and_keeps_it(self):
        cfg = Path(self.tmp.name) / "config.json"
        drive = self.a.home / "Dropbox"
        drive.mkdir(parents=True)
        env = {**self.env(cfg), "LOCALAPPDATA": "", "APPDATA": ""}
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(ccsync.main(["setup", "--drive", "dropbox", "--machine", "mac-a"]), 0)
            self.assertEqual(Path(json.loads(cfg.read_text(encoding="utf-8"))["root"]), drive / "ClaudeSync")
            self.assertEqual(ccsync.main(["setup"]), 0)
            self.assertEqual(json.loads(cfg.read_text(encoding="utf-8"))["machine"], "mac-a")
            self.assertEqual(Path(json.loads(cfg.read_text(encoding="utf-8"))["root"]), drive / "ClaudeSync")
            self.assertEqual(ccsync.main(["setup", "--drive", "icloud"]), 1)
        self.assertIn("No icloud folder found", err.getvalue())

    def test_find_drive_reads_google_drive_and_dropbox_locations(self):
        g = self.a.home / "Library" / "CloudStorage" / "GoogleDrive-x" / "Il mio Drive"
        d = Path(self.tmp.name) / "elsewhere" / "Dropbox"
        g.mkdir(parents=True)
        d.mkdir(parents=True)
        info = self.a.home / ".dropbox" / "info.json"
        info.parent.mkdir()
        info.write_text(json.dumps({"personal": {"path": str(d)}}), encoding="utf-8")
        with mock.patch.dict(os.environ, {"LOCALAPPDATA": "", "APPDATA": ""}):
            self.assertIn(g, ccsync.find_drive("gdrive", self.a.home))
            self.assertEqual(ccsync.find_drive("dropbox", self.a.home), [d])

    @unittest.skipUnless(shutil.which("sh"), "needs sh (Git Bash on Windows)")
    def test_session_end_hook_syncs_in_the_background(self):
        cfg = Path(self.tmp.name) / "config.json"
        cfg.write_text(json.dumps({"root": str(self.root), "machine": "mac-a"}), encoding="utf-8")
        write_session(self.a.project("Work") / f"{SID}.jsonl", [rec("user", "perché", "2026-11-20T10:00:00Z")])
        (self.a.project("Work") / "memory").mkdir()
        hook = (Path(__file__).resolve().parents[1] / "hooks" / "session-end.sh").as_posix()
        subprocess.run(["sh", hook], input=b"{}", env={**os.environ, **self.env(cfg)}, check=True, timeout=30)
        status = self.root / "index" / "mac-a.status.json"
        for _ in range(100):
            if status.exists():
                break
            time.sleep(0.1)
        log = self.a.ctx.claude_dir / "cloud-sync.log"
        self.assertTrue(status.exists(), log.read_text(encoding="utf-8") if log.exists() else "no log")
        time.sleep(0.5)  # let the background process exit before the folder is deleted
        index = ccsync.load_index(self.root / "index" / "mac-a.jsonl")
        self.assertEqual(index[SID]["first_prompt"], "perché")
        self.assertEqual(index[SID]["archive"], f"archive/mac-a/HOME-Work/{SID}.jsonl")

    def test_changed_session_is_recopied(self):
        proj = self.a.project("Work")
        f = proj / f"{SID}.jsonl"
        write_session(f, [rec("user", "first", "2026-11-20T10:00:00Z")])
        ccsync.archive_sessions(self.a.ctx)
        with open(f, "a", encoding="utf-8") as fh:
            fh.write(rec("assistant", "result: second", "2026-11-20T11:00:00Z") + "\n")
        self.assertEqual(ccsync.archive_sessions(self.a.ctx)["sessions_copied"], 1)
        index = ccsync.load_index(self.root / "index" / "mac-a.jsonl")
        self.assertEqual(index[SID]["last_result"], "second")


if __name__ == "__main__":
    unittest.main()
