#!/usr/bin/env python3
"""todo.txt due-task scanner for the niziul.tuxedo shell plugin.

Usage:
  todo_due.py scan [--projects p1,p2] [--state-file PATH] [--notify-window-hours N]
                   [--done-limit N]
  todo_due.py mark-digest --state-file PATH --date YYYY-MM-DD
  todo_due.py complete --hash HASH16
  todo_due.py restore --hash HASH16
  todo_due.py read-file --path PATH
  todo_due.py write-file --path PATH --json JSON

Reads the todo.txt that tuxedo resolves ($TODO_FILE, then $TODO_DIR/todo.txt,
then ~/Documents/todo/todo.txt), finds open tasks whose due: tag is today or
overdue. Also lists recent completed tasks from the sibling done.txt (or
$DONE_FILE; --done-limit caps how many, 0 disables). With --state-file
it also tracks which tasks already triggered a notification so shell restarts
don't re-spam, and returns only genuinely fresh dues in "notify". Prints JSON
to stdout.

`complete` closes the scan-to-click race: it re-reads todo.txt, resolves the
content hash emitted by `scan` to the task's CURRENT parser index (tuxedo
numbers parsed tasks, so blank lines are skipped), then runs
`tuxedo do N && tuxedo archive` against a private snapshot of those exact
bytes and applies the result back only if the real list is still byte-identical
(optimistic concurrency). `restore` is its mirror: under an exclusive directory
lock it re-reads done.txt, resolves a done-task hash to the line's CURRENT
position, and moves the line back to todo.txt (dropping the
"x <completed-date>" prefix), comparing-and-swapping the archive so a
concurrent append is never lost.
"""

import argparse
import contextlib
import errno
import hashlib
import json
import os
import re
import select
import stat as statmod
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX
    fcntl = None

DUE_RE = re.compile(r"\bdue:(\d{4}-\d{2}-\d{2})(?:[T ](\d{1,2}:\d{2}))?")
PRI_RE = re.compile(r"^\(([A-Z])\)\s+")
DATE_PREFIX_RE = re.compile(r"^\d{4}-\d{2}-\d{2}\s+")
CREATED_RE = re.compile(r"^(?:\([A-Za-z]\)\s+)?(\d{4}-\d{2}-\d{2})(?:\s|$)")
PROJECT_RE = re.compile(r"(?<!\S)\+([\w-]+)")
CONTEXT_RE = re.compile(r"(?<!\S)@([\w-]+)")
DONE_RE = re.compile(r"^x\s+(?:(\d{4}-\d{2}-\d{2})\s+(.*))?$")
STATE_LIMIT = 600
MAX_FILE_LINES = 5000
MAX_LINE_BYTES = 8192
MAX_TASKS = 500
# Per-task tag cap. A single valid line can hold thousands of +projects and
# @contexts; without a cap the QML side would build an item per tag per task.
MAX_TAGS_PER_TASK = 8
MAX_TODO_BYTES = 8 * 1024 * 1024
MAX_STATE_BYTES = 1_048_576
MAX_SETTINGS_BYTES = 65536
MAX_STDOUT_BYTES = 524288
SUBPROCESS_TIMEOUT = 30
SUBPROCESS_OUTPUT_LIMIT = 65536


def _open_flags(base: int) -> int:
    flags = base | os.O_CLOEXEC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK
    return flags


class LockUnavailableError(OSError):
    """A required directory lock could not be acquired."""


@contextlib.contextmanager
def exclusive_locks(directories, required: bool = False):
    """Hold an exclusive ``flock`` on each directory for the whole block.

    Locking the containing directory (not the data file) is deliberate: the
    files are replaced with ``rename``, which swaps the inode, so a lock on the
    file itself would be lost at the first write. A directory's inode is stable.
    This serialises every plugin mutation (complete/restore) against the others,
    so a read-validate-write sequence cannot interleave with another one.

    When ``required`` is True, failing to lock a real, existing directory aborts
    instead of silently proceeding without coordination. Missing directories are
    ignored (the subsequent file operation will fail on its own).
    """
    if fcntl is None:  # pragma: no cover - non-POSIX
        if required:
            raise LockUnavailableError(errno.ENOTSUP, "file locking unavailable")
        yield
        return
    fds = []
    try:
        for directory in sorted({os.fspath(p) for p in directories}):
            try:
                fd = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            except OSError as exc:
                if required and exc.errno not in (errno.ENOENT, errno.ENOTDIR):
                    raise LockUnavailableError(exc.errno, "directory lock unavailable", directory)
                continue
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                os.close(fd)
                if required:
                    raise LockUnavailableError(exc.errno, "directory lock unavailable", directory)
                continue
            fds.append(fd)
        if required and not fds:
            # No existing directory could be locked at all.
            raise LockUnavailableError(errno.ENOENT, "no task directory could be locked")
        yield
    finally:
        for fd in fds:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass


