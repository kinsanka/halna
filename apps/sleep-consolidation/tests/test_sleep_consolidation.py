"""Private fixtures for Halna's sleep maintenance. No gateway, model, modem or network."""
from contextlib import closing, redirect_stdout
from datetime import datetime, timedelta
import io
import json
from pathlib import Path
import sqlite3
import stat
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import Mock, patch

import consolidate as job
from files import atomic_json, lock, read_json
import memory
from qmd_job import Qmd, parse_status
from transcript import clean_turn, owner_active, read_turns, Turn

OWNER = "fixture-owner"
PHONE = "1" + "0" * 10
OTHER = "2" + "0" * 10
NIGHT = datetime(2026, 11, 29, 3, 30, tzinfo=job.TZ)
RUN_DAY = NIGHT.date()
OLDER = NIGHT.timestamp() - 3600
CHECK_SLEEP = job.sleeping


def mode(path):
    return stat.S_IMODE(path.stat().st_mode)


def args(**options):
    return SimpleNamespace(**{"dry_run": False, "force": False, "qmd_only": False,
                              "skip_llm": False, "force_qmd": False, **options})


def documents():
    return {
        "MEMORY.md": ("# MEMORY\n\n## Canonical Shared History\n已婚事实。\n宝宝事实。\n\n"
                      "## Memory Discipline\n只记录确切事实。\n§\n" + "普通记忆条目。" * 85 + "\n"),
        "USER.md": ("# USER\n\nINFP。\n伴侣关系事实。\n§\n" + "普通资料条目。" * 85 + "\n"),
    }


def response(**changes):
    return {"daily_note": {"title": "普通互动", "summary": "讨论了计划。确认了时间。",
                           "highlights": ["说好了下次复查"], "open_loops": []},
            "memory_md_updated": None, "user_md_updated": None, "memory_change_reason": "无更新", **changes}


