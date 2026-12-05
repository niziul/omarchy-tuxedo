#!/usr/bin/env python3
import errno
import hashlib
import json
import os
import signal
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
            self.assertEqual(env["TODO_FILE"], str(todo))
            self.assertEqual(env["DONE_FILE"], str(done))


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
        self.assertEqual(calls[0], ["tuxedo", "do", "2"])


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

    def test_remove_suffix_only_when_tail(self):
        p = self.dir / "f.txt"
        p.write_bytes(b"base\nours\nother\n")
        self.assertFalse(todo_due.remove_appended_suffix(p, b"ours\n"))
        self.assertEqual(p.read_bytes(), b"base\nours\nother\n")

        p.write_bytes(b"base\nours\n")
        self.assertTrue(todo_due.remove_appended_suffix(p, b"ours\n"))
        self.assertEqual(p.read_bytes(), b"base\n")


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
        def boom(path, data, expected=None):
            raise OSError(errno.EIO, "injected failure")

        orig = todo_due.write_regular_file_atomic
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

    def test_concurrent_archive_edit_is_preserved(self):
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

        self.assertFalse(out["ok"])
        self.assertTrue(out["rolledBack"])
        self.assertEqual(self.todo.read_text(encoding="utf-8"), "")
        content = self.done.read_text(encoding="utf-8")
        self.assertIn(self.line, content)          # original row untouched
        self.assertIn("concurrent", content)       # concurrent edit kept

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


if __name__ == "__main__":
    unittest.main()
