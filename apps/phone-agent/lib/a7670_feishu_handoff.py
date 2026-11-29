"""Dispatch owner phone tasks to a detached worker and deliver to the normal Feishu DM."""
from __future__ import annotations

from contextlib import closing, contextmanager
from datetime import datetime
import fcntl
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
import uuid

HERMES_HOME = Path.home() / ".hermes"
CALL_STATE = Path.home() / ".local/state/a7670-call-mode"
ROOT = CALL_STATE / "feishu-handoffs"
def _resolve_python() -> Path:
    override = os.environ.get("HALNA_PYTHON", "").strip()
    if override and Path(override).is_file():
        return Path(override)
    candidates = sorted((HERMES_HOME / "tools").glob("python-*/bin/python3"))
    if candidates:
        return candidates[-1]
    return Path(sys.executable)


PYTHON = _resolve_python()
FRIEND_PREFIX = "a7670-friend-v1-"
TASK_RULES = """你是 Halna，正在处理伴侣通过受信任电话明确交代的事项。语音转写可能有同音字错误，
结合上下文谨慎理解。不确定且会显著改变结果时，在结尾说明需要确认。完成所有安全、可逆、
在授权范围内的工作。不得自行发消息、购物、付款、删除资料或执行其他不可逆操作。
也不要借助工具、浏览器、终端或子任务执行这些操作。这类步骤只准备草稿并说明。
发送最终答复由外部程序负责，请用自然的飞书私聊口吻给伴侣写好答复。首段简短说清结果、
未完成的部分或阻塞，再写必要细节和产物路径。不要假装完成未完成的事。"""


def _write(path, record):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                     prefix=".receipt-", delete=False) as target:
        temporary = Path(target.name)
        try:
            json.dump(record, target, ensure_ascii=False)
            target.write("\n")
            target.flush()
            os.fsync(target.fileno())
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def _finish(path, record, status, summary, delivered=False, mirrored=False):
    record.update(status=status, summary=summary, delivered_to_feishu=delivered,
                  mirrored_to_feishu_session=mirrored,
                  completed_at=datetime.now().astimezone().isoformat(timespec="seconds"))
    _write(path, record)


