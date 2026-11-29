"""Offline incremental indexing against the gateway's existing qmd store."""
from contextlib import closing
import os
from pathlib import Path
import re
import signal
import sqlite3
import subprocess


class QmdError(RuntimeError):
    pass


class Qmd:
    def __init__(self, home):
        self.root = home / "assistant/qmd"
        self.index = self.root / "cache/qmd/index.sqlite"
        self.cli = self.root / "runtime/node_modules/.bin/qmd"
        override = os.environ.get("HALNA_NODE", "").strip()
        if override and Path(override).is_file():
            self.node = Path(override)
        else:
            nodes = sorted((home / "tools").glob("node-*/bin/node"))
            if nodes:
                self.node = nodes[-1]
            else:
                import shutil as _shutil
                found = _shutil.which("node")
                self.node = Path(found) if found else (home / "tools/node/bin/node")
        self.env = {
            "HOME": str(home.parent),
            "PATH": f"{self.node.parent}:/usr/local/bin:/usr/bin:/bin",
            "LANG": "C.UTF-8",
            "QMD_CONFIG_DIR": str(self.root / "config"),
            "XDG_CACHE_HOME": str(self.root / "cache"),
            "QMD_FORCE_CPU": "1",
            "QMD_EMBED_PARALLELISM": "1",
            "NODE_LLAMA_CPP_SKIP_DOWNLOAD": "true",
        }

    def command(self, stage, script, *args, capture=False):
        try:
            with subprocess.Popen(
                ["/usr/bin/unshare", "--user", "--map-current-user", "--net", "--wd",
                 str(self.root), str(self.node), str(script), *args],
                env=self.env, text=True, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, start_new_session=True,
            ) as process:
                try:
                    output, _ = process.communicate(timeout=780)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    process.communicate()
                    raise QmdError(stage) from None
                if process.returncode:
                    raise QmdError(stage)
        except OSError:
            raise QmdError(stage) from None
        return output

    def fingerprint(self):
        value = self.command("fingerprint", Path(__file__).with_name("qmd-fingerprint.mjs"),
                             capture=True).strip()
        if not re.fullmatch(r"[0-9a-f]{64}", value):
            raise QmdError("fingerprint_format")
        return value

    def status(self):
        value = self.command("status", self.cli, "status", capture=True)
        return parse_status(value)

    def reader(self):
        return sqlite3.connect(self.index.as_uri() + "?mode=ro", uri=True, timeout=2)

    def run(self, previous, force, report):
        start = self.fingerprint()
        before = self.status()
        report["before"] = before
        if not (force or start != previous or before["orphaned"] or before["pending"]):
            report.update(result="unchanged", after=before)
            return start

        # Hold a read transaction across all three operations as a WAL reader probe.
        with closing(self.reader()) as reader:
            mode = reader.execute("PRAGMA journal_mode").fetchone()[0]
            if mode != "wal":
                raise QmdError("index_requires_wal")
            reader.execute("BEGIN")
            sql = "SELECT count(*) FROM documents WHERE active=1"
            snapshot = reader.execute(sql).fetchone()
            for step in ("update", "embed", "cleanup"):
                self.command(step, self.cli, step)
            if reader.execute(sql).fetchone() != snapshot:
                raise QmdError("wal_reader_snapshot")
        with closing(self.reader()) as reader:
            reader.execute(sql).fetchone()
        after = self.status()
        report.update(after=after, wal_reader_verified=True, result="updated")
        if after["pending"] or after["orphaned"]:
            raise QmdError("index_not_fully_maintained")
        # A concurrent vault write needs a fresh pass, even if qmd's scan missed it.
        return start if self.fingerprint() == start else None


def parse_status(stdout):
    labels = {"Total": "files", "Vectors": "vectors", "Orphaned": "orphaned", "Pending": "pending"}
    counts = re.findall(r"^\s*(Total|Vectors|Orphaned|Pending):\s*([\d,]+)", stdout, re.M)
    data = {labels[key]: int(value.replace(",", "")) for key, value in counts}
    if "files" not in data or "vectors" not in data:
        raise QmdError("status_format")
    return {"orphaned": 0, "pending": 0, **data}
