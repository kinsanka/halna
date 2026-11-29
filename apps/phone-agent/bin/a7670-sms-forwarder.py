#!/usr/bin/python3
"""Forward SMS messages received by a SIMCom A7670 modem to Feishu."""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
from pathlib import Path
import stat
import re
import select
import subprocess
import sys
import termios
import time
import tty
import urllib.error
import urllib.request
from collections import deque
from datetime import datetime


WEBHOOK_PREFIX = "https://open.feishu.cn/open-apis/bot/v2/hook/"
HEX_RE = re.compile(r"^[0-9A-Fa-f]+$")
CMTI_RE = re.compile(r'^\+CMTI:\s*"[^"]+",(\d+)$')
CMGL_RE = re.compile(r"^\+CMGL:\s*(\d+),")
CLIP_RE = re.compile(r'^\+CLIP:\s*"([+\d]+)"')
VOICE_AGENT = str(Path.home() / ".local/bin/a7670-voice-agent.py")
OUTBOUND_ROOT = Path.home() / ".local/state/a7670-call-mode/outbound"


def log(message: str) -> None:
    stamp = datetime.now().astimezone().isoformat(timespec="seconds")
    print(f"{stamp} {message}", flush=True)


def decode_ucs2(value: str) -> str:
    value = value.strip().replace("\x00", "")
    if len(value) >= 4 and len(value) % 4 == 0 and HEX_RE.fullmatch(value):
        try:
            return bytes.fromhex(value).decode("utf-16-be").strip("\x00")
        except (UnicodeDecodeError, ValueError):
            pass
    return value


def quoted_fields(line: str) -> list[str]:
    return re.findall(r'"([^"]*)"', line)


class ATError(RuntimeError):
    pass


class Modem:
    def __init__(self, port: str, baud: int = 115200) -> None:
        self.port = port
        self.baud = baud
        self.fd: int | None = None
        self.buffer = b""
        self.pending_indices: deque[int] = deque()

    def open(self) -> None:
        self.fd = os.open(
            self.port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK
        )
        tty.setraw(self.fd)
        attrs = termios.tcgetattr(self.fd)
        speed = getattr(termios, f"B{self.baud}")
        attrs[4] = speed
        attrs[5] = speed
        termios.tcsetattr(self.fd, termios.TCSANOW, attrs)
        termios.tcflush(self.fd, termios.TCIOFLUSH)
        self.buffer = b""

    def close(self) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def readline(self, timeout: float) -> str | None:
        if self.fd is None:
            raise ATError("serial port is not open")
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            while b"\n" in self.buffer:
                raw, self.buffer = self.buffer.split(b"\n", 1)
                line = raw.strip(b"\r\x00").decode("utf-8", errors="replace")
                if line:
                    return line
            ready, _, _ = select.select(
                [self.fd], [], [], max(0.0, deadline - time.monotonic())
            )
            if not ready:
                return None
            chunk = os.read(self.fd, 65535)
            if not chunk:
                raise ATError("serial port disconnected")
            self.buffer += chunk
        return None

    def command(self, command: str, timeout: float = 12.0) -> list[str]:
        if self.fd is None:
            raise ATError("serial port is not open")
        os.write(self.fd, (command + "\r").encode("ascii"))
        deadline = time.monotonic() + timeout
        response: list[str] = []
        while time.monotonic() < deadline:
            line = self.readline(max(0.1, deadline - time.monotonic()))
            if line is None:
                break
            if line == command:
                continue
            if line == "OK":
                return response
            if line == "ERROR" or line.startswith(("+CME ERROR", "+CMS ERROR")):
                raise ATError(f"{command}: {line}")
            match = CMTI_RE.match(line)
            if match:
                self.pending_indices.append(int(match.group(1)))
                continue
            response.append(line)
        raise ATError(f"{command}: response timeout")

    def initialize(self) -> None:
        for command, timeout in (
            ("AT", 4.0),
            ("ATE0", 4.0),
            ("AT+CMEE=2", 4.0),
            ("AT+CMGF=1", 5.0),
            ('AT+CSCS="UCS2"', 5.0),
            ('AT+CPMS="SM","SM","SM"', 20.0),
            ("AT+CNMI=2,1,0,0,0", 10.0),
            ("AT+CLIP=1", 5.0),
        ):
            self.command(command, timeout)

    def read_message(self, index: int) -> tuple[str, str] | None:
        lines = self.command(f"AT+CMGR={index}", 15.0)
        header_pos = next(
            (i for i, line in enumerate(lines) if line.startswith("+CMGR:")), None
        )
        if header_pos is None:
            return None
        fields = quoted_fields(lines[header_pos])
        sender = decode_ucs2(fields[1]) if len(fields) > 1 else "未知"
        body_lines = lines[header_pos + 1 :]
        body = "\n".join(decode_ucs2(line) for line in body_lines).strip()
        return sender or "未知", body

    def list_messages(self) -> list[tuple[int, str, str]]:
        try:
            lines = self.command('AT+CMGL="ALL"', 25.0)
        except ATError:
            lines = self.command("AT+CMGL=4", 25.0)
        messages: list[tuple[int, str, str]] = []
        current_index: int | None = None
        current_sender = "未知"
        body_lines: list[str] = []

        def finish() -> None:
            nonlocal current_index, current_sender, body_lines
            if current_index is not None:
                body = "\n".join(decode_ucs2(line) for line in body_lines).strip()
                messages.append((current_index, current_sender, body))
            current_index = None
            current_sender = "未知"
            body_lines = []

        for line in lines:
            match = CMGL_RE.match(line)
            if match:
                finish()
                current_index = int(match.group(1))
                fields = quoted_fields(line)
                current_sender = decode_ucs2(fields[1]) if len(fields) > 1 else "未知"
            elif current_index is not None:
                body_lines.append(line)
        finish()
        return messages

    def delete_message(self, index: int) -> None:
        self.command(f"AT+CMGD={index}", 12.0)


