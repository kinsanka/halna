"""Small call-audio scheduler; no persona, templates, credentials or model calls."""
from __future__ import annotations

import collections
import math
import queue
import select
import subprocess
import threading
import time
from pathlib import Path
import sys

RATE = 16000
FRAME_MS = 20
FRAME_BYTES = RATE * FRAME_MS // 1000 * 2
NONVOICE_READY = object()


class Cancellation:
    """One response owns its cancellation; a later response never clears it."""

    def __init__(self):
        self.event = threading.Event()
        self.reason = ""
        self.submitted = False
        self.turn_completed = False
        self._lock = threading.Lock()
        self._callbacks = []

    def is_set(self):
        return self.event.is_set()

    def add(self, callback):
        with self._lock:
            cancelled = self.is_set()
            if not cancelled:
                self._callbacks.append(callback)
        if cancelled:
            self._invoke(callback)
        return callback

    def remove(self, callback):
        with self._lock:
            if callback in self._callbacks:
                self._callbacks.remove(callback)

    @staticmethod
    def _invoke(callback):
        try:
            callback()
        except Exception:
            pass

    def cancel(self, reason="caller speech"):
        with self._lock:
            if self.is_set():
                return
            self.reason = reason
            self.event.set()
            callbacks, self._callbacks = self._callbacks, []
        for callback in callbacks:
            self._invoke(callback)


class SpeechGate:
    """Debounced WebRTC VAD with pre-roll; energy is only a noise floor."""

    def __init__(self, is_speech, rms, floor=450, start_ms=100,
                 interrupt_ms=400, silence_ms=700, max_speech=20):
        self.is_speech = is_speech
        self.rms = rms
        self.floor = floor
        self.start_frames = max(3, math.ceil(start_ms / FRAME_MS))
        self.interrupt_frames = max(self.start_frames, math.ceil(interrupt_ms / FRAME_MS))
        self.silence_ms = silence_ms
        self.max_frames = math.ceil(max_speech * 1000 / FRAME_MS)
        self.pre_roll = collections.deque(maxlen=self.interrupt_frames + 15)
        self.window = collections.deque(maxlen=self.interrupt_frames)
        self.active = False
        self.silent_ms = 0
        self.frames = 0

    def feed(self, frame, response_active=False):
        voiced = self.rms(frame) >= self.floor and self.is_speech(frame, RATE)
        if not self.active:
            self.pre_roll.append(frame)
            self.window.append(bool(voiced))
            required = self.interrupt_frames if response_active else self.start_frames
            recent = list(self.window)[-required:]
            if (len(recent) < required or not voiced
                    or sum(recent) < math.ceil(required * .8)):
                return "idle", ()
            initial = tuple(self.pre_roll)
            self.pre_roll.clear()
            self.window.clear()
            self.active = True
            self.frames = len(initial)
            self.silent_ms = 0
            return "start", initial
        self.frames += 1
        self.silent_ms = 0 if voiced else self.silent_ms + FRAME_MS
        if self.silent_ms >= self.silence_ms or self.frames >= self.max_frames:
            self.active = False
            self.window.clear()
            return "end", (frame,)
        return "audio", (frame,)


def make_vad():
    sys.path.insert(0, str(Path.home() / ".local/lib/a7670-phone-vad"))
    import webrtcvad
    return webrtcvad.Vad(2).is_speech


