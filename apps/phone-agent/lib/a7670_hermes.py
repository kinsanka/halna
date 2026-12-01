"""Persistent native Hermes phone turns and detached, cancellable previews."""
from __future__ import annotations

import copy
from contextlib import closing
import queue
import re
import sqlite3
import threading
import time
import unicodedata
from pathlib import Path

from a7670_duplex import Cancellation


import difflib

_TRAIL_PUNCT = "。！？.!?，,、…~"
_INNER_PUNCT_RE = re.compile(r"[，,、；;：:\s]+")
_TRAIL_FILLER_RE = re.compile(r"[啊呀呢吧嘛哦哈嗯啦哟]+$")
_NEG_CHARS = ("不", "没", "别", "非", "无", "勿", "莫")
_NEG_PAUSE_RE = re.compile(r"[不没别非无勿莫][，,、\s]")
_NUM_TOKENS_RE = re.compile(r"[0-9零〇一二两三四五六七八九十百千万半]+")


def comparable(text):
    # Preserve internal punctuation ("不，吃" is different from "不吃").
    return unicodedata.normalize("NFC", text).strip().rstrip(_TRAIL_PUNCT).strip()


def preview_compatible(preview_text, final_text):
    # Compare only the newly-spoken tail when a shared multi-line prefix exists,
    # so long accumulated `pending` text never masks a truncated final clause.
    plines = [ln for ln in unicodedata.normalize("NFC", preview_text).splitlines() if ln.strip()]
    flines = [ln for ln in unicodedata.normalize("NFC", final_text).splitlines() if ln.strip()]
    if len(plines) > 1 and len(flines) > 1:
        shared = 0
        while shared < len(plines) - 1 and shared < len(flines) - 1 and plines[shared] == flines[shared]:
            shared += 1
        if shared:
            preview_text = "\n".join(plines[shared:])
            final_text = "\n".join(flines[shared:])
    a = comparable(preview_text)
    b = comparable(final_text)
    if not a or not b:
        return a == b
    if a == b:
        return True
    # Reject any negation change or negation-pause flip ("不，吃" vs "不吃").
    if any(a.count(c) != b.count(c) for c in _NEG_CHARS):
        return False
    if bool(_NEG_PAUSE_RE.search(a)) != bool(_NEG_PAUSE_RE.search(b)):
        return False
    # Reject any numeric/date/time change ("就是十" vs "就是11月30号的早上9点").
    if _NUM_TOKENS_RE.findall(a) != _NUM_TOKENS_RE.findall(b):
        return False
    sa = _TRAIL_FILLER_RE.sub("", _INNER_PUNCT_RE.sub("", a))
    sb = _TRAIL_FILLER_RE.sub("", _INNER_PUNCT_RE.sub("", b))
    if not sa or not sb:
        return False
    if sa == sb:
        return True
    # Never accept a preview if the caller kept speaking meaningfully past it.
    if len(sb) > len(sa) + 1:
        return False
    if min(len(sa), len(sb)) >= 6 and difflib.SequenceMatcher(None, sa, sb).ratio() >= 0.92:
        return True
    return False



def protect_public_agent(agent):
    """Keep owner files/plugins excluded after compaction, including preview forks."""
    native_builder = agent._build_system_prompt
    def public_builder(system_message=None):
        agent.skip_context_files = True
        agent.load_soul_identity = False
        agent._memory_store = None
        agent._memory_manager = None
        agent._memory_enabled = agent._user_profile_enabled = False
        agent._plugin_system_prompt_sections_snapshot = ()
        agent._auto_load_skills_result = ("", [], [])
        agent._auto_load_skills_resolved = True
        return native_builder(system_message)
    agent.skip_background_review = True
    agent._build_system_prompt = public_builder
    # Apply the same exclusion before a cached prompt can be reused.
    public_builder()


