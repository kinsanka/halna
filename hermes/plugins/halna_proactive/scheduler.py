"""Zero-token local eligibility checks, one model decision, and guarded dispatch."""
import argparse
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta
import hashlib
from heapq import nlargest
import json
import os
from pathlib import Path
import random
import re
import secrets
import shlex
import sqlite3
import stat
import subprocess
import sys
import time
from urllib.request import build_opener, ProxyHandler

from .context_bridge import latest_owner_phone_activity
from .state import (PHONE_MARKER, PROACTIVE_SOURCE, ROOT, Store, active_overrides, atomic_json,
                    in_window, interval, local_now, lock, parse_date, parse_until, read_json, short_text)

HOME = Path.home() / ".hermes"
PHONE_QUEUE = Path.home() / ".local/state/a7670-call-mode/outbound"
PHONE_ENV = Path.home() / ".config/a7670-sms-forwarder.env"
VOICE_AGENT = str(Path.home() / ".local/bin/a7670-voice-agent.py").encode()
MOOD = re.compile(r"郁闷|难过|崩溃|撑不住|压力(?:很|太)大|好累|太累|身心俱疲|生气|心情(?:不|很差)|不舒服|好焦虑|很焦虑|怎么办|担心")
ASLEEP = re.compile(r"睡觉|熟睡|睡着|入睡|睡梦|睡眠|午睡|\bsleep(?:ing)?\b", re.I)
SLEEP = "sleep_nudge"
WAKE = "wake_up"
UNANSWERED = "unanswered_followup"
ROUTINE = ("miss_you", "note_chat", "life_chat", "mood_care", UNANSWERED)
UNANSWERED_DEFAULTS = {
    "enabled": True,
    "min_minutes": 40,
    "mid_minutes": 60,
    "max_minutes": 180,
    "prob_early": 0.35,
    "prob_late": 0.60,
}
EMOTIONS = {"calm", "playful", "worried", "upset", "blue"}
STRONG = {"worried", "upset", "blue"}
FAREWELL = re.compile(r"^(?:(?:我)?(?:真的)?(?:已经)?(?:躺下了|已经睡下|睡了|要睡了|去睡觉了)|晚安)(?:[。！!～~\s]|别催|[,，]|$)")


@dataclass(frozen=True)
class Chance:
    kind: str
    dates: tuple[str, ...] = ()
    target: str = ""
    voice: bool = False
    probability: float | None = None


def open_readonly(path):
    return sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1.5)


def native_checkin(home, now):
    path = home / "assistant/assistant.sqlite3"
    if not path.exists():
        raise ValueError("native check-in store unavailable")
    with closing(open_readonly(path)) as db:
        controls = {k: json.loads(v) for k, v in db.execute(
            "SELECT key,value FROM kv WHERE key IN ('paused','snooze_until','busy','busy_until')")}
        recent = db.execute("""
            SELECT status, created, delivered FROM notices
            WHERE created >= ? OR delivered >= ?""",
            (now.timestamp() - 86400, now.timestamp() - 86400)).fetchall()
    pending = any(status == "pending" and now.timestamp() - created < 1800
                  for status, created, _ in recent)
    last = max((delivered or (created if status == "delivery_unknown" else 0)
                for status, created, delivered in recent), default=0)
    return controls, pending, last


def is_paused(controls, now):
    return (controls.get("paused", False) or controls.get("busy", False) or
            max(controls.get("snooze_until", 0), controls.get("busy_until", 0)) > now.timestamp())


def voice_busy(ignore_pid=None):
    for process in Path("/proc").glob("[0-9]*"):
        try:
            if process.name == str(ignore_pid) or process.stat().st_uid != os.getuid():
                continue
            argv = (process / "cmdline").read_bytes().split(b"\x00")
            if VOICE_AGENT in argv[:3] and (b"--call" in argv or b"--answer" in argv):
                return True
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue
    return False


