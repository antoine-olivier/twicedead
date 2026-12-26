#!/usr/bin/env python3
"""
Guest-side real-kernel ext4 + SQLite WAL workload, 512-byte sector diffing,
hardware-realistic power-cut fault injection (prefix, reverse-order, torn 4KiB->512B),
and Witness O verification. Runs inside Virtax Linux 6.18.66 Machines.
"""
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import urllib.request

SECTOR_SIZE = 512
MNT = "/mnt/target"
DB_PATH = f"{MNT}/ledger.db"


def run(cmd: list[str], check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, check=check)


def http_json(url: str, method: str = "GET", payload: dict | None = None) -> dict:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"} if data is not None else {},
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


def cmd_init_disk(dev: str):
    run(["mkfs.ext4", "-F", "-q", "-b", "4096", dev])
    os.makedirs(MNT, exist_ok=True)
    run(["mount", "-t", "ext4", dev, MNT])
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS ledger ("
        "tx_id INTEGER PRIMARY KEY, amount INTEGER NOT NULL, payload TEXT NOT NULL, payload_sha256 TEXT NOT NULL)"
    )
    conn.commit()
    conn.close()
    run(["sync"])
    run(["umount", MNT])
    print(json.dumps({"ok": True, "action": "init_disk", "dev": dev}))


def cmd_workload(dev: str, witness_url: str, num_tx: int, sync_mode: str):
    os.makedirs(MNT, exist_ok=True)
    run(["mount", "-t", "ext4", dev, MNT])
    http_json(f"{witness_url}/reset", method="POST", payload={})

    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute(f"PRAGMA synchronous={sync_mode};")
    # Disable auto-checkpoint during burst so WAL carries live in-flight commits
    conn.execute("PRAGMA wal_autocheckpoint=0;")

    for tx_id in range(1, num_tx + 1):
        payload = f"virtax-v5c-tx-{tx_id}-" + ("X" * 180)
        digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        amount = tx_id * 100
        conn.execute(
            "INSERT INTO ledger(tx_id, amount, payload, payload_sha256) VALUES (?, ?, ?, ?)",
            (tx_id, amount, payload, digest),
        )
        conn.commit()
        http_json(
            f"{witness_url}/ack",
            method="POST",
            payload={"tx_id": tx_id, "amount": amount, "payload_sha256": digest},
        )
    conn.close()
    run(["sync"])
    run(["umount", MNT])
    print(json.dumps({"ok": True, "action": "workload", "acked": num_tx, "sync_mode": sync_mode}))