class NativeRun:
    def __init__(self, invoke, agent, prompt, history, context, log, preview=False):
        self.agent, self.prompt, self.history = agent, prompt, history
        self.context, self.preview = context, preview
        self.token = Cancellation()
        self.done = threading.Event()
        self.events = queue.Queue()
        self.result = None
        self.error = None
        self.started = time.monotonic()
        self.first_text = None
        self.log = log
        self._invoke = invoke
        self.thread = threading.Thread(target=self._work, daemon=True, name="phone-hermes-native")

    def start(self):
        self.thread.start()
        return self

    def _delta(self, text):
        if not text or self.token.is_set():
            return
        if self.first_text is None:
            self.first_text = time.monotonic() - self.started
            self.log(f"hermes {'preview' if self.preview else 'native'} first token={self.first_text:.3f}s")
        self.events.put(str(text))

    def _work(self):
        try:
            self.result = self._invoke(self)
            if self.result.get("failed") or self.result.get("interrupted"):
                if not self.token.is_set():
                    raise RuntimeError("native Hermes turn failed or interrupted")
            elif self.first_text is None and self.result.get("final_response"):
                self._delta(self.result["final_response"])
        except BaseException as exc:
            self.error = exc
        finally:
            self.done.set()
            self.events.put(None)

    def cancel(self, reason="preview superseded"):
        self.token.cancel(reason)

    def stream(self, cancellation=None):
        hook = cancellation.add(lambda: self.cancel("caller speech")) if cancellation else None
        if cancellation is not None:
            cancellation.submitted = True
        try:
            while True:
                if self.token.is_set() or (cancellation is not None and cancellation.is_set()):
                    return
                try:
                    item = self.events.get(timeout=.1)
                except queue.Empty:
                    continue
                if item is None:
                    break
                yield item
            if self.error and not self.token.is_set():
                raise RuntimeError(f"native Hermes failed: {type(self.error).__name__}") from self.error
        finally:
            if hook is not None:
                cancellation.remove(hook)


def resolve_phone_session(home, session, display_title=None):
    """Find the display title first, then the original key for old histories."""
    database = Path(home) / "state.db"
    if not database.exists():
        return None
    with closing(sqlite3.connect(f"file:{database}?mode=ro", uri=True)) as db:
        for title in dict.fromkeys((display_title or session, session)):
            row = db.execute("SELECT id FROM sessions WHERE title=? ORDER BY rowid DESC LIMIT 1",
                             (title,)).fetchone()
            if row:
                return row[0]
    return None


def disable_phone_tool_search():
    """Only this short-lived phone worker; never change another profile or gateway settings."""
    from tools import tool_search
    settings = tool_search.ToolSearchConfig.from_raw({"enabled": "off"})
    tool_search.load_config = tool_search.load_config_readonly = lambda: settings


def load_feishu_bridge_context(home):
    """Best-effort <5ms local SQLite read of recent 24h owner Feishu DM turns (never friend mode)."""
    try:
        import sys
        plugins = str(Path(home) / "plugins")
        if plugins not in sys.path:
            sys.path.insert(0, plugins)
        from halna_proactive.context_bridge import build_feishu_context_for_phone
        return build_feishu_context_for_phone(Path(home))
    except Exception:
        return ""


def require_no_phone_tools(agent):
    if agent.tools or agent.valid_tool_names:
        raise RuntimeError("phone frontend must have zero tools")


