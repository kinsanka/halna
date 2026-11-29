"""Doubao binary ASR wire using Hermes' native live-session lifecycle."""
from __future__ import annotations

from array import array
import gzip
import json
import math
import struct
import threading
import time
import uuid

from tools.transcription_streaming import StreamingSession

URL = 'wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_async'
RESOURCE = 'volc.seedasr.sauc.duration'
PACKET_BYTES = 3200  # 100 ms, mono PCM16 at 16 kHz for lower streaming latency.


def packet(kind, payload, *, final=False, serialized=False):
    compressed = gzip.compress(payload)
    header = bytes([0x11, (kind << 4) | (2 if final else 0), 0x11 if serialized else 0x01, 0])
    return header + struct.pack('>I', len(compressed)) + compressed


def decode_packet(raw):
    if not isinstance(raw, bytes) or len(raw) < 8 or raw[0] >> 4 != 1:
        raise ValueError('Invalid Doubao response header')
    offset = (raw[0] & 15) * 4
    kind, flags = raw[1] >> 4, raw[1] & 15
    serialization, compression = raw[2] >> 4, raw[2] & 15
    if offset < 4 or len(raw) < offset + 4:
        raise ValueError('Truncated Doubao response')
    sequence, error = 0, 0
    if kind == 15:
        error = struct.unpack_from('>I', raw, offset)[0]
        offset += 4
    elif kind == 9 and flags & 1:
        sequence = struct.unpack_from('>i', raw, offset)[0]
        offset += 4
    elif kind != 9:
        raise ValueError('Unexpected Doubao response type')
    if len(raw) < offset + 4:
        raise ValueError('Missing Doubao response length')
    size = struct.unpack_from('>I', raw, offset)[0]
    payload = raw[offset+4:]
    if size != len(payload) or compression not in (0, 1):
        raise ValueError('Invalid Doubao response payload')
    if compression == 1:
        payload = gzip.decompress(payload)
    if error:
        # Do not forward server messages that might echo credentials.
        raise ValueError(f'Doubao ASR error code {error}')
    if serialization != 1:
        raise ValueError('Doubao response is not JSON')
    body = json.loads(payload)
    if not isinstance(body, dict):
        raise ValueError('Invalid Doubao JSON response')
    code = body.get('code')
    if code not in (None, 0, 20000000):
        raise ValueError(f'Doubao ASR status {code}')
    result = body.get('result') or {}
    if isinstance(result, list):
        text = ''.join(str(item.get('text') or '') for item in result if isinstance(item, dict))
    elif isinstance(result, dict):
        text = str(result.get('text') or '')
    else:
        text = ''
    return text, bool(flags & 2 or sequence < 0)