def diff_devices(dev_old: str, dev_new: str, max_bytes: int = 32 * 1024 * 1024) -> list[int]:
    changed_sectors: list[int] = []
    chunk = 65536
    with open(dev_old, "rb") as f1, open(dev_new, "rb") as f2:
        offset = 0
        while offset < max_bytes:
            b1 = f1.read(chunk)
            b2 = f2.read(chunk)
            if not b1 or not b2:
                break
            if b1 != b2:
                n = min(len(b1), len(b2))
                for s in range(0, n, SECTOR_SIZE):
                    if b1[s : s + SECTOR_SIZE] != b2[s : s + SECTOR_SIZE]:
                        changed_sectors.append((offset + s) // SECTOR_SIZE)
            offset += chunk
    return changed_sectors


def cmd_diff(dev_old: str, dev_new: str, out_json: str):
    sectors = diff_devices(dev_old, dev_new)
    res = {"changed_count": len(sectors), "sectors": sectors}
    with open(out_json, "w", encoding="utf-8") as f:
        json.dump(res, f)
    print(json.dumps({"ok": True, "changed_count": len(sectors)}))


def apply_sector_subset(dev_dst: str, dev_src: str, sectors_to_apply: list[int], tear_last: bool):
    with open(dev_src, "rb") as src, open(dev_dst, "r+b", buffering=0) as dst:
        for idx, sec in enumerate(sectors_to_apply):
            off = sec * SECTOR_SIZE
            src.seek(off)
            data = src.read(SECTOR_SIZE)
            if tear_last and idx == len(sectors_to_apply) - 1:
                # Realistic 512B torn write: only first 256 bytes hit platter before power loss
                dst.seek(off)
                old_half = dst.read(SECTOR_SIZE)[256:]
                data = data[:256] + old_half
            dst.seek(off)
            dst.write(data)
        dst.flush()
        os.fsync(dst.fileno())


def cmd_probe_crash(
    dev_target: str,
    dev_source: str,
    sectors_json: str,
    witness_url: str,
    mode: str,
    frac: float,
    tear_last: bool,
    capture_recovery_diff_dev: str | None = None,
):
    with open(sectors_json, "r", encoding="utf-8") as f:
        sectors: list[int] = json.load(f)["sectors"]

    k = max(1, min(len(sectors), int(round(len(sectors) * frac))))
    if mode == "prefix":
        chosen = sectors[:k]
    elif mode == "reverse":
        chosen = list(reversed(sectors))[:k]
    elif mode == "stride":
        chosen = [s for i, s in enumerate(sectors) if i % 2 == 0][:k]
    elif mode == "drop_head":
        chosen = sectors[len(sectors) - k :]
    else:
        chosen = sectors[:k]

    apply_sector_subset(dev_target, dev_source, chosen, tear_last=tear_last)

    # Snapshot pre-recovery state to optional reference disk if requested (for Gen-2 trace!)
    if capture_recovery_diff_dev:
        run(["dd", f"if={dev_target}", f"of={capture_recovery_diff_dev}", "bs=1M", "count=32", "status=none"])

    os.makedirs(MNT, exist_ok=True)
    mount_res = run(["mount", "-t", "ext4", dev_target, MNT], check=False)
    mount_ok = mount_res.returncode == 0

    integrity = "MOUNT_FAILED"
    rows: list[dict] = []
    sqlite_err = ""
    if mount_ok:
        try:
            conn = sqlite3.connect(DB_PATH, timeout=5.0)
            integrity = str(conn.execute("PRAGMA integrity_check;").fetchone()[0])
            cur = conn.execute("SELECT tx_id, amount, payload_sha256 FROM ledger ORDER BY tx_id;")
            rows = [{"tx_id": r[0], "amount": r[1], "payload_sha256": r[2]} for r in cur.fetchall()]
            # Trigger WAL checkpoint so recovery writes back to main DB (Gen-1 -> Gen-2 trace!)
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            conn.close()
        except Exception as e:
            integrity = "SQLITE_ERROR"
            sqlite_err = str(e)
        run(["sync"], check=False)
        run(["umount", MNT], check=False)

    fsck_res = run(["fsck.ext4", "-n", "-f", dev_target], check=False)
    witness = http_json(f"{witness_url}/verify", method="POST", payload={"rows": rows})

    recovery_sectors: list[int] = []
    if capture_recovery_diff_dev:
        recovery_sectors = diff_devices(capture_recovery_diff_dev, dev_target)

    state_hash = hashlib.sha256(
        json.dumps({"integrity": integrity, "rows": rows}, sort_keys=True).encode("utf-8")
    ).hexdigest()[:16]

    out = {
        "mode": mode,
        "frac": frac,
        "tear_last": tear_last,
        "applied_sectors": len(chosen),
        "total_sectors": len(sectors),
        "mount_ok": mount_ok,
        "fsck_rc": fsck_res.returncode,
        "sqlite_integrity": integrity,
        "sqlite_err": sqlite_err,
        "witness_ok": witness["ok"],
        "missing_tx_count": len(witness["missing_tx_ids"]),
        "corrupted_tx_count": len(witness["corrupted_tx_ids"]),
        "observed_rows": witness["observed_count"],
        "expected_rows": witness["expected_count"],
        "state_hash": state_hash,
        "recovery_wrote_sectors": len(recovery_sectors),
        "recovery_sectors": recovery_sectors[:512],
    }
    print(json.dumps(out))


def cmd_probe_subset(
    dev_target: str,
    dev_source: str,
    subset_json: str,
    witness_url: str,
    tear_last: bool,
):
    with open(subset_json, "r", encoding="utf-8") as f:
        chosen: list[int] = json.load(f)["sectors"]

    apply_sector_subset(dev_target, dev_source, chosen, tear_last=tear_last)

    os.makedirs(MNT, exist_ok=True)
    mount_res = run(["mount", "-t", "ext4", dev_target, MNT], check=False)
    mount_ok = mount_res.returncode == 0
    integrity = "MOUNT_FAILED"
    rows: list[dict] = []
    if mount_ok:
        try:
            conn = sqlite3.connect(DB_PATH, timeout=5.0)
            integrity = str(conn.execute("PRAGMA integrity_check;").fetchone()[0])
            cur = conn.execute("SELECT tx_id, amount, payload_sha256 FROM ledger ORDER BY tx_id;")
            rows = [{"tx_id": r[0], "amount": r[1], "payload_sha256": r[2]} for r in cur.fetchall()]
            conn.close()
        except Exception:
            integrity = "SQLITE_ERROR"
        run(["umount", MNT], check=False)

    witness = http_json(f"{witness_url}/verify", method="POST", payload={"rows": rows})
    failed = (not mount_ok) or (integrity != "ok") or (not witness["ok"])
    print(
        json.dumps(
            {
                "subset_len": len(chosen),
                "sectors": chosen,
                "mount_ok": mount_ok,
                "sqlite_integrity": integrity,
                "witness_ok": witness["ok"],
                "failed": failed,
            }
        )
    )


if __name__ == "__main__":
    action = sys.argv[1]
    if action == "init_disk":
        cmd_init_disk(sys.argv[2])
    elif action == "workload":
        cmd_workload(sys.argv[2], sys.argv[3], int(sys.argv[4]), sys.argv[5])
    elif action == "diff":
        cmd_diff(sys.argv[2], sys.argv[3], sys.argv[4])
    elif action == "probe_crash":
        cmd_probe_crash(
            dev_target=sys.argv[2],
            dev_source=sys.argv[3],
            sectors_json=sys.argv[4],
            witness_url=sys.argv[5],
            mode=sys.argv[6],
            frac=float(sys.argv[7]),
            tear_last=(sys.argv[8].lower() == "true"),
            capture_recovery_diff_dev=(sys.argv[9] if len(sys.argv) > 9 and sys.argv[9] != "none" else None),
        )
    elif action == "probe_subset":
        cmd_probe_subset(
            dev_target=sys.argv[2],
            dev_source=sys.argv[3],
            subset_json=sys.argv[4],
            witness_url=sys.argv[5],
            tear_last=(sys.argv[6].lower() == "true"),
        )
    else:
        raise SystemExit(f"Unknown action: {action}")
