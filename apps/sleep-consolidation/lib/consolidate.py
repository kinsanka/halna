"""Nightly owner memory consolidation and local index maintenance."""
import argparse
from contextlib import closing
from datetime import datetime, timedelta
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
from urllib.error import HTTPError
from urllib.request import ProxyHandler, build_opener
from zoneinfo import ZoneInfo

HOME = Path.home() / ".hermes"
RUNTIME = Path.home() / ".local/state/halna-sleep-consolidation"
PHONE_ENV = Path.home() / ".config/a7670-sms-forwarder.env"
TZ = ZoneInfo("Asia/Shanghai")

sys.path.insert(0, str(HOME / "plugins"))
from halna_proactive.scheduler import ASLEEP, voice_busy

from files import atomic_json, lock, read_json
from memory import (LIMITS, recorded_run, redact, render_note, save_daily_note,
                    update_memories)
from phone_compact import compact_phone_session
from qmd_job import Qmd, QmdError
from transcript import owner_active, read_turns


def sleeping():
    try:
        opener = build_opener(ProxyHandler({}))
        with opener.open("http://127.0.0.1:9120/api/v1/context", timeout=2) as response:
            data = json.loads(response.read(65536))
        activity = data.get("activity") if isinstance(data, dict) else None
    except HTTPError:
        return False
    except OSError:
        return None
    except (ValueError, TypeError):
        return False
    if not isinstance(activity, str):
        return False
    # A negated or explicitly awake activity can mention sleep.
    awake = re.search(r"(?:没|尚未|没有|不)[ \t]*(?:睡觉|熟睡|睡着|入睡)"
                      r"|醒着|刚醒|睡醒|准备睡|起床|尚未入眠|\b(?:not|about to)\s+sleep(?:ing)?\b",
                      activity, re.I)
    return bool(ASLEEP.search(activity)) and not awake


def gate(now, force, home, phone_env):
    if force:
        return None
    if voice_busy():
        return "active_call"
    if not 2 <= now.hour < 7:
        return "outside_beijing_sleep_window"
    try:
        if owner_active(home, phone_env, now.timestamp() - 1800, now.timestamp()):
            return "recent_owner_activity"
    except (ValueError, OSError, sqlite3.Error):
        return "owner_activity_unavailable"
    if sleeping() is False:
        return "halna_awake_or_unknown"
    return None


def maintain_database(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=5.0,
                                 isolation_level=None)) as db:
        checkpoint = db.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
        db.execute("PRAGMA optimize").fetchall()
    return dict(zip(("busy", "wal_frames", "checkpointed_frames"), checkpoint))


def codex(home, payload):
    runtime = subprocess.run([str(home.parent / ".local/bin/hermes"), "--print-runtime-command"],
                             capture_output=True, check=True, timeout=8, text=True)
    python = json.loads(runtime.stdout)[0]
    completed = subprocess.run(
        [python, "-I", "-B", str(Path(__file__).with_name("model_worker.py"))],
        input=json.dumps(payload, ensure_ascii=False), text=True, capture_output=True,
        timeout=115, check=False, env={**os.environ, "HERMES_HOME": str(home)},
    )
    if completed.returncode:
        raise RuntimeError("isolated Codex request failed")
    response = json.loads(completed.stdout)
    limits = response["limits"]
    if set(limits) != set(LIMITS) or any(type(limits[name]) is not int or not 400 <= limits[name] <= LIMITS[name]
                                         for name in LIMITS):
        raise ValueError("invalid Codex response limits")
    return response["output"], limits


def excerpt(turns):
    dialogue = []
    remaining = 24000
    owner_indices = [i for i, turn in enumerate(turns) if turn.role == "user"][-2:]
    for index in range(len(turns) - 1, -1, -1):
        turn = turns[index]
        if remaining <= 0 and index not in owner_indices:
            continue
        remaining -= len(turn.text) + 65
        dialogue.append({"时间": datetime.fromtimestamp(turn.timestamp, TZ).isoformat(timespec="minutes"),
                         "来源": turn.channel, "角色": "主人" if turn.role == "user" else "Halna",
                         "内容": turn.text})
    return dialogue[::-1]


def log(event, **fields):
    # Only caller-selected counters and fixed diagnostic codes belong on stdio.
    print(json.dumps({"event": event, **fields}, ensure_ascii=False), flush=True)


def consolidate_memory(home, run_day, turns, state, runtime, report):
    directory = home / "memories"
    originals = {name: (directory / name).read_bytes().decode("utf-8") for name in LIMITS}
    note_day = datetime.fromtimestamp(turns[-1].timestamp, TZ).date()
    output, limits = codex(home, {
        **{name: redact(text) for name, text in originals.items()},
        "日记日期": note_day.isoformat(), "对话": excerpt(turns),
    })
    note = render_note(output)
    timestamp = turns[-1].timestamp
    save_daily_note(home, note_day, run_day, timestamp, note)
    state.update(last_consolidated_date=run_day.isoformat(), last_consolidated_msg_ts=timestamp)
    atomic_json(runtime / "state.json", state)
    report.update(llm="saved", note_date=note_day.isoformat())
    report["memory_updates"] = update_memories(home, originals, output, limits, run_day)
    for name, outcome in report["memory_updates"].items():
        log("memory_candidate", file=name, outcome=outcome)