def read_bounded_regular_file(path, max_bytes: int) -> bytes:
    fd = os.open(os.fspath(path), _open_flags(os.O_RDONLY))
    try:
        st = os.fstat(fd)
        if not statmod.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, "not a regular file", os.fspath(path))
        if st.st_size > max_bytes:
            raise OSError(errno.EFBIG, "file too large", os.fspath(path))
        chunks = []
        n = 0
        while True:
            chunk = os.read(fd, min(65536, max_bytes - n + 1))
            if not chunk:
                break
            n += len(chunk)
            if n > max_bytes:
                raise OSError(errno.EFBIG, "file too large", os.fspath(path))
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def split_lines(data: bytes, max_lines: int = MAX_FILE_LINES) -> list:
    lines = []
    start = 0
    length = len(data)
    while start < length and len(lines) < max_lines:
        nl = data.find(b"\n", start)
        if nl == -1:
            lines.append(data[start:])
            break
        lines.append(data[start:nl + 1])
        start = nl + 1
    return lines


def iter_bounded_lines(data: bytes, max_line_bytes: int = MAX_LINE_BYTES,
                       max_lines: int = MAX_FILE_LINES):
    for n, raw in enumerate(split_lines(data, max_lines), 1):
        if len(raw) > max_line_bytes:
            continue
        yield n, raw.decode("utf-8", errors="replace")


def iter_line_spans(data: bytes):
    """Yield (line_no, start, end, raw) for every line, with no line cap.

    Used by destructive rewrites (restore) so that lines past MAX_FILE_LINES
    are never silently dropped. Callers must already have bounded ``data``.
    """
    start = 0
    length = len(data)
    n = 0
    while start < length:
        nl = data.find(b"\n", start)
        end = length if nl == -1 else nl + 1
        n += 1
        yield n, start, end, data[start:end]
        start = end


def tuxedo_task_position(data: bytes, target_hash: str):
    """Map a line content hash to `(parsed_index, physical_line)`.

    `tuxedo do N` addresses the Nth entry of `todo::parse_file`, which drops
    whitespace-only lines (but keeps done rows and any other non-empty line).
    So the physical line number is NOT a valid task number when blank lines
    exist. Count every non-empty line to reproduce tuxedo's 1-based index.
    """
    index = 0
    for physical, _start, _end, raw_b in iter_line_spans(data):
        # Decide emptiness on decoded text: tuxedo trims Unicode whitespace
        # (str::trim), so a line holding only e.g. U+00A0 is NOT a task. Using
        # bytes.strip() here would count it and shift every later index.
        stripped = raw_b.decode("utf-8", errors="replace").strip()
        if not stripped:
            continue
        index += 1
        if len(raw_b) > MAX_LINE_BYTES:
            continue
        if stripped.startswith("x "):
            continue
        if hashlib.sha256(stripped.encode("utf-8")).hexdigest()[:16] == target_hash:
            return index, physical
    return None, None


def write_regular_file_atomic(path, data: bytes, expected: bytes | None = None) -> None:
    """Atomically replace `path` with `data`.

    When `expected` is given, re-read the destination just before the rename and
    abort with EAGAIN if it no longer matches, so a concurrent edit is never
    silently overwritten (compare-and-swap).
    """
    dest = Path(path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".tmp")
    try:
        os.unlink(tmp)
    except FileNotFoundError:
        pass
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(os.fspath(tmp), flags, 0o600)
    try:
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            view = view[written:]
        os.fsync(fd)
        try:
            st = os.lstat(dest)
            if statmod.S_ISLNK(st.st_mode) or not statmod.S_ISREG(st.st_mode):
                raise OSError(errno.ELOOP, "refusing non-regular destination", os.fspath(dest))
        except FileNotFoundError:
            pass
        if expected is not None:
            try:
                current = read_bounded_regular_file(dest, len(expected) + 1)
            except FileNotFoundError:
                current = None
            except OSError as exc:
                # A larger file also means "changed" rather than a hard error.
                if exc.errno == errno.EFBIG:
                    current = None
                else:
                    raise
            if current != expected:
                raise OSError(errno.EAGAIN, "destination changed on disk", os.fspath(dest))
        os.replace(tmp, dest)
    finally:
        os.close(fd)
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass


