//! A7670 listener: the Python conversational worker runs only while a call is active.
use base64::{engine::general_purpose::STANDARD, Engine as _};
use chrono::Local;
use hmac::{Hmac, Mac};
use serde_json::{json, Value};
use sha2::Sha256;
use std::{
    collections::{BTreeMap, HashMap, VecDeque},
    env,
    fs::{self, File, OpenOptions},
    io::{Read, Write},
    os::unix::{
        fs::{MetadataExt, OpenOptionsExt, PermissionsExt},
        io::{AsRawFd, FromRawFd},
    },
    path::{Path, PathBuf},
    process::Command,
    thread,
    time::{Duration, Instant},
};
type Result<T> = std::result::Result<T, String>;
fn log(s: &str) {
    println!("{} {s}", Local::now().to_rfc3339());
}
fn digits(s: &str) -> String {
    let n: String = s.chars().filter(|c| c.is_ascii_digit()).collect();
    if n.starts_with("86") && n.len() == 13 {
        n[2..].into()
    } else {
        n
    }
}
fn valid_number(n: &str) -> bool {
    let n = n.strip_prefix('+').unwrap_or(n);
    (7..=15).contains(&n.len()) && n.chars().all(|c| c.is_ascii_digit())
}
fn quoted(s: &str) -> Vec<String> {
    s.split('"')
        .enumerate()
        .filter(|(i, _)| i % 2 == 1)
        .map(|(_, s)| s.into())
        .collect()
}
fn clip_number(raw: &str) -> String {
    if valid_number(raw) {
        return raw.into();
    }
    // CLIP can report plain digits or UCS2 hex when AT+CSCS is UCS2.
    if let Ok(bytes) = hex_bytes(raw) {
        if let Ok(decoded) = decode_ucs2(&bytes) {
            if valid_number(&decoded) {
                return decoded;
            }
        }
    }
    String::new()
}

#[derive(Clone, Copy, Debug, Eq, Hash, PartialEq)]
enum ConcatRef {
    EightBit(u8),
    SixteenBit(u16),
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
struct Concat {
    reference: ConcatRef,
    total: u8,
    sequence: u8,
}

#[derive(Debug, Eq, PartialEq)]
struct Sms {
    sender: String,
    text: String,
    concat: Option<Concat>,
    pdu: Vec<u8>,
}

fn hex_bytes(line: &str) -> Result<Vec<u8>> {
    let line = line.trim();
    if line.len() % 2 != 0 || !line.bytes().all(|b| b.is_ascii_hexdigit()) {
        return Err("invalid PDU hex".into());
    }
    line.as_bytes()
        .chunks_exact(2)
        .map(|pair| {
            let hex = std::str::from_utf8(pair).unwrap();
            u8::from_str_radix(hex, 16).map_err(|_| "invalid PDU hex".into())
        })
        .collect()
}

fn take_bytes<'a>(input: &mut &'a [u8], count: usize) -> Result<&'a [u8]> {
    if input.len() < count {
        return Err("truncated SMS PDU".into());
    }
    let (head, tail) = input.split_at(count);
    *input = tail;
    Ok(head)
}

fn decode_ucs2(bytes: &[u8]) -> Result<String> {
    if bytes.len() % 2 != 0 {
        return Err("odd UCS2 byte count".into());
    }
    let units: Vec<_> = bytes
        .chunks_exact(2)
        .map(|pair| u16::from_be_bytes([pair[0], pair[1]]))
        .collect();
    Ok(String::from_utf16_lossy(&units))
}

const GSM7: [char; 128] = [
    '@', '£', '$', '¥', 'è', 'é', 'ù', 'ì', 'ò', 'Ç', '\n', 'Ø', 'ø', '\r', 'Å', 'å', 'Δ', '_',
    'Φ', 'Γ', 'Λ', 'Ω', 'Π', 'Ψ', 'Σ', 'Θ', 'Ξ', '\x1b', 'Æ', 'æ', 'ß', 'É', ' ', '!', '"', '#',
    '¤', '%', '&', '\'', '(', ')', '*', '+', ',', '-', '.', '/', '0', '1', '2', '3', '4', '5', '6',
    '7', '8', '9', ':', ';', '<', '=', '>', '?', '¡', 'A', 'B', 'C', 'D', 'E', 'F', 'G', 'H', 'I',
    'J', 'K', 'L', 'M', 'N', 'O', 'P', 'Q', 'R', 'S', 'T', 'U', 'V', 'W', 'X', 'Y', 'Z', 'Ä', 'Ö',
    'Ñ', 'Ü', '§', '¿', 'a', 'b', 'c', 'd', 'e', 'f', 'g', 'h', 'i', 'j', 'k', 'l', 'm', 'n', 'o',
    'p', 'q', 'r', 's', 't', 'u', 'v', 'w', 'x', 'y', 'z', 'ä', 'ö', 'ñ', 'ü', 'à',
];

fn decode_gsm7(bytes: &[u8], start_bit: usize, septets: usize) -> Result<String> {
    if start_bit + septets * 7 > bytes.len() * 8 {
        return Err("truncated GSM-7 data".into());
    }
    let mut text = String::new();
    let mut escaped = false;
    for i in 0..septets {
        let bit = start_bit + i * 7;
        let mut value = bytes[bit / 8] >> (bit % 8);
        if bit % 8 > 1 {
            value |= bytes[bit / 8 + 1] << (8 - bit % 8);
        }
        let septet = value & 0x7f;
        if escaped {
            text.push(match septet {
                0x0a => '\x0c',
                0x14 => '^',
                0x28 => '{',
                0x29 => '}',
                0x2f => '\\',
                0x3c => '[',
                0x3d => '~',
                0x3e => ']',
                0x40 => '|',
                0x65 => '€',
                _ => ' ',
            });
            escaped = false;
        } else if septet == 0x1b {
            escaped = true;
        } else {
            text.push(GSM7[usize::from(septet)]);
        }
    }
    if escaped {
        text.push('�');
    }
    Ok(text)
}

fn decode_address(address: &[u8], kind: u8, length: usize) -> Result<String> {
    match kind & 0x70 {
        0x50 => decode_gsm7(address, 0, length * 4 / 7),
        ton => {
            let mut sender = String::new();
            if ton == 0x10 {
                sender.push('+');
            }
            for i in 0..length {
                let digit = (address[i / 2] >> (4 * (i % 2))) & 0x0f;
                let digit = b"0123456789*#abc"
                    .get(usize::from(digit))
                    .ok_or("invalid SMS address digit")?;
                sender.push(char::from(*digit));
            }
            Ok(sender)
        }
    }
}

#[derive(Clone, Copy)]
enum Alphabet {
    Gsm7,
    EightBit,
    Ucs2,
}

