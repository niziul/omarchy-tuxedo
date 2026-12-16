#!/usr/bin/env python3
import errno
import contextlib
import hashlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import todo_due  # noqa: E402


class BoundedReadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_valid_regular_file(self):
        path = self.dir / "ok.txt"
        path.write_bytes(b"hello\nworld\n")
        self.assertEqual(todo_due.read_bounded_regular_file(path, 1024), b"hello\nworld\n")

    def test_fifo_rejected_without_blocking(self):
        path = self.dir / "fifo"
        os.mkfifo(path)

        def _timeout(_signum, _frame):
            raise TimeoutError("FIFO open blocked")

        old = signal.signal(signal.SIGALRM, _timeout)
        signal.alarm(2)
        try:
            with self.assertRaises(OSError) as ctx:
                todo_due.read_bounded_regular_file(path, 1024)
            self.assertIn(ctx.exception.errno, (errno.EINVAL, errno.ENXIO, errno.EAGAIN))
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, old)

    def test_symlink_rejected(self):
        target = self.dir / "target.txt"
        target.write_bytes(b"secret\n")
        link = self.dir / "link.txt"
        link.symlink_to(target)
        with self.assertRaises(OSError) as ctx:
            todo_due.read_bounded_regular_file(link, 1024)
        self.assertIn(ctx.exception.errno, (errno.ELOOP, errno.EINVAL, errno.EPERM))

    def test_oversized_rejected(self):
        path = self.dir / "big.txt"
        path.write_bytes(b"x" * 2048)
        with self.assertRaises(OSError) as ctx:
            todo_due.read_bounded_regular_file(path, 1024)
        self.assertEqual(ctx.exception.errno, errno.EFBIG)

    def test_missing_file(self):
        with self.assertRaises(OSError):
            todo_due.read_bounded_regular_file(self.dir / "nope.txt", 1024)

    def test_oversized_line_skipped(self):
        huge = b"a" * (todo_due.MAX_LINE_BYTES + 1) + b"\n"
        ok = b"(A) 2026-08-26 buy milk due:2026-08-26\n"
        lines = list(todo_due.iter_bounded_lines(huge + ok))
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0][0], 2)
        self.assertIn("buy milk", lines[0][1])

    def test_load_state_rejects_symlink_and_fifo(self):
        real = self.dir / "state.json"
        real.write_text('{"notified":["a"]}', encoding="utf-8")
        link = self.dir / "state-link.json"
        link.symlink_to(real)
        self.assertEqual(todo_due.load_state(str(link)), {})

        fifo = self.dir / "state-fifo.json"
        os.mkfifo(fifo)
        old = signal.signal(signal.SIGALRM, lambda *_: (_ for _ in ()).throw(TimeoutError("blocked")))
        signal.alarm(2)
        try:
            self.assertEqual(todo_due.load_state(str(fifo)), {})
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, old)

    def test_load_state_rejects_oversized(self):
        path = self.dir / "state.json"
        path.write_bytes(b"{" + b"x" * (todo_due.MAX_STATE_BYTES + 10) + b"}")
        self.assertEqual(todo_due.load_state(str(path)), {})

    def test_save_and_load_state_roundtrip(self):
        path = self.dir / "state.json"
        todo_due.save_state(str(path), {"notified": ["k1"], "digest": {"2026-08-26": True}})
        self.assertEqual(todo_due.load_state(str(path))["notified"], ["k1"])

    def test_run_capped_uses_output_limit(self):
        rc, out, exceeded = todo_due.run_capped(
            [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'x' * 200000)"],
            max_out=todo_due.SUBPROCESS_OUTPUT_LIMIT,
            timeout=5,
        )
        self.assertTrue(exceeded)
        self.assertLessEqual(len(out), todo_due.SUBPROCESS_OUTPUT_LIMIT)
        self.assertNotEqual(rc, 0)

    def test_run_capped_small_output(self):
        rc, out, exceeded = todo_due.run_capped(
            [sys.executable, "-c", "print('ok', end='')"],
            timeout=5,
        )
        self.assertFalse(exceeded)
        self.assertEqual(rc, 0)
        self.assertEqual(out, b"ok")

    def test_read_file_missing_prints_object(self):
        class A:
            path = str(self.dir / "missing.json")
        captured = BytesIOSafe()
        old_out = sys.stdout
        sys.stdout = captured
        try:
            todo_due.cmd_read_file(A())
        finally:
            sys.stdout = old_out
        self.assertEqual(captured.buffer.getvalue(), b"{}\n")

    def test_write_file_rejects_symlink_target_name(self):
        dest = self.dir / "settings.json"
        dest.write_text("{}", encoding="utf-8")
        link = self.dir / "settings-link.json"
        link.symlink_to(dest)
        class A:
            path = str(link)
            json = '{"alwaysShow":true}'
        captured = BytesIOSafe()
        old_out = sys.stdout
        sys.stdout = captured
        try:
            todo_due.cmd_write_file(A())
        finally:
            sys.stdout = old_out
        payload = json.loads(captured.buffer.getvalue().decode())
        self.assertFalse(payload.get("ok", True))


