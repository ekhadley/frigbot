"""tailnet-only dashboard for frigbot: service status, the latest log file, and the memory files. tailscale serve publishes it from 127.0.0.1:8002."""
import subprocess
from datetime import datetime
from pathlib import Path

from flask import Flask, abort, jsonify, render_template, request

ROOT = Path(__file__).parent.parent
LOG_DIR = ROOT / "logs"
MEMORIES_DIR = ROOT / "memories"

app = Flask(__name__)

def service_status() -> tuple[bool, datetime | None]:
    """whether frigbot.service is active, and when it started"""
    out = subprocess.run(["systemctl", "--user", "show", "frigbot.service", "--property=ActiveState,ActiveEnterTimestamp", "--timestamp=unix"], capture_output=True, text=True, check=True).stdout
    props = dict(line.split("=", 1) for line in out.strip().splitlines())
    active = props["ActiveState"] == "active"
    return active, datetime.fromtimestamp(int(props["ActiveEnterTimestamp"][1:])) if active else None

@app.route("/")
def index():
    active, started = service_status()
    since = None
    if started:
        s = int((datetime.now() - started).total_seconds())
        since = f"{s // 86400}d {s % 86400 // 3600}h {s % 3600 // 60}m {s % 60}s"
    return render_template("frigbot.html", systemd_is_active=active, systemd_start_time=started and started.strftime("%Y-%m-%d %H:%M:%S"), systemd_time_since=since)

@app.route("/api/logs")
def logs():
    """lines of the newest log file, newest first. offset counts lines back from the end."""
    offset = max(0, int(request.args.get("offset", 0)))
    limit = max(1, min(int(request.args.get("limit", 100)), 500))
    lines = [l for l in max(LOG_DIR.glob("frigbot_*.jsonl")).read_text().splitlines() if l.strip()]
    end = max(0, len(lines) - offset)
    start = max(0, end - limit)
    return jsonify({"lines": lines[start:end][::-1], "has_more": start > 0, "total_lines": len(lines), "offset": offset})

@app.route("/api/memories")
def memories():
    return jsonify({"files": sorted(p.name for p in MEMORIES_DIR.glob("*.md"))})

@app.route("/api/memories/<name>")
def memory(name: str):
    path = MEMORIES_DIR / name
    if path.parent != MEMORIES_DIR or path.suffix != ".md":
        abort(404)
    return jsonify({"filename": name, "content": path.read_text()})

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=8002)
