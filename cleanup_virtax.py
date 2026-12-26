#!/usr/bin/env python3
"""Clean up all v5c-* test machines, points, disks, and networks on the Virtax cluster."""
import json
import os
import subprocess
from pathlib import Path

VX = os.path.expanduser("~/.local/bin/vx")
ENV = {
    **os.environ,
    "PATH": f"{os.path.expanduser('~/.local/bin')}:{os.environ.get('PATH', '')}",
    "VIRTAX_API": os.environ.get("VIRTAX_API", "10.132.0.3"),
    "VIRTAX_INSECURE": "1",
    "VIRTAX_API_KEY": (Path.home() / ".virtax-state" / "api-key").read_text().strip(),
}

def vx(*args):
    p = subprocess.run([VX, *args], env=ENV, capture_output=True, text=True, timeout=30)
    return p.stdout.strip()

def items(raw: str, key: str) -> list[dict]:
    data = json.loads(raw or "{}")
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        for k in (key, "items", "list"):
            if isinstance(data.get(k), list):
                return [x for x in data[k] if isinstance(x, dict)]
    return []

for m in items(vx("machine", "list", "--json"), "machines"):
    if str(m.get("name", "")).startswith("v5c-"):
        vx("machine", "stop", m["id"])
        vx("machine", "remove", m["id"])

for pt in items(vx("point", "list", "--json"), "points"):
    if str(pt.get("name", "")).startswith(("v5c-", "p0-")):
        vx("point", "remove", pt["id"])

for d in items(vx("disk", "list", "--json"), "disks"):
    if str(d.get("name", "")).startswith("v5c-"):
        vx("disk", "remove", d["id"])

for n in items(vx("network", "list", "--json"), "networks"):
    if str(n.get("name", "")).startswith("v5c-"):
        vx("network", "remove", n["id"])

print("Cleanup complete.")