class ContinuousInput:
    """Single lifetime recorder; native per-utterance STT finalized off capture."""

    def __init__(self, device, open_session, config, rms, log,
                 floor=450, interrupt_ms=400, silence_ms=700, max_speech=20,
                 vad=None, on_partial=None, with_ids=False):
        self.device = device
        self.open_session = open_session
        self.config = config
        self.log = log
        self.gate = SpeechGate(vad or make_vad(), rms, floor=floor,
                               interrupt_ms=interrupt_ms, silence_ms=silence_ms,
                               max_speech=max_speech)
        self.stop = threading.Event()
        self.speaking = threading.Event()
        self.ready = threading.Event()
        self.activity = threading.Event()
        self._lock = threading.Lock()
        self._response = None
        self._session = None
        self._sessions = set()
        self._finalize = queue.Queue(maxsize=4)
        self.transcripts = queue.Queue(maxsize=4)
        self.error = None
        self.recorder = None
        self.threads = []
        self._monitoring = False
        self._call_active = True
        self.on_partial = on_partial
        self.with_ids = with_ids
        self._utterance = 0

    def bind(self, response):
        with self._lock:
            self._response = response
            speaking = self.speaking.is_set() or self.gate.active
        if self.stop.is_set():
            response.cancel("call input stopped")
        elif speaking:
            response.cancel("caller already speaking")

    def unbind(self, response):
        with self._lock:
            if self._response is not response:
                return
            self._response = None
            speaking = self.speaking.is_set() or self.gate.active
            stopped = self.stop.is_set()
        # A speech/stop signal may have won the lock just before the capture
        # thread invokes its cancellation callbacks.
        if stopped:
            response.cancel("call input stopped")
        elif speaking:
            response.cancel("caller speech")

    def _busy(self):
        frames = self.gate.window
        starting = len(frames) >= 2 and frames[-1] and frames[-2]
        return bool(self._sessions or self.speaking.is_set() or self.gate.active or starting)

    def bind_idle(self, response):
        with self._lock:
            if self.stop.is_set() or self._busy() or not self.transcripts.empty():
                return False
            self._response = response
            return True

    def _speech_started(self):
        with self._lock:
            self.speaking.set()
            response = self._response
        self.activity.set()
        if response is not None:
            started = time.monotonic()
            response.cancel("caller speech")
            self.log(f"barge-in: stop dispatched in {time.monotonic() - started:.3f}s")

    def start(self):
        self.recorder = subprocess.Popen(
            ["arecord", "-q", "-D", self.device, "-f", "S16_LE", "-r", str(RATE),
             "-c", "1", "-t", "raw"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.threads = [threading.Thread(target=self._capture, daemon=True,
                                        name="phone-continuous-input"),
                        threading.Thread(target=self._finish, daemon=True,
                                        name="phone-stt-finalizer")]
        for worker in self.threads:
            worker.start()
        if not self.ready.wait(3):
            self.close()
            raise RuntimeError("continuous call input did not start")
        if self.error:
            self.close()
            raise RuntimeError(str(self.error))
        return self

    def watch_call(self, modem):
        """Only this thread polls AT during duplex audio; never share serial reads."""
        self._monitoring = True
        def monitor():
            try:
                while not self.stop.is_set():
                    if not modem.active():
                        self._call_active = False
                        self.stop.set()
                        self.activity.set()
                        with self._lock:
                            response = self._response
                        if response is not None:
                            response.cancel("remote hangup")
                        return
                    self.stop.wait(.8)
            except Exception as exc:
                self._fail(exc)
        worker = threading.Thread(target=monitor, daemon=True, name="phone-call-monitor")
        self.threads.append(worker)
        worker.start()

    def _capture(self):
        buffer = bytearray()
        try:
            pipe = self.recorder.stdout
            while not self.stop.is_set():
                readable, _, _ = select.select([pipe], [], [], .2)
                if not readable:
                    if self.recorder.poll() is not None:
                        raise RuntimeError("continuous call recorder exited")
                    continue
                chunk = pipe.read1(FRAME_BYTES)
                if not chunk:
                    raise RuntimeError("continuous call capture ended")
                buffer.extend(chunk)
                while len(buffer) >= FRAME_BYTES and not self.stop.is_set():
                    frame = bytes(buffer[:FRAME_BYTES])
                    del buffer[:FRAME_BYTES]
                    self.ready.set()
                    with self._lock:
                        response_active = self._response is not None
                        event, frames = self.gate.feed(frame, response_active)
                    if event == "start":
                        self._speech_started()
                        self._utterance += 1
                        uid = self._utterance
                        if self.on_partial:
                            self.on_partial(uid, "")
                        callback = (lambda text, uid=uid: self.on_partial(uid, text)) if self.on_partial else (lambda text: None)
                        session = self.open_session(callback, self.config)
                        if session is None:
                            raise RuntimeError("native streaming STT unavailable")
                        with self._lock:
                            if self.stop.is_set():
                                session.cancel()
                                return
                            self._session = session
                            self._sessions.add(session)
                    if self._session is not None:
                        for part in frames:
                            self._session.push_audio(part)
                    if event == "end" and self._session is not None:
                        session, self._session = self._session, None
                        session.end_audio()
                        self._finalize.put_nowait((self._utterance, session) if self.with_ids else session)
                        self.speaking.clear()
        except Exception as exc:
            if not self.stop.is_set():
                self._fail(exc)

    def _fail(self, error):
        self.error = error
        self.ready.set()
        self.stop.set()
        self.activity.set()
        with self._lock:
            response = self._response
        if response is not None:
            response.cancel("call input failed")

    def _finish(self):
        while not self.stop.is_set():
            try:
                item = self._finalize.get(timeout=.2)
            except queue.Empty:
                continue
            uid, session = item if self.with_ids else (None, item)
            try:
                started = time.monotonic()
                result = session.finalize()
                if self.stop.is_set():
                    return
                if not result.get("success"):
                    raise RuntimeError(str(result.get("error") or "STT failed"))
                text = str(result.get("transcript") or "").strip()
                self.log(f"stt finalization={time.monotonic() - started:.3f}s")
                self.log(f"caller: {text or '[empty]'}")
                self.transcripts.put_nowait((uid, text) if self.with_ids else text)
                self.activity.set()
            except Exception as exc:
                self._fail(exc)
                return
            finally:
                with self._lock:
                    self._sessions.discard(session)

    def next_transcript(self, modem, timeout, *, idle_ready=None):
        self.idle_timeout = False
        idle_since = time.monotonic()
        deadline = idle_since + timeout
        while not self.stop.is_set():
            self.activity.clear()
            if self.error:
                raise RuntimeError(str(self.error))
            if not self._call_active or (not self._monitoring and not modem.active()):
                return None
            try:
                return self.transcripts.get_nowait()
            except queue.Empty:
                pass
            # Speech and STT finalization are not idle timeouts.
            with self._lock:
                busy = self._busy()
            now = time.monotonic()
            if busy:
                idle_since = now
                deadline = now + timeout
            elif idle_ready and idle_ready(idle_since, now):
                return NONVOICE_READY
            elif now >= deadline:
                self.idle_timeout = True
                return ""
            self.activity.wait(.2)
        if self.error:
            raise RuntimeError(str(self.error))
        return None

    def close(self):
        self.stop.set()
        self.activity.set()
        with self._lock:
            sessions = tuple(self._sessions)
            response = self._response
        if response is not None:
            response.cancel("call ended")
        for session in sessions:
            session.cancel()
        if self.recorder is not None:
            if self.recorder.poll() is None:
                self.recorder.terminate()
                try:
                    self.recorder.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    self.recorder.kill()
                    self.recorder.wait(timeout=1)
            if self.recorder.stdout:
                self.recorder.stdout.close()
        for worker in self.threads:
            worker.join(timeout=3)