def append_regular_file_data(path, data: bytes) -> bytes:
    """Append ``data`` to ``path``, always keeping a line boundary.

    If the file is non-empty and does not end in a newline, a ``\\n`` separator
    is inserted first, so an append never merges into the previous line. Returns
    the exact bytes written, which the caller uses to roll back on failure.
    """
    fd = os.open(os.fspath(path),
                 _open_flags(os.O_RDWR | os.O_APPEND | os.O_CREAT), 0o600)
    try:
        st = os.fstat(fd)
        if not statmod.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, "not a regular file", os.fspath(path))
        separator = b""
        if st.st_size:
            os.lseek(fd, st.st_size - 1, os.SEEK_SET)
            if os.read(fd, 1) != b"\n":
                separator = b"\n"
        payload = separator + data
        view = memoryview(payload)
        while view:
            written = os.write(fd, view)
            view = view[written:]
        return payload
    finally:
        os.close(fd)


def append_regular_file(path, text: str) -> bytes:
    return append_regular_file_data(path, text.encode("utf-8"))


def remove_appended_suffix(path, suffix: bytes) -> bool:
    """Remove exactly ``suffix`` from the tail of ``path``.

    Fail-closed by design: only removes the bytes when they are still the exact
    tail and the compare-and-swap rewrite succeeds. If the suffix is not the
    tail (concurrent append, duplicate content, or reshaped file), the data is
    left intact and False is returned so the caller can report a conflict
    instead of deleting the wrong bytes.
    """
    if not suffix:
        return False
    for _ in range(3):
        try:
            current = read_bounded_regular_file(path, MAX_TODO_BYTES)
        except OSError:
            return False
        if not current.endswith(suffix):
            return False
        updated = current[:-len(suffix)]
        try:
            write_regular_file_atomic(path, updated, expected=current)
            return True
        except OSError as exc:
            if exc.errno != errno.EAGAIN:
                return False
            # Changed between read and replace: re-read and retry.
    return False


def emit_json(payload) -> None:
    blob = json.dumps(payload, ensure_ascii=False)
    data = blob.encode("utf-8")
    if len(data) > MAX_STDOUT_BYTES and isinstance(payload, dict):
        for key in ("notify", "doneTasks", "tasks"):
            if not isinstance(payload.get(key), list):
                continue
            while payload[key] and len(json.dumps(payload, ensure_ascii=False).encode("utf-8")) > MAX_STDOUT_BYTES:
                payload[key].pop()
        if isinstance(payload.get("tasks"), list):
            payload["overdueCount"] = sum(1 for t in payload["tasks"] if t.get("overdue"))
            payload["todayCount"] = sum(1 for t in payload["tasks"] if t.get("today"))
        blob = json.dumps(payload, ensure_ascii=False)
        data = blob.encode("utf-8")
    if len(data) > MAX_STDOUT_BYTES:
        data = json.dumps({"ok": False, "error": "output too large"}).encode("utf-8")
    sys.stdout.buffer.write(data + b"\n")


def run_capped(argv, *, env=None, timeout=SUBPROCESS_TIMEOUT,
               max_out=SUBPROCESS_OUTPUT_LIMIT):
    proc = subprocess.Popen(
        argv,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        close_fds=True,
    )
    buf = bytearray()
    deadline = time.monotonic() + timeout
    exceeded = False
    try:
        fd = proc.stdout.fileno()
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                proc.kill()
                proc.wait()
                raise subprocess.TimeoutExpired(argv, timeout)
            ready, _, _ = select.select([proc.stdout], [], [], min(0.2, remaining))
            if ready:
                chunk = os.read(fd, 4096)
                if not chunk:
                    break
                room = max_out - len(buf)
                if room <= 0 or len(chunk) > room:
                    buf.extend(chunk[:max(0, room)])
                    exceeded = True
                    proc.kill()
                    break
                buf.extend(chunk)
            elif proc.poll() is not None:
                while True:
                    chunk = os.read(fd, 4096)
                    if not chunk:
                        break
                    room = max_out - len(buf)
                    if len(chunk) > room:
                        buf.extend(chunk[:max(0, room)])
                        exceeded = True
                        break
                    buf.extend(chunk)
                break
        if proc.poll() is None:
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
    except BaseException:
        try:
            if proc.stdout:
                proc.stdout.close()
            proc.kill()
            proc.wait()
        except Exception:
            pass
        raise
    if proc.stdout:
        proc.stdout.close()
    rc = proc.returncode if proc.returncode is not None else -1
    return rc, bytes(buf), exceeded