fn alphabet(dcs: u8) -> Result<Alphabet> {
    match dcs >> 4 {
        0x0..=0x7 => {
            if dcs & 0x20 != 0 {
                return Err("compressed SMS PDU is unsupported".into());
            }
            Ok(match dcs & 0x0c {
                0x04 => Alphabet::EightBit,
                0x08 => Alphabet::Ucs2,
                _ => Alphabet::Gsm7,
            })
        }
        0xE => Ok(Alphabet::Ucs2),
        0xF if dcs & 0x04 != 0 => Ok(Alphabet::EightBit),
        _ => Ok(Alphabet::Gsm7),
    }
}

fn concat_header(mut header: &[u8]) -> Result<Option<Concat>> {
    let mut concat = None;
    while !header.is_empty() {
        let ie = take_bytes(&mut header, 2)?;
        let data = take_bytes(&mut header, usize::from(ie[1]))?;
        let (reference, total, sequence) = match (ie[0], data) {
            (0x00, [id, total, seq]) => (ConcatRef::EightBit(*id), *total, *seq),
            (0x08, [hi, lo, total, seq]) => (
                ConcatRef::SixteenBit(u16::from_be_bytes([*hi, *lo])),
                *total,
                *seq,
            ),
            (0x00 | 0x08, _) => return Err("invalid SMS concatenation header".into()),
            _ => continue,
        };
        if total == 0 || sequence == 0 || sequence > total || concat.is_some() {
            return Err("invalid SMS concatenation sequence".into());
        }
        concat = Some(Concat {
            reference,
            total,
            sequence,
        });
    }
    Ok(concat)
}

fn parse_deliver(line: &str) -> Result<Option<Sms>> {
    let bytes = hex_bytes(line)?;
    let mut pdu = bytes.as_slice();
    let sca_length = usize::from(take_bytes(&mut pdu, 1)?[0]);
    take_bytes(&mut pdu, sca_length)?;
    let first = take_bytes(&mut pdu, 1)?[0];
    if first & 0x03 != 0 {
        return Ok(None);
    }
    let oa = take_bytes(&mut pdu, 2)?;
    let length = usize::from(oa[0]);
    let address = take_bytes(&mut pdu, length.div_ceil(2))?;
    let sender = decode_address(address, oa[1], length)?;
    // TP-PID, TP-DCS, seven TP-SCTS octets, and TP-UDL.
    let fields = take_bytes(&mut pdu, 10)?;
    let alphabet = alphabet(fields[1])?;
    let udl = usize::from(fields[9]);
    let ud_bytes = match alphabet {
        Alphabet::Gsm7 => (udl * 7).div_ceil(8),
        _ => udl,
    };
    let data = take_bytes(&mut pdu, ud_bytes)?;
    let (header_len, concat) = if first & 0x40 != 0 {
        let mut header = data;
        let length = usize::from(take_bytes(&mut header, 1)?[0]);
        (length + 1, concat_header(take_bytes(&mut header, length)?)?)
    } else {
        (0, None)
    };
    let text = match alphabet {
        Alphabet::Gsm7 => {
            let header_septets = (header_len * 8).div_ceil(7);
            let text_septets = udl
                .checked_sub(header_septets)
                .ok_or("invalid GSM-7 UDH size")?;
            decode_gsm7(data, header_septets * 7, text_septets)?
        }
        Alphabet::EightBit => String::from_utf8_lossy(&data[header_len..]).into_owned(),
        Alphabet::Ucs2 => decode_ucs2(&data[header_len..])?,
    };
    Ok(Some(Sms {
        sender,
        text,
        concat,
        pdu: bytes,
    }))
}

