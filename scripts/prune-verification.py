#!/usr/bin/env python3
"""Expire superseded local verification runs. Report candidates by default."""

import argparse
from collections import Counter
from contextlib import suppress
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import time

ROOT = Path(__file__).resolve().parents[1]
RUN_NAME = re.compile(rb"([a-z0-9][a-z0-9_-]+?)-(?:[0-9]{8}-[0-9]{6}-[0-9]+|[a-z0-9_]{8})")
WORDS = re.compile(rb"[A-Za-z0-9_.-]+")
TERMINAL = {"finished": "passed", "failed": "failed", "interrupted": "failed"}
INPUT_ALIASES = {
    "native": "native",
    "native xtest": "native",
    "xtest": "native",
    "rfb": "rfb",
    "authenticated rfb": "rfb",
}
GIB = 1024**3
MAX_REFERENCE_BYTES = 16 * 1024**2


def input_mode(report):
    for field in ("input", "input_mode"):
        value = report.get(field)
        if isinstance(value, str) and (mode := INPUT_ALIASES.get(value.strip().casefold())):
            return mode
    for field in ("remote_input", "remote", "rfb"):
        value = report.get(field)
        if isinstance(value, bool):
            return "rfb" if value else "native"
    return None


def runs(directory, *, skip=()):
    for entry in directory.iterdir():
        if entry in skip:
            continue
        match = RUN_NAME.fullmatch(os.fsencode(entry.name))
        if not match or not stat.S_ISDIR(entry.lstat().st_mode):
            continue
        report = entry / "result.json"
        with suppress(OSError, ValueError):
            info = report.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_REFERENCE_BYTES:
                continue
            value = json.loads(report.read_bytes())
            if not isinstance(value, dict):
                continue
            status = value.get("status")
            verdict = TERMINAL.get(status) if isinstance(status, str) else None
            if "status" not in value and isinstance(value.get("passed"), bool):
                verdict = "passed" if value["passed"] else "failed"
            if verdict:
                yield entry, (match[1], input_mode(value), verdict), max(entry.stat().st_mtime, info.st_mtime)


def referenced_names(data, names):
    return {name for match in WORDS.finditer(data) if (name := match[0].rstrip(b".")) in names}


def tracked_references(root, names):
    tracked = subprocess.check_output(["git", "-C", root, "ls-files", "-z"])
    protected = set()
    for filename in tracked.split(b"\0"):
        if not filename:
            continue
        path = root / os.fsdecode(filename)
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue  # The committed copy is scanned below.
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_REFERENCE_BYTES:
            continue
        data = path.read_bytes()
        if b"\0" not in data[:4096]:
            protected.update(referenced_names(data, names))

    # Keep links from HEAD even when a document is being edited or removed.
    committed = subprocess.run(
        ["git", "-C", root, "grep", "-FIzl", "-e", ".local/verification", "HEAD"],
        check=False, capture_output=True,
    )
    if committed.returncode not in (0, 1):
        raise RuntimeError("Could not inspect committed verification references")
    for ref in committed.stdout.split(b"\0"):
        if ref:
            data = subprocess.check_output(["git", "-C", root, "show", os.fsdecode(ref)])
            protected.update(referenced_names(data, names))

    # The index can contain newer evidence than both HEAD and the worktree.
    staged = subprocess.check_output(
        ["git", "-C", root, "diff", "--cached", "--name-only", "--no-renames",
         "--diff-filter=AMT", "--ignore-submodules=all", "-z", "--"]
    )
    for filename in staged.split(b"\0"):
        if not filename:
            continue
        ref = ":" + os.fsdecode(filename)
        size = int(subprocess.check_output(["git", "-C", root, "cat-file", "-s", ref]))
        if size <= MAX_REFERENCE_BYTES:
            data = subprocess.check_output(["git", "-C", root, "show", ref])
            if b"\0" not in data[:4096]:
                protected.update(referenced_names(data, names))
    return protected


def local_references(local, names):
    protected = set()
    for pointer in (*local.glob("*current*"), local / "retention-keep.txt"):
        with suppress(FileNotFoundError):
            info = pointer.lstat()
            if stat.S_ISLNK(info.st_mode):
                protected.update(referenced_names(os.fsencode(pointer.readlink()), names))
            elif stat.S_ISREG(info.st_mode) and info.st_size <= MAX_REFERENCE_BYTES:
                protected.update(referenced_names(pointer.read_bytes(), names))
    return protected