def run(args, *, home=HOME, runtime=RUNTIME, phone_env=PHONE_ENV, now=None):
    now = (now or datetime.now(TZ)).astimezone(TZ)
    run_day = now.date()
    with lock(runtime / "run.lock", dry_run=args.dry_run) as acquired:
        if not acquired:
            log("skipped", reason="already_running")
            return 0
        blocked = gate(now, args.force, home, phone_env)
        if blocked:
            log("dry_run" if args.dry_run else "skipped", decision=blocked)
            return 0

        skip_phone_compact = bool(getattr(args, "skip_phone_compact", False))
        compact_phone_only = bool(getattr(args, "compact_phone_only", False))

        report = {"run_date": run_day.isoformat(), "qmd": {}}
        state_ok = True
        dialogue_ok = True
        try:
            state = read_json(runtime / "state.json")
            watermark = float(state.get("last_consolidated_msg_ts", 0))
            if not math.isfinite(watermark) or watermark < 0:
                raise ValueError("invalid message cursor")
        except (TypeError, ValueError, OSError):
            state_ok, state, watermark = False, {}, 0.0

        new_turns = []
        recovered_day, recovered_timestamp = None, 0.0
        if state_ok and not (args.qmd_only or args.skip_llm or compact_phone_only):
            try:
                recovered_day, recovered_timestamp = recorded_run(home / "memories/daily", run_day)
                watermark = max(watermark, recovered_timestamp)
                if (state.get("last_consolidated_date") != run_day.isoformat()
                        and recovered_day != run_day.isoformat()):
                    start = watermark or now.timestamp() - 36 * 3600
                    new_turns = read_turns(home, phone_env, start, now.timestamp())
            except (ValueError, OSError, sqlite3.Error):
                dialogue_ok = False
        owner_turns = sum(turn.role == "user" for turn in new_turns)
        if args.skip_llm or args.qmd_only or compact_phone_only:
            report["llm"] = "disabled"
        elif not (state_ok and dialogue_ok):
            report["llm"] = "state_or_dialogue_unavailable"
        elif state.get("last_consolidated_date") == run_day.isoformat() or recovered_day == run_day.isoformat():
            report["llm"] = "already_consolidated"
        elif owner_turns < 2:
            report["llm"] = "insufficient_owner_turns"
        else:
            report["llm"] = "eligible"

        if args.dry_run:
            extra = {}
            if not (args.qmd_only or args.skip_llm or skip_phone_compact):
                try:
                    extra["phone_compaction"] = compact_phone_session(
                        home, runtime, phone_env, run_day, dry_run=True, tz=TZ
                    )
                except Exception:
                    extra["phone_compaction"] = {"status": "unavailable"}
            log("dry_run", decision=report["llm"], new_owner_turns=owner_turns, **extra)
            return 0
        log("started", llm=report["llm"])

        failed = not (state_ok and dialogue_ok)
        try:
            if recovered_day and recovered_timestamp > float(state.get("last_consolidated_msg_ts", 0)):
                state.update(last_consolidated_date=recovered_day, last_consolidated_msg_ts=recovered_timestamp)
                atomic_json(runtime / "state.json", state)
            if report["llm"] == "eligible":
                consolidate_memory(home, run_day, new_turns, state, runtime, report)
        except Exception:
            failed = True
            report["memory_stage_error"] = True
            log("memory_stage_failed")

        if not (args.qmd_only or args.skip_llm or skip_phone_compact):
            try:
                report["phone_compaction"] = compact_phone_session(
                    home, runtime, phone_env, run_day, voice_busy_fn=voice_busy, tz=TZ
                )
                log("phone_compaction_complete", **report["phone_compaction"])
            except Exception:
                failed = True
                report["phone_compaction"] = {"status": "failed"}
                log("phone_compaction_failed")

        if not compact_phone_only:
            try:
                qmd = Qmd(home)
                fingerprint = qmd.run(state.get("qmd_fingerprint"), args.force_qmd
                                      or (args.qmd_only and args.force), report["qmd"])
                if state_ok and fingerprint is not None and fingerprint != state.get("qmd_fingerprint"):
                    state["qmd_fingerprint"] = fingerprint
                    atomic_json(runtime / "state.json", state)
                log("qmd_complete", **report["qmd"])
            except QmdError as exc:
                failed = True
                report["qmd"]["error"] = exc.args[0]
                log("qmd_failed", **report["qmd"])
            except Exception:
                failed = True
                report["qmd"]["error"] = "index_or_state_unavailable"
                log("qmd_failed", **report["qmd"])

        if not args.qmd_only:
            try:
                report["database"] = maintain_database(home / "state.db")
                log("database_complete", **report["database"])
            except (OSError, sqlite3.Error):
                failed = True
                report["database"] = {"error": "maintenance_failed"}
                log("database_failed")

        atomic_json(runtime / "latest.json", report)
        return int(failed)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="evaluate gates without writes or model calls")
    parser.add_argument("--force", action="store_true", help="bypass sleep and activity gates for a manual run")
    parser.add_argument("--qmd-only", action="store_true", help="perform qmd maintenance only")
    parser.add_argument("--skip-llm", action="store_true", help="perform qmd and SQLite maintenance only")
    parser.add_argument("--force-qmd", action="store_true", help="refresh qmd even when files are unchanged")
    parser.add_argument("--skip-phone-compact", action="store_true", help="skip nightly 3-tier phone session compaction")
    parser.add_argument("--compact-phone-only", action="store_true", help="run 3-tier phone session compaction and SQLite maintenance only")
    try:
        return run(parser.parse_args())
    except Exception:
        log("run_failed", reason="configuration_or_local_io")
        return 1


if __name__ == "__main__":
    sys.exit(main())