class BytesIOSafe:
    def __init__(self):
        from io import BytesIO
        self.buffer = BytesIO()


class QmlContractTests(unittest.TestCase):
    def setUp(self):
        self.panel = (ROOT / "Panel.qml").read_text(encoding="utf-8")
        self.components = {
            name: (ROOT / "components" / name).read_text(encoding="utf-8")
            for name in ("MarqueeText.qml", "Chip.qml", "TaskCard.qml")
        }

    def test_no_fileview(self):
        self.assertNotIn("FileView", self.panel)
        for src in self.components.values():
            self.assertNotIn("FileView", src)

    def test_no_cat_pathname_read(self):
        self.assertNotIn('["cat"', self.panel)
        self.assertNotIn('command = ["cat"', self.panel)

    def test_settings_go_through_bounded_commands(self):
        self.assertIn('"read-file"', self.panel)
        self.assertIn('"write-file"', self.panel)
        self.assertNotIn("python3\", \"-c\"", self.panel)

    def test_plain_text_on_untrusted_sinks(self):
        for name, src in self.components.items():
            self.assertIn("textFormat: Text.PlainText", src, name)

    def test_tuxedo_launch_uses_app_id_and_single_quoting(self):
        # xdg-terminal-exec silently discards unknown options such as --class,
        # so the float window rule must be selected with --app-id instead.
        self.assertIn("--app-id=tuxedo-float", self.panel)
        self.assertNotIn("--class=", self.panel)
        # shTodoDir returns a raw path and launchTuxedo shell-quotes it once.
        # Pre-quoting inside shTodoDir would make TODO_DIR contain literal
        # quote characters (and suppress $HOME expansion).
        self.assertIn("Util.shellQuote(dir)", self.panel)
        self.assertNotIn('return "\'" + envDir', self.panel)
        self.assertNotIn("return '$HOME/Documents/todo'", self.panel)

    def test_taskcard_caps_tag_chips(self):
        # A line can hold thousands of tags; never build one QML item per tag.
        src = self.components["TaskCard.qml"]
        self.assertIn("maxTagChips", src)
        self.assertNotIn("model: card.modelData.projects", src)
        self.assertNotIn("model: card.modelData.contexts", src)

    def test_no_capture_output(self):
        src = (ROOT / "scripts" / "todo_due.py").read_text(encoding="utf-8")
        self.assertNotIn("capture_output", src)
        self.assertIn("run_capped", src)
        self.assertIn("SUBPROCESS_OUTPUT_LIMIT", src)
        self.assertIn("read_bounded_regular_file", src)
        self.assertIn("O_NOFOLLOW", src)
        self.assertIn("MAX_LINE_BYTES", src)


class ScanIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.todo = self.dir / "todo.txt"
        today = __import__("datetime").date.today().isoformat()
        self.todo.write_text(f"(A) {today} buy milk +home due:{today}\n", encoding="utf-8")
        self.old_env = {k: os.environ.get(k) for k in ("TODO_DIR", "TODO_FILE", "DONE_FILE")}
        for k in self.old_env:
            os.environ.pop(k, None)
        os.environ["TODO_DIR"] = str(self.dir)

    def tearDown(self):
        for k, v in self.old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def test_scan_reads_due_task(self):
        from io import BytesIO
        class A:
            projects = ""
            state_file = ""
            notify_window_hours = 24
            done_limit = 0
        captured = BytesIOSafe()
        old = sys.stdout
        sys.stdout = captured
        try:
            todo_due.cmd_scan(A())
        finally:
            sys.stdout = old
        data = json.loads(captured.buffer.getvalue().decode())
        self.assertEqual(len(data["tasks"]), 1)
        self.assertEqual(data["tasks"][0]["text"], "buy milk +home")
        self.assertNotIn("raw", data["tasks"][0])


class EnvIsolation:
    """Save/clear/restore the todo.txt path env vars around each test."""

    KEYS = ("TODO_DIR", "TODO_FILE", "DONE_FILE")

    def _isolate_env(self):
        self.old_env = {k: os.environ.get(k) for k in self.KEYS}
        for k in self.KEYS:
            os.environ.pop(k, None)

    def _restore_env(self):
        for k, v in self.old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def capture_json(fn, arg):
    captured = BytesIOSafe()
    old = sys.stdout
    sys.stdout = captured
    try:
        fn(arg)
    finally:
        sys.stdout = old
    return json.loads(captured.buffer.getvalue().decode())


