#!/usr/bin/env python3
"""todo.txt due-task scanner for the niziul.tuxedo shell plugin.

Usage:
  todo_due.py scan [--projects p1,p2] [--state-file PATH] [--notify-window-hours N]
                   [--done-limit N]
  todo_due.py mark-digest --state-file PATH --date YYYY-MM-DD
  todo_due.py complete --hash HASH16
  todo_due.py restore --hash HASH16

Reads $TODO_DIR/todo.txt (fallback ~/Documents/todo), finds open tasks whose
due: tag is today or overdue. Also lists recent completed tasks from the
sibling done.txt (--done-limit caps how many, 0 disables). With --state-file
it also tracks which tasks already triggered a notification so shell restarts
don't re-spam, and returns only genuinely fresh dues in "notify". Prints JSON
to stdout.

`complete` closes the scan-to-click race: it re-reads todo.txt, resolves the
content hash emitted by `scan` to the task's CURRENT line number, then runs
`tuxedo do N && tuxedo archive` itself. `restore` is its mirror: it resolves
a done-task hash against a fresh read of done.txt and moves the line back to
todo.txt (dropping the "x <completed-date>" prefix).
"""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, time as dtime
from pathlib import Path

DUE_RE = re.compile(r"\bdue:(\d{4}-\d{2}-\d{2})(?:[T ](\d{1,2}:\d{2}))?")
PRI_RE = re.compile(r"^\(([A-Z])\)\s+")
DATE_PREFIX_RE = re.compile(r"^\d{4}-\d{2}-\d{2}\s+")
CREATED_RE = re.compile(r"^(?:\([A-Za-z]\)\s+)?(\d{4}-\d{2}-\d{2})(?:\s|$)")
PROJECT_RE = re.compile(r"(?<!\S)\+([\w-]+)")
CONTEXT_RE = re.compile(r"(?<!\S)@([\w-]+)")
DONE_RE = re.compile(r"^x\s+(?:(\d{4}-\d{2}-\d{2})\s+(.*))?$")
STATE_LIMIT = 600
MAX_FILE_LINES = 5000
MAX_TASKS = 500
MAX_STATE_BYTES = 1_048_576  # 1 MB
SUBPROCESS_TIMEOUT = 30
SUBPROCESS_OUTPUT_LIMIT = 65536  # 64 KB


def todo_file() -> Path:
    env_dir = os.environ.get("TODO_DIR")
    candidates = [
        Path(env_dir) / "todo.txt" if env_dir else None,
        Path.home() / "Documents" / "todo" / "todo.txt",
    ]
    for c in candidates:
        if c and c.is_file():
            return c
    raise SystemExit("no todo.txt found (set TODO_DIR)")


def parse_due(date_s: str, time_s: str | None) -> datetime | None:
    try:
        y, m, d = (int(p) for p in date_s.split("-"))
        if time_s:
            hh, mm = (int(p) for p in time_s.split(":"))
            return datetime(y, m, d, hh, mm)
        # date-only dues count until the end of that day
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
        p = Path(path)
        if p.exists() and p.stat().st_size > MAX_STATE_BYTES:
            return {}
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return {}


def save_state(path: str, state: dict) -> None:
    notified = state.get("notified", [])
    digest = state.get("digest", {})
    if len(notified) > STATE_LIMIT:
        notified = notified[-STATE_LIMIT:]
    if len(digest) > 400:
        digest = dict(sorted(digest.items())[-400:])
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps({"notified": notified, "digest": digest}), encoding="utf-8")
    tmp.replace(p)


def scan_done(done_path: Path, filters: set, limit: int) -> list:
    """Recent completed tasks from done.txt, newest first."""
    tasks = []
    if limit <= 0 or not done_path.is_file():
        return tasks
    with done_path.open(encoding="utf-8") as f:
        for n, raw in enumerate(f, 1):
            if n > MAX_FILE_LINES:
                break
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
                # content hash of the whole archived line; completion date is
                # frozen once archived, so the key is stable across scans
                "key": hashlib.sha256(stripped.encode("utf-8")).hexdigest()[:16],
                "completed": completed,
                "text": clean_text(rest),
                "projects": projects,
                "contexts": CONTEXT_RE.findall(rest),
                "priority": pri_m.group(1) if pri_m else "",
            })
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

    with tf.open(encoding="utf-8") as f:
        for n, raw in enumerate(f, 1):
            if n > MAX_FILE_LINES:
                break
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
            # Dues always emit as zero-padded local ISO (date-only ones become
            # T23:59 = end of day, which also keeps JS parsing them as local
            # rather than UTC); allDay flags the absence of a real time.
            content_hash = hashlib.sha256(stripped.encode("utf-8")).hexdigest()[:16]
            task = {
                "n": n,
                "key": content_hash,
                "text": clean_text(stripped),
                "due": due.strftime("%Y-%m-%dT%H:%M"),
                "allDay": m.group(2) is None,
                "overdue": due < now,
                "today": due.date() == now.date(),
                "projects": projects,
                "contexts": CONTEXT_RE.findall(stripped),
                "priority": pri_m.group(1) if pri_m else "",
                "created": cre_m.group(1) if cre_m else "",
                "raw": stripped,
            }
            tasks.append(task)
            if len(tasks) >= MAX_TASKS:
                break

            # Dedup key derived from task content, not its line number:
            # `tuxedo archive` sweeps done tasks into done.txt and shifts
            # line numbers between scans, which would corrupt n-based keys.
            key = content_hash + "|" + m.group(0)
            if due <= now and window_start <= due and key not in notified_set:
                notify.append(task)
                fresh_keys.append(key)

    if fresh_keys and args.state_file:
        state.setdefault("notified", []).extend(fresh_keys)
        save_state(args.state_file, state)

    print(json.dumps({
        "file": str(tf),
        "tasks": tasks,
        "overdueCount": sum(1 for t in tasks if t["overdue"]),
        "todayCount": sum(1 for t in tasks if t["today"]),
        "notify": notify,
        "doneTasks": scan_done(tf.parent / "done.txt", filters, args.done_limit),
        # persisted digest marker so QML does not re-fire after a shell restart
        "digestFired": state.get("digest", {}).get(now.strftime("%Y-%m-%d")) is True,
    }))


