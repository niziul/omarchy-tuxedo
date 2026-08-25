#!/usr/bin/env python3
"""todo.txt due-task scanner for the niziul.tuxedo shell plugin.

Usage:
  todo_due.py scan [--projects p1,p2] [--state-file PATH] [--notify-window-hours N]
                   [--done-limit N]
  todo_due.py mark-digest --state-file PATH --date YYYY-MM-DD

Reads $TODO_DIR/todo.txt (fallback ~/Documents/todo), finds open tasks whose
due: tag is today or overdue. Also lists recent completed tasks from the
sibling done.txt (--done-limit caps how many, 0 disables). With --state-file
it also tracks which tasks already triggered a notification so shell restarts
don't re-spam, and returns only genuinely fresh dues in "notify". Prints JSON
to stdout.
"""

import argparse
import hashlib
import json
import os
import re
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
        for raw in f:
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
            task = {
                "n": n,
                "text": clean_text(stripped),
                "due": due.strftime("%Y-%m-%dT%H:%M"),
                "overdue": due < now,
                "today": due.date() == now.date(),
                "projects": projects,
                "contexts": CONTEXT_RE.findall(stripped),
                "priority": pri_m.group(1) if pri_m else "",
                "created": cre_m.group(1) if cre_m else "",
                "raw": stripped,
            }
            tasks.append(task)

            # Dedup key derived from task content, not its line number:
            # `tuxedo archive` sweeps done tasks into done.txt and shifts
            # line numbers between scans, which would corrupt n-based keys.
            key = hashlib.sha256(stripped.encode("utf-8")).hexdigest()[:16] + "|" + m.group(0)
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
    }))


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

    args = ap.parse_args()
    if args.cmd == "scan":
        cmd_scan(args)
    elif args.cmd == "mark-digest":
        state = load_state(args.state_file)
        state.setdefault("digest", {})[args.date] = True
        save_state(args.state_file, state)
        print(json.dumps({"ok": True}))


if __name__ == "__main__":
    main()