class DoubaoSession(StreamingSession):
    provider = 'doubao'

    def __init__(self, config, on_partial, context, completed, log):
        super().__init__(on_partial)
        self.config = config
        self.context = context[:49]
        self.completed, self.log = completed, log
        self.end_lock = threading.Lock()
        self.end_sent = False
        self.socket_lock = threading.Lock()
        self.socket = None
        self.count = self.squares = self.clipped = self.peak = 0
        self.metrics_logged = False

    def push_audio(self, pcm):
        if len(pcm) % 2:
            raise ValueError('PCM16 chunk must contain complete samples')
        samples = array('h'); samples.frombytes(pcm)
        self.count += len(samples)
        self.squares += sum(x*x for x in samples)
        self.clipped += sum(abs(x) >= 32760 for x in samples)
        self.peak = max(self.peak, max((abs(x) for x in samples), default=0))
        super().push_audio(pcm)

    def end_audio(self):
        with self.end_lock:
            if not self.end_sent:
                self.end_sent = True
                super().end_audio()

    def cancel(self):
        super().cancel()
        with self.socket_lock:
            socket = self.socket
        if socket is not None:
            threading.Thread(target=socket.close, daemon=True, name='doubao-cancel-close').start()

    def request(self):
        request = dict(model_name='bigmodel', enable_itn=True, enable_punc=True,
                       enable_ddc=False, result_type='full', show_utterances=True,
                       enable_nonstream=bool(self.config.get('second_pass', True)))
        if self.context:
            request['corpus'] = {'context': json.dumps({'context_type': 'dialog_ctx',
                                   'context_data': [{'text': self.context}]}, ensure_ascii=False)}
        return dict(user={'uid': 'halna-phone'},
                    audio=dict(format='pcm', codec='raw', rate=16000, bits=16, channel=1),
                    request=request)

    def _session(self):
        from websockets.sync.client import connect
        socket = None
        headers = {'X-Api-Key': self.config['api_key'],
                   'X-Api-Resource-Id': self.config.get('resource_id', RESOURCE),
                   'X-Api-Request-Id': str(uuid.uuid4()), 'X-Api-Connect-Id': str(uuid.uuid4())}
        try:
            url = self.config.get('url', URL)
            if url != URL:
                return self._error('Unapproved Doubao endpoint')
            socket = connect(url, additional_headers=headers, open_timeout=8,
                             close_timeout=1, max_size=2**20)
            with self.socket_lock:
                self.socket = socket
            if self._cancelled.is_set():
                return self._error('cancelled')
            socket.send(packet(1, json.dumps(self.request(), ensure_ascii=False).encode(), serialized=True))
            pending = bytearray()
            ending = None
            last_sent = time.monotonic() - .1
            latest = ''
            while not self._cancelled.is_set():
                if ending is None:
                    while True:
                        chunk = self._take_audio(block=False)
                        if chunk is None:
                            ending = time.monotonic()
                            break
                        if not chunk:
                            break
                        pending.extend(chunk)
                now = time.monotonic()
                # Stream 100 ms chunks during speech, and immediately flush tail audio on end_audio().
                if ending is None and now - last_sent >= .1 and len(pending) >= PACKET_BYTES:
                    body = bytes(pending[:PACKET_BYTES]); del pending[:PACKET_BYTES]
                    socket.send(packet(2, body, final=False))
                    last_sent = now
                elif ending is not None and ending >= 0:
                    while len(pending) > PACKET_BYTES:
                        body = bytes(pending[:PACKET_BYTES]); del pending[:PACKET_BYTES]
                        socket.send(packet(2, body, final=False))
                    body = bytes(pending); pending.clear()
                    socket.send(packet(2, body, final=True))
                    last_sent = now
                    ending = -now  # Negative marks that the terminal frame was sent.
                if ending is not None and ending < 0 and now + ending > 12:
                    return self._error('Doubao final response timed out')
                try:
                    raw = socket.recv(timeout=.02)
                except TimeoutError:
                    continue
                text, final_result = decode_packet(raw)
                if text:
                    latest = text
                    self._set_partial(text)
                if final_result:
                    if ending is None or ending >= 0:
                        return self._error('Doubao ended before all captured audio was sent')
                    return dict(success=True, transcript=latest, provider=self.provider)
            return self._error('cancelled')
        except Exception as error:
            status = getattr(getattr(error, 'response', None), 'status_code', None)
            if status is not None:
                return self._error(f'Doubao connection rejected: HTTP {status}')
            if isinstance(error, ValueError):
                return self._error(str(error))
            return self._error('Doubao stream failed: ' + type(error).__name__)
        finally:
            with self.socket_lock:
                self.socket = None
            if socket is not None:
                threading.Thread(target=socket.close, daemon=True, name='doubao-stream-close').start()

    def finalize(self, timeout=20):
        result = super().finalize(timeout)
        if not self.metrics_logged:
            self.metrics_logged = True
            rms = math.sqrt(self.squares/max(1, self.count))
            self.log(f'stt input seconds={self.count/16000:.2f} rms={rms:.0f} peak={self.peak} '
                     f'clipped={self.clipped/max(1,self.count):.3%} provider=doubao')
        if result.get('success') and result.get('transcript'):
            self.completed(result['transcript'])
        return result