def outbound_status(queue, now, ignore_id=""):
    cooldown, active = 0, False
    for path in queue.glob("*.json"):
        if path.stem == ignore_id:
            continue
        try:
            info = path.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or
                    info.st_mode & 0o022 or info.st_size > 65536):
                continue
            status = read_json(path).get("status")
        except FileNotFoundError:
            continue
        if status == "queued":
            active = True
        elif status == "dialing":
            # The listener deliberately leaves interrupted claims as dialing. Fade out
            # orphaned claims after the full failed-call cooldown.
            active |= now.timestamp() - info.st_mtime < 300 * 60
            cooldown = max(cooldown, info.st_mtime)
        elif status in {"completed", "failed", "cancelled", "no_answer", "busy", "hangup"}:
            # Native completed does not prove an answer and always ends with a hangup.
            cooldown = max(cooldown, info.st_mtime)
    return active, cooldown


def wake_interval(cfg, state, now):
    override = state.get("wake_window")
    explicit = bool(override and override.get("date") == now.date().isoformat())
    start, end = interval(now.date(), override if explicit else cfg["wake_window"])
    return start, end, explicit


def sleep_interval(cfg, state, now):
    override = state.get("sleep_window")
    if override:
        start, end = interval(parse_date(override["date"]), override)
        if start <= now < end:
            return start, end, override.get("voice", False)
        replaced_default = (start.date() + timedelta(days=1) if start.hour >= 9 else start.date())
        if now.date() == replaced_default:
            return None
    start, end = interval(now.date(), cfg["sleep_window"])
    if now < start and start.date() < end.date():
        start -= timedelta(days=1)
        end -= timedelta(days=1)
    return (start, end, False) if start <= now < end else None


def allowed_time(cfg, state, now):
    start, end, explicit = wake_interval(cfg, state, now)
    wake = start <= now < end
    if in_window(now, *cfg["hard_quiet"]):
        return "wake" if explicit and wake else "hard_quiet"
    if in_window(now, *cfg["do_not_disturb"]):
        return "sleep"
    return "wake" if wake else "normal"


def unanswered_feishu_candidate(home, cfg, state, now, latest_chat_at, *, env_path=None):
    """Return unanswered proactive Feishu metadata when within escalation window and unacknowledged."""
    ucfg = {**UNANSWERED_DEFAULTS, **(cfg.get("unanswered_escalation") or {})}
    if not ucfg.get("enabled", True):
        return None
    record = state.get("last_proactive_feishu")
    if not isinstance(record, dict) or record.get("escalated_at"):
        return None
    sent_at = record.get("sent_at")
    if not isinstance(sent_at, (int, float)) or sent_at <= 0:
        return None
    elapsed_min = (now.timestamp() - float(sent_at)) / 60.0
    if elapsed_min < float(ucfg["min_minutes"]) or elapsed_min > float(ucfg["max_minutes"]):
        return None
    if latest_chat_at is not None and float(latest_chat_at) > float(sent_at):
        return None
    phone_at = latest_owner_phone_activity(home, env_path=PHONE_ENV if env_path is None else env_path, now=now)
    if phone_at is not None and float(phone_at) > float(sent_at):
        return None
    prob = float(ucfg["prob_early"]) if elapsed_min < float(ucfg["mid_minutes"]) else float(ucfg["prob_late"])
    return {
        "id": str(record.get("id") or ""),
        "sent_at": float(sent_at),
        "elapsed_minutes": round(elapsed_min),
        "text_excerpt": short_text(record.get("text_excerpt") or "", 180),
        "reason": short_text(record.get("reason") or "", 60),
        "source": short_text(record.get("source") or "", 60),
        "probability": prob,
    }