def process_references(directory, names):
    prefix = os.fsencode(directory) + b"/"
    protected = set()

    def inspect(data, *, relative=False):
        for hit in data.split(prefix)[1:]:
            match = WORDS.match(hit)
            if match and match[0] in names:
                protected.add(match[0])
        if relative:
            protected.update(referenced_names(data, names))

    for process in Path("/proc").iterdir():
        try:
            if not process.name.isdecimal() or process.stat().st_uid != os.getuid():
                continue
        except FileNotFoundError:
            continue
        for item in ("cwd", "exe"):
            with suppress(OSError):
                inspect(os.fsencode((process / item).readlink()))
        for item in ("cmdline", "environ", "maps"):
            with suppress(OSError):
                data = (process / item).read_bytes()
                inspect(data, relative=item == "cmdline")
        with suppress(OSError):
            for fd in (process / "fd").iterdir():
                with suppress(OSError):
                    inspect(os.fsencode(fd.readlink()))
    return protected


def mounted_runs(directory, names):
    prefix = os.fsencode(directory) + b"/"
    protected = set()
    for line in Path("/proc/self/mountinfo").read_bytes().splitlines():
        mountpoint = re.sub(rb"\\([0-7]{3})", lambda m: bytes([int(m[1], 8)]), line.split()[4])
        if mountpoint.startswith(prefix):
            name = mountpoint[len(prefix):].split(b"/", 1)[0]
            if name in names:
                protected.add(name)
    return protected


def inspect_tree(path, cutoff, device):
    """Return allocated bytes only for an old, private, generated tree."""
    total = 0

    def fail(error):
        raise error

    try:
        root_info = path.lstat()
        if (not stat.S_ISDIR(root_info.st_mode) or root_info.st_dev != device
                or root_info.st_uid != os.getuid() or root_info.st_mtime >= cutoff
                or root_info.st_mode & 0o300 != 0o300):
            return None
        for parent, directories, files in os.walk(path, onerror=fail, followlinks=False):
            for name in (*directories, *files):
                info = (Path(parent) / name).lstat()
                if (name in {".git", ".ssh", ".gnupg"} or info.st_dev != device
                        or info.st_uid != os.getuid() or info.st_mtime >= cutoff
                        or stat.S_ISDIR(info.st_mode) and info.st_mode & 0o300 != 0o300
                        or not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)
                                or stat.S_ISLNK(info.st_mode))):
                    return None
                # Do not claim blocks from files shared by hard links.
                if not stat.S_ISREG(info.st_mode) or info.st_nlink == 1:
                    total += info.st_blocks * 512
    except OSError:
        return None
    return root_info.st_blocks * 512 + total


def inventory(directory):
    """Measure coverage of the existing retention policy without selecting anything for removal."""
    entries = {entry for entry in directory.iterdir() if stat.S_ISDIR(entry.lstat().st_mode)}
    mounted = mounted_runs(directory, {os.fsencode(p.name) for p in entries})
    skip = {p for p in entries if os.fsencode(p.name) in mounted}
    known = {p for p, _, _ in runs(directory, skip=skip)}
    groups = {}
    for entry in entries - skip:
        if entry in known:
            group = "completed"
        elif not RUN_NAME.fullmatch(os.fsencode(entry.name)):
            group = "other_name"
        elif not os.path.lexists(entry / "result.json"):
            group = "missing_result"
        else:
            group = "other_result"
        groups[os.fsencode(entry)] = group
    # One traversal counts hard links only once. Do not follow symlinks or publish names.
    result = subprocess.run(
        ["du", "--null", "--summarize", "--one-file-system", "--block-size=1", "--files0-from=-"],
        input=b"".join(name + b"\0" for name in sorted(groups)), capture_output=True,
    )
    sizes = Counter()
    for row in result.stdout.split(b"\0"):
        if row:
            size, name = row.split(b"\t", 1)
            sizes[groups[name]] += int(size)
    return {"mode": "inventory", "partial": bool(result.returncode or skip), "mounted": len(skip),
            "groups": {name: {"directories": count, "allocated_bytes": sizes[name]}
                       for name, count in sorted(Counter(groups.values()).items())}}


