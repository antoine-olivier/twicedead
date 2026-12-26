#!/usr/bin/env python3
"""Clean up all v5c-* TwiceDead machines, points, disks, and networks on the Virtax cluster."""
import json
import os
import shutil
import subprocess
import sys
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
ERRORS: list[str] = []


def vx(*args: str, allow_fail: bool = False) -> tuple[int, str, str]:
    try:
        p = subprocess.run([VX, *args], env=ENV, capture_output=True, text=True, timeout=30)
    except subprocess.TimeoutExpired:
        msg = f"vx {' '.join(args)} timed out after 30s"
        if not allow_fail:
            ERRORS.append(msg)
            print(f"ERROR: {msg}", file=sys.stderr)
        return 124, "", msg
    if p.returncode != 0 and not allow_fail:
        msg = f"vx {' '.join(args)} failed (rc={p.returncode}): {p.stderr.strip() or p.stdout.strip()}"
        ERRORS.append(msg)
        print(f"ERROR: {msg}", file=sys.stderr)
    return p.returncode, p.stdout.strip(), p.stderr.strip()


def items(rc: int, raw: str, key: str) -> list[dict]:
    if rc != 0:
        return []
    try:
        data = json.loads(raw or "{}")
    except json.JSONDecodeError as e:
        msg = f"Failed to parse JSON for {key}: {e}"
        ERRORS.append(msg)
        print(f"ERROR: {msg}", file=sys.stderr)
        return []
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        for k in (key, "items", "list"):
            if isinstance(data.get(k), list):
                return [x for x in data[k] if isinstance(x, dict)]
    return []


def main() -> int:
    ERRORS.clear()
    m_rc, m_raw, _ = vx("machine", "list", "--json")
    for m in items(m_rc, m_raw, "machines"):
        if str(m.get("name", "")).startswith("v5c-"):
            vx("machine", "stop", m["id"], allow_fail=True)
            vx("machine", "wait", m["id"], "stopped", allow_fail=True)
            vx("machine", "remove", m["id"])

    pt_rc, pt_raw, _ = vx("point", "list", "--json")
    for pt in items(pt_rc, pt_raw, "points"):
        if str(pt.get("name", "")).startswith("v5c-"):
            vx("point", "remove", pt["id"])

    d_rc, d_raw, _ = vx("disk", "list", "--json")
    for d in items(d_rc, d_raw, "disks"):
        if str(d.get("name", "")).startswith("v5c-"):
            vx("disk", "remove", d["id"])

    n_rc, n_raw, _ = vx("network", "list", "--json")
    for n in items(n_rc, n_raw, "networks"):
        if str(n.get("name", "")).startswith("v5c-"):
            vx("network", "remove", n["id"])

    if ERRORS:
        print(f"Cleanup finished with {len(ERRORS)} error(s).", file=sys.stderr)
        return 1

    print("Cleanup complete.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
