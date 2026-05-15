import json
import time
from pathlib import Path
from flask import request

AUDIT_LOG = "logs/audit.log"

Path("logs").mkdir(exist_ok=True)

def write_audit_log(
    project: str,
    action: str,
    status: str,
    message: str = "",
    services: list | None = None
):
    record = {
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        "project": project,
        "action": action,
        "status": status,
        "message": message,
        "services": services or [],
        "client_ip": request.remote_addr
    }

    with open(AUDIT_LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")