def prune(directory, hours, budget, limit, apply):
    cutoff = time.time() - hours * 3600
    entries = sorted(runs(directory), key=lambda item: (item[2], item[0].name), reverse=True)
    names = {os.fsencode(entry.name) for entry, _, _ in entries}
    protected = tracked_references(ROOT, names) | local_references(directory.parent, names)
    protected |= process_references(directory, names) | mounted_runs(directory, names)
    latest = set()
    candidates = []
    kept = Counter()
    for entry, identity, modified in entries:
        if identity not in latest:
            latest.add(identity)
            kept["latest_in_suite"] += 1
        elif os.fsencode(entry.name) in protected:
            kept["referenced"] += 1
        elif modified >= cutoff:
            kept["recent"] += 1
        else:
            candidates.append(entry)

    device = directory.stat().st_dev
    selected = []
    remaining = budget
    for entry in reversed(candidates):
        if len(selected) == limit or remaining <= 0:
            break
        size = inspect_tree(entry, cutoff, device)
        if size is None:
            kept["unsafe_or_recent_contents"] += 1
        elif size <= remaining:
            selected.append((entry, size, entry.lstat()))
            remaining -= size
        else:
            kept["over_byte_limit"] += 1

    retired = []
    errors = {}
    if apply and selected:
        selected_names = {os.fsencode(entry.name) for entry, _, _ in selected}
        busy = process_references(directory, selected_names) | local_references(directory.parent, selected_names)
        busy |= tracked_references(ROOT, selected_names) | mounted_runs(directory, selected_names)
        for entry, size, original in selected:
            try:
                current = entry.lstat()
            except FileNotFoundError:
                kept["changed_during_scan"] += 1
                continue
            if (os.fsencode(entry.name) in busy or not stat.S_ISDIR(current.st_mode)
                    or (current.st_dev, current.st_ino, current.st_mtime_ns)
                    != (original.st_dev, original.st_ino, original.st_mtime_ns)
                    or inspect_tree(entry, cutoff, device) != size):
                kept["changed_during_scan"] += 1
                continue
            try:
                shutil.rmtree(entry)
                retired.append((entry, size))
            except OSError as error:
                errors[entry.name] = str(error)

    report = retired if apply else [(entry, size) for entry, size, _ in selected]
    return {
        "mode": "apply" if apply else "preview",
        "completed_runs": len(entries),
        "superseded_runs": len(candidates),
        "runs": len(report),
        "allocated_bytes": sum(size for _, size in report),
        "kept": dict(kept),
        "removal_errors": errors,
        "artifacts": [entry.name for entry, _ in report],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--apply", action="store_true", help="remove only eligible runs")
    action.add_argument("--inventory", action="store_true", help="report disk usage by recognition status only")
    parser.add_argument("--older-than-hours", type=int, default=72)
    parser.add_argument("--max-gib", type=int, default=16)
    parser.add_argument("--max-runs", type=int, default=500)
    parser.add_argument("--summary", action="store_true", help="suppress individual artifact names")
    args = parser.parse_args()
    if min(args.older_than_hours, args.max_gib, args.max_runs) < 1:
        parser.error("retention and limits must be positive")
    local = ROOT / ".local"
    directory = local / "verification"
    if not directory.exists():
        print(json.dumps({"mode": "inventory", "groups": {}, "mounted": 0, "partial": False}
                         if args.inventory else {"runs": 0, "allocated_bytes": 0}))
        return
    if local.is_symlink() or directory.is_symlink() or not directory.is_dir():
        raise SystemExit("Verification directory must be a real directory in this checkout")
    if args.inventory:
        print(json.dumps(inventory(directory)))
        return
    if not shutil.rmtree.avoids_symlink_attacks:
        raise SystemExit("Safe directory removal is unavailable on this platform")
    with (local / ".verification-retention.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(json.dumps({"runs": 0, "allocated_bytes": 0, "status": "already running"}))
            return
        report = prune(directory, args.older_than_hours, args.max_gib * GIB, args.max_runs, args.apply)
    if args.summary:
        report.pop("artifacts")
    print(json.dumps(report, indent=2))
    if report["removal_errors"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
