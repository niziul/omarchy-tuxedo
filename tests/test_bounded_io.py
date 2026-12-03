#!/usr/bin/env python3
import errno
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
        self.old_todo_dir = os.environ.get("TODO_DIR")
        os.environ["TODO_DIR"] = str(self.dir)

    def tearDown(self):
        if self.old_todo_dir is None:
            os.environ.pop("TODO_DIR", None)
        else:
            os.environ["TODO_DIR"] = self.old_todo_dir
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


if __name__ == "__main__":
    unittest.main()