def run_scan(**overrides):
    class A:
        projects = ""
        state_file = ""
        notify_window_hours = 24
        done_limit = 0
    for k, v in overrides.items():
        setattr(A, k, v)
    return capture_json(todo_due.cmd_scan, A())


class FileResolutionTests(EnvIsolation, unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self._isolate_env()

    def tearDown(self):
        self._restore_env()
        self.tmp.cleanup()

    def test_scan_prefers_todo_file_over_dir(self):
        d1, d2 = self.root / "d1", self.root / "d2"
        d1.mkdir()
        d2.mkdir()
        today = __import__("datetime").date.today().isoformat()
        (d1 / "todo.txt").write_text(f"task from dir due:{today}\n", encoding="utf-8")
        todo = d2 / "todo.txt"
        todo.write_text(f"task from file due:{today}\n", encoding="utf-8")
        os.environ["TODO_DIR"] = str(d1)
        os.environ["TODO_FILE"] = str(todo)
        data = run_scan()
        self.assertEqual(data["file"], str(todo))
        self.assertEqual([t["text"] for t in data["tasks"]], ["task from file"])

    def test_scan_done_honors_done_file(self):
        d = self.root / "d"
        d.mkdir()
        today = __import__("datetime").date.today().isoformat()
        (d / "todo.txt").write_text(f"task due:{today}\n", encoding="utf-8")
        done = self.root / "archive" / "done.txt"
        done.parent.mkdir()
        done.write_text("x 2026-08-26 old task\n", encoding="utf-8")
        os.environ["TODO_DIR"] = str(d)
        os.environ["DONE_FILE"] = str(done)
        data = run_scan(done_limit=5)
        self.assertEqual([t["text"] for t in data["doneTasks"]], ["old task"])

    def test_complete_pins_all_resolved_paths(self):
        d = self.root / "d"
        d.mkdir()
        today = __import__("datetime").date.today().isoformat()
        line = f"buy milk due:{today}"
        todo = d / "todo.txt"
        todo.write_text(line + "\n", encoding="utf-8")
        done = self.root / "elsewhere" / "done.txt"
        os.environ["TODO_DIR"] = str(d)
        os.environ["TODO_FILE"] = str(todo)
        os.environ["DONE_FILE"] = str(done)

        calls = []
        orig = todo_due.run_capped

        def fake(argv, **kw):
            calls.append(dict(kw.get("env") or {}))
            return (0, b"", False)

        todo_due.run_capped = fake
        try:
            class A:
                hash = hashlib.sha256(line.encode("utf-8")).hexdigest()[:16]
            out = capture_json(todo_due.cmd_complete, A())
        finally:
            todo_due.run_capped = orig

        self.assertTrue(out["ok"])
        self.assertEqual(len(calls), 2)  # do + archive
        for env in calls:
            # tuxedo is pointed at a private snapshot seeded from the resolved
            # paths, so its numbering can't drift from the bytes we indexed.
            self.assertIn("tuxedo-complete-", env["TODO_FILE"])
            self.assertTrue(env["TODO_FILE"].endswith("/todo.txt"))
            self.assertTrue(env["DONE_FILE"].endswith("/done.txt"))
            self.assertEqual(env["TODO_DIR"], os.path.dirname(env["TODO_FILE"]))
            self.assertEqual(os.path.dirname(env["DONE_FILE"]), env["TODO_DIR"])
        # The fake made no change, so the live list is rewritten identically.
        self.assertEqual(todo.read_text(encoding="utf-8"), line + "\n")


class RestoreTests(EnvIsolation, unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self._isolate_env()
        os.environ["TODO_DIR"] = str(self.dir)

    def tearDown(self):
        self._restore_env()
        self.tmp.cleanup()

    def _restore(self, target_line):
        h = hashlib.sha256(target_line.encode("utf-8")).hexdigest()[:16]

        class A:
            hash = h

        return capture_json(todo_due.cmd_restore, A())

    def test_restore_keeps_rows_beyond_scan_cap(self):
        target = "x 2026-08-26 buy milk +home"
        rows = [target] + [
            f"x 2026-08-26 archived {i}" for i in range(todo_due.MAX_FILE_LINES + 50)
        ]
        (self.dir / "done.txt").write_text("\n".join(rows) + "\n", encoding="utf-8")
        (self.dir / "todo.txt").write_text("", encoding="utf-8")

        out = self._restore(target)
        self.assertTrue(out["ok"], out)

        remaining = (self.dir / "done.txt").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(remaining), len(rows) - 1)
        self.assertEqual(remaining[-1], f"x 2026-08-26 archived {todo_due.MAX_FILE_LINES + 49}")
        self.assertEqual(
            (self.dir / "todo.txt").read_text(encoding="utf-8").strip(), "buy milk +home"
        )

    def test_restore_finds_target_beyond_scan_cap(self):
        rows = [
            f"x 2026-08-26 archived {i}" for i in range(todo_due.MAX_FILE_LINES + 10)
        ]
        target = "x 2026-08-26 deep task"
        rows.append(target)
        (self.dir / "done.txt").write_text("\n".join(rows) + "\n", encoding="utf-8")
        (self.dir / "todo.txt").write_text("", encoding="utf-8")

        out = self._restore(target)
        self.assertTrue(out["ok"], out)
        self.assertEqual(
            (self.dir / "todo.txt").read_text(encoding="utf-8").strip(), "deep task"
        )


class TagCapTests(EnvIsolation, unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self._isolate_env()
        os.environ["TODO_DIR"] = str(self.dir)
        today = __import__("datetime").date.today().isoformat()
        projects = " ".join(f"+p{i}" for i in range(50))
        contexts = " ".join(f"@c{i}" for i in range(50))
        (self.dir / "todo.txt").write_text(
            f"big task {projects} {contexts} due:{today}\n", encoding="utf-8"
        )

    def tearDown(self):
        self._restore_env()
        self.tmp.cleanup()

    def test_scan_caps_tags_per_task(self):
        task = run_scan()["tasks"][0]
        self.assertEqual(len(task["projects"]), todo_due.MAX_TAGS_PER_TASK)
        self.assertEqual(len(task["contexts"]), todo_due.MAX_TAGS_PER_TASK)

    def test_filter_matches_tag_beyond_output_cap(self):
        # The filter is applied to the full tag list, then output is capped.
        data = run_scan(projects="p49")
        self.assertEqual(len(data["tasks"]), 1)
        self.assertNotIn("p49", data["tasks"][0]["projects"])


class TuxedoIndexTests(unittest.TestCase):
    """tuxedo `do N` indexes parsed tasks, so blank lines must be skipped."""

    def _hash(self, text):
        return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]

    def test_blank_lines_are_skipped(self):
        data = b"a\n\nb\n"
        self.assertEqual(
            todo_due.tuxedo_task_position(data, self._hash("b")), (2, 3)
        )

    def test_done_and_overlong_rows_still_count(self):
        over = b"x" * (todo_due.MAX_LINE_BYTES + 1)
        data = b"a\n" + over + b"\nx 2026-01-01 done\nb\n"
        # index: a=1, overlong=2, done=3, b=4 ; physical b is line 4
        self.assertEqual(
            todo_due.tuxedo_task_position(data, self._hash("b")), (4, 4)
        )

    def test_crlf_and_leading_spaces(self):
        data = b"  a  \r\n\r\nb\r\n"
        self.assertEqual(
            todo_due.tuxedo_task_position(data, self._hash("b")), (2, 3)
        )

    def test_done_rows_are_not_completable(self):
        data = b"x 2026-01-01 done\n"
        self.assertEqual(
            todo_due.tuxedo_task_position(data, self._hash("x 2026-01-01 done")),
            (None, None),
        )

    def test_unicode_whitespace_only_line_is_not_a_task(self):
        # tuxedo trims Unicode whitespace, so U+00A0 alone is not a task and
        # must not shift the index (would make `tuxedo do N` hit the wrong row).
        data = "a\n\u00a0\nb\n".encode("utf-8")
        self.assertEqual(
            todo_due.tuxedo_task_position(data, self._hash("b")), (2, 3)
        )

    def test_missing_hash(self):
        self.assertEqual(todo_due.tuxedo_task_position(b"a\nb\n", "0" * 16), (None, None))


class CompleteIndexTests(EnvIsolation, unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self._isolate_env()
        os.environ["TODO_DIR"] = str(self.dir)

    def tearDown(self):
        self._restore_env()
        self.tmp.cleanup()

    def test_complete_passes_parsed_index_not_physical_line(self):
        today = __import__("datetime").date.today().isoformat()
        target = f"target B due:{today}"
        (self.dir / "todo.txt").write_text(
            f"task A due:{today}\n\n{target}\n", encoding="utf-8"
        )
        calls = []
        orig = todo_due.run_capped

        def fake(argv, **kw):
            calls.append(list(argv))
            return (0, b"", False)

        todo_due.run_capped = fake
        try:
            class A:
                hash = hashlib.sha256(target.encode("utf-8")).hexdigest()[:16]
            out = capture_json(todo_due.cmd_complete, A())
        finally:
            todo_due.run_capped = orig

        self.assertTrue(out["ok"], out)
        self.assertEqual(out["line"], 3)   # physical line
        self.assertEqual(out["task"], 2)   # tuxedo parsed index
        self.assertEqual(calls[0], ["tuxedo", "--json", "do", "2"])
        self.assertEqual(calls[1], ["tuxedo", "archive"])


class AtomicWriteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_cas_accepts_unchanged_destination(self):
        p = self.dir / "f.txt"
        p.write_bytes(b"old")
        todo_due.write_regular_file_atomic(p, b"new", expected=b"old")
        self.assertEqual(p.read_bytes(), b"new")

    def test_cas_rejects_changed_destination(self):
        p = self.dir / "f.txt"
        p.write_bytes(b"changed elsewhere")
        with self.assertRaises(OSError) as ctx:
            todo_due.write_regular_file_atomic(p, b"new", expected=b"old")
        self.assertEqual(ctx.exception.errno, errno.EAGAIN)
        self.assertEqual(p.read_bytes(), b"changed elsewhere")

    def test_remove_suffix_only_removes_exact_tail(self):
        p = self.dir / "f.txt"
        # Our suffix is still the tail -> removed, rest kept.
        p.write_bytes(b"base\nours\n")
        self.assertTrue(todo_due.remove_appended_suffix(p, b"ours\n"))
        self.assertEqual(p.read_bytes(), b"base\n")

        # A concurrent append landed after us: do NOT guess by content.
        p.write_bytes(b"base\nours\nother\n")
        self.assertFalse(todo_due.remove_appended_suffix(p, b"ours\n"))
        self.assertEqual(p.read_bytes(), b"base\nours\nother\n")

        # Same bytes exist earlier: never delete the wrong occurrence.
        p.write_bytes(b"ours\nother\n")
        self.assertFalse(todo_due.remove_appended_suffix(p, b"ours\n"))
        self.assertEqual(p.read_bytes(), b"ours\nother\n")

        # Not present at all -> no-op.
        p.write_bytes(b"base\nother\n")
        self.assertFalse(todo_due.remove_appended_suffix(p, b"ours\n"))
        self.assertEqual(p.read_bytes(), b"base\nother\n")


class CompleteRollbackSafetyTests(EnvIsolation, unittest.TestCase):
    def test_complete_with_nonempty_archive_delta_appends_bytes(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        d = Path(tmp.name)
        todo = d / "todo.txt"
        done = d / "done.txt"
        today = __import__("datetime").date.today().isoformat()
        target = f"buy milk due:{today} +home"
        todo.write_text(target + "\n", encoding="utf-8")
        done.write_text("x 2026-12-01 old done\n", encoding="utf-8")
        old_env = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(old_env)))
        os.environ["TODO_DIR"] = str(d)
        os.environ["TODO_FILE"] = str(todo)
        os.environ["DONE_FILE"] = str(done)

        orig = todo_due.run_capped
        def fake(argv, **kw):
            if "do" in argv:
                Path(kw["env"]["TODO_FILE"]).write_text("", encoding="utf-8")
                completed = f"x {today} {today} {target}"
                return (0, json.dumps({"ok": True, "action": "done", "tasks": [{"n": 1, "raw": completed}]}).encode(), False)
            if "archive" in argv:
                Path(kw["env"]["DONE_FILE"]).write_text(
                    f"x 2026-12-01 old done\nx {today} {today} {target}\n", encoding="utf-8")
                Path(kw["env"]["TODO_FILE"]).write_text("", encoding="utf-8")
                return (0, b"", False)
            return (0, b"", False)
        todo_due.run_capped = fake
        self.addCleanup(lambda: setattr(todo_due, 'run_capped', orig))

        class A:
            hash = hashlib.sha256(target.encode("utf-8")).hexdigest()[:16]
        out = capture_json(todo_due.cmd_complete, A())
        self.assertTrue(out.get("ok"), out)
        self.assertTrue(out.get("archived"), out)
        self.assertEqual(todo.read_text(encoding="utf-8"), "")
        done_text = done.read_text(encoding="utf-8")
        self.assertIn("old done", done_text)
        self.assertIn(target, done_text)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.todo = self.dir / "todo.txt"
        self.done = self.dir / "done.txt"
        self._isolate_env()
        os.environ["TODO_DIR"] = str(self.dir)
        self.todo.write_text("task one +a\n", encoding="utf-8")
        self.done.write_text("", encoding="utf-8")

    def tearDown(self):
        self._restore_env()
        self.tmp.cleanup()

    def test_lock_unavailable_aborts_before_mutation(self):
        orig = todo_due.exclusive_locks

        @contextlib.contextmanager
        def locked(*a, **k):
            raise todo_due.LockUnavailableError(errno.EAGAIN, "locked")
            yield

        todo_due.exclusive_locks = locked
        try:
            out = capture_json(todo_due.cmd_complete, type("A", (), {"hash": hashlib.sha256(b"task one +a").hexdigest()[:16]})())
        finally:
            todo_due.exclusive_locks = orig
        self.assertFalse(out["ok"])
        self.assertIn("could not lock", out["error"])
        self.assertEqual(self.todo.read_text(encoding="utf-8"), "task one +a\n")
        self.assertEqual(self.done.read_text(encoding="utf-8"), "")


class RestoreAtomicityTests(EnvIsolation, unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.todo = self.dir / "todo.txt"
        self.done = self.dir / "done.txt"
        self._isolate_env()
        os.environ["TODO_DIR"] = str(self.dir)
        self.line = "x 2026-12-05 restore me +home"
        self.hash = hashlib.sha256(self.line.encode("utf-8")).hexdigest()[:16]
        self.done.write_text(self.line + "\n", encoding="utf-8")
        self.todo.write_text("", encoding="utf-8")

    def tearDown(self):
        self._restore_env()
        self.tmp.cleanup()

    def _restore(self):
        class A:
            hash = self.hash

        return capture_json(todo_due.cmd_restore, A())

    def test_failed_archive_write_rolls_back_todo(self):
        orig = todo_due.write_regular_file_atomic

        def boom(path, data, expected=None):
            # Fail only the archive rewrite; the todo rollback must still work.
            if Path(path) == self.done:
                raise OSError(errno.EIO, "injected failure")
            return orig(path, data, expected)

        todo_due.write_regular_file_atomic = boom
        try:
            out = self._restore()
        finally:
            todo_due.write_regular_file_atomic = orig

        self.assertFalse(out["ok"])
        self.assertTrue(out["rolledBack"])
        self.assertEqual(self.todo.read_text(encoding="utf-8"), "")
        self.assertEqual(
            self.done.read_text(encoding="utf-8"), self.line + "\n"
        )

    def test_append_landing_before_reread_is_preserved(self):
        # A concurrent append that lands before the pre-write re-read is
        # folded into the rewrite, so the restore still succeeds and keeps it.
        extra = "x 2026-12-05 concurrent +other\n"
        orig_append = todo_due.append_regular_file

        def append_then_edit(path, text):
            written = orig_append(path, text)
            with open(self.done, "a", encoding="utf-8") as fh:
                fh.write(extra)
            return written

        todo_due.append_regular_file = append_then_edit
        try:
            out = self._restore()
        finally:
            todo_due.append_regular_file = orig_append

        self.assertTrue(out["ok"], out)
        self.assertIn("restore me +home", self.todo.read_text(encoding="utf-8"))
        content = self.done.read_text(encoding="utf-8")
        self.assertNotIn(self.line + "\n", content)   # target removed
        self.assertIn("concurrent +other", content)   # concurrent edit kept

    def test_change_after_reread_aborts_and_rolls_back(self):
        # A write that slips in after the re-read makes the compare-and-swap
        # fail; rollback is attempted but only when our append is still the
        # exact tail (safe). Here no concurrent todo append happened, so the
        # restore append is rolled back and the archive edit is kept.
        extra = "x 2026-12-05 late +other\n"
        orig = todo_due.write_regular_file_atomic

        def write_then_edit(path, data, expected=None):
            if Path(path) == self.done and expected is not None:
                with open(self.done, "a", encoding="utf-8") as fh:
                    fh.write(extra)
            return orig(path, data, expected)

        todo_due.write_regular_file_atomic = write_then_edit
        try:
            out = self._restore()
        finally:
            todo_due.write_regular_file_atomic = orig

        self.assertFalse(out["ok"])
        self.assertTrue(out["rolledBack"])
        self.assertEqual(out["error"], "done.txt changed on disk; restore cancelled")
        self.assertEqual(self.todo.read_text(encoding="utf-8"), "")
        content = self.done.read_text(encoding="utf-8")
        self.assertIn(self.line, content)             # target not lost
        self.assertIn("late +other", content)         # concurrent edit kept

    def test_restore_conflict_after_todo_append_reports_no_rollback(self):
        # If the todo append is no longer the exact tail when restore aborts,
        # do not delete by content match; keep data and report the conflict.
        orig = todo_due.write_regular_file_atomic

        def fail_archive(path, data, expected=None):
            if Path(path) == self.done and expected is not None:
                # make the todo append non-tail, then force the archive CAS to fail
                with open(self.todo, "a", encoding="utf-8") as fh:
                    fh.write("concurrent +later\n")
                with open(self.done, "a", encoding="utf-8") as fh:
                    fh.write("x 2026-12-06 someone else\n")
            return orig(path, data, expected)

        todo_due.write_regular_file_atomic = fail_archive
        try:
            out = self._restore()
        finally:
            todo_due.write_regular_file_atomic = orig

        self.assertFalse(out["ok"])
        self.assertFalse(out["rolledBack"])
        self.assertIn("verify for duplicates/conflict", out["error"])
        todo = self.todo.read_text(encoding="utf-8")
        self.assertIn("restore me +home", todo)
        self.assertIn("concurrent +later", todo)

    def test_restore_last_line_without_trailing_newline(self):
        self.done.write_text(self.line, encoding="utf-8")
        out = self._restore()
        self.assertTrue(out["ok"], out)
        self.assertEqual(
            self.todo.read_text(encoding="utf-8").strip(), "restore me +home"
        )
        self.assertEqual(self.done.read_text(encoding="utf-8"), "")

    def test_restore_does_not_glue_onto_unterminated_todo(self):
        # todo.txt without a trailing newline must gain a separator, not merge.
        self.todo.write_text("existing task", encoding="utf-8")
        out = self._restore()
        self.assertTrue(out["ok"], out)
        self.assertEqual(
            self.todo.read_text(encoding="utf-8"),
            "existing task\nrestore me +home\n",
        )

    def test_cas_conflict_retries_and_preserves_concurrent_append(self):
        # A concurrent append that lands between the re-read and the CAS rename
        # makes the first replace fail with EAGAIN; restore must retry (not abort)
        # so the target is removed while the concurrent line is preserved.
        extra = "x 2026-12-05 late +other\n"
        orig = todo_due.write_regular_file_atomic
        calls = {"n": 0}

        def flaky(path, data, expected=None):
            if Path(path) == self.done and expected is not None:
                calls["n"] += 1
                if calls["n"] == 1:
                    with open(self.done, "a", encoding="utf-8") as fh:
                        fh.write(extra)
            return orig(path, data, expected)

        todo_due.write_regular_file_atomic = flaky
        try:
            out = self._restore()
        finally:
            todo_due.write_regular_file_atomic = orig

        self.assertTrue(out["ok"], out)
        self.assertGreaterEqual(calls["n"], 2)
        self.assertIn("restore me +home", self.todo.read_text(encoding="utf-8"))
        content = self.done.read_text(encoding="utf-8")
        self.assertNotIn(self.line + "\n", content)
        self.assertIn("late +other", content)

    def test_target_gone_on_reread_keeps_restored_todo(self):
        # If the target disappeared between the initial read and the pre-write
        # re-read, but our todo append already happened, keep the restored task
        # (losing it would be worse than a harmless duplicate).
        orig_append = todo_due.append_regular_file

        def append_then_remove(path, text):
            written = orig_append(path, text)
            if Path(path) == self.todo:
                self.done.write_text("x 2026-12-05 unrelated +x\n", encoding="utf-8")
            return written

        todo_due.append_regular_file = append_then_remove
        try:
            out = self._restore()
        finally:
            todo_due.append_regular_file = orig_append

        self.assertTrue(out["ok"], out)
        self.assertIn("restore me +home", self.todo.read_text(encoding="utf-8"))


class AppendLineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_adds_separator_only_when_needed(self):
        p = self.dir / "t.txt"
        p.write_bytes(b"a\n")
        self.assertEqual(todo_due.append_regular_file(p, "b\n"), b"b\n")
        self.assertEqual(p.read_bytes(), b"a\nb\n")

        self.assertEqual(todo_due.append_regular_file(p, "c\n"), b"c\n")
        self.assertEqual(p.read_bytes(), b"a\nb\nc\n")

    def test_empty_file_needs_no_separator(self):
        p = self.dir / "t.txt"
        self.assertEqual(todo_due.append_regular_file(p, "a\n"), b"a\n")
        self.assertEqual(p.read_bytes(), b"a\n")


class ArchiveDeltaTests(unittest.TestCase):
    def test_prefix_append(self):
        self.assertEqual(todo_due._archive_delta(b"a\n", b"a\nb\n"), b"b\n")

    def test_missing_trailing_newline(self):
        self.assertEqual(todo_due._archive_delta(b"a", b"a\nb\n"), b"b\n")

    def test_empty_archive(self):
        self.assertEqual(todo_due._archive_delta(b"", b"b\n"), b"b\n")

    def test_no_change(self):
        self.assertEqual(todo_due._archive_delta(b"a\n", b"a\n"), b"")

    def test_unexpected_layout_is_rejected(self):
        with self.assertRaises(ValueError):
            todo_due._archive_delta(b"a\n", b"z\n")


class CompletedRowParsingTests(unittest.TestCase):
    def test_parses_raw_rows(self):
        payload = json.dumps({
            "ok": True, "action": "done",
            "tasks": [{"n": 1, "raw": "x 2026-01-01 a"},
                      {"n": 2, "raw": "x 2026-01-01 b"}],
        }).encode()
        self.assertEqual(
            todo_due._completed_task_rows(payload),
            ["x 2026-01-01 a", "x 2026-01-01 b"],
        )

    def test_empty_output_is_unknown(self):
        self.assertIsNone(todo_due._completed_task_rows(b""))

    def test_non_json_is_unknown(self):
        self.assertIsNone(todo_due._completed_task_rows(b"not json"))

    def test_missing_tasks_is_unknown(self):
        self.assertIsNone(todo_due._completed_task_rows(b'{"ok":true}'))

    def test_bad_task_entry_is_unknown(self):
        self.assertIsNone(
            todo_due._completed_task_rows(b'{"tasks":[{"n":1}]}'))

    def test_line_present_is_exact(self):
        self.assertTrue(todo_due._line_present("a\nb\n", "b"))
        self.assertFalse(todo_due._line_present("a\nbb\n", "b"))
        self.assertFalse(todo_due._line_present("", "b"))


class CompleteTransactionTests(EnvIsolation, unittest.TestCase):
    """Completion runs on a snapshot and only applies if the list is unchanged."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self._isolate_env()
        os.environ["TODO_DIR"] = str(self.dir)
        self.today = __import__("datetime").date.today().isoformat()
        self.target = f"target B due:{self.today}"
        self.todo = self.dir / "todo.txt"
        self.todo.write_text(
            f"task A due:{self.today}\n\n{self.target}\n", encoding="utf-8"
        )
        os.environ["TODO_FILE"] = str(self.todo)
        os.environ["DONE_FILE"] = str(self.dir / "done.txt")

    def tearDown(self):
        self._restore_env()
        self.tmp.cleanup()

    def _complete(self, fake):
        orig = todo_due.run_capped
        todo_due.run_capped = fake
        try:
            class A:
                hash = hashlib.sha256(self.target.encode("utf-8")).hexdigest()[:16]
            return capture_json(todo_due.cmd_complete, A())
        finally:
            todo_due.run_capped = orig

    def test_aborts_without_touching_anything_if_list_changed(self):
        external = "edited externally\n"

        def fake(argv, **kw):
            if "do" in argv:
                # An external writer shifts the live list mid-operation.
                self.todo.write_text(external, encoding="utf-8")
            return (0, b"", False)

        out = self._complete(fake)
        self.assertFalse(out["ok"], out)
        self.assertEqual(out["error"], "todo.txt changed on disk; nothing completed")
        self.assertEqual(self.todo.read_text(encoding="utf-8"), external)
        self.assertFalse((self.dir / "done.txt").exists())

    def test_applies_identical_snapshot_when_unchanged(self):
        def fake(argv, **kw):
            return (0, b"", False)

        out = self._complete(fake)
        self.assertTrue(out["ok"], out)
        # Fake changed nothing, so the live list is the same bytes.
        self.assertEqual(
            self.todo.read_text(encoding="utf-8"),
            f"task A due:{self.today}\n\n{self.target}\n",
        )

    def test_aborts_when_completed_row_disappears(self):
        # tuxedo claims it completed a row, but neither done.txt nor the
        # resulting list contains it: that would be data loss, so abort.
        completed = f"x {self.today} {self.today} target B due:{self.today}"
        payload = json.dumps({
            "ok": True, "action": "done",
            "tasks": [{"n": 2, "raw": completed}],
        }).encode()

        def fake(argv, **kw):
            return (0, payload, False)

        original = self.todo.read_text(encoding="utf-8")
        out = self._complete(fake)
        self.assertFalse(out["ok"], out)
        self.assertEqual(out["error"], "completion did not persist; nothing changed")
        self.assertEqual(self.todo.read_text(encoding="utf-8"), original)
        self.assertFalse((self.dir / "done.txt").exists())

    def test_accepts_completed_row_written_into_snapshot(self):
        completed = f"x {self.today} {self.today} target B due:{self.today}"
        payload = json.dumps({
            "ok": True, "action": "done",
            "tasks": [{"n": 2, "raw": completed}],
        }).encode()

        def fake(argv, **kw):
            if "do" in argv:
                Path(kw["env"]["TODO_FILE"]).write_text(
                    f"task A due:{self.today}\n\n{completed}\n", encoding="utf-8")
            return (0, payload, False)

        out = self._complete(fake)
        self.assertTrue(out["ok"], out)
        self.assertIn(completed, self.todo.read_text(encoding="utf-8"))

    def test_archive_timeout_does_not_duplicate_row(self):
        # If archive wrote done.txt but was killed before truncating todo.txt,
        # trusting its delta would duplicate the row. Keeping it in todo.txt is
        # the safe state: the completion is still recorded exactly once.
        completed = f"x {self.today} {self.today} target B due:{self.today}"
        payload = json.dumps({
            "ok": True, "action": "done",
            "tasks": [{"n": 2, "raw": completed}],
        }).encode()

        def fake(argv, **kw):
            if "do" in argv:
                Path(kw["env"]["TODO_FILE"]).write_text(
                    f"task A due:{self.today}\n\n{completed}\n", encoding="utf-8")
                return (0, payload, False)
            raise subprocess.TimeoutExpired(argv, 1)

        out = self._complete(fake)
        self.assertTrue(out["ok"], out)
        self.assertFalse(out["archived"])
        text = self.todo.read_text(encoding="utf-8")
        self.assertEqual(text.count(completed), 1)
        self.assertFalse((self.dir / "done.txt").exists())


if __name__ == "__main__":
    unittest.main()