def eligibility(home, queue, cfg, state, now, *, ignore_id="", ignore_pid=None, allow_unanswered_bypass=False):
    if cfg.get("enabled") is not True:
        return "disabled", None
    mode = allowed_time(cfg, state, now)
    if mode == "hard_quiet":
        return mode, None
    if state.get("mute_until") and parse_until(state["mute_until"]) > now:
        return "muted", None
    controls, pending, native_last = native_checkin(home, now)
    if is_paused(controls, now):
        return "assistant_paused_or_snoozed", None
    if pending:
        return "native_checkin_pending", None
    queued, outbound_last = outbound_status(queue, now, ignore_id)
    if queued or voice_busy(ignore_pid):
        return "phone_busy", None
    elapsed = now.timestamp()
    if outbound_last and elapsed - outbound_last < cfg["outbound_cooldown_minutes"] * 60:
        return "outbound_cooldown", None
    dispatch = state.get("last_dispatch", {})
    last = dispatch.get("at", 0) if dispatch.get("id") != ignore_id else 0
    if max(last, native_last) and elapsed - max(last, native_last) < cfg["cooldown_minutes"] * 60:
        if mode == "normal" and allow_unanswered_bypass:
            return "", mode
        return "contact_cooldown", mode
    return "", mode


def native_checkin_allowed(home, now=None, store=None):
    """Keep the existing check-in away from sleep/wake windows and recent proactive sends."""
    store, now = store or Store(), now or local_now()
    try:
        cfg, state = store.config(), store.read()
        if cfg.get("enabled") is not True:
            return True
        if allowed_time(cfg, state, now) != "normal" or sleep_interval(cfg, state, now):
            return False
        if state.get("mute_until") and parse_until(state["mute_until"]) > now:
            return False
        due = state.get("sleep_followup_at")
        if due and parse_until(due) - timedelta(minutes=15) <= now < (
                parse_until(due) + timedelta(minutes=cfg["sleep_followup_grace_minutes"])):
            return False
        dispatch = state.get("last_dispatch", {})
        if now.timestamp() - dispatch.get("at", 0) < cfg["cooldown_minutes"] * 60:
            return False
        queued, recent = outbound_status(PHONE_QUEUE, now)
        return not (queued or voice_busy() or now.timestamp() - recent < cfg["outbound_cooldown_minutes"] * 60)
    except (OSError, ValueError, TypeError, KeyError):
        return False