class NativeEngine:
    """One local agent per phone worker; restore only its titled SQLite conversation."""
    def __init__(self, home, workspace, session, model, reasoning, rules, log, friend_mode=False,
                 display_title=None):
        import os
        if friend_mode and not session.startswith("a7670-friend-v1-"):
            raise RuntimeError("friend calls require an isolated session")
        friend_mode = friend_mode or session.startswith("a7670-friend-v1-")
        self.friend_mode = friend_mode
        self.feishu_stream_managed = False
        os.environ.pop("HALNA_PHONE_FEISHU_STREAM_MANAGED", None)
        os.environ["HERMES_HOME"] = str(home)
        os.environ["HALNA_PHONE_FRONTEND"] = "1"
        os.environ["HALNA_PHONE_OWNER"] = "0" if friend_mode else "1"
        os.environ["HERMES_EPHEMERAL_SYSTEM_PROMPT"] = rules
        Path(workspace).mkdir(parents=True, exist_ok=True)
        os.chdir(workspace)
        from agent.interrupt_compat import request_hard_interrupt
        from hermes_cli.runtime_provider import resolve_runtime_provider
        from hermes_constants import parse_reasoning_effort
        from hermes_state import SessionDB
        from run_agent import AIAgent
        self.interrupt = request_hard_interrupt
        self.rules, self.log = rules, log
        self.session, self.home = session, Path(home)
        self.title = display_title or session
        self.lock = threading.RLock()
        self.active = None
        self.revision = 0
        self.next_preview = None
        self.preview_agent = None
        self.preview_runs = []
        self.preview_lock = threading.Lock()
        resolved = resolve_phone_session(self.home, session, self.title)
        # New Hermes CLI is a gateway proxy, not an in-process agent. Keep streaming,
        # interrupt and preview local without applying any gateway launch overrides.
        disable_phone_tool_search()
        runtime = resolve_runtime_provider(requested="openai-codex", target_model=model)
        self.db = SessionDB(self.home / "state.db")
        self.agent = None
        try:
            self.history = self.db.get_messages_as_conversation(
                resolved, include_ancestors=True, repair_alternation=True, include_row_ids=True
            ) if resolved else []
            self.agent = AIAgent(
                model=model, provider=runtime["provider"], api_mode=runtime["api_mode"],
                api_key=runtime.get("api_key"), base_url=runtime.get("base_url"),
                credential_pool=runtime.get("credential_pool"), requested_provider="openai-codex",
                max_iterations=1, run_budget_seconds=90, enabled_toolsets=["no_mcp"],
                quiet_mode=True, platform="cli", session_id=resolved, session_db=self.db,
                reasoning_config=parse_reasoning_effort(reasoning), ephemeral_system_prompt=self._overlay(""),
                skip_context_files=friend_mode, load_soul_identity=not friend_mode,
                skip_memory=friend_mode, skip_background_review=True, cwd=str(workspace),
            )
            self.agent._end_session_on_close = False
            self.agent._skip_mcp_refresh = True
            self.agent.suppress_status_output = True
            require_no_phone_tools(self.agent)
            if friend_mode:
                protect_public_agent(self.agent)
            self.agent._cached_system_prompt = self.agent._build_system_prompt()
            prompt = self.agent._cached_system_prompt
            if not friend_mode and not all(word in prompt for word in ("HALNA", "INFP", "Canonical Shared History")):
                raise RuntimeError("native phone persona or memory missing")
            if friend_mode and any(word in prompt for word in ("Canonical Shared History", "INFP", "knowledge-vault", "Obsidian Vault")):
                raise RuntimeError("owner context leaked into friend conversation")
        except BaseException:
            if self.agent is not None:
                self.agent.close()
            self.db.close()
            raise

    def _overlay(self, context):
        return f"{self.rules}\n{context}" if context else self.rules

    def enable_feishu_stream(self):
        import os
        if self.friend_mode:
            raise PermissionError("friend calls cannot use the Feishu stream")
        self.feishu_stream_managed = True
        os.environ["HALNA_PHONE_FEISHU_STREAM_MANAGED"] = "1"

    def _preview_wire_prompt(self, prompt):
        if self.friend_mode:
            return prompt
        live_feishu = load_feishu_bridge_context(self.home)
        return f"{prompt}\n\n{live_feishu}" if live_feishu else prompt

    def _invoke(self, run):
        lock = self.preview_lock if run.preview else self.lock
        with lock:
            if run.token.is_set():
                return {"interrupted": True}
            agent = run.agent
            require_no_phone_tools(agent)
            if not run.preview:
                run.history = copy.deepcopy(self.history)
            wire_prompt = run.prompt
            if run.preview and not self.feishu_stream_managed:
                # Legacy opt-out: detached forks do not run pre_llm_call.
                wire_prompt = self._preview_wire_prompt(wire_prompt)
            additions = (run.context, "" if self.friend_mode else run.feishu_context)
            run.wire_prompt = wire_prompt
            # Use Hermes's native turn-note channel so reminder/router hooks still
            # see the caller's actual words, while the API sees the turn sidecar.
            agent._gateway_turn_context_notes = "\n\n".join(filter(None, additions))
            agent.stream_delta_callback = run._delta
            hook = run.token.add(lambda: self.interrupt(agent, "phone response cancelled"))
            try:
                result = agent.run_conversation(user_message=wire_prompt, persist_user_message=run.prompt,
                                                conversation_history=copy.deepcopy(run.history))
                if not run.preview:
                    self.history = result.get("messages") or run.history
                    self.revision += 1
                    self.db.set_session_title(agent.session_id, self.title)
                return result
            finally:
                run.token.remove(hook)
                agent._gateway_turn_context_notes = ""
                agent.stream_delta_callback = None

    def begin(self, prompt, context="", preview=False, *, feishu_context=""):
        if preview:
            # Do not snapshot while a real turn mutates/compacts native history.
            if self.active is not None and not self.active.done.is_set():
                return None
            if self.preview_agent is None:
                from agent.background_review import build_cache_parity_fork
                self.preview_agent, _, routed = build_cache_parity_fork(
                    self.agent, {}, max_iterations=1, write_origin="phone_preview")
                if routed or self.preview_agent.tools or self.preview_agent._session_db is not None:
                    raise RuntimeError("phone preview isolation failed")
                if getattr(self, "friend_mode", False):
                    protect_public_agent(self.preview_agent)
                self.preview_agent.skip_background_review = True
                self.preview_agent.run_budget_seconds = 20
            agent = self.preview_agent
            # Fresh prompt/history snapshot, but reuse this fork's model connection.
            agent._cached_system_prompt = self.agent._cached_system_prompt
        else:
            agent = self.agent
        run = NativeRun(self._invoke, agent, prompt, copy.deepcopy(self.history),
                        context, self.log, preview)
        run.feishu_context = feishu_context
        run.revision = self.revision
        if not preview:
            self.active = run
        else:
            self.preview_runs = [old for old in self.preview_runs if not old.done.is_set()]
            self.preview_runs.append(run)
        return run.start()

    def stream(self, prompt, context="", cancellation=None, *, feishu_context=""):
        candidate, self.next_preview = self.next_preview, None
        match = (candidate is not None and not candidate.token.is_set()
                 and preview_compatible(candidate.prompt, prompt)
                 and candidate.context == context and candidate.revision == self.revision
                 and candidate.feishu_context == feishu_context
                 and candidate.error is None
                 and (not candidate.done.is_set() or (candidate.result
                      and not candidate.result.get("failed") and not candidate.result.get("interrupted"))))
        if match:
            self.log("phone preview accepted after final transcript validation")
            yield from candidate.stream(cancellation)
            if (candidate.done.is_set() and not candidate.token.is_set() and candidate.result
                    and not candidate.result.get("failed") and not candidate.result.get("interrupted")
                    and (cancellation is None or not cancellation.is_set())):
                with self.lock:
                    # Only validated, finished reply enters the canonical native transcript.
                    messages = copy.deepcopy(candidate.result.get("messages") or [])
                    idx = candidate.result.get("current_turn_user_idx")
                    if not isinstance(idx, int) or not 0 <= idx < len(messages):
                        raise RuntimeError("preview result has no native turn boundary")
                    messages[idx]["content"] = prompt
                    wire = getattr(candidate, "wire_prompt", None)
                    if not messages[idx].get("api_content") and isinstance(wire, str) and wire and wire != prompt:
                        messages[idx]["api_content"] = wire
                    messages[idx].pop("_db_persisted", None)
                    self.agent._persist_user_message_override = None
                    self.agent._persist_user_message_idx = idx
                    self.agent._persist_session(messages, self.history)
                    self.history = messages
                    self.revision += 1
                    if cancellation is not None:
                        cancellation.turn_completed = True
            return
        if candidate is not None:
            candidate.cancel("final transcript differs")
            self.log("phone preview discarded; final transcript used")
        run = self.begin(prompt, context, feishu_context=feishu_context)
        yield from run.stream(cancellation)
        if (cancellation is not None and not cancellation.is_set() and run.done.is_set()
                and not run.token.is_set() and run.result
                and not run.result.get("failed") and not run.result.get("interrupted")):
            cancellation.turn_completed = True

    def close(self):
        for run in [self.active, self.next_preview, *self.preview_runs]:
            if run is not None:
                run.cancel("call ended")
                run.done.wait(2)
        try:
            if self.preview_agent is not None:
                self.preview_agent.close()
            self.agent.close()
        finally:
            self.db.close()