def post_to_feishu(
    webhook_url: str,
    signing_secret: str,
    local_number: str,
    sender: str,
    body: str,
) -> None:
    body = body.replace("\x00", "").strip() or "（空短信）"
    sender = sender.replace("\x00", "").strip() or "未知"
    text = f"{body}\n本机号码：{local_number}\n来信号码：[{sender}]"
    message: dict[str, object] = {
        "msg_type": "text",
        "content": {"text": text},
    }
    if signing_secret:
        timestamp = int(time.time())
        string_to_sign = f"{timestamp}\n{signing_secret}"
        signature = base64.b64encode(
            hmac.new(
                string_to_sign.encode("utf-8"),
                digestmod=hashlib.sha256,
            ).digest()
        ).decode("ascii")
        message["timestamp"] = timestamp
        message["sign"] = signature
    payload = json.dumps(message, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        webhook_url,
        data=payload,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    last_error: Exception | None = None
    for attempt in range(1, 4):
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                response_body = response.read().decode("utf-8", errors="replace")
                if response.status != 200:
                    raise RuntimeError(f"HTTP {response.status}: {response_body[:200]}")
                result = json.loads(response_body or "{}")
                code = result.get("code", result.get("StatusCode", 0))
                if code not in (0, None):
                    raise RuntimeError(f"Feishu error: {result}")
                return
        except (urllib.error.URLError, TimeoutError, RuntimeError, json.JSONDecodeError) as exc:
            last_error = exc
            if attempt < 3:
                time.sleep(2**attempt)
    raise RuntimeError(f"webhook delivery failed: {last_error}")


def process_message(
    modem: Modem,
    index: int,
    sender: str,
    body: str,
    webhook_url: str,
    signing_secret: str,
    local_number: str,
) -> None:
    log(f"received SMS index={index} sender={sender}")
    post_to_feishu(webhook_url, signing_secret, local_number, sender, body)
    modem.delete_message(index)
    log(f"forwarded and deleted SMS index={index}")


def normalized_number(number: str) -> str:
    digits = re.sub(r"\D", "", number)
    return digits[2:] if digits.startswith("86") and len(digits) == 13 else digits


def run_phone_mode(port: str, caller: str, trusted_caller: str) -> None:
    if not normalized_number(trusted_caller) or normalized_number(caller) != normalized_number(trusted_caller):
        log(f"rejected incoming call from untrusted number {caller}")
        return
    log(f"starting phone mode for trusted caller {caller}")
    completed = subprocess.run(
        [
            VOICE_AGENT,
            "--answer",
            "--call", caller,
            "--port", port,
            "--trusted-task-number", trusted_caller,
        ],
        check=False,
    )
    log(f"phone mode exited with code {completed.returncode}")



def next_outbound_call():
    if not OUTBOUND_ROOT.exists():
        return None
    for path in sorted(OUTBOUND_ROOT.glob("*.json")):
        metadata = path.lstat()
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_mode & 0o022 or metadata.st_uid != os.getuid():
            continue
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if record.get("status") != "queued":
            continue
        if not re.fullmatch(r"\+?\d{7,15}", str(record.get("number", ""))):
            record["status"] = "failed"
            record["error"] = "invalid phone number"
            save_outbound_call(path, record)
            continue
        return path, record
    return None


def save_outbound_call(path, record):
    temporary = path.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8") as target:
        target.write(json.dumps(record, ensure_ascii=False, indent=2) + "\n")
    temporary.chmod(0o600)
    temporary.replace(path)


def run_outbound_call(path, record, port, owner):
    # Claim before dialing; a service restart cannot silently duplicate a call.
    record["status"] = "dialing"
    save_outbound_call(path, record)
    command = [VOICE_AGENT, "--call", record["number"], "--port", port,
               "--trusted-task-number", owner, "--contact-name", str(record.get("contact_name", ""))[:100],
               "--call-reason", str(record.get("reason", ""))[:600]]
    if normalized_number(record["number"]) != normalized_number(owner):
        command.append("--no-background")
    try:
        result = subprocess.run(command, check=False)
        record["status"] = "completed" if result.returncode == 0 else "failed"
        record["exit_code"] = result.returncode
    except Exception as exc:
        record["status"] = "failed"
        record["error"] = type(exc).__name__
    save_outbound_call(path, record)


def prepare_phone_mode() -> None:
    try:
        completed = subprocess.run(
            [VOICE_AGENT, "--prepare"],
            check=False,
            timeout=120,
        )
        if completed.returncode == 0:
            log("persistent phone session is ready")
        else:
            log(f"phone session preparation exited with code {completed.returncode}")
    except subprocess.TimeoutExpired:
        log("phone session preparation timed out; calls will retry preparation")


def run_forwarder(
    port: str,
    webhook_url: str,
    signing_secret: str,
    local_number: str,
    trusted_caller: str,
) -> None:
    while True:
        modem = Modem(port)
        try:
            modem.open()
            modem.initialize()
            log(f"listening on {port}")
            next_scan = 0.0
            while True:
                now = time.monotonic()
                if now >= next_scan:
                    for index, sender, body in modem.list_messages():
                        try:
                            process_message(
                                modem,
                                index,
                                sender,
                                body,
                                webhook_url,
                                signing_secret,
                                local_number,
                            )
                        except Exception as exc:
                            log(f"SMS index={index} retained after delivery failure: {exc}")
                    next_scan = time.monotonic() + 30.0

                while modem.pending_indices:
                    index = modem.pending_indices.popleft()
                    message = modem.read_message(index)
                    if message is None:
                        continue
                    sender, body = message
                    try:
                        process_message(
                            modem,
                            index,
                            sender,
                            body,
                            webhook_url,
                            signing_secret,
                            local_number,
                        )
                    except Exception as exc:
                        log(f"SMS index={index} retained after delivery failure: {exc}")

                outbound = next_outbound_call()
                if outbound and not any(line.startswith("+CLCC:") for line in modem.command("AT+CLCC", 3.0)):
                    modem.close()
                    run_outbound_call(*outbound, port, trusted_caller)
                    break
                line = modem.readline(1.0)
                if line:
                    match = CMTI_RE.match(line)
                    if match:
                        modem.pending_indices.append(int(match.group(1)))
                        continue
                    incoming = CLIP_RE.match(line)
                    if incoming:
                        caller = incoming.group(1)
                        if not normalized_number(trusted_caller) or normalized_number(caller) != normalized_number(trusted_caller):
                            modem.command("AT+CHUP", 10.0)
                            log(f"rejected incoming call from untrusted number {caller}")
                            continue
                        modem.close()
                        run_phone_mode(port, caller, trusted_caller)
                        break
        except Exception as exc:
            log(f"modem loop failed: {exc}; retrying in 5 seconds")
            time.sleep(5)
        finally:
            modem.close()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--test-webhook", action="store_true")
    args = parser.parse_args()

    webhook_url = os.environ.get("FEISHU_WEBHOOK_URL", "").strip().replace("\x00", "")
    signing_secret = os.environ.get("FEISHU_SIGNING_SECRET", "").strip()
    local_number = os.environ.get("LOCAL_NUMBER", "").strip()
    port = os.environ.get("MODEM_PORT", "/dev/ttyUSB2").strip()
    trusted_caller = os.environ.get("A7670_TRUSTED_CALLER", "").strip()
    if not webhook_url.startswith(WEBHOOK_PREFIX):
        print("FEISHU_WEBHOOK_URL is missing or invalid", file=sys.stderr)
        return 2
    if args.test_webhook:
        post_to_feishu(
            webhook_url,
            signing_secret,
            local_number,
            "系统测试",
            "通信模块短信转发服务测试",
        )
        log("test webhook delivered successfully")
        return 0
    run_forwarder(port, webhook_url, signing_secret, local_number, trusted_caller)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