def human_activity(home, now):
    owner = read_json(home / "assistant/config.json")
    with closing(open_readonly(home / "state.db")) as db:
        sessions = [row[0] for row in db.execute("""
            SELECT id FROM sessions WHERE parent_session_id IS NULL AND
              (source='feishu' AND user_id=? AND chat_type='dm' AND COALESCE(created_source,source)='feishu'
               OR source IN ('cli','desktop','tui','webui') AND COALESCE(created_source,source)=source)
              AND COALESCE(title,'') NOT LIKE '通话%' AND COALESCE(title,'') NOT LIKE 'a7670%'
            ORDER BY COALESCE(last_activity_at,started_at) DESC LIMIT 120""", (owner.get("sender_id"),))]
        if not sessions:
            return None, []
        placeholders = ",".join("?" for _ in sessions)
        rows = db.execute(f"""
            SELECT role, content, timestamp, session_id FROM messages
            WHERE session_id IN ({placeholders}) AND role IN ('user','assistant')
              AND (active IS NULL OR active=1) AND timestamp<=?
              AND (role='user' OR tool_calls IS NULL OR tool_calls IN ('[]',''))
            ORDER BY timestamp DESC, id DESC LIMIT 120""",
            (*sessions, now.timestamp() + 2)).fetchall()
    human = [row for row in rows if row[0] == "user" and row[1]]
    latest = human[0][2] if human else None
    current = human[0][3] if human else None
    excerpt = []
    for role, content, at, session in rows:
        if session != current or now.timestamp() - at > 36 * 3600:
            continue
        if isinstance(content, str) and content.startswith("["):
            try:
                parts = json.loads(content)
                if isinstance(parts, list):
                    content = " ".join(p["text"] for p in parts if isinstance(p, dict) and
                                       p.get("type") in {"text", "input_text"} and isinstance(p.get("text"), str))
            except ValueError:
                pass
        clean = short_text(content, 230)
        if clean:
            excerpt.append({"who": role, "minutes_ago": max(0, int((now.timestamp() - at) // 60)), "text": clean})
        if len(excerpt) == 8:
            break
    return latest, excerpt


def life_context():
    try:
        opener = build_opener(ProxyHandler({}))
        with opener.open("http://127.0.0.1:9120/api/v1/context", timeout=2) as response:
            data = json.loads(response.read(65536))
        return {key: short_text(data.get(key), 120) for key in ("activity", "location", "until")}
    except (OSError, ValueError, AttributeError):
        return {}


def resolve_vault_path(home):
    raw = ""
    env_file = home / ".env"
    try:
        for line in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            if key.strip() == "OBSIDIAN_VAULT_PATH":
                raw = value.strip()
                if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ("'", '"'):
                    raw = raw[1:-1]
                break
    except OSError:
        pass
    if not raw and home == HOME:
        raw = os.environ.get("OBSIDIAN_VAULT_PATH", "").strip()
    if raw:
        return Path(os.path.expanduser(raw))
    return home / "knowledge-vault"


def note_candidates(home, now, contacted):
    vault = resolve_vault_path(home)
    if not vault.is_dir():
        return []
    recent = []
    for directory, dirs, files in os.walk(vault):
        dirs[:] = [name for name in dirs if not name.startswith(".") and not any(
            part in name.casefold() for part in ("backup", "备份", "snapshot", "trash", "回收站"))]
        for name in files:
            path = Path(directory) / name
            if path.suffix.casefold() != ".md" or name.startswith(".") or any(
                    fragment in name.casefold() for fragment in (".bak", "backup", "备份")) or path.is_symlink():
                continue
            try:
                stamp = path.stat().st_mtime
            except OSError:
                continue
            if 0 <= now.timestamp() - stamp < 24 * 3600:
                note_id = hashlib.sha256(str(path.relative_to(vault)).encode()).hexdigest()[:16]
                if note_id not in contacted:
                    recent.append((stamp, path, note_id))
    result = []
    for _, path, note_id in nlargest(3, recent):
        try:
            with path.open(encoding="utf-8", errors="replace") as stream:
                body = stream.read(3500)
        except OSError:
            continue
        body = re.sub(r"\A---\s*\n.*?\n---\s*\n", "", body, count=1, flags=re.S)
        result.append({"key": note_id, "title": short_text(path.stem, 85), "text": short_text(body, 180)})
    return result


def sleep_dates(start, end):
    anchor = start.date() + timedelta(days=1) if start.hour >= 9 else start.date()
    return tuple(sorted({anchor.isoformat(), end.date().isoformat()}))


def schedule_chance(cfg, state, now, mode, latest, recent):
    followup = active_overrides(state, now, cfg["sleep_followup_grace_minutes"]).get("sleep_followup_at")
    today = now.date().isoformat()
    done = set(state.get("sleep_done_dates", []))
    if mode == "wake":
        wake_start, _, _ = wake_interval(cfg, state, now)
        if state.get("wake_sent_date") == today:
            return "wake_already_contacted", None
        if latest and latest >= (wake_start - timedelta(minutes=cfg["wake_activity_lookback_minutes"])).timestamp():
            return "owner_already_active", None
        return "", Chance(WAKE, (today,), voice=True)
    if followup and parse_until(followup) <= now and today not in done:
        return "", Chance(SLEEP, (today,), target=followup, voice=state.get("sleep_followup_voice", False))
    sleep = sleep_interval(cfg, state, now)
    if sleep:
        first, end, voice = sleep
        dates = sleep_dates(first, end)
        if done.intersection(dates) or set(state.get("sleep_sent_dates", [])).intersection(dates):
            return "sleep_already_handled", None
        if not latest or now.timestamp() - latest > cfg["sleep_activity_minutes"] * 60:
            return "owner_not_recently_active", None
        last_user = next((entry["text"] for entry in recent if entry["who"] == "user"), "")
        if FAREWELL.match(last_user):
            return "owner_said_goodnight", None
        return "", Chance(SLEEP, dates, voice=voice)
    if mode == "sleep":
        return "sleep_only", None
    return "", None


def routine_chance(cfg, state, now, latest, recent, life, notes):
    has_mood = any(entry["who"] == "user" and entry["minutes_ago"] <= 360 and MOOD.search(entry["text"])
                   for entry in recent)
    last = state.get("last_dispatch", {})
    silence = latest is not None and now.timestamp() - latest >= cfg["silent_hours_for_checkin"] * 3600
    unanswered = last.get("action") == "message" and latest and latest < last.get("at", 0)
    if has_mood or (silence and unanswered):
        return Chance("mood_care")
    if notes:
        return Chance("note_chat")
    if life.get("activity") and not silence:
        return Chance("life_chat")
    return Chance("miss_you")


def should_roll(cfg, chance, draw=random.random):
    if chance.target:
        return True
    prob = chance.probability if chance.probability is not None else cfg["probabilities"][chance.kind]
    return draw() < prob


def validate_decision(raw, chance):
    if not isinstance(raw, dict) or set(raw) != {"action", "reason_kind", "emotion", "message_text", "call_task"}:
        raise ValueError("invalid decision fields")
    action, reason, emotion = raw["action"], raw["reason_kind"], raw["emotion"]
    allowed = (chance.kind,) if chance.kind in {SLEEP, WAKE} else (chance.kind, "mood_care")
    if action not in ("skip", "message", "call") or reason not in allowed or emotion not in EMOTIONS:
        raise ValueError("invalid decision category")
    if action == "skip":
        if raw["message_text"] is not None or raw["call_task"] is not None:
            raise ValueError("skip cannot carry a delivery")
        return raw
    call_required = chance.voice or emotion in STRONG or chance.kind == UNANSWERED
    if action == "message":
        clean = short_text(raw["message_text"], 220)
        if call_required or raw["call_task"] is not None or not clean or any(
                character in clean for character in ("@", "<", ">")):
            raise ValueError("message violates routing or content constraints")
        return {**raw, "message_text": clean}
    if chance.kind == UNANSWERED and emotion not in STRONG:
        raise ValueError("unanswered escalation call requires worried/upset/blue emotion")
    if not (call_required or reason == SLEEP) or raw["message_text"] is not None:
        raise ValueError("call violates emotion routing")
    task = raw["call_task"]
    if not isinstance(task, dict) or set(task) != {"goal", "known_facts", "constraints", "end_when"}:
        raise ValueError("invalid call card")
    goal = short_text(task["goal"], 130)
    if not goal:
        raise ValueError("missing call goal")
    card = {"goal": goal}
    for key in ("known_facts", "constraints", "end_when"):
        items = task[key]
        if not isinstance(items, list) or len(items) > 3 or any(not isinstance(x, str) or not x.strip() for x in items):
            raise ValueError("invalid call card list")
        limit = 1 if key == "constraints" else 2
        card[key] = [short_text(x, 50) for x in items[:limit]]
    card["constraints"].append(PHONE_MARKER)
    card["end_when"].append("对方提出结束或表明已完成就收尾。")
    if len(json.dumps(card, ensure_ascii=False, separators=(",", ":"))) > 600:
        raise ValueError("call card exceeds native queue wire limit")
    return {**raw, "call_task": card}


def owner_number(path):
    for line in path.read_text(encoding="utf-8").splitlines():
        name, sep, value = line.partition("=")
        if sep and name.strip() == "A7670_TRUSTED_CALLER":
            parts = shlex.split(value, comments=True)
            if len(parts) == 1 and re.fullmatch(r"\+?[0-9]{7,15}", parts[0]):
                return parts[0]
            break
    raise ValueError("trusted caller unavailable")


def question(chance, now, latest, recent, life, notes, cfg, state, *, unanswered=None):
    payload = {
        "now_shanghai": now.isoformat(), "chance": chance.kind, "voice_required": chance.voice,
        "agreed_followup": bool(chance.target),
        "minutes_since_owner": None if latest is None else max(0, round((now.timestamp() - latest) / 60)),
        "recent_dialogue_newest_first": recent, "life": life,
        "notes": [{k: v for k, v in item.items() if k != "key"} for item in notes],
        "schedule": {k: v for k, v in active_overrides(state, now, cfg["sleep_followup_grace_minutes"]).items()
                     if k != "note"},
    }
    if unanswered:
        payload["unanswered_feishu"] = {
            "elapsed_minutes": unanswered["elapsed_minutes"],
            "reason": unanswered["reason"],
            "source": unanswered["source"],
            "text_excerpt": unanswered["text_excerpt"],
        }
    return payload


def hermes_worker(home, arguments, data, timeout):
    # Use the installed phone/Hermes Python line without importing Hermes at idle.
    launcher = home.parent / ".local/bin/hermes"
    runtime = subprocess.run([str(launcher), "--print-runtime-command"], capture_output=True,
                             check=True, timeout=8, text=True)
    python = json.loads(runtime.stdout)[0]
    try:
        completed = subprocess.run([python, str(Path(__file__).with_name("native.py")), *arguments],
                                   input=json.dumps(data, ensure_ascii=False), text=True, capture_output=True,
                                   timeout=timeout, check=False, env={**os.environ, "HERMES_HOME": str(home)})
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("Hermes worker timed out") from exc
    if completed.returncode:
        raise RuntimeError("Hermes " + arguments[0] + " worker failed (" + str(completed.returncode) + ")")
    return json.loads(completed.stdout)


def run(*, dry_run, force_eval, home=HOME, store=None, queue=PHONE_QUEUE, clock=local_now,
        evaluate=None, deliver=None):
    store = store or Store()
    evaluate = evaluate or (lambda payload: hermes_worker(home, ["decision"], payload, 48))
    deliver = deliver or (lambda payload: hermes_worker(home, ["message"], payload, 28))
    now, cfg, state = clock(), store.config(), store.read()
    blocked, mode = eligibility(home, queue, cfg, state, now)
    latest, recent = None, []
    unanswered = None
    if blocked == "contact_cooldown" and mode == "normal":
        latest, recent = human_activity(home, now)
        unanswered = unanswered_feishu_candidate(home, cfg, state, now, latest)
        if unanswered:
            blocked = ""
    if blocked and not force_eval:
        return {"result": blocked, "model_called": False}
    if latest is None and not recent:
        latest, recent = human_activity(home, now)
    if unanswered is None and mode == "normal":
        unanswered = unanswered_feishu_candidate(home, cfg, state, now, latest)
    reason, chance = schedule_chance(cfg, state, now, mode, latest, recent) if mode else (blocked, None)
    if reason and not force_eval:
        return {"result": reason, "model_called": False}
    life = life_context()
    sleeping = bool(ASLEEP.search(life.get("activity", "")))
    notes = note_candidates(home, now, state.get("contacted_notes", {}))
    if chance is None and unanswered is not None and mode == "normal":
        chance = Chance(UNANSWERED, voice=False, probability=unanswered["probability"])
    chance = chance or routine_chance(cfg, state, now, latest, recent, life, notes)
    if sleeping and chance.kind not in {WAKE, "mood_care", UNANSWERED} and not chance.target and not force_eval:
        return {"result": "halna_asleep", "model_called": False}
    hit = should_roll(cfg, chance)
    if not hit and not force_eval:
        return {"result": "probability_skip", "reason_kind": chance.kind, "model_called": False}
    decision = validate_decision(
        evaluate(question(chance, now, latest, recent, life, notes, cfg, state,
                          unanswered=unanswered if chance.kind == UNANSWERED else None)),
        chance,
    )
    summary = {key: decision[key] for key in ("action", "reason_kind", "emotion")}
    if sleeping and chance.kind in {"mood_care", UNANSWERED} and decision["action"] != "skip" and decision["emotion"] != "worried":
        return {"result": "halna_asleep", "model_called": True, "decision": summary}
    if (not dry_run and chance.kind in ROUTINE and decision["action"] == "call" and
            "last_routine_call_owner_at" in state and state["last_routine_call_owner_at"] == latest):
        return {"result": "prior_call_same_context", "model_called": True}
    if dry_run:
        return {"result": "dry_run", "gate": blocked or reason or ("eligible" if hit else "probability_skip"),
                "model_called": True, "model": "gpt-6.2-sol", "reasoning": "low", "decision": summary}

    with store.locked():
        current, current_cfg, current_time = store.read(), store.config(), clock()
        is_unanswered = chance.kind == UNANSWERED
        blocked, new_mode = eligibility(home, queue, current_cfg, current, current_time,
                                        allow_unanswered_bypass=is_unanswered)
        if blocked:
            return {"result": blocked, "model_called": True}
        if cfg != current_cfg or state.get("schedule_revision") != current.get("schedule_revision"):
            return {"result": "schedule_changed", "model_called": True}
        latest_now, recent_now = human_activity(home, current_time)
        reason, current_chance = schedule_chance(cfg, current, current_time, new_mode, latest_now, recent_now)
        if reason or latest_now != latest or (current_chance != chance if chance.kind in {SLEEP, WAKE} else current_chance):
            return {"result": reason or "context_changed", "model_called": True}
        if is_unanswered:
            still_unanswered = unanswered_feishu_candidate(home, current_cfg, current, current_time, latest_now)
            if not still_unanswered or still_unanswered["sent_at"] != unanswered["sent_at"]:
                return {"result": "context_changed", "model_called": True}
        if decision["action"] == "skip":
            if chance.target:
                current.pop("sleep_followup_at", None)
                current.pop("sleep_followup_voice", None)
                store.save(current)
            return {"result": "model_skip", "model_called": True}

        identifier = current_time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(8)
        current["last_dispatch"] = {
            "id": identifier, "at": current_time.timestamp(), "action": decision["action"],
            "reason_kind": decision["reason_kind"], "expires_at": current_time.timestamp() + 600,
            "schedule_revision": current.get("schedule_revision"), "sleep_dates": list(chance.dates),
            "followup": chance.target, "latest_owner_at": latest_now,
            "unanswered_escalation": is_unanswered,
            "unanswered_sent_at": unanswered["sent_at"] if is_unanswered and unanswered else None,
        }
        if chance.target:
            current.pop("sleep_followup_at", None)
            current.pop("sleep_followup_voice", None)
        if chance.kind == WAKE:
            current["wake_sent_date"] = chance.dates[0]
        elif chance.kind == SLEEP and not chance.target:
            current["sleep_sent_dates"] = list(chance.dates)
        if decision["reason_kind"] == "note_chat" and notes:
            current["contacted_notes"] = {key: stamp for key, stamp in state.get("contacted_notes", {}).items()
                                          if current_time.timestamp() - stamp < 86400}
            current["contacted_notes"].update({item["key"]: current_time.timestamp() for item in notes})
        if decision["action"] == "call":
            if chance.kind in ROUTINE:
                current["last_routine_call_owner_at"] = latest_now
            if is_unanswered and isinstance(current.get("last_proactive_feishu"), dict):
                current["last_proactive_feishu"]["escalated_at"] = current_time.timestamp()
            number = owner_number(PHONE_ENV)
            card = decision["call_task"]
            record = {"id": identifier, "status": "queued", "number": number, "contact_name": "",
                      "reason": json.dumps(card, ensure_ascii=False, separators=(",", ":")),
                      "task": card, "created_at": current_time.isoformat(), "source": PROACTIVE_SOURCE,
                      "no_background": True}
            with lock(queue / ".halna-phone.lock"):
                if outbound_status(queue, current_time)[0] or voice_busy():
                    return {"result": "phone_busy", "model_called": True}
                store.save(current)
                atomic_json(queue / (identifier + ".json"), record)
            return {"result": "call_queued", "model_called": True, "decision": summary}
        store.save(current)

    sent = deliver({"id": identifier, "text": decision["message_text"]})
    if sent.get("sent"):
        store.record_proactive_feishu(
            sent_at=current_time.timestamp(),
            text_excerpt=decision["message_text"],
            reason=decision["reason_kind"],
            source="halna_proactive_call",
            message_id=identifier,
        )
    return {"result": "message_sent" if sent.get("sent") else "message_suppressed",
            "model_called": True, "decision": summary}


def reservation_allowed(home, queue, store, identifier, action, *, ignore_pid=None, now=None):
    cfg, state, now = store.config(), store.read(), now or local_now()
    reservation = state.get("last_dispatch", {})
    if (reservation.get("id") != identifier or reservation.get("action") != action or
            reservation.get("schedule_revision") != state.get("schedule_revision") or
            now.timestamp() >= reservation.get("expires_at", 0)):
        return False
    unanswered_esc = bool(reservation.get("unanswered_escalation"))
    blocked, mode = eligibility(home, queue, cfg, state, now, ignore_id=identifier, ignore_pid=ignore_pid,
                                allow_unanswered_bypass=unanswered_esc)
    if blocked:
        return False
    kind = reservation["reason_kind"]
    if kind == WAKE and mode != "wake":
        return False
    if kind == SLEEP and not reservation.get("followup") and not sleep_interval(cfg, state, now):
        return False
    if kind not in {WAKE, SLEEP} and mode != "normal":
        return False
    latest, _ = human_activity(home, now)
    if latest != reservation.get("latest_owner_at"):
        return False
    if unanswered_esc and reservation.get("unanswered_sent_at"):
        phone_at = latest_owner_phone_activity(home, env_path=PHONE_ENV, now=now)
        if phone_at is not None and float(phone_at) > float(reservation["unanswered_sent_at"]):
            return False
    return True


def status(home=HOME, store=None, queue=PHONE_QUEUE, now=None):
    store, now = store or Store(), now or local_now()
    cfg, state = store.config(), store.read()
    controls, pending, native_last = native_checkin(home, now)
    queued, last_call = outbound_status(queue, now)
    last_contact = max(native_last, state.get("last_dispatch", {}).get("at", 0))
    cooldowns = {}
    for key, stamp, minutes in (("contact_until", last_contact, cfg["cooldown_minutes"]),
                                ("outbound_until", last_call, cfg["outbound_cooldown_minutes"])):
        if stamp and (end := stamp + minutes * 60) > now.timestamp():
            cooldowns[key] = datetime.fromtimestamp(end, now.tzinfo).isoformat()
    return {"enabled": cfg.get("enabled") is True, "timezone": cfg["timezone"], "now": now.isoformat(),
            "defaults": {key: cfg[key] for key in ("hard_quiet", "do_not_disturb", "wake_window", "sleep_window")},
            "overrides": active_overrides(state, now, cfg["sleep_followup_grace_minutes"]),
            "cooldowns": cooldowns, "assistant_paused_or_snoozed": bool(is_paused(controls, now)),
            "native_checkin_pending": pending, "phone_busy": queued or voice_busy()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--force-eval", action="store_true")
    options = parser.parse_args()
    if options.force_eval and not options.dry_run:
        parser.error("--force-eval requires --dry-run")
    started = time.monotonic()
    try:
        if options.dry_run:
            result = run(dry_run=True, force_eval=options.force_eval)
        else:
            try:
                with lock(ROOT / "run.lock", nonblocking=True):
                    result = run(dry_run=False, force_eval=False)
            except BlockingIOError:
                result = {"result": "scheduler_busy", "model_called": False}
        result["elapsed_ms"] = round(1000 * (time.monotonic() - started))
        print(json.dumps(result, ensure_ascii=False))
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as exc:
        # Do not leak diagnostics that can contain secret literals or private input.
        print(json.dumps({"result": "failed_closed", "error_type": type(exc).__name__}))
        if options.dry_run:
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
