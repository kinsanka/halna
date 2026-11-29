"""Daily notes and guarded updates to Hermes's long-term memories."""
from contextlib import ExitStack
from datetime import date, timedelta
import math
from pathlib import Path
import re
import shutil

from files import atomic_text, lock
from transcript import SECRETS, redact

LIMITS = {"MEMORY.md": 2200, "USER.md": 1375}
FIELDS = {"MEMORY.md": "memory_md_updated", "USER.md": "user_md_updated"}
BULLETS = {"highlights": 5, "open_loops": 3}
STR = {"type": "string"}


def schema_object(properties):
    return {"type": "object", "properties": properties, "required": list(properties),
            "additionalProperties": False}


SCHEMA = schema_object({
    "daily_note": schema_object({
        "title": STR, "summary": STR,
        **{key: {"type": "array", "items": STR} for key in BULLETS},
    }),
    **{key: {"type": ["string", "null"]} for key in FIELDS.values()},
    "memory_change_reason": STR,
})


def note_text(text, max_length):
    if not isinstance(text, str) or not text.strip() or len(text.strip()) > max_length:
        raise ValueError("invalid daily note text")
    return " ".join(redact(text).split()).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def render_note(output):
    if not isinstance(output, dict) or output.keys() != SCHEMA["properties"].keys():
        raise ValueError("invalid model output fields")
    note = output["daily_note"]
    if (not isinstance(note, dict) or note.keys() != SCHEMA["properties"]["daily_note"]["properties"].keys()
            or not isinstance(output["memory_change_reason"], str)):
        raise ValueError("invalid model output types")
    summary = note_text(note["summary"], 800)
    sentences = [part for part in re.split(r"[。！？!?]+|\.(?=\s|$)", summary) if part.strip()]
    if not 2 <= len(sentences) <= 4:
        raise ValueError("invalid note summary")
    lines = [f'## {note_text(note["title"], 20)}', "", summary]
    for name, limit in BULLETS.items():
        items = note[name]
        if not isinstance(items, list) or len(items) > limit:
            raise ValueError("invalid note list")
        if items:
            lines.extend(("", "### 要点" if name == "highlights" else "### 待跟进"))
            lines.extend("- " + note_text(item, 260) for item in items)
    return "\n".join(lines) + "\n"


def protected_section(text, heading):
    match = re.search(r"(?m)^" + re.escape(heading) + r"[ \t]*$", text)
    if not match:
        return None
    return re.split(r"(?m)^(?:#{1,2}[ \t]|§[ \t]*$)", text[match.end():], maxsplit=1)[0].strip()


def reject_reason(name, original, candidate, limit):
    if not isinstance(candidate, str):
        return "type"
    if not candidate.strip():
        return "empty"
    if len(candidate) > limit or len(candidate) < max(400, math.ceil(len(original) / 2)):
        return "length"
    if SECRETS.search(candidate):
        return "secret"
    heading = "# " + Path(name).stem
    if next((line for line in candidate.splitlines() if line.strip()), "") != heading:
        return "heading"
    pieces = re.split(r"(?m)^§[ \t]*$", candidate)
    if candidate.count("§") != len(pieces) - 1 or any(not piece.strip() for piece in pieces):
        return "delimiter"
    if "§" in original and len(pieces) == 1:
        return "delimiter"
    if name == "MEMORY.md":
        old = protected_section(original, "## Canonical Shared History")
        new = protected_section(candidate, "## Canonical Shared History")
        discipline = protected_section(candidate, "## Memory Discipline")
        if not old or not new or not discipline:
            return "anchor"
        if any(line.strip() not in {item.strip() for item in new.splitlines()}
               for line in old.splitlines() if line.strip()):
            return "canonical_facts"
    else:
        if not re.search(r"\bINFP\b", candidate):
            return "anchor"
        # The base profile above the first delimiter contains the canonical relationship facts.
        old_base = re.split(r"(?m)^§[ \t]*$", original, maxsplit=1)[0]
        old_lines = {line.strip() for line in old_base.splitlines() if line.strip()}
        new_lines = {line.strip() for line in pieces[0].splitlines()}
        if not old_lines.issubset(new_lines):
            return "partner_facts"
    return None


def backup_once(path, destination):
    if not destination.exists():
        atomic_text(destination, path.read_bytes().decode("utf-8"))


def prune_backups(root, run_day):
    cutoff = run_day - timedelta(days=30)
    for directory in root.iterdir():
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", directory.name):
            continue
        try:
            backup_day = date.fromisoformat(directory.name)
        except ValueError:
            continue
        if not directory.is_symlink() and directory.is_dir() and backup_day < cutoff:
            shutil.rmtree(directory)


def update_memories(home, originals, output, limits, run_day):
    changes = {name: output[key] for name, key in FIELDS.items()
               if output[key] is not None and output[key] != originals[name]}
    backup = home / "halna-deployment-backups/sleep-memory"
    if backup.is_dir():
        prune_backups(backup, run_day)
    if not changes:
        return {}
    directory = home / "memories"
    with ExitStack() as stack:
        for name in sorted(changes):
            if not stack.enter_context(lock(directory / (name + ".lock"))):
                return {name: "lock_busy"}
        rejections = {}
        for name, proposed in changes.items():
            current = (directory / name).read_bytes().decode("utf-8")
            if current != originals[name]:
                rejections[name] = "changed_during_model"
                continue
            reason = reject_reason(name, current, proposed, min(limits[name], LIMITS[name]))
            if reason:
                rejections[name] = reason
        if rejections:
            return rejections
        for name in changes:
            backup_once(directory / name, backup / run_day.isoformat() / name)
        for name, proposed in changes.items():
            atomic_text(directory / name, proposed)
    return {name: "updated" for name in changes}


def daily_marker(run_day):
    return f"<!-- halna-sleep {run_day.isoformat()} "


def recorded_run(directory, run_day):
    marker = re.compile(r"(?m)^<!-- halna-sleep (\d{4}-\d{2}-\d{2}) (\d+(?:\.\d+)?) -->$")
    completed = []
    cutoff = run_day - timedelta(days=2)
    for path in directory.glob("????-??-??.md"):
        if not path.is_symlink() and path.is_file():
            completed.extend((day, float(ts)) for day, ts in marker.findall(path.read_text(encoding="utf-8"))
                             if cutoff.isoformat() <= day <= run_day.isoformat())
    return max(completed, default=(None, 0.0))


def save_daily_note(home, note_day, run_day, timestamp, text):
    path = home / f"memories/daily/{note_day}.md"
    if path.exists():
        original = path.read_bytes().decode("utf-8")
        if any(line.startswith(daily_marker(run_day)) for line in original.splitlines()):
            return
        backup = home / "halna-deployment-backups/sleep-memory" / run_day.isoformat() / "daily"
        backup_once(path, backup / path.name)
    else:
        original = f"# {note_day}\n"
    separator = "\n" if original.endswith("\n") else "\n\n"
    atomic_text(path, original + separator + daily_marker(run_day)
                + f"{timestamp!r} -->\n" + text)