def _is_regular_nonsymlink(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return statmod.S_ISREG(st.st_mode)


def todo_file() -> Path:
    """Resolve todo.txt the same way `tuxedo` does (todo.sh-compatible).

    `$TODO_FILE` wins verbatim, then `$TODO_DIR/todo.txt`, then the plugin's
    default `~/Documents/todo/todo.txt`. Honoring TODO_FILE here is essential:
    otherwise scan reads one list while `tuxedo do` edits another.
    """
    env_file = os.environ.get("TODO_FILE")
    if env_file:
        return Path(env_file)
    env_dir = os.environ.get("TODO_DIR")
    if env_dir:
        return Path(env_dir) / "todo.txt"
    fallback = Path.home() / "Documents" / "todo" / "todo.txt"
    if _is_regular_nonsymlink(fallback):
        return fallback
    raise SystemExit("no todo.txt found (set TODO_DIR or TODO_FILE)")


def done_file(todo_path: Path) -> Path:
    """Resolve done.txt the way `tuxedo` does: `$DONE_FILE`, else sibling."""
    env_file = os.environ.get("DONE_FILE")
    if env_file:
        return Path(env_file)
    return todo_path.parent / "done.txt"


def parse_due(date_s: str, time_s: str | None) -> datetime | None:
    try:
        y, m, d = (int(p) for p in date_s.split("-"))
        if time_s:
            hh, mm = (int(p) for p in time_s.split(":"))
            return datetime(y, m, d, hh, mm)
        return datetime(y, m, d, 23, 59)
    except ValueError:
        return None


def clean_text(line: str) -> str:
    text = PRI_RE.sub("", line)
    text = DATE_PREFIX_RE.sub("", text, count=1)
    text = DUE_RE.sub("", text)
    return re.sub(r"\s{2,}", " ", text).strip()


def load_state(path: str) -> dict:
    if not path:
        return {}
    try:
        data = read_bounded_regular_file(path, MAX_STATE_BYTES)
        parsed = json.loads(data.decode("utf-8"))
        if isinstance(parsed, dict):
            return parsed
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        pass
    return {}


def save_state(path: str, state: dict) -> None:
    notified = state.get("notified", [])
    digest = state.get("digest", {})
    if len(notified) > STATE_LIMIT:
        notified = notified[-STATE_LIMIT:]
    if len(digest) > 400:
        digest = dict(sorted(digest.items())[-400:])
    payload = json.dumps({"notified": notified, "digest": digest}).encode("utf-8")
    write_regular_file_atomic(path, payload)


def scan_done(done_path: Path, filters: set, limit: int) -> list:
    tasks = []
    if limit <= 0:
        return tasks
    try:
        data = read_bounded_regular_file(done_path, MAX_TODO_BYTES)
    except OSError:
        return tasks
    for _n, raw in iter_bounded_lines(data):
        stripped = raw.strip()
        m = DONE_RE.match(stripped)
        if not m:
            continue
        completed = m.group(1) or ""
        rest = m.group(2) or ""
        projects = PROJECT_RE.findall(rest)
        if filters and not any(p.lower() in filters for p in projects):
            continue
        pri_m = PRI_RE.match(rest)
        tasks.append({
            "key": hashlib.sha256(stripped.encode("utf-8")).hexdigest()[:16],
            "completed": completed,
            "text": clean_text(rest),
            "projects": projects[:MAX_TAGS_PER_TASK],
            "contexts": CONTEXT_RE.findall(rest)[:MAX_TAGS_PER_TASK],
            "priority": pri_m.group(1) if pri_m else "",
        })
        if len(tasks) >= MAX_TASKS:
            break
    tasks.sort(key=lambda t: t["completed"], reverse=True)
    return tasks[:limit]


def cmd_scan(args) -> None:
    now = datetime.now()
    window_start = now - timedelta(hours=args.notify_window_hours)

    filters = set()
    if args.projects:
        filters = {p.strip().lstrip("+").lower() for p in args.projects.split(",") if p.strip()}

    state = load_state(args.state_file)
    notified_set = set(state.get("notified", []))

    tf = todo_file()
    tasks = []
    notify = []
    fresh_keys = []

    try:
        data = read_bounded_regular_file(tf, MAX_TODO_BYTES)
    except OSError:
        emit_json({
            "file": str(tf),
            "tasks": [],
            "overdueCount": 0,
            "todayCount": 0,
            "notify": [],
            "doneTasks": [],
            "digestFired": state.get("digest", {}).get(now.strftime("%Y-%m-%d")) is True,
        })
        return

    for n, raw in iter_bounded_lines(data):
        stripped = raw.strip()
        if not stripped or stripped.startswith("x "):
            continue
        m = DUE_RE.search(stripped)
        if not m:
            continue
        projects = PROJECT_RE.findall(stripped)
        if filters and not any(p.lower() in filters for p in projects):
            continue
        due = parse_due(m.group(1), m.group(2))
        if due is None:
            continue

        pri_m = PRI_RE.match(stripped)
        cre_m = CREATED_RE.match(stripped)
        content_hash = hashlib.sha256(stripped.encode("utf-8")).hexdigest()[:16]
        task = {
            "n": n,
            "key": content_hash,
            "text": clean_text(stripped),
            "due": due.strftime("%Y-%m-%dT%H:%M"),
            "allDay": m.group(2) is None,
            "overdue": due < now,
            "today": due.date() == now.date(),
            "projects": projects[:MAX_TAGS_PER_TASK],
            "contexts": CONTEXT_RE.findall(stripped)[:MAX_TAGS_PER_TASK],
            "priority": pri_m.group(1) if pri_m else "",
            "created": cre_m.group(1) if cre_m else "",
        }
        tasks.append(task)
        if len(tasks) >= MAX_TASKS:
            break

        key = content_hash + "|" + m.group(0)
        if due <= now and window_start <= due and key not in notified_set:
            notify.append(task)
            fresh_keys.append(key)

    if fresh_keys and args.state_file:
        state.setdefault("notified", []).extend(fresh_keys)
        save_state(args.state_file, state)

    emit_json({
        "file": str(tf),
        "tasks": tasks,
        "overdueCount": sum(1 for t in tasks if t["overdue"]),
        "todayCount": sum(1 for t in tasks if t["today"]),
        "notify": notify,
        "doneTasks": scan_done(done_file(tf), filters, args.done_limit),
        "digestFired": state.get("digest", {}).get(now.strftime("%Y-%m-%d")) is True,
    })


def _archive_delta(old_done: bytes, new_done: bytes) -> bytes:
    """Return the task lines `tuxedo archive` appended to done.txt.

    `archive_completed` writes ``previous_body`` (read fresh) and then appends
    the serialized completed tasks, inserting a ``\\n`` first when the previous
    body had no trailing newline. The returned value is just the new task lines,
    with any such joining newline removed.
    """
    if new_done == old_done:
        return b""
    if old_done and not old_done.endswith(b"\n") and new_done.startswith(old_done + b"\n"):
        delta = new_done[len(old_done) + 1:]
    elif new_done.startswith(old_done):
        delta = new_done[len(old_done):]
    else:
        raise ValueError("unexpected done.txt layout")
    return delta


def _completed_task_rows(do_out: bytes):
    """Return the completed task ``raw`` lines from `tuxedo --json do` output.

    ``None`` means the output was not the expected JSON, in which case the
    caller skips the post-condition check (the snapshot still guarantees the
    index is correct). An empty list is a real answer: nothing was completed.
    """
    if not do_out:
        return None
    try:
        payload = json.loads(do_out.decode("utf-8", errors="replace"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    tasks = payload.get("tasks")
    if not isinstance(tasks, list):
        return None
    rows = []
    for task in tasks:
        raw = task.get("raw") if isinstance(task, dict) else None
        if not isinstance(raw, str):
            return None
        rows.append(raw)
    return rows


def _line_present(text: str, raw: str) -> bool:
    return any(line == raw for line in text.splitlines())


def _find_done_span(data: bytes, target_hash: str):
    """Locate a done-task line by content hash.

    Returns ``(line_no, start, end, restored_text)`` or ``None``. Iterates every
    line (bounded by bytes) so a rewrite never drops rows past MAX_FILE_LINES.
    """
    for n, start, end, raw_b in iter_line_spans(data):
        if len(raw_b) > MAX_LINE_BYTES:
            continue
        stripped = raw_b.decode("utf-8", errors="replace").strip()
        m = DONE_RE.match(stripped)
        if not m:
            continue
        if hashlib.sha256(stripped.encode("utf-8")).hexdigest()[:16] == target_hash:
            return n, start, end, (m.group(2) or "").strip()
    return None


def cmd_complete(args: argparse.Namespace) -> None:
    tf = todo_file()
    df = done_file(tf)
    # Serialise against other plugin mutations (rapid clicks, complete+restore).
    try:
        with exclusive_locks([tf.parent, df.parent], required=True):
            try:
                todo_bytes = read_bounded_regular_file(tf, MAX_TODO_BYTES)
            except OSError:
                emit_json({"ok": False, "error": "todo.txt unreadable"})
                return

            # tuxedo indexes parsed tasks, not physical lines (blank lines are
            # skipped), so resolve the hash to tuxedo's 1-based task number.
            task_index, physical = tuxedo_task_position(todo_bytes, args.hash)
            if task_index is None:
                emit_json({"ok": False, "error": "task not found (file changed since scan?)"})
                return

            try:
                done_bytes = read_bounded_regular_file(df, MAX_TODO_BYTES)
            except FileNotFoundError:
                done_bytes = b""
            except OSError:
                emit_json({"ok": False, "error": "done.txt unreadable"})
                return

            # Run tuxedo against a private byte-identical snapshot. Because tuxedo
            # reads exactly the bytes we indexed, a concurrent edit of the real file
            # cannot shift its task numbering -- it can only make the final
            # compare-and-swap fail, which aborts without completing anything.
            try:
                with tempfile.TemporaryDirectory(prefix="tuxedo-complete-") as tmp:
                    tmpdir = Path(tmp)
                    snap_todo = tmpdir / "todo.txt"
                    snap_done = tmpdir / "done.txt"
                    write_regular_file_atomic(snap_todo, todo_bytes)
                    write_regular_file_atomic(snap_done, done_bytes)
                    env = dict(os.environ)
                    env["TODO_FILE"] = os.fspath(snap_todo)
                    env["TODO_DIR"] = os.fspath(tmpdir)
                    env["DONE_FILE"] = os.fspath(snap_done)
                    try:
                        rc, do_out, exceeded = run_capped(
                            ["tuxedo", "--json", "do", str(task_index)], env=env)
                    except subprocess.TimeoutExpired:
                        emit_json({"ok": False, "error": "tuxedo do timed out"})
                        return
                    if rc != 0 or exceeded:
                        emit_json({"ok": False, "error": "tuxedo do failed"})
                        return

                    archived = False
                    try:
                        arc_rc, _out, arc_ex = run_capped(["tuxedo", "archive"], env=env)
                        archived = arc_rc == 0 and not arc_ex
                    except subprocess.TimeoutExpired:
                        # Keep the completion; the done row simply stays in todo.txt.
                        pass

                    try:
                        new_todo = read_bounded_regular_file(snap_todo, MAX_TODO_BYTES)
                    except OSError:
                        emit_json({"ok": False, "error": "tuxedo output unreadable"})
                        return
                    try:
                        new_done = read_bounded_regular_file(snap_done, MAX_TODO_BYTES)
                    except FileNotFoundError:
                        new_done = done_bytes
                    except OSError:
                        emit_json({"ok": False, "error": "tuxedo output unreadable"})
                        return
                    # Only trust the archive delta when `archive` exited cleanly.
                    # If it timed out after writing done.txt but before truncating
                    # todo.txt, the snapshot would contain the same line in both
                    # files and the blind append below would duplicate it in the
                    # real archive. `archive` is idempotent, so re-running it on
                    # the snapshot repairs that case.
                    if not archived and new_done != done_bytes and new_todo != todo_bytes:
                        try:
                            arc_rc, _out, arc_ex = run_capped(["tuxedo", "archive"], env=env)
                            if arc_rc == 0 and not arc_ex:
                                new_todo = read_bounded_regular_file(snap_todo, MAX_TODO_BYTES)
                                new_done = read_bounded_regular_file(snap_done, MAX_TODO_BYTES)
                                archived = True
                        except (OSError, subprocess.TimeoutExpired):
                            # Leave `archived` false so the fallback keeps both
                            # the completion and the done-file delta.
                            pass
            except OSError:
                emit_json({"ok": False, "error": "temp snapshot unavailable"})
                return

            # Apply only the done.txt delta, then compare-and-swap the todo list.
            # This keeps any concurrent line a user added to todo.txt, while the
            # expected=todo_bytes CAS makes a conflicting in-place edit fail
            # closed instead of completing the wrong task.
            moved = b""
            if new_done != done_bytes:
                try:
                    moved = _archive_delta(done_bytes, new_done)
                except ValueError:
                    emit_json({"ok": False, "error": "tuxedo produced unexpected done.txt layout"})
                    return

            # Post-condition: every task tuxedo says it completed must end up
            # somewhere -- archived into done.txt, or still present as a done row
            # in todo.txt when archive was skipped/failed. This makes a bug in the
            # delta math abort instead of losing a task.
            completed_rows = _completed_task_rows(do_out)
            if completed_rows is not None:
                moved_text = moved.decode("utf-8", errors="replace")
                todo_text = new_todo.decode("utf-8", errors="replace")
                for raw in completed_rows:
                    if _line_present(moved_text, raw):
                        continue
                    if _line_present(todo_text, raw):
                        continue
                    emit_json({"ok": False,
                               "error": "completion did not persist; nothing changed"})
                    return

            appended = b""
            if moved:
                try:
                    appended = append_regular_file_data(df, moved)
                except OSError:
                    emit_json({"ok": False, "error": "done.txt not writable"})
                    return

            try:
                write_regular_file_atomic(tf, new_todo, expected=todo_bytes)
            except OSError as exc:
                rolled_back = remove_appended_suffix(df, appended) if appended else True
                if exc.errno == errno.EAGAIN:
                    msg = "todo.txt changed on disk; nothing completed"
                else:
                    msg = "todo.txt not writable"
                if appended and not rolled_back:
                    msg += " (done.txt append could not be rolled back safely; verify for duplicates/conflict)"
                emit_json({"ok": False, "error": msg, "rolledBack": rolled_back})
                return
            emit_json({"ok": True, "line": physical, "task": task_index, "archived": archived})
    except (OSError, LockUnavailableError):
        emit_json({"ok": False, "error": "could not lock task files; no changes made"})
        return


def cmd_restore(args: argparse.Namespace) -> None:
    tf = todo_file()
    df = done_file(tf)
    try:
        with exclusive_locks([tf.parent, df.parent], required=True):
            if not _is_regular_nonsymlink(df):
                emit_json({"ok": False, "error": "no done.txt found"})
                return

            try:
                data = read_bounded_regular_file(df, MAX_TODO_BYTES)
            except OSError:
                emit_json({"ok": False, "error": "done.txt unreadable"})
                return

            found = _find_done_span(data, args.hash)
            if found is None:
                emit_json({"ok": False, "error": "task not found (done.txt changed since scan?)"})
                return
            target_idx, _start, _end, restored_line = found
            if not restored_line:
                emit_json({"ok": False, "error": "archived line has no text to restore"})
                return

            try:
                appended = append_regular_file(tf, restored_line + "\n")
            except OSError:
                emit_json({"ok": False, "error": "todo.txt not writable"})
                return

            # Re-read the archive under the lock right before rewriting it and
            # splice the line out of the freshest bytes, so an append that landed
            # since the first read is preserved. Retry the compare-and-swap when the
            # archive changes between the read and the rename, so a concurrent
            # external edit does not lose the restored task or a later archive row.
            for _ in range(3):
                try:
                    fresh = read_bounded_regular_file(df, MAX_TODO_BYTES)
                except OSError:
                    rolled_back = remove_appended_suffix(tf, appended)
                    msg = "done.txt unreadable"
                    if not rolled_back:
                        msg += " (todo.txt append could not be rolled back safely; verify for duplicates/conflict)"
                    emit_json({"ok": False, "error": msg, "rolledBack": rolled_back})
                    return
                loc = _find_done_span(fresh, args.hash)
                if loc is None:
                    # Our target is already gone (e.g. a concurrent restore/repair
                    # removed it) but our todo append already happened; keep the
                    # restored task rather than rolling it back and losing it.
                    emit_json({"ok": True, "line": target_idx, "deduped": True})
                    return
                _n, start, end, _line = loc
                remaining = fresh[:start] + fresh[end:]
                try:
                    write_regular_file_atomic(df, remaining, expected=fresh)
                    break
                except OSError as exc:
                    if exc.errno == errno.EAGAIN:
                        continue
                    rolled_back = remove_appended_suffix(tf, appended)
                    msg = "done.txt not writable"
                    if not rolled_back:
                        msg += " (todo.txt append could not be rolled back safely; verify for duplicates/conflict)"
                    emit_json({"ok": False, "error": msg, "rolledBack": rolled_back})
                    return
            else:
                rolled_back = remove_appended_suffix(tf, appended)
                msg = "done.txt changed on disk; restore cancelled"
                if not rolled_back:
                    msg += " (todo.txt append could not be rolled back safely; verify for duplicates/conflict)"
                emit_json({"ok": False, "error": msg, "rolledBack": rolled_back})
                return

            emit_json({"ok": True, "line": target_idx})
    except (OSError, LockUnavailableError):
        emit_json({"ok": False, "error": "could not lock task files; no changes made"})
        return


def cmd_read_file(args: argparse.Namespace) -> None:
    try:
        data = read_bounded_regular_file(args.path, MAX_SETTINGS_BYTES)
    except OSError:
        sys.stdout.buffer.write(b"{}\n")
        return
    if len(data) > MAX_STDOUT_BYTES:
        data = data[:MAX_STDOUT_BYTES]
    sys.stdout.buffer.write(data if data.endswith(b"\n") else data + b"\n")


def cmd_write_file(args: argparse.Namespace) -> None:
    path = args.path
    content = args.content if hasattr(args, "content") else args.json
    if not isinstance(path, str) or not path:
        emit_json({"ok": False, "error": "path required"})
        return
    if not isinstance(content, str):
        emit_json({"ok": False, "error": "content required"})
        return
    encoded = content.encode("utf-8")
    if len(encoded) > MAX_SETTINGS_BYTES:
        emit_json({"ok": False, "error": "content too large"})
        return
    # Refuse to create or follow a symlink; write only a regular target file.
    if os.path.lexists(path) and not _is_regular_nonsymlink(path):
        emit_json({"ok": False, "error": "refusing to write non-regular file"})
        return
    try:
        write_regular_file_atomic(path, encoded)
    except OSError as exc:
        emit_json({"ok": False, "error": str(exc)})
        return
    emit_json({"ok": True})

def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("scan")
    s.add_argument("--projects", default="", help="comma-separated project filter (+tags)")
    s.add_argument("--state-file", default="", help="JSON file tracking sent notifications")
    s.add_argument("--notify-window-hours", type=int, default=24,
                   help="only auto-notify dues newer than this many hours")
    s.add_argument("--done-limit", type=int, default=10,
                   help="recent completed tasks to include (0 disables)")

    d = sub.add_parser("mark-digest")
    d.add_argument("--state-file", required=True)
    d.add_argument("--date", required=True, help="YYYY-MM-DD")

    c = sub.add_parser("complete")
    c.add_argument("--hash", required=True, help="16-hex content hash emitted by scan")

    r = sub.add_parser("restore")
    r.add_argument("--hash", required=True, help="16-hex content hash emitted for a done task")

    rf = sub.add_parser("read-file")
    rf.add_argument("--path", required=True)

    wf = sub.add_parser("write-file")
    wf.add_argument("--path", required=True)
    wf.add_argument("--json", required=True)

    args = ap.parse_args()
    if args.cmd == "scan":
        cmd_scan(args)
    elif args.cmd == "mark-digest":
        state = load_state(args.state_file)
        state.setdefault("digest", {})[args.date] = True
        save_state(args.state_file, state)
        emit_json({"ok": True})
    elif args.cmd == "complete":
        cmd_complete(args)
    elif args.cmd == "restore":
        cmd_restore(args)
    elif args.cmd == "read-file":
        cmd_read_file(args)
    elif args.cmd == "write-file":
        cmd_write_file(args)


if __name__ == "__main__":
    main()