fn read_pdu(index: u32, lines: &[String]) -> Option<Sms> {
    let pdu = lines
        .iter()
        .map(|line| line.trim())
        .find(|line| !line.is_empty() && line.bytes().all(|b| b.is_ascii_hexdigit()));
    match pdu.map(|line| parse_deliver(line)) {
        Some(Ok(Some(sms))) => Some(sms),
        Some(Ok(None)) => {
            log(&format!(
                "SMS index={index} retained: PDU is not SMS-DELIVER"
            ));
            None
        }
        Some(Err(e)) => {
            log(&format!("SMS index={index} retained: {e}"));
            None
        }
        None => {
            log(&format!("SMS index={index} retained: missing SMS PDU"));
            None
        }
    }
}
struct Modem {
    file: File,
    buffer: Vec<u8>,
    pending: VecDeque<u32>,
    incoming: VecDeque<String>,
}
impl Modem {
    fn open(port: &str) -> Result<Self> {
        let file = OpenOptions::new()
            .read(true)
            .write(true)
            .custom_flags(libc::O_NONBLOCK | libc::O_NOCTTY)
            .open(port)
            .map_err(|e| e.to_string())?;
        let fd = file.as_raw_fd();
        unsafe {
            let mut t: libc::termios = std::mem::zeroed();
            if libc::tcgetattr(fd, &mut t) != 0 {
                return Err(std::io::Error::last_os_error().to_string());
            }
            libc::cfmakeraw(&mut t);
            libc::cfsetispeed(&mut t, libc::B115200);
            libc::cfsetospeed(&mut t, libc::B115200);
            if libc::tcsetattr(fd, libc::TCSANOW, &t) != 0 {
                return Err(std::io::Error::last_os_error().to_string());
            }
            libc::tcflush(fd, libc::TCIOFLUSH);
        }
        Ok(Self {
            file,
            buffer: vec![],
            pending: VecDeque::new(),
            incoming: VecDeque::new(),
        })
    }
    fn line(&mut self, timeout: Duration) -> Result<Option<String>> {
        self.line_or_event(timeout, None)
    }
    fn line_or_event(&mut self, timeout: Duration, wakeup: Option<i32>) -> Result<Option<String>> {
        let deadline = Instant::now() + timeout;
        loop {
            if let Some(end) = self.buffer.iter().position(|c| *c == b'\n') {
                let raw: Vec<u8> = self.buffer.drain(..=end).collect();
                let s = String::from_utf8_lossy(&raw)
                    .trim_matches(|c| c == '\r' || c == '\n' || c == '\0')
                    .to_string();
                if !s.is_empty() {
                    return Ok(Some(s));
                }
                continue;
            }
            let remaining = deadline.saturating_duration_since(Instant::now());
            if remaining.is_zero() {
                return Ok(None);
            }
            let mut p = [
                libc::pollfd {
                    fd: self.file.as_raw_fd(),
                    events: libc::POLLIN,
                    revents: 0,
                },
                libc::pollfd {
                    fd: wakeup.unwrap_or(-1),
                    events: libc::POLLIN,
                    revents: 0,
                },
            ];
            let ready = unsafe {
                libc::poll(
                    p.as_mut_ptr(),
                    2,
                    remaining.as_millis().min(i32::MAX as u128) as i32,
                )
            };
            if ready < 0 {
                let e = std::io::Error::last_os_error();
                if e.kind() == std::io::ErrorKind::Interrupted {
                    continue;
                }
                return Err(e.to_string());
            }
            if ready == 0 || p[1].revents & libc::POLLIN != 0 {
                return Ok(None);
            }
            let mut b = [0u8; 4096];
            match self.file.read(&mut b) {
                Ok(0) => return Err("serial port disconnected".into()),
                Ok(n) => {
                    self.buffer.extend_from_slice(&b[..n]);
                    if self.buffer.len() > 262144 {
                        return Err("serial buffer exceeded limit".into());
                    }
                }
                Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => {}
                Err(e) => return Err(e.to_string()),
            }
        }
    }
    fn unsolicited(&mut self, line: &str) -> bool {
        if line.starts_with("+CMTI:") {
            if let Some(i) = line
                .rsplit(',')
                .next()
                .and_then(|s| s.trim().parse::<u32>().ok())
            {
                self.pending.push_back(i);
            }
            true
        } else if line.starts_with("+CLIP:") {
            if let Some(n) = quoted(line).first() {
                self.incoming.push_back(clip_number(n));
            }
            true
        } else {
            false
        }
    }
    fn command(&mut self, command: &str, seconds: u64) -> Result<Vec<String>> {
        self.command_with_optional_sms(command, seconds, false)
    }
    fn command_with_optional_sms(
        &mut self,
        command: &str,
        seconds: u64,
        allow_missing: bool,
    ) -> Result<Vec<String>> {
        let deadline = Instant::now() + Duration::from_secs(seconds);
        let mut payload = format!("{command}\r").into_bytes();
        while !payload.is_empty() {
            match self.file.write(&payload) {
                Ok(n) => {
                    if n == 0 {
                        return Err("serial write closed".into());
                    }
                    payload.drain(..n);
                }
                Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                    thread::sleep(Duration::from_millis(5))
                }
                Err(e) => return Err(e.to_string()),
            }
            if Instant::now() >= deadline {
                return Err("serial write timeout".into());
            }
        }
        let mut lines = vec![];
        while Instant::now() < deadline {
            match self.line(deadline.saturating_duration_since(Instant::now()))? {
                Some(s) if s == command => {}
                Some(s) if s == "OK" => return Ok(lines),
                Some(s)
                    if allow_missing
                        && s.strip_prefix("+CMS ERROR:").is_some_and(|error| {
                            let error = error.trim();
                            error == "321" || error.eq_ignore_ascii_case("invalid memory index")
                        }) =>
                {
                    return Ok(vec![]);
                }
                Some(s)
                    if s == "ERROR"
                        || s.starts_with("+CME ERROR")
                        || s.starts_with("+CMS ERROR") =>
                {
                    return Err(format!("{command}: modem error"))
                }
                Some(s) => {
                    if !self.unsolicited(&s) {
                        lines.push(s);
                    }
                }
                None => break,
            }
        }
        Err(format!("{command}: response timeout"))
    }
    fn initialize(&mut self) -> Result<()> {
        for (c, t) in [
            ("AT", 4),
            ("ATE0", 4),
            ("AT+CMEE=2", 4),
            ("AT+CMGF=0", 5),
            ("AT+CSCS=\"UCS2\"", 5),
            ("AT+CPMS=\"SM\",\"SM\",\"SM\"", 20),
            ("AT+CNMI=2,1,0,0,0", 10),
            ("AT+CLIP=1", 5),
        ] {
            self.command(c, t)?;
        }
        Ok(())
    }
    fn read_message(&mut self, index: u32) -> Result<Option<Sms>> {
        let lines = self.command_with_optional_sms(&format!("AT+CMGR={index}"), 15, true)?;
        Ok(lines
            .iter()
            .position(|s| s.starts_with("+CMGR:"))
            .and_then(|pos| read_pdu(index, &lines[pos + 1..])))
    }
    fn list_messages(&mut self) -> Result<Vec<(u32, Sms)>> {
        let lines = self.command("AT+CMGL=4", 25)?;
        let mut headers = lines
            .iter()
            .enumerate()
            .filter_map(|(pos, line)| line.strip_prefix("+CMGL:").map(|fields| (pos, fields)))
            .peekable();
        let mut messages = vec![];
        while let Some((pos, fields)) = headers.next() {
            let end = headers.peek().map_or(lines.len(), |(next, _)| *next);
            if let Some(index) = fields.split(',').next().and_then(|i| i.trim().parse().ok()) {
                if let Some(sms) = read_pdu(index, &lines[pos + 1..end]) {
                    messages.push((index, sms));
                }
            } else {
                log("ignoring malformed +CMGL header");
            }
        }
        Ok(messages)
    }
    fn delete_message(&mut self, index: u32) -> Result<()> {
        self.command_with_optional_sms(&format!("AT+CMGD={index}"), 12, true)?;
        Ok(())
    }
}
struct Config {
    port: String,
    webhook: String,
    secret: String,
    local: String,
    owner: String,
    worker: PathBuf,
    queue: PathBuf,
}
impl Config {
    fn env() -> Result<Self> {
        let get = |k: &str| env::var(k).unwrap_or_default().trim().replace('\0', "");
        let webhook = get("FEISHU_WEBHOOK_URL");
        if !webhook.starts_with("https://open.feishu.cn/open-apis/bot/v2/hook/") {
            return Err("FEISHU_WEBHOOK_URL is missing or invalid".into());
        }
        let owner = get("A7670_TRUSTED_CALLER");
        if !valid_number(&owner) {
            return Err("A7670_TRUSTED_CALLER is missing or invalid".into());
        }
        let port = get("MODEM_PORT");
        Ok(Self {
            port: if port.is_empty() {
                "/dev/ttyUSB2".into()
            } else {
                port
            },
            webhook,
            secret: get("FEISHU_SIGNING_SECRET"),
            local: get("LOCAL_NUMBER"),
            owner,
            worker: env::var("A7670_VOICE_AGENT")
                .map(PathBuf::from)
                .unwrap_or_else(|_| PathBuf::from(env::var("HOME").unwrap_or_else(|_| "/root".into())).join(".local/bin/a7670-voice-agent.py")),
            queue: env::var("A7670_OUTBOUND_ROOT")
                .map(PathBuf::from)
                .unwrap_or_else(|_| {
                    PathBuf::from(env::var("HOME").unwrap_or_else(|_| "/root".into())).join(".local/state/a7670-call-mode/outbound")
                }),
        })
    }
}
fn message(cfg: &Config, sender: &str, body: &str) -> Value {
    let clean = body.replace('\0', "");
    let body = if clean.trim().is_empty() {
        "（空短信）"
    } else {
        clean.trim()
    };
    let clean = sender.replace('\0', "");
    let sender = if clean.trim().is_empty() {
        "未知"
    } else {
        clean.trim()
    };
    let mut v = json!({"msg_type":"text","content":{"text":format!("{body}\n本机号码：{}\n来信号码：[{sender}]",cfg.local)}});
    if !cfg.secret.is_empty() {
        let timestamp = Local::now().timestamp();
        let key = format!("{timestamp}\n{}", cfg.secret);
        let mac = Hmac::<Sha256>::new_from_slice(key.as_bytes()).unwrap();
        v["timestamp"] = json!(timestamp);
        v["sign"] = json!(STANDARD.encode(mac.finalize().into_bytes()));
    }
    v
}
fn post(client: &reqwest::blocking::Client, cfg: &Config, sender: &str, body: &str) -> Result<()> {
    let payload = message(cfg, sender, body);
    for attempt in 0..3 {
        let good = client
            .post(&cfg.webhook)
            .json(&payload)
            .send()
            .and_then(|r| r.error_for_status())
            .and_then(|r| r.json::<Value>())
            .is_ok_and(|v| {
                v.get("code")
                    .or_else(|| v.get("StatusCode"))
                    .and_then(Value::as_i64)
                    == Some(0)
            });
        if good {
            return Ok(());
        }
        if attempt < 2 {
            thread::sleep(Duration::from_secs(1 << (attempt + 1)));
        }
    }
    Err("webhook delivery failed; SMS retained".into())
}
const CONCAT_TIMEOUT: Duration = Duration::from_secs(18);
const SMS_RETRY: Duration = Duration::from_secs(30);