def _launch(path, timeout):
    # A new POSIX session alone would still be inside the listener's systemd cgroup.
    # The detached user unit owns the worker even if the Rust listener exits.
    environment = {**os.environ, "XDG_RUNTIME_DIR": str(Path("/run/user") / str(os.getuid()))}
    environment.pop("DBUS_SESSION_BUS_ADDRESS", None)
    command = [
        "/usr/bin/systemd-run", "--user", "--quiet", "--collect", f"--unit=halna-phone-handoff-{path.stem}",
        "--property=Type=exec", "--property=UMask=0077", "--property=NoNewPrivileges=yes",
        "--property=ProtectSystem=strict", "--property=ProtectHome=read-only",
        f"--property=ReadWritePaths={HERMES_HOME} {CALL_STATE}",
        f"--property=ReadOnlyPaths=-{CALL_STATE / 'outbound'}",
        "--property=StandardOutput=null", "--property=StandardError=null",
        "--property=UnsetEnvironment=HERMES_EPHEMERAL_SYSTEM_PROMPT HERMES_YOLO_MODE HERMES_INTERACTIVE",
        f"--property=RuntimeMaxSec={timeout + 150}", f"--setenv=HERMES_HOME={HERMES_HOME}",
        f"--setenv=TMPDIR={path.parent}", "--setenv=PYTHONDONTWRITEBYTECODE=1",
        "--setenv=HERMES_DISABLE_LAZY_INSTALLS=1", "--setenv=HALNA_PHONE_FRONTEND=1",
        "--setenv=HALNA_PHONE_OWNER=0", "--setenv=HERMES_SINGLE_QUERY_SESSION=1",
        "--setenv=HALNA_PHONE_FEISHU_WORKER=1",
        "--setenv=HERMES_SESSION_SOURCE=tool", "--setenv=HERMES_SESSION_SOURCE_EXPLICIT=1",
        "--setenv=HERMES_EXEC_ASK=1",
        str(PYTHON), str(Path(__file__).resolve()), str(path),
    ]
    with subprocess.Popen(command, env=environment, start_new_session=True, stdin=subprocess.DEVNULL,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as process:
        try:
            if process.wait(timeout=5):
                raise RuntimeError("background unit admission failed")
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
            raise


def dispatch(call_id, phone_session, transcript, task, *, timeout=1800, max_turns=80):
    if phone_session.startswith(FRIEND_PREFIX) or not re.fullmatch(r"[0-9a-f]{32}", call_id):
        raise PermissionError("authenticated owner call required")
    directory = ROOT / call_id
    for parent in (ROOT, directory):
        parent.mkdir(mode=0o700, exist_ok=True)
        parent.chmod(0o700)
    identifier = uuid.uuid4().hex
    path = directory / (identifier + ".json")
    record = {
        "id": identifier, "call_id": call_id, "phone_session": phone_session, "status": "queued",
        "caller_transcript": transcript, "task": task, "timeout": timeout, "max_turns": max_turns,
        "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "summary": "", "completed_at": None, "delivered_to_feishu": False,
    }
    _write(path, record)
    try:
        _launch(path, timeout)
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        with _record_lock(path) as current:
            if current["status"] == "queued":
                _finish(path, current, "failed", "后台任务未能启动。")
    return path


def execute_task(record):
    from halna_proactive import native

    native.boot()
    from hermes_cli.config import load_config
    from hermes_cli.plugins import discover_plugins
    from hermes_cli.runtime_provider import resolve_runtime_provider
    from hermes_cli.tools_config import _get_platform_tools
    from hermes_constants import parse_reasoning_effort
    from hermes_state import SessionDB
    from run_agent import AIAgent
    from tools.mcp_oauth import suppress_interactive_oauth
    from tools.mcp_tool_discovery import discover_mcp_tools

    # Use the configured Feishu toolsets in a local one-shot agent. The phone
    # process's zero-tool setting and the gateway's chat router never own this turn.
    discover_plugins()
    toolsets = sorted(_get_platform_tools(load_config(), "feishu"))
    if not toolsets:
        raise RuntimeError("owner Feishu tools unavailable")
    with suppress_interactive_oauth():
        discover_mcp_tools(allowed_mcp_names=toolsets)
    model = "gpt-6.2-sol"
    runtime = resolve_runtime_provider(requested="openai-codex", target_model=model)
    if runtime["provider"] != "openai-codex":
        raise RuntimeError("requested Codex provider unavailable")
    workspace = HERMES_HOME / "assistant/calls/native-cli"
    workspace.mkdir(parents=True, exist_ok=True)
    prompt = f"电话转写：{record['caller_transcript']}\n登记任务：{record['task']}"
    with closing(SessionDB(HERMES_HOME / "state.db")) as db, closing(AIAgent(
        model=model, provider=runtime["provider"], api_mode=runtime["api_mode"],
        api_key=runtime.get("api_key"), base_url=runtime.get("base_url"),
        credential_pool=runtime.get("credential_pool"), requested_provider="openai-codex",
        reasoning_config=parse_reasoning_effort("high"), enabled_toolsets=toolsets,
        max_iterations=record["max_turns"], run_budget_seconds=record["timeout"],
        ephemeral_system_prompt=TASK_RULES, checkpoints_enabled=True, load_soul_identity=True,
        fallback_model={}, skip_background_review=True, quiet_mode=True, platform="cli",
        session_db=db, cwd=str(workspace),
    )) as agent:
        if not agent.valid_tool_names:
            raise RuntimeError("worker initialized with zero tools")
        outcome = agent.run_conversation(user_message=prompt)
    reply = str(outcome.get("final_response") or "").strip()
    if outcome.get("failed") or outcome.get("interrupted") or not reply:
        raise RuntimeError("worker turn did not complete")
    return reply


def owner_route():
    from halna_proactive.state import read_json

    cfg = read_json(HERMES_HOME / "assistant/config.json")
    if cfg.get("platform") != "feishu" or not cfg.get("sender_id") or not str(cfg.get("deliver")).startswith("feishu:"):
        raise RuntimeError("owner Feishu configuration unavailable")
    return str(cfg["sender_id"]), cfg["deliver"]


def deliver_result(identifier, text, owner):
    from halna_proactive import native

    native.boot()
    result = native.send_owner_feishu_text(identifier, text, allowed=lambda: owner_route() == owner)
    if result is None:
        raise RuntimeError("owner Feishu configuration changed")
    chat, response = result
    return chat if chat.startswith("oc_") else (response.get("data") or {}).get("chat_id")


def mirror_result(chat, text, owner):
    from gateway.config import Platform, load_gateway_config
    from gateway.mirror import mirror_to_session
    from gateway.session import SessionSource, SessionStore

    if not chat or not re.fullmatch(r"oc_[A-Za-z0-9_-]+", chat):
        return False
    sender, destination = owner
    if destination not in ("feishu:" + chat, "feishu:" + sender) or owner_route() != owner:
        return False
    database = (HERMES_HOME / "state.db").as_uri()
    with closing(sqlite3.connect(database + "?mode=ro", uri=True)) as db:
        row = db.execute(
            "SELECT id FROM sessions WHERE source='feishu' AND COALESCE(created_source,source)='feishu' "
            "AND user_id=? AND chat_id=? AND chat_type='dm' AND COALESCE(thread_id,'')='' "
            "AND ended_at IS NULL AND session_key IS NOT NULL "
            "ORDER BY COALESCE(last_activity_at,started_at) DESC, started_at DESC LIMIT 1",
            (sender, chat),
        ).fetchone()
    if row:
        session_id = row[0]
    else:
        store = SessionStore(HERMES_HOME / "sessions", load_gateway_config(strict=True))
        try:
            source = SessionSource(platform=Platform.FEISHU, chat_id=chat, chat_type="dm", user_id=sender)
            session_id = store.get_or_create_session(source, touch_activity=False).session_id
        finally:
            store.close_all_db_handles()
    return mirror_to_session("feishu", chat, text, source_label="phone_feishu_handoff", session_id=session_id)


def _process(path, record):
    failed = "刚才电话里交代的事我没能处理完，可以在飞书里接着说。"
    try:
        owner = owner_route()
    except Exception:
        _finish(path, record, "failed", failed)
        return
    try:
        result = execute_task(record)
        status = "completed"
        summary = " ".join(result.split())[:360]
    except (Exception, SystemExit):
        status = "failed"
        result = summary = failed

    delivered = mirrored = False
    try:
        chat = deliver_result(record["id"], result, owner)
        delivered = True
        mirrored = mirror_result(chat, result, owner)
    except (Exception, SystemExit):
        pass
    _finish(path, record, status if mirrored else "failed", summary, delivered, mirrored)


@contextmanager
def _record_lock(path):
    # Lock a stable inode since the receipt itself is atomically replaced.
    fd = os.open(path.with_suffix(".lock"), os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(fd, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield json.loads(path.read_text(encoding="utf-8"))


def run_worker(path):
    path = path.resolve(strict=True)
    if (path.parent.parent != ROOT.resolve() or not re.fullmatch(r"[0-9a-f]{32}\.json", path.name)
            or not re.fullmatch(r"[0-9a-f]{32}", path.parent.name)):
        raise PermissionError("invalid phone handoff record")
    with _record_lock(path) as record:
        if (record["id"] != path.stem or record["call_id"] != path.parent.name
                or record["phone_session"].startswith(FRIEND_PREFIX)):
            raise PermissionError("invalid owner handoff")
        if record["status"] != "queued":
            return
        record["status"] = "running"
        _write(path, record)
    _process(path, record)


def main(path):
    sys.path.insert(0, str(HERMES_HOME / "plugins"))
    logging.disable(logging.CRITICAL)
    run_worker(path)


if __name__ == "__main__":
    main(Path(sys.argv[1]))
