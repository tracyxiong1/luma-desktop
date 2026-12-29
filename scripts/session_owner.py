"""Identify the live supervisor of an explicitly selected session."""
import os


def matches_owner(process, manifest):
    try:
        ticks = (process / "stat").read_text().rsplit(") ", 1)[1].split()[19]
        argv = (process / "cmdline").read_bytes().split(b"\0")
        return (process.stat().st_uid == os.getuid() and ticks == manifest["session_start_ticks"]
                and any(argument.endswith(b"scripts/run-session.py") for argument in argv))
    except (OSError, KeyError, IndexError):
        return False