class PreviewCoordinator:
    """Up to three speculative previews per utterance after 200 ms of stable partial text."""
    def __init__(self, engine, stable_seconds=.35, min_chars=4, max_attempts=3, *, feishu_context=None):
        self.engine = engine
        self.stable_seconds, self.min_chars = stable_seconds, min_chars
        self.max_attempts = max_attempts
        self.feishu_context = feishu_context or (lambda: "")
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.armed = False
        self.prefix = self.context = ""
        self.latest = None
        self.attempts = {}
        self.finalized = set()
        self.last_preview_key = None
        self.candidate = None
        self.thread = threading.Thread(target=self._watch, daemon=True, name="phone-preview-watch")
        self.thread.start()

    def arm(self, prefix, context):
        with self.lock:
            self.prefix, self.context, self.armed = prefix, context, True

    def partial(self, utterance, text):
        with self.lock:
            if self.latest is not None and utterance < self.latest[0]:
                return  # Late frames from an older STT socket cannot revise a newer utterance.
            if self.latest is not None and self.latest[0] == utterance and self.latest[1] == text:
                return  # Repeated partial/keepalive must not reset stability.
            self.latest = (utterance, text, time.monotonic())
            if self.candidate is not None and (self.candidate[0] != utterance
                    or not preview_compatible(self.candidate[1].prompt, self._prompt(text))):
                self.candidate[1].cancel("partial transcript changed")
                self.candidate = None

    def _prompt(self, text):
        return "\n".join(item for item in (self.prefix, text) if item)

    def _watch(self):
        while not self.stop.wait(.05):
            with self.lock:
                if not self.armed or self.latest is None:
                    continue
                uid, text, changed = self.latest
                feishu = self.feishu_context()
                if self.candidate is not None and self.candidate[1].feishu_context != feishu:
                    self.candidate[1].cancel("Feishu events changed")
                    self.candidate = None
                if uid in self.finalized or self.attempts.get(uid, 0) >= self.max_attempts:
                    continue
                if len(text.strip()) < self.min_chars:
                    continue
                if self.candidate is not None and self.candidate[0] == uid:
                    continue
                if time.monotonic() - changed < self.stable_seconds:
                    continue
                prompt = self._prompt(text)
                key = (uid, comparable(prompt), feishu)
                if key == self.last_preview_key:
                    continue
                run = self.engine.begin(prompt, self.context, preview=True, feishu_context=feishu)
                if run is not None:
                    self.attempts[uid] = self.attempts.get(uid, 0) + 1
                    self.last_preview_key = key
                    self.candidate = (uid, run)

    def final(self, utterance, text):
        with self.lock:
            self.armed = False
            self.finalized.add(utterance)
            pair, self.candidate = self.candidate, None
            if pair is None:
                return None
            uid, run = pair
            if uid != utterance or not preview_compatible(run.prompt, self._prompt(text)):
                run.cancel("final transcript differs")
                self.engine.log("phone preview discarded; recognition revised")
                return None
            return run
    def close(self):
        self.stop.set()
        self.thread.join(2)
        with self.lock:
            if self.candidate:
                self.candidate[1].cancel("call ended")
                self.candidate[1].done.wait(2)
