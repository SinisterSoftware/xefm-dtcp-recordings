"""Recording metadata columns for XeFM's pane and sort menu."""
from datetime import datetime
import re

from dtcp_recordings.paths import entry_for_path


def in_recordings(path):
    return str(path).startswith("dtcprec://")


def channel(directory, entries):
    return [(entry.channel or None) if entry else None
            for entry in (entry_for_path(row.path) for row in entries)]


def start(directory, entries):
    def timestamp(entry):
        if not entry or not entry.date or entry.date == "不明":
            return None
        try:
            return datetime.fromisoformat(entry.date.strip()).timestamp()
        except (ValueError, OverflowError, OSError):
            return None

    return [timestamp(entry_for_path(row.path)) for row in entries]


def duration(directory, entries):
    def seconds(entry):
        if not entry or not entry.duration or entry.duration == "不明":
            return None
        try:
            parts = [float(part) for part in entry.duration.strip().split(":")]
        except ValueError:
            return None
        total = 0.0
        for part in parts:
            total = total * 60 + part
        return total if total >= 0 else None

    return [seconds(entry_for_path(row.path)) for row in entries]


def format_start(value, entry):
    if value is None:
        return "不明"
    recording = entry_for_path(entry.path)
    if recording and re.fullmatch(r"\d{4}-\d{2}-\d{2}", recording.date.strip()):
        return recording.date.strip()
    return datetime.fromtimestamp(value).strftime("%Y-%m-%d %H:%M")