def cmd_complete(args: argparse.Namespace) -> None:
    """Resolve a scan-emitted content hash to the task's CURRENT line and
    complete it. Re-reading todo.txt here (instead of trusting the line
    number captured at scan time) closes the race where edits between scan
    and click would `tuxedo do` the wrong task."""
    tf = todo_file()
    target = None
    with tf.open(encoding="utf-8") as f:
        for n, raw in enumerate(f, 1):
            if n > MAX_FILE_LINES:
                break
            stripped = raw.strip()
            if not stripped or stripped.startswith("x "):
                continue
            if hashlib.sha256(stripped.encode("utf-8")).hexdigest()[:16] == args.hash:
                target = n
                break

    if target is None:
        print(json.dumps({"ok": False, "error": "task not found (file changed since scan?)"}))
        return

    env = dict(os.environ)
    # Run tuxedo against the very directory we just scanned, whatever the
    # session env claimed.
    env["TODO_DIR"] = str(tf.parent)
    try:
        run = subprocess.run(
            ["tuxedo", "do", str(target)], env=env,
            capture_output=True, text=True,
            timeout=SUBPROCESS_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        print(json.dumps({"ok": False, "error": "tuxedo do timed out"}))
        return
    ok = run.returncode == 0
    archived = False
    if ok:
        try:
            arch = subprocess.run(
                ["tuxedo", "archive"], env=env,
                capture_output=True, text=True,
                timeout=SUBPROCESS_TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            print(json.dumps({"ok": False, "error": "tuxedo archive timed out"}))
            return
        archived = arch.returncode == 0
    print(json.dumps({"ok": ok, "line": target, "archived": archived}))


def cmd_restore(args: argparse.Namespace) -> None:
    """Move an archived task back to todo.txt ("un-done"). Like `complete`,
    the hash is resolved against a fresh read of done.txt so edits between
    scan and click cannot restore the wrong line. todo.txt is appended FIRST,
    then done.txt is rewritten without the line — if anything dies in between
    the worst case is the task existing in both files, never vanishing."""
    tf = todo_file()
    df = tf.parent / "done.txt"
    if not df.is_file():
        print(json.dumps({"ok": False, "error": "no done.txt found"}))
        return

    target_idx = None
    restored_line = ""
    with df.open(encoding="utf-8") as f:
        for n, raw in enumerate(f, 1):
            if n > MAX_FILE_LINES:
                break
            stripped = raw.strip()
            m = DONE_RE.match(stripped)
            if not m:
                continue
            if hashlib.sha256(stripped.encode("utf-8")).hexdigest()[:16] == args.hash:
                target_idx = n
                # everything after "x <completed-date>" — priority, created
                # date and due: tag ride along, exactly the pre-do line
                restored_line = (m.group(2) or "").strip()
                break

    if target_idx is None:
        print(json.dumps({"ok": False, "error": "task not found (done.txt changed since scan?)"}))
        return
    if not restored_line:
        print(json.dumps({"ok": False, "error": "archived line has no text to restore"}))
        return

    with tf.open("a", encoding="utf-8") as f:
        f.write(restored_line + "\n")

    lines = []
    with df.open(encoding="utf-8") as f:
        for n, raw in enumerate(f, 1):
            if n > MAX_FILE_LINES:
                break
            lines.append(raw)
    remaining = [l for i, l in enumerate(lines, 1) if i != target_idx]
    tmp = df.with_suffix(".tmp")
    tmp.write_text("".join(remaining), encoding="utf-8")
    tmp.replace(df)

    print(json.dumps({"ok": True, "line": target_idx}))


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

    args = ap.parse_args()
    if args.cmd == "scan":
        cmd_scan(args)
    elif args.cmd == "mark-digest":
        state = load_state(args.state_file)
        state.setdefault("digest", {})[args.date] = True
        save_state(args.state_file, state)
        print(json.dumps({"ok": True}))
    elif args.cmd == "complete":
        cmd_complete(args)
    elif args.cmd == "restore":
        cmd_restore(args)


if __name__ == "__main__":
    main()