struct SmsGroup {
    parts: BTreeMap<u8, String>,
    indices: Vec<u32>,
    flush_at: Instant,
    retry_at: Option<Instant>,
}

impl SmsGroup {
    fn deadline(&self) -> Instant {
        self.flush_at.max(self.retry_at.unwrap_or(self.flush_at))
    }

    fn body(&self, total: u8) -> String {
        let count = self.parts.len();
        let mut body: String = self.parts.values().map(String::as_str).collect();
        if count < usize::from(total) {
            // Keep the notice separate from the original message.
            body.push_str(&format!("\n（长短信缺失部分分片：已收 {count}/{total}）"));
        }
        body
    }
}

struct SmsDeletion {
    at: Instant,
    verify_index: bool,
}

impl SmsDeletion {
    fn new(at: Instant) -> Self {
        Self {
            at,
            verify_index: false,
        }
    }
}

#[derive(Default)]
struct SmsInbox {
    groups: HashMap<(String, ConcatRef, u8), SmsGroup>,
    // A modem may reuse an index after a delete with a lost response.
    tracked: HashMap<u32, Vec<u8>>,
    deletions: BTreeMap<u32, SmsDeletion>,
}

impl SmsInbox {
    fn accept(&mut self, index: u32, sms: Sms, now: Instant) -> Option<Sms> {
        if self.tracked.contains_key(&index) {
            return None;
        }
        let Some(concat) = sms.concat.filter(|part| part.total > 1) else {
            return Some(sms);
        };
        let group = self
            .groups
            .entry((sms.sender, concat.reference, concat.total))
            .or_insert_with(|| SmsGroup {
                parts: BTreeMap::new(),
                indices: vec![],
                flush_at: now + CONCAT_TIMEOUT,
                retry_at: None,
            });
        if let Some(previous) = group.parts.get(&concat.sequence) {
            // A reused reference can collide with an in-flight message. Keep
            // conflicting SIM records available for a later scan.
            if previous != &sms.text {
                log(&format!(
                    "SMS index={index} retained: conflicting concatenation part"
                ));
                return None;
            }
        } else {
            group.parts.insert(concat.sequence, sms.text);
            group.flush_at = if group.parts.len() == usize::from(concat.total) {
                now
            } else {
                now + CONCAT_TIMEOUT
            };
        }
        group.indices.push(index);
        self.tracked.insert(index, sms.pdu);
        None
    }

    fn receive(
        &mut self,
        modem: &mut Modem,
        client: &reqwest::blocking::Client,
        cfg: &Config,
        index: u32,
        sms: Sms,
    ) {
        if let Some(sms) = self.accept(index, sms, Instant::now()) {
            match post(client, cfg, &sms.sender, &sms.text) {
                Ok(()) => {
                    self.tracked.insert(index, sms.pdu);
                    self.deletions
                        .insert(index, SmsDeletion::new(Instant::now()));
                    self.delete_due(modem);
                }
                Err(e) => log(&format!("SMS index={index} retained: {e}")),
            }
        }
    }

    fn forward_due(&mut self, now: Instant, mut deliver: impl FnMut(&str, &str) -> Result<()>) {
        self.groups.retain(|(sender, _, total), group| {
            if group.deadline() > now {
                return true;
            }
            match deliver(sender, &group.body(*total)) {
                Ok(()) => {
                    for &index in &group.indices {
                        self.deletions.insert(index, SmsDeletion::new(now));
                    }
                    false
                }
                Err(e) => {
                    log(&format!(
                        "multipart SMS retained ({} parts): {e}",
                        group.parts.len()
                    ));
                    group.retry_at = Some(Instant::now() + SMS_RETRY);
                    true
                }
            }
        });
    }

    fn delete_due(&mut self, modem: &mut Modem) {
        let now = Instant::now();
        self.deletions.retain(|index, deletion| {
            if deletion.at > now {
                return true;
            }
            let outcome = (|| {
                if deletion.verify_index {
                    match modem.read_message(*index)? {
                        Some(sms) if self.tracked.get(index) == Some(&sms.pdu) => {}
                        Some(_) => {
                            modem.pending.push_back(*index);
                            return Ok(false);
                        }
                        None => return Ok(false),
                    }
                }
                modem.delete_message(*index)?;
                Ok::<_, String>(true)
            })();
            match outcome {
                Ok(deleted) => {
                    self.tracked.remove(index);
                    if deleted {
                        log(&format!("forwarded and deleted SMS index={index}"));
                    }
                    false
                }
                Err(e) => {
                    log(&format!(
                        "SMS index={index} forwarded, deletion will retry: {e}"
                    ));
                    deletion.at = Instant::now() + SMS_RETRY;
                    deletion.verify_index = true;
                    true
                }
            }
        });
    }

