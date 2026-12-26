#!/usr/bin/env python3
"""Clean up all v5c-* TwiceDead machines, points, disks, and networks on the Virtax cluster."""
import json
import os
import shutil
import subprocess
from pathlib import Path

VX = shutil.which("vx") or os.path.expanduser("~/.local/bin/vx")


def build_env() -> dict[str, str]:
    env = dict(os.environ)
    local_bin = os.path.expanduser("~/.local/bin")
    if local_bin not in env.get("PATH", ""):
        env["PATH"] = f"{local_bin}:{env.get('PATH', '')}"
    if "VIRTAX_API_KEY" not in env:
        key_path = Path.home() / ".virtax-state" / "api-key"
        if key_path.exists():
            env["VIRTAX_API_KEY"] = key_path.read_text(encoding="utf-8").strip()
    return env


ENV = build_env()


def vx(*args: str) -> str:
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
    if str(pt.get("name", "")).startswith("v5c-"):
        vx("point", "remove", pt["id"])

for d in items(vx("disk", "list", "--json"), "disks"):
    if str(d.get("name", "")).startswith("v5c-"):
        vx("disk", "remove", d["id"])

for n in items(vx("network", "list", "--json"), "networks"):
    if str(n.get("name", "")).startswith("v5c-"):
        vx("network", "remove", n["id"])

print("Cleanup complete.")