class Fixtures(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.home = self.root / ".hermes"
        self.runtime = self.root / "runtime"
        self.phone_env = self.root / "phone.env"
        self.phone_env.write_text(f'A7670_TRUSTED_CALLER="{PHONE}"\n')
        atomic_json(self.home / "assistant/config.json", {"platform": "feishu", "sender_id": OWNER})
        self.originals = documents()
        directory = self.home / "memories"
        directory.mkdir()
        for filename, contents in self.originals.items():
            (directory / filename).write_text(contents)
        self.db = self.home / "state.db"
        with closing(sqlite3.connect(self.db)) as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE sessions (
                    id TEXT PRIMARY KEY, source TEXT, created_source TEXT, user_id TEXT,
                    chat_type TEXT, title TEXT, parent_session_id TEXT
                );
                CREATE TABLE messages (
                    id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, timestamp REAL,
                    content TEXT, active INTEGER, _compressed_summary INTEGER, observed INTEGER,
                    tool_call_id TEXT, tool_name TEXT, tool_calls TEXT
                );
            """)

    def session(self, key, source="feishu", sender=OWNER, kind="dm", title=None,
                parent=None, created=None):
        with sqlite3.connect(self.db) as db:
            db.execute("INSERT INTO sessions VALUES(?,?,?,?,?,?,?)",
                       (key, source, created, sender, kind, title, parent))

    def message(self, key, content="普通聊天", role="user", timestamp=OLDER, active=1,
                compressed=0, observed=0, call_id=None, tool=None, calls=None):
        with sqlite3.connect(self.db) as db:
            db.execute("INSERT INTO messages VALUES(NULL,?,?,?,?,?,?,?,?,?,?)",
                       (key, role, timestamp, content, active, compressed, observed, call_id, tool, calls))

    def run_job(self, options, now=NIGHT):
        with redirect_stdout(io.StringIO()):
            return job.run(options, home=self.home, runtime=self.runtime,
                           phone_env=self.phone_env, now=now)

    def latest(self):
        return read_json(self.runtime / "latest.json")


class GateTests(Fixtures):
    def setUp(self):
        super().setUp()
        for name, result in (("voice_busy", False), ("sleeping", True)):
            mocked = patch.object(job, name, return_value=result)
            setattr(self, name, mocked.start())
            self.addCleanup(mocked.stop)

    def gate(self, time=NIGHT, force=False):
        return job.gate(time, force, self.home, self.phone_env)

    def test_active_call_blocks_before_sleep_or_chat_lookup(self):
        self.voice_busy.return_value = True
        with patch.object(job, "owner_active", side_effect=AssertionError):
            self.assertEqual(self.gate(), "active_call")
            self.assertIsNone(self.gate(force=True))
        self.sleeping.assert_not_called()

    def test_recent_owner_feishu_and_phone_block_including_attachment_or_emoji(self):
        self.session("feishu")
        self.session("phone", source="cli", title="通话" + PHONE)
        at = NIGHT.timestamp() - 1799
        for session, value in [("feishu", '[{"type":"image_url"}]'), ("phone", "🌙")]:
            with self.subTest(channel=session):
                self.message(session, value, timestamp=at)
                self.assertEqual(self.gate(), "recent_owner_activity")
                with sqlite3.connect(self.db) as db:
                    db.execute("DELETE FROM messages")

    def test_recent_friend_synthetic_turn_or_exact_cutoff_does_not_block(self):
        self.session("a7670-friend-v1-fixture", source="cli", title="通话" + PHONE)
        self.session("phone", source="cli", title="通话" + PHONE)
        self.session("feishu")
        self.message("a7670-friend-v1-fixture", timestamp=NIGHT.timestamp() - 2)
        self.message("phone", "【通话开始】", timestamp=NIGHT.timestamp() - 2)
        self.message("feishu", timestamp=NIGHT.timestamp() - 1800)
        self.assertIsNone(self.gate())

    def test_awake_sleeping_unreachable_and_window(self):
        self.sleeping.return_value = False
        self.assertEqual(self.gate(), "halna_awake_or_unknown")
        self.sleeping.return_value = True
        self.assertIsNone(self.gate())
        self.sleeping.return_value = None
        self.assertIsNone(self.gate())
        self.assertEqual(self.gate(NIGHT.replace(hour=7)), "outside_beijing_sleep_window")
        self.assertEqual(self.gate(NIGHT.replace(hour=1)), "outside_beijing_sleep_window")

    def test_missing_owner_channel_configuration_fails_closed(self):
        self.phone_env.unlink()
        self.assertEqual(self.gate(), "owner_activity_unavailable")

    def test_life_http_parses_only_activity_and_negation(self):
        for text, expected in [("在熟睡", True), ("还没睡着", False), ("起床后谈睡眠", False)]:
            stream = io.BytesIO(json.dumps({"activity": text}).encode())
            opener = Mock()
            opener.open.return_value = stream
            with patch.object(job, "build_opener", return_value=opener):
                self.assertIs(CHECK_SLEEP(), expected)
            opener.open.assert_called_once_with("http://127.0.0.1:9120/api/v1/context", timeout=2)

    def test_run_lock_is_never_bypassed(self):
        with lock(self.runtime / "run.lock"):
            with patch.object(job, "codex") as model, patch.object(job, "Qmd") as qmd:
                self.assertEqual(self.run_job(args(force=True)), 0)
            model.assert_not_called()
            qmd.assert_not_called()


class TranscriptTests(Fixtures):
    def test_authentication_and_tool_turn_filtering(self):
        definitions = [
            ("feishu", {}, True),
            ("owner-phone", {"source": "cli", "title": "通话" + PHONE}, True),
            ("legacy-owner", {"source": "cli", "title": "a7670-phone-mode"}, True),
            ("friend", {"source": "cli", "title": "a7670-friend-v1-fixture"}, False),
            ("a7670-friend-v1-fake-title", {"source": "cli", "title": "通话" + PHONE}, False),
            ("other-call", {"source": "cli", "title": "通话" + OTHER}, False),
            ("group", {"kind": "group"}, False),
            ("other-id", {"sender": "fixture-other"}, False),
            ("cron", {"source": "cron"}, False),
            ("rerouted-cron", {"created": "cron"}, False),
            ("subagent", {"parent": "feishu"}, False),
            ("subagent-phone", {"source": "cli", "title": "通话" + PHONE, "parent": "owner-phone"}, False),
            ("cli", {"source": "cli"}, False),
        ]
        for i, (sid, fields, _) in enumerate(definitions):
            self.session(sid, **fields)
            self.message(sid, "fixture line " + str(i))
        for fields in [
            {"role": "tool"}, {"active": 0}, {"compressed": 1}, {"observed": 1}, {"call_id": "fake"},
            {"role": "assistant", "calls": '[{"id":"fixture"}]'}, {"tool": "fixture-tool"},
        ]:
            self.message("feishu", "excluded synthetic turn", **fields)
        self.message("feishu", "【通话开始】")
        self.message("feishu", "当前生活背景（按需使用）：上下文")
        self.message("feishu", "【近期电话通话近况】\n[00:00] 伴侣: echo")
        self.message("feishu", "keepable assistant text", role="assistant")
        content = read_turns(self.home, self.phone_env, OLDER - 1, NIGHT.timestamp())
        self.assertEqual([(t.channel, t.role, t.text) for t in content], [
            ("飞书", "user", "fixture line 0"), ("电话", "user", "fixture line 1"),
            ("电话", "user", "fixture line 2"), ("飞书", "assistant", "keepable assistant text"),
        ])
        self.assertEqual(read_turns(self.home, self.phone_env, OLDER, NIGHT.timestamp()), [])
        self.assertFalse(owner_active(self.home, self.phone_env, OLDER, NIGHT.timestamp()))

    def test_secret_cleaning_and_echo_removal(self):
        hidden = [PHONE, "sk-" + "fixture", "ghp_" + "fixture", "Bearer " + "fixture",
                  "密码：" + "fixture", "https://" + "example.invalid/a?secret=fixture",
                  "-----BEGIN " + "FIXTURE-----\ninternal\n-----END FIXTURE-----"]
        for value in hidden:
            with self.subTest(kind=hidden.index(value)):
                clean = clean_turn("hello " + value)
                self.assertTrue(clean.startswith("hello"))
                self.assertTrue(value not in clean)
        self.assertEqual(clean_turn("【近期电话通话近况】\n[00:00] Halna: echo\n真实消息"), "真实消息")
        self.assertEqual(clean_turn("当前生活背景（按需使用）：上下文\n真实消息"), "真实消息")
        self.assertEqual(clean_turn("只有正常文字[[END_CALL]]额外内容"), "只有正常文字")


class MemoryTests(Fixtures):
    def decision(self, name, candidate):
        return memory.reject_reason(name, self.originals[name], candidate, memory.LIMITS[name])

    def test_caps_and_minimum_size(self):
        for name in self.originals:
            original = self.originals[name]
            cap = memory.LIMITS[name]
            with self.subTest(name=name):
                self.assertIsNone(self.decision(name, original + "字" * (cap - len(original))))
                self.assertEqual(self.decision(name, original + "字" * (cap + 1 - len(original))), "length")
                self.assertEqual(self.decision(name, original[:399]), "length")
                self.assertEqual(self.decision(name, " "), "empty")
        large = self.originals["MEMORY.md"] + "字" * 1000
        self.assertEqual(memory.reject_reason("MEMORY.md", large, self.originals["MEMORY.md"], 2200),
                         "length")

    def test_exact_canonical_anchors_and_delimiters(self):
        old = self.originals["MEMORY.md"]
        cases = {
            "# MEMORY": "heading", "## Canonical Shared History": "anchor",
            "## Memory Discipline": "anchor", "宝宝事实。": "canonical_facts", "已婚事实。": "canonical_facts",
            "\n§\n": "delimiter",
        }
        for anchor, reason in cases.items():
            with self.subTest(anchor=anchor):
                self.assertEqual(self.decision("MEMORY.md", old.replace(anchor, "\n")), reason)
        user = self.originals["USER.md"]
        self.assertEqual(self.decision("USER.md", user.replace("INFP", "INFJ")), "anchor")
        self.assertEqual(self.decision("USER.md", user.replace("伴侣关系事实。", "其他事实。")), "partner_facts")
        self.assertEqual(self.decision("USER.md", user + "隐藏§分隔符"), "delimiter")
        self.assertIsNone(self.decision("USER.md", user + "日期为2026-11-29。"))

    def test_secret_rejection_including_standalone_prefixes(self):
        for candidate in ["+" + "86 " + PHONE, PHONE, "sk-", "ghp_", "Bearer", "-----BEGIN",
                          "ou_", "oc_", "https://" + "example.invalid?token=fixture"]:
            with self.subTest(kind=len(candidate)):
                self.assertEqual(self.decision("MEMORY.md", self.originals["MEMORY.md"] + candidate), "secret")

    def test_guard_failure_leaves_both_originals_intact(self):
        with patch("memory.atomic_text") as write:
            result = memory.update_memories(self.home, self.originals, response(
                memory_md_updated=self.originals["MEMORY.md"] + "新闻。",
                user_md_updated=self.originals["USER.md"].replace("INFP", "INFJ")),
                memory.LIMITS, RUN_DAY)
        self.assertEqual(result, {"USER.md": "anchor"})
        write.assert_not_called()
        for name, old in self.originals.items():
            self.assertEqual((self.home / "memories" / name).read_text(), old)

    def test_backups_private_atomic_and_pruned_and_lock_respected(self):
        backup = self.home / "halna-deployment-backups/sleep-memory"
        stale = backup / (RUN_DAY - timedelta(days=31)).isoformat()
        stale.mkdir(parents=True)
        changed = {name: value + "新增条目。\n" for name, value in self.originals.items()}
        output = response(memory_md_updated=changed["MEMORY.md"], user_md_updated=changed["USER.md"])
        directory = self.home / "memories"
        with lock(directory / "MEMORY.md.lock"):
            self.assertEqual(memory.update_memories(self.home, self.originals, output, memory.LIMITS, RUN_DAY),
                             {"MEMORY.md": "lock_busy"})
        original_inode = (directory / "MEMORY.md").stat().st_ino
        result = memory.update_memories(self.home, self.originals, output, memory.LIMITS, RUN_DAY)
        self.assertEqual(result, {"MEMORY.md": "updated", "USER.md": "updated"})
        for name, old in self.originals.items():
            path = directory / name
            saved = backup / RUN_DAY.isoformat() / name
            self.assertEqual(path.read_text(), changed[name])
            self.assertEqual(saved.read_text(), old)
            self.assertEqual(mode(path), 0o600)
            self.assertEqual(mode(saved), 0o600)
        self.assertFalse(stale.exists())
        self.assertNotEqual((directory / "MEMORY.md").stat().st_ino, original_inode)
        self.assertEqual(memory.update_memories(self.home, self.originals, output, memory.LIMITS, RUN_DAY),
                         {"MEMORY.md": "changed_during_model", "USER.md": "changed_during_model"})

    def test_daily_note_append_secret_hygiene_and_non_clobber(self):
        directory = self.home / "memories/daily"
        directory.mkdir()
        day = RUN_DAY - timedelta(days=1)
        path = directory / f"{day}.md"
        original = "# Earlier\r\n\r\nExisting text.  "
        path.write_bytes(original.encode())
        output = response()
        output["daily_note"]["highlights"].append("有一个联系标识 " + PHONE)
        timestamp = OLDER - 4 * 3600 + 0.636192
        memory.save_daily_note(self.home, day, RUN_DAY, timestamp, memory.render_note(output))
        saved = path.read_bytes()
        self.assertTrue(saved.startswith(original.encode()))
        self.assertTrue(PHONE.encode() not in saved)
        self.assertIn("## 普通互动".encode(), saved)
        self.assertEqual(mode(path), 0o600)
        self.assertEqual(memory.recorded_run(directory, RUN_DAY), (RUN_DAY.isoformat(), timestamp))
        memory.save_daily_note(self.home, day, RUN_DAY, timestamp + 1, "duplicate")
        self.assertEqual(path.read_bytes(), saved)

    def test_schema_rejects_extra_fields_large_lists_and_invalid_summary(self):
        for field, contents in [("title", "字" * 21), ("summary", "只有一句。"), ("highlights", ["字"] * 6)]:
            output = response()
            output["daily_note"][field] = contents
            with self.assertRaises(ValueError):
                memory.render_note(output)
        with self.assertRaises(ValueError):
            memory.render_note(response(extra="invalid"))


class PipelineTests(Fixtures):
    def setUp(self):
        super().setUp()
        self.session("feishu")
        for name in ("Qmd", "codex"):
            mocked = patch.object(job, name)
            setattr(self, name, mocked.start())
            self.addCleanup(mocked.stop)
        self.Qmd.return_value.run.return_value = "fixture-checksum"
        self.codex.return_value = (response(), memory.LIMITS)

    def test_less_than_two_owner_messages_means_zero_tokens_and_maintenance(self):
        self.message("feishu")
        self.message("feishu", role="assistant")
        self.assertEqual(self.run_job(args(force=True)), 0)
        self.codex.assert_not_called()
        self.Qmd.return_value.run.assert_called_once()
        self.assertEqual(self.latest()["llm"], "insufficient_owner_turns")
        self.assertIn("database", self.latest())

    def test_model_called_once_and_rejected_update_still_writes_daily_note(self):
        self.message("feishu", timestamp=OLDER - 4 * 3600)
        self.message("feishu", timestamp=OLDER - 4 * 3600 + 1)
        self.codex.return_value = (response(memory_md_updated="invalid"), memory.LIMITS)
        self.assertEqual(self.run_job(args(force=True)), 0)
        self.assertEqual(self.latest()["memory_updates"], {"MEMORY.md": "length"})
        self.assertEqual(self.latest()["note_date"], (RUN_DAY - timedelta(days=1)).isoformat())
        self.assertIn("database", self.latest())
        self.assertEqual((self.home / "memories/MEMORY.md").read_text(), self.originals["MEMORY.md"])
        self.assertEqual(self.run_job(args(force=True)), 0)
        self.codex.assert_called_once()
        self.assertEqual(self.latest()["llm"], "already_consolidated")
        self.assertEqual(self.Qmd.return_value.run.call_count, 2)
        self.assertEqual(mode(self.runtime / "state.json"), 0o600)
        self.assertEqual(mode(self.runtime / "latest.json"), 0o600)

    def test_invalid_draft_type_preserves_valid_daily_note(self):
        self.message("feishu", timestamp=OLDER - 1)
        self.message("feishu")
        self.codex.return_value = (response(user_md_updated=[]), memory.LIMITS)
        self.assertEqual(self.run_job(args(force=True)), 0)
        self.assertEqual(self.latest()["memory_updates"], {"USER.md": "type"})
        self.assertEqual(self.latest()["note_date"], RUN_DAY.isoformat())

    def test_first_run_caps_at_36_hours_and_later_run_uses_watermark(self):
        first = NIGHT.timestamp() - 40 * 3600
        self.message("feishu", timestamp=first)
        self.message("feishu", timestamp=first + 1)
        self.assertEqual(self.run_job(args(force=True)), 0)
        self.codex.assert_not_called()
        atomic_json(self.runtime / "state.json", {"last_consolidated_msg_ts": first - 1})
        self.assertEqual(self.run_job(args(force=True)), 0)
        self.codex.assert_called_once()

    def test_torn_state_recovers_from_existing_note_and_previous_day_watermark(self):
        self.message("feishu", timestamp=OLDER - 2)
        self.message("feishu", timestamp=OLDER - 1)
        memory.save_daily_note(self.home, RUN_DAY, RUN_DAY, OLDER - 1, memory.render_note(response()))
        self.assertEqual(self.run_job(args(force=True)), 0)
        self.codex.assert_not_called()
        self.assertEqual(self.latest()["llm"], "already_consolidated")
        self.assertEqual(read_json(self.runtime / "state.json")["last_consolidated_msg_ts"], OLDER - 1)
        (self.runtime / "state.json").unlink()
        self.assertEqual(self.run_job(args(force=True), now=NIGHT + timedelta(days=1)), 0)
        self.codex.assert_not_called()
        self.assertEqual(self.latest()["llm"], "insufficient_owner_turns")

    def test_dry_run_writes_nothing_even_when_eligible(self):
        self.message("feishu", timestamp=OLDER - 1)
        self.message("feishu")
        self.assertEqual(self.run_job(args(force=True, dry_run=True)), 0)
        self.assertFalse(self.runtime.exists())
        self.assertFalse((self.home / "memories/daily").exists())
        self.codex.assert_not_called()
        self.Qmd.assert_not_called()

    def test_failed_model_still_runs_both_local_stages(self):
        self.message("feishu", timestamp=OLDER - 1)
        self.message("feishu")
        self.codex.side_effect = RuntimeError("synthetic failure")
        self.assertEqual(self.run_job(args(force=True)), 1)
        self.assertNotIn("last_consolidated_msg_ts", read_json(self.runtime / "state.json"))
        self.Qmd.return_value.run.assert_called_once()
        self.assertIn("database", self.latest())

    def test_skip_llm_and_qmd_only(self):
        for options, has_db in [(args(force=True, skip_llm=True), True),
                                (args(force=True, qmd_only=True), False)]:
            self.assertEqual(self.run_job(options), 0)
            self.assertEqual(self.latest()["llm"], "disabled")
            self.assertEqual("database" in self.latest(), has_db)
        self.codex.assert_not_called()
        self.assertTrue(self.Qmd.return_value.run.call_args.args[1])

    def test_excerpt_includes_two_owner_turns_under_heavy_assistant_output(self):
        turns = [Turn("飞书", "user", OLDER, "谈话"), Turn("飞书", "user", OLDER, "谈话")]
        turns += [Turn("飞书", "assistant", OLDER, "字" * 650) for _ in range(90)]
        self.assertEqual(sum(row["角色"] == "主人" for row in job.excerpt(turns)), 2)


class MaintenanceTests(Fixtures):
    def test_state_db_uses_only_passive_and_optimize_and_preserves_reader(self):
        calls = []
        real_connect = sqlite3.connect

        def trace(*arguments, **keywords):
            self.assertEqual(keywords["timeout"], 5.0)
            database = real_connect(*arguments, **keywords)
            database.set_trace_callback(calls.append)
            return database

        with closing(real_connect(self.db)) as reader, closing(real_connect(self.db)) as writer:
            reader.execute("BEGIN")
            reader.execute("SELECT count(*) FROM messages").fetchone()
            writer.execute("INSERT INTO messages(id) VALUES(1)")
            writer.commit()
            with patch.object(job.sqlite3, "connect", side_effect=trace):
                counts = job.maintain_database(self.db)
            self.assertEqual(calls, ["PRAGMA wal_checkpoint(PASSIVE)", "PRAGMA optimize"])
            self.assertEqual(reader.execute("SELECT count(*) FROM messages").fetchone()[0], 0)
            self.assertIn("wal_frames", counts)

    def test_qmd_status_and_skip_orphan_cleanup_and_reader(self):
        before = parse_status(" Total: 33 files indexed\n  Vectors: 259 embedded\n  Orphaned: 104 chunks\n")
        after = parse_status(" Total: 36 files indexed\n  Vectors: 250 embedded\n")
        self.assertEqual(before, {"files": 33, "vectors": 259, "orphaned": 104, "pending": 0})
        qmd = Qmd(self.home)
        qmd.index = self.db
        with sqlite3.connect(self.db) as db:
            db.execute("CREATE TABLE documents(active INTEGER)")
        with patch.object(qmd, "fingerprint", return_value="same"), \
                patch.object(qmd, "status", side_effect=[after, before, after]), \
                patch.object(qmd, "command") as command:
            report = {}
            self.assertEqual(qmd.run("same", False, report), "same")
            self.assertEqual(report["result"], "unchanged")
            command.assert_not_called()
            report = {}
            self.assertEqual(qmd.run("same", False, report), "same")
            self.assertEqual([call.args[0] for call in command.call_args_list], ["update", "embed", "cleanup"])
            self.assertTrue(report["wal_reader_verified"])
            self.assertEqual(report["after"], after)


if __name__ == "__main__":
    unittest.main()