    fn deadline(&self) -> Option<Instant> {
        self.groups
            .values()
            .map(SmsGroup::deadline)
            .chain(self.deletions.values().map(|deletion| deletion.at))
            .min()
    }
}
fn safe_record(p: &Path) -> Option<Value> {
    let m = fs::symlink_metadata(p).ok()?;
    if !m.is_file()
        || m.mode() & 0o022 != 0
        || m.uid() != unsafe { libc::getuid() }
        || m.len() > 65536
    {
        return None;
    }
    serde_json::from_slice(&fs::read(p).ok()?).ok()
}
fn save(p: &Path, r: &Value) -> Result<()> {
    let tmp = p.with_extension("tmp");
    let mut f = OpenOptions::new()
        .write(true)
        .create(true)
        .truncate(true)
        .mode(0o600)
        .custom_flags(libc::O_NOFOLLOW)
        .open(&tmp)
        .map_err(|e| e.to_string())?;
    f.set_permissions(fs::Permissions::from_mode(0o600))
        .map_err(|e| e.to_string())?;
    serde_json::to_writer(&mut f, r).map_err(|e| e.to_string())?;
    f.write_all(b"\n").map_err(|e| e.to_string())?;
    f.sync_all().map_err(|e| e.to_string())?;
    fs::rename(tmp, p).map_err(|e| e.to_string())
}
fn next_queue(root: &Path) -> Result<Option<(PathBuf, Value)>> {
    if !root.exists() {
        return Ok(None);
    }
    let mut paths: Vec<PathBuf> = fs::read_dir(root)
        .map_err(|e| e.to_string())?
        .filter_map(|e| e.ok().map(|e| e.path()))
        .filter(|p| p.extension().is_some_and(|x| x == "json"))
        .collect();
    paths.sort();
    for p in paths {
        if let Some(mut r) = safe_record(&p) {
            if r["status"] != "queued" {
                continue;
            }
            if !valid_number(r["number"].as_str().unwrap_or("")) {
                r["status"] = json!("failed");
                r["error"] = json!("invalid phone number");
                save(&p, &r)?;
                continue;
            }
            return Ok(Some((p, r)));
        }
    }
    Ok(None)
}
fn run_call(cfg: &Config, number: &str, incoming: bool, record: Option<&Value>) -> Result<i32> {
    if incoming && digits(number) != digits(&cfg.owner) {
        return Err("untrusted caller".into());
    }
    let mut cmd = Command::new(&cfg.worker);
    if incoming {
        cmd.arg("--answer");
    }
    cmd.args(["--port", &cfg.port])
        .env("A7670_CALL_NUMBER", number)
        .env("A7670_TRUSTED_CALLER", &cfg.owner)
        .env_remove("A7670_CONTACT_NAME")
        .env_remove("A7670_CALL_REASON");
    if let Some(r) = record {
        let name: String = r["contact_name"]
            .as_str()
            .unwrap_or("")
            .chars()
            .take(100)
            .collect();
        let reason: String = r["reason"]
            .as_str()
            .unwrap_or("")
            .chars()
            .take(600)
            .collect();
        cmd.env("A7670_CONTACT_NAME", name)
            .env("A7670_CALL_REASON", reason);
        if digits(number) != digits(&cfg.owner) {
            cmd.arg("--no-background");
        }
    }
    cmd.status()
        .map(|s| s.code().unwrap_or(-1))
        .map_err(|_| "phone worker could not start".into())
}
fn outgoing(cfg: &Config, p: &Path, mut r: Value) -> Result<()> {
    r["status"] = json!("dialing");
    save(p, &r)?;
    let number = r["number"].as_str().unwrap_or("").to_string();
    match run_call(cfg, &number, false, Some(&r)) {
        Ok(code) => {
            r["status"] = json!(if code == 0 { "completed" } else { "failed" });
            r["exit_code"] = json!(code);
        }
        Err(_) => {
            r["status"] = json!("failed");
            r["error"] = json!("phone_worker_unavailable");
        }
    }
    save(p, &r)
}
// Directory notifications wake outbound dispatch immediately. Completed JSON jobs
// are scanned only at startup/notifications, with a slow recovery scan as a fallback.
struct QueueWatch {
    file: File,
}
impl QueueWatch {
    fn new(root: &Path) -> Result<Self> {
        fs::create_dir_all(root).map_err(|e| e.to_string())?;
        let path = std::ffi::CString::new(root.as_os_str().as_encoded_bytes())
            .map_err(|_| "invalid queue path")?;
        let fd = unsafe { libc::inotify_init1(libc::IN_NONBLOCK | libc::IN_CLOEXEC) };
        if fd < 0 {
            return Err(std::io::Error::last_os_error().to_string());
        }
        let file = unsafe { File::from_raw_fd(fd) };
        if unsafe {
            libc::inotify_add_watch(
                fd,
                path.as_ptr(),
                libc::IN_CLOSE_WRITE
                    | libc::IN_MOVED_TO
                    | libc::IN_CREATE
                    | libc::IN_DELETE_SELF
                    | libc::IN_MOVE_SELF,
            )
        } < 0
        {
            return Err(std::io::Error::last_os_error().to_string());
        }
        Ok(Self { file })
    }
    fn drain(&mut self) {
        let mut b = [0u8; 4096];
        while self.file.read(&mut b).is_ok_and(|n| n > 0) {}
    }
}
fn listen(cfg: &Config) -> Result<()> {
    let client = reqwest::blocking::Client::builder()
        .timeout(Duration::from_secs(15))
        .redirect(reqwest::redirect::Policy::none())
        .build()
        .map_err(|_| "HTTP client init failed")?;
    let mut sms = SmsInbox::default();
    loop {
        let run: Result<()> = (|| {
            let mut watcher = QueueWatch::new(&cfg.queue).ok();
            let mut check_queue = true;
            let mut m = Modem::open(&cfg.port)?;
            m.initialize()?;
            log("Rust modem listener ready");
            let mut next = Instant::now();
            loop {
                if Instant::now() >= next {
                    for (index, message) in m.list_messages()? {
                        sms.receive(&mut m, &client, cfg, index, message);
                    }
                    next = Instant::now() + Duration::from_secs(300);
                    check_queue = true;
                }
                while let Some(index) = m.pending.pop_front() {
                    if !sms.tracked.contains_key(&index) {
                        if let Some(message) = m.read_message(index)? {
                            sms.receive(&mut m, &client, cfg, index, message);
                        }
                    }
                }
                sms.forward_due(Instant::now(), |sender, body| {
                    post(&client, cfg, sender, body)
                });
                sms.delete_due(&mut m);
                if check_queue {
                    check_queue = false;
                    if let Some((p, r)) = next_queue(&cfg.queue)? {
                        if !m
                            .command("AT+CLCC", 3)?
                            .iter()
                            .any(|s| s.starts_with("+CLCC:"))
                        {
                            drop(m);
                            outgoing(cfg, &p, r)?;
                            return Ok(());
                        }
                    }
                }
                if let Some(caller) = m.incoming.pop_front() {
                    if digits(&caller) != digits(&cfg.owner) || digits(&cfg.owner).is_empty() {
                        m.command("AT+CHUP", 10)?;
                        log("rejected untrusted incoming call");
                        continue;
                    }
                    drop(m);
                    let code = run_call(cfg, &caller, true, None)?;
                    log(&format!("phone worker exited with code {code}"));
                    return Ok(());
                }
                if !m.pending.is_empty() {
                    continue;
                }
                let timeout = next
                    .min(sms.deadline().unwrap_or(next))
                    .saturating_duration_since(Instant::now())
                    .min(if watcher.is_some() {
                        Duration::from_secs(300)
                    } else {
                        Duration::from_secs(5)
                    });
                if let Some(line) =
                    m.line_or_event(timeout, watcher.as_ref().map(|w| w.file.as_raw_fd()))?
                {
                    m.unsolicited(&line);
                } else {
                    check_queue = true;
                    if let Some(w) = watcher.as_mut() {
                        w.drain();
                    }
                }
            }
        })();
        if let Err(e) = run {
            log(&format!("modem loop failed: {e}; retrying in 5 seconds"));
            thread::sleep(Duration::from_secs(5));
        }
    }
}
fn main() {
    let result = (|| {
        let cfg = Config::env()?;
        if env::args().any(|a| a == "--check") {
            println!(
                "{}",
                json!({"ok":true,"rust_listener":true,"owner_configured":true,"queue_path_configured":true})
            );
            return Ok(());
        }
        if env::args().any(|a| a == "--test-webhook") {
            let c = reqwest::blocking::Client::builder()
                .timeout(Duration::from_secs(15))
                .build()
                .map_err(|_| "HTTP client init failed")?;
            return post(&c, &cfg, "系统测试", "通信模块短信转发服务测试");
        }
        listen(&cfg)
    })();
    if let Err(e) = result {
        eprintln!("{e}");
        std::process::exit(2);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn clip_accepts_plain_and_ucs2_numbers() {
        let sample = "+12025550100";
        let encoded: String = sample.encode_utf16().map(|n| format!("{n:04X}")).collect();
        assert_eq!(clip_number(sample), sample);
        assert_eq!(clip_number(&encoded), sample);
        assert_eq!(clip_number("010101010101"), "010101010101");
        assert_eq!(clip_number("unavailable"), "");
        assert_eq!(digits("+8613800138000"), "13800138000");
        assert!(valid_number("+8613800138000"));
        assert!(!valid_number("13800138000;ATD"));
    }
    #[test]
    fn fields() {
        assert_eq!(
            quoted("+CLIP: \"00310032\",129,,,\"example\""),
            vec!["00310032", "example"]
        );
    }

    fn pdu_hex(first: u8, oa: &[u8], dcs: u8, udl: usize, data: &[u8]) -> String {
        // A nonempty service centre address and a seven-octet timestamp.
        let mut pdu = vec![3, 0x91, 0x21, 0x43, first];
        pdu.extend_from_slice(oa);
        pdu.extend_from_slice(&[0, dcs, 0x62, 0x11, 0x62, 0x01, 0, 0, 0x23]);
        pdu.push(udl.try_into().unwrap());
        pdu.extend_from_slice(data);
        pdu.iter().map(|byte| format!("{byte:02X}")).collect()
    }

    const INTL_OA: [u8; 8] = [11, 0x91, 0x21, 0x20, 0x55, 0x05, 0x01, 0xF0];

    fn concat_udh(reference: ConcatRef, total: u8, sequence: u8) -> Vec<u8> {
        match reference {
            ConcatRef::EightBit(id) => vec![5, 0, 3, id, total, sequence],
            ConcatRef::SixteenBit(id) => {
                let [hi, lo] = id.to_be_bytes();
                vec![6, 8, 4, hi, lo, total, sequence]
            }
        }
    }

    fn ucs2_pdu(text: &str, mut udh: Vec<u8>) -> String {
        let first = if udh.is_empty() { 0 } else { 0x40 };
        udh.extend(text.encode_utf16().flat_map(u16::to_be_bytes));
        pdu_hex(first, &INTL_OA, 0x08, udh.len(), &udh)
    }

    fn pack_septets(udh: &[u8], septets: &[u8]) -> (usize, Vec<u8>) {
        let header_septets = (udh.len() * 8).div_ceil(7);
        let udl = header_septets + septets.len();
        let mut data = vec![0; (udl * 7).div_ceil(8)];
        data[..udh.len()].copy_from_slice(udh);
        for (i, &septet) in septets.iter().enumerate() {
            for bit in 0..7 {
                if septet & (1 << bit) != 0 {
                    let pos = (header_septets + i) * 7 + bit;
                    data[pos / 8] |= 1 << (pos % 8);
                }
            }
        }
        (udl, data)
    }

    #[test]
    fn single_ucs2_and_one_part_header_forward_immediately() {
        let mut inbox = SmsInbox::default();
        for (i, udh) in [vec![], concat_udh(ConcatRef::EightBit(42), 1, 1)]
            .into_iter()
            .enumerate()
        {
            let sms = parse_deliver(&ucs2_pdu("你好，世界！🌏", udh))
                .unwrap()
                .unwrap();
            let single = inbox.accept(i as u32 + 1, sms, Instant::now()).unwrap();
            assert_eq!(single.sender, "+12025550100");
            assert_eq!(single.text, "你好，世界！🌏");
        }
        assert!(inbox.deadline().is_none());
    }

    #[test]
    fn out_of_order_chinese_segments_for_both_reference_widths() {
        for reference in [ConcatRef::EightBit(42), ConcatRef::SixteenBit(0x4321)] {
            for order in [&[2, 1][..], &[3, 1, 2], &[3, 1, 4, 2]] {
                let now = Instant::now();
                let total = order.len() as u8;
                let phrases = [
                    "在银河的边缘 ",
                    " 有一颗星星，",
                    "正在发光。",
                    "这里是第四片。",
                ];
                let mut inbox = SmsInbox::default();
                for (i, &sequence) in order.iter().enumerate() {
                    let pdu = ucs2_pdu(
                        phrases[usize::from(sequence - 1)],
                        concat_udh(reference, total, sequence),
                    );
                    let sms = parse_deliver(&pdu).unwrap().unwrap();
                    assert_eq!(
                        sms.concat,
                        Some(Concat {
                            reference,
                            total,
                            sequence
                        })
                    );
                    inbox.accept(i as u32 + 1, sms, now);
                    let expected_delay = if i + 1 == order.len() {
                        Duration::ZERO
                    } else {
                        CONCAT_TIMEOUT
                    };
                    assert_eq!(inbox.deadline(), Some(now + expected_delay));
                }
                let indices: Vec<_> = (1..=u32::from(total)).collect();
                assert_eq!(inbox.groups.values().next().unwrap().indices, indices);
                let mut delivered = vec![];
                for _ in 0..2 {
                    inbox.forward_due(now, |sender, body| {
                        assert_eq!(sender, "+12025550100");
                        delivered.push(body.to_owned());
                        Ok(())
                    });
                }
                assert_eq!(delivered, [phrases[..order.len()].concat()]);
                assert_eq!(inbox.deletions.keys().copied().collect::<Vec<_>>(), indices);
            }
        }
    }

    #[test]
    fn gsm7_extension_and_udh_padding() {
        let septets = [
            0x48, 0x69, 0x1B, 0x14, 0x1B, 0x28, 0x1B, 0x29, 0x1B, 0x2f, 0x1B, 0x3c, 0x1b, 0x3d,
            0x1b, 0x3e, 0x1b, 0x40, 0x1b, 0x65, 0x1b, 0x0a, 0x00,
        ];
        for udh in [
            vec![],
            concat_udh(ConcatRef::EightBit(42), 2, 1),
            concat_udh(ConcatRef::SixteenBit(0x4321), 2, 1),
            vec![8, 0, 3, 42, 2, 1, 0x70, 1, 9],
        ] {
            let (udl, data) = pack_septets(&udh, &septets);
            let pdu = pdu_hex(
                if udh.is_empty() { 0 } else { 0x40 },
                &INTL_OA,
                0,
                udl,
                &data,
            );
            let sms = parse_deliver(&pdu).unwrap().unwrap();
            assert_eq!(sms.text, "Hi^{}\\[~]|€\x0c@");
            assert_eq!(sms.concat.is_some(), !udh.is_empty());
        }
    }

    #[test]
    fn numeric_and_alphanumeric_senders_and_eight_bit_payload() {
        let (chars, address) = pack_septets(&[], b"NOTICE");
        let mut oa = vec![(chars * 7).div_ceil(4) as u8, 0xd0];
        oa.extend(address);
        let sample = b"caf\xc3\xa9\xff";
        for (oa, sender) in [
            (&oa[..], "NOTICE"),
            (&[5, 0xa1, 0x21, 0x43, 0xf5][..], "12345"),
        ] {
            let pdu = pdu_hex(0, oa, 0xf4, sample.len(), sample);
            let sms = parse_deliver(&pdu).unwrap().unwrap();
            assert_eq!(sms.sender, sender);
            assert_eq!(sms.text, "café�");
        }
    }

    #[test]
    fn missing_segments_flush_18_seconds_after_last_new_part() {
        let now = Instant::now();
        let later = now + Duration::from_secs(10);
        let duplicate_time = later + Duration::from_secs(11);
        let mut inbox = SmsInbox::default();
        let part = |sequence, body| {
            parse_deliver(&ucs2_pdu(
                body,
                concat_udh(ConcatRef::EightBit(42), 4, sequence),
            ))
            .unwrap()
            .unwrap()
        };
        inbox.accept(9, part(3, "第三片"), now);
        assert_eq!(inbox.deadline(), Some(now + CONCAT_TIMEOUT));
        inbox.accept(5, part(1, "第一片"), later);
        inbox.accept(5, part(1, "第一片"), duplicate_time);
        inbox.accept(6, part(1, "第一片"), duplicate_time);
        inbox.accept(7, part(1, "冲突片"), duplicate_time);
        assert_eq!(inbox.deadline(), Some(later + CONCAT_TIMEOUT));
        assert_eq!(inbox.groups.values().next().unwrap().indices, [9, 5, 6]);
        assert!(!inbox.tracked.contains_key(&7));
        let deadline = inbox.deadline().unwrap();
        inbox.forward_due(deadline - Duration::from_millis(1), |_, _| {
            panic!("incomplete group forwarded before the deadline")
        });
        inbox.forward_due(deadline, |_, body| {
            assert_eq!(body, "第一片第三片\n（长短信缺失部分分片：已收 2/4）");
            Err("simulated webhook failure".into())
        });
        assert!(inbox.deletions.is_empty());
        assert_eq!(inbox.groups.len(), 1);
        let retry = inbox.deadline().unwrap();
        inbox.forward_due(retry, |_, body| {
            assert_eq!(body, "第一片第三片\n（长短信缺失部分分片：已收 2/4）");
            Ok(())
        });
        assert!(inbox.groups.is_empty());
        assert_eq!(
            inbox.deletions.keys().copied().collect::<Vec<_>>(),
            [5, 6, 9]
        );
    }

    #[test]
    fn non_deliver_and_malformed_pdus_are_ignored_safely() {
        assert_eq!(parse_deliver("0001").unwrap(), None);
        for invalid in ["", "0", "x000", "0100", "0040", "00F000"] {
            assert!(parse_deliver(invalid).is_err(), "{invalid}");
        }
        for udh in [
            vec![6, 0, 3, 1, 2, 1],
            vec![5, 0, 3, 1, 2, 0],
            vec![5, 0, 3, 1, 2, 3],
        ] {
            assert!(parse_deliver(&ucs2_pdu("", udh)).is_err());
        }
    }
    #[test]
    fn queue_claim_and_permissions() {
        let p = env::temp_dir().join(format!("halna-native-test-{}", std::process::id()));
        let _ = fs::remove_dir_all(&p);
        fs::create_dir(&p).unwrap();
        let job = p.join("job.json");
        save(&job, &json!({"status":"queued","number":"13800138000"})).unwrap();
        assert!(next_queue(&p).unwrap().is_some());
        save(&job, &json!({"status":"dialing","number":"13800138000"})).unwrap();
        assert!(next_queue(&p).unwrap().is_none());
        assert_eq!(fs::metadata(&job).unwrap().mode() & 0o777, 0o600);
        fs::remove_dir_all(&p).unwrap();
    }
    #[test]
    fn queue_notifications() {
        let p = env::temp_dir().join(format!("halna-watch-test-{}", std::process::id()));
        fs::create_dir_all(&p).unwrap();
        let mut w = QueueWatch::new(&p).unwrap();
        save(
            &p.join("job.json"),
            &json!({"status":"queued","number":"13800138000"}),
        )
        .unwrap();
        let mut fd = libc::pollfd {
            fd: w.file.as_raw_fd(),
            events: libc::POLLIN,
            revents: 0,
        };
        assert_eq!(unsafe { libc::poll(&mut fd, 1, 1000) }, 1);
        w.drain();
        assert_eq!(unsafe { libc::poll(&mut fd, 1, 0) }, 0);
        fs::remove_dir_all(p).unwrap();
    }
    fn modem_pty() -> (Modem, File) {
        let mut master = 0;
        let mut slave = 0;
        assert_eq!(
            unsafe {
                libc::openpty(
                    &mut master,
                    &mut slave,
                    std::ptr::null_mut(),
                    std::ptr::null(),
                    std::ptr::null(),
                )
            },
            0
        );
        let mut term: libc::termios = unsafe { std::mem::zeroed() };
        unsafe {
            libc::tcgetattr(slave, &mut term);
            libc::cfmakeraw(&mut term);
            libc::tcsetattr(slave, libc::TCSANOW, &term);
        }
        let slave = unsafe { File::from_raw_fd(slave) };
        let master = unsafe { File::from_raw_fd(master) };
        let modem = Modem {
            file: slave,
            buffer: vec![],
            pending: VecDeque::new(),
            incoming: VecDeque::new(),
        };
        (modem, master)
    }

    #[test]
    fn modem_unsolicited_during_response() {
        let (mut m, mut master) = modem_pty();
        let child = thread::spawn(move || {
            let mut b = [0; 100];
            master.read(&mut b).unwrap();
            master.write_all(b"\r\n+CMTI: \"SM\",4\r\n+CLIP: \"13800138000\",129\r\n+CLCC: 1,1,4,0,0\r\nOK\r\n").unwrap();
            master
        });
        let response = m.command("AT+CLCC", 2).unwrap();
        assert_eq!(response, vec!["+CLCC: 1,1,4,0,0"]);
        assert_eq!(m.pending.pop_front(), Some(4));
        assert_eq!(m.incoming.pop_front(), Some("13800138000".into()));
        child.join().unwrap();
    }

    #[test]
    fn startup_scan_assembles_preexisting_pdu_records() {
        let (mut modem, mut master) = modem_pty();
        let child = thread::spawn(move || {
            let mut command = [0; 10];
            master.read_exact(&mut command).unwrap();
            assert_eq!(&command, b"AT+CMGL=4\r");
            let reference = ConcatRef::SixteenBit(0x1234);
            let first = ucs2_pdu("重启", concat_udh(reference, 2, 1));
            let second = ucs2_pdu("前收件", concat_udh(reference, 2, 2));
            write!(
                master,
                "\r\n+CMGL: 2,1,,26\r\n{second}\r\n+CMGL: 3,2,,1\r\n0001\r\n+CMTI: \"SM\",4\r\n+CMGL: 4,0,,24\r\n{first}\r\nOK\r\n"
            ).unwrap();
            master
        });
        let mut inbox = SmsInbox::default();
        let now = Instant::now();
        let messages = modem.list_messages().unwrap();
        assert_eq!(messages.len(), 2);
        for (index, sms) in messages {
            inbox.accept(index, sms, now);
        }
        let mut forwarded = vec![];
        inbox.forward_due(now, |_, body| {
            forwarded.push(body.to_owned());
            Ok(())
        });
        assert_eq!(forwarded, ["重启前收件"]);
        assert_eq!(modem.pending.pop_front(), Some(4));
        assert_eq!(inbox.deletions.keys().copied().collect::<Vec<_>>(), [2, 4]);
        child.join().unwrap();
    }

    #[test]
    fn deletion_retry_only_deletes_the_forwarded_pdu() {
        let original = ucs2_pdu("原短信", vec![]);
        for changed in [false, true] {
            let current = if changed {
                ucs2_pdu("新短信", vec![])
            } else {
                original.clone()
            };
            let (mut modem, mut master) = modem_pty();
            let child = thread::spawn(move || {
                let mut command = [0; 10];
                master.read_exact(&mut command).unwrap();
                assert_eq!(&command, b"AT+CMGR=2\r");
                write!(master, "\r\n+CMGR: 1,,20\r\n{current}\r\nOK\r\n").unwrap();
                if !changed {
                    master.read_exact(&mut command).unwrap();
                    assert_eq!(&command, b"AT+CMGD=2\r");
                    master.write_all(b"\r\nOK\r\n").unwrap();
                }
                master
            });
            let mut inbox = SmsInbox::default();
            inbox.tracked.insert(2, hex_bytes(&original).unwrap());
            inbox.deletions.insert(
                2,
                SmsDeletion {
                    at: Instant::now(),
                    verify_index: true,
                },
            );
            inbox.delete_due(&mut modem);
            assert!(inbox.deletions.is_empty());
            assert!(inbox.tracked.is_empty());
            assert_eq!(modem.pending.pop_front(), changed.then_some(2));
            child.join().unwrap();
        }
    }

    #[test]
    fn friend_worker_flags_and_task_unicode() {
        let p = env::temp_dir().join(format!("halna-worker-test-{}", std::process::id()));
        fs::create_dir_all(&p).unwrap();
        let worker = p.join("worker");
        fs::write(
            &worker,
            b"#!/bin/sh\nprintf '%s\n' \"$@\" > \"$0.args\"\nprintf '%s\n' \"$A7670_CALL_NUMBER\" \"$A7670_TRUSTED_CALLER\" \"$A7670_CONTACT_NAME\" \"$A7670_CALL_REASON\" > \"$0.env\"\n",
        )
        .unwrap();
        fs::set_permissions(&worker, fs::Permissions::from_mode(0o700)).unwrap();
        let cfg = Config {
            port: "/dev/null".into(),
            webhook: String::new(),
            secret: String::new(),
            local: String::new(),
            owner: "13800138000".into(),
            worker: worker.clone(),
            queue: p.clone(),
        };
        let reason = "联系 +12025550101，聊聊游戏。".repeat(100);
        let record = json!({"number":"13800138001","contact_name":"新朋友","reason":reason,"status":"queued"});
        let job = p.join("call.json");
        save(&job, &record).unwrap();
        outgoing(&cfg, &job, record).unwrap();
        let args = fs::read_to_string(worker.with_extension("args")).unwrap();
        assert_eq!(args, "--port\n/dev/null\n--no-background\n");
        let worker_env = fs::read_to_string(worker.with_extension("env")).unwrap();
        assert_eq!(
            worker_env,
            format!(
                "13800138001\n13800138000\n新朋友\n{}\n",
                reason.chars().take(600).collect::<String>()
            )
        );
        assert_eq!(safe_record(&job).unwrap()["status"], "completed");
        assert!(run_call(&cfg, "13800138001", true, None).is_err());
        assert_eq!(run_call(&cfg, "13800138000", true, None).unwrap(), 0);
        assert_eq!(
            fs::read_to_string(worker.with_extension("args")).unwrap(),
            "--answer\n--port\n/dev/null\n"
        );
        assert_eq!(
            fs::read_to_string(worker.with_extension("env")).unwrap(),
            "13800138000\n13800138000\n\n\n"
        );
        fs::remove_dir_all(p).unwrap();
    }
}
