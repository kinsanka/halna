"""Native cron pre-run gate. Silent ticks never instantiate an agent."""
from pathlib import Path
import json
import os
import sys

home = Path(os.environ.get("HERMES_HOME", Path.home() / ".hermes"))
sys.path.insert(0, str(home / "hermes-agent"))
import hermes_bootstrap
sys.path.insert(0, str(home / "plugins"))
from halna_assistant.assistant import Assistant
from cron.executions import get_execution, list_executions

a = Assistant(home)
a.reconcile(get_execution)
job_id = a.config()["reminder_job_id"]
live = [r for r in list_executions(job_id=job_id, limit=3)
        if r["status"] == "running"] if job_id else []
print(json.dumps(a.due(live[0]["id"] if len(live) == 1 else ""), ensure_ascii=False))
