#!/usr/bin/env python3
"""
Guest-side real-kernel ext4 + SQLite WAL workload, full-device 512-byte sector diffing,
hardware-realistic 4KiB->512B atomic sector fault injection (no sub-sector 256B tears),
and Witness O verification. Runs inside Virtax Linux KVM Machines.
"""
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import urllib.request

SECTOR_SIZE = 512
SECTORS_PER_BLOCK = 8  # 4 KiB filesystem block = 8 x 512B atomic disk sectors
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


def device_size_bytes(dev: str) -> int:
    fd = os.open(dev, os.O_RDONLY)
    try:
        return os.lseek(fd, 0, os.SEEK_END)
    finally:
        os.close(fd)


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


def cmd_workload_dirty(dev: str, witness_url: str, num_tx: int, sync_mode: str):
    """
    Commit live SQLite WAL transactions and ACK each to Witness O, then leave ext4 mounted
    and the SQLite -wal file uncheckpointed so the orchestrator can trigger a real hardware
    power-cut (`vx machine stop`) without clean umount or WAL close.
    """
    os.makedirs(MNT, exist_ok=True)
    run(["mount", "-t", "ext4", dev, MNT])
    http_json(f"{witness_url}/reset", method="POST", payload={})

    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute(f"PRAGMA synchronous={sync_mode};")
    conn.execute("PRAGMA wal_autocheckpoint=0;")

    for tx_id in range(1, num_tx + 1):
        payload = f"twicedead-tx-{tx_id}-" + ("X" * 180)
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

    # Flush committed WAL pages to block device while keeping SQLite WAL active and ext4 mounted!
    run(["sync"])
    wal_size = os.path.getsize(f"{DB_PATH}-wal") if os.path.exists(f"{DB_PATH}-wal") else 0
    print(
        json.dumps(
            {
                "ok": True,
                "action": "workload_dirty",
                "acked": num_tx,
                "sync_mode": sync_mode,
                "wal_bytes_live": wal_size,
            }
        ),
        flush=True,
    )
    # Exit abruptly without closing SQLite connection or unmounting ext4.
    os._exit(0)


def diff_devices(dev_old: str, dev_new: str) -> list[int]:
    max_bytes = min(device_size_bytes(dev_old), device_size_bytes(dev_new))
    changed_sectors: list[int] = []
    chunk = 65536
    with open(dev_old, "rb") as f1, open(dev_new, "rb") as f2:
        offset = 0
        while offset < max_bytes:
            to_read = min(chunk, max_bytes - offset)
            b1 = f1.read(to_read)
            b2 = f2.read(to_read)
            if not b1 or not b2:
                break
            if b1 != b2:
                n = min(len(b1), len(b2))
                for s in range(0, n, SECTOR_SIZE):
                    if b1[s : s + SECTOR_SIZE] != b2[s : s + SECTOR_SIZE]:
                        changed_sectors.append((offset + s) // SECTOR_SIZE)
            offset += len(b1)
    return changed_sectors


def cmd_diff(dev_old: str, dev_new: str, out_json: str):
    sectors = diff_devices(dev_old, dev_new)
    res = {"changed_count": len(sectors), "sectors": sectors}
    with open(out_json, "w", encoding="utf-8") as f:
        json.dump(res, f)
    print(json.dumps({"ok": True, "changed_count": len(sectors)}))


def build_fault_sector_subset(sectors: list[int], mode: str, frac: float, tear_4k_block: bool) -> list[int]:
    """
    Group modified 512B sectors into 4KiB filesystem blocks, select a subset per fault mode,
    and optionally simulate a hardware-realistic 4KiB -> 512B block tear (writing only the
    first 4 atomic 512B sectors of the final 4KiB block; never sub-512B intra-sector tears).
    """
    blocks: dict[int, list[int]] = {}
    for s in sectors:
        blk = s // SECTORS_PER_BLOCK
        blocks.setdefault(blk, []).append(s)
    ordered_blocks = [blocks[b] for b in sorted(blocks.keys())]
    if not ordered_blocks:
        return []

    k_blk = max(1, min(len(ordered_blocks), int(round(len(ordered_blocks) * frac))))
    if mode == "prefix":
        chosen_blks = ordered_blocks[:k_blk]
    elif mode == "reverse":
        chosen_blks = list(reversed(ordered_blocks))[:k_blk]
    elif mode == "drop_head":
        chosen_blks = ordered_blocks[len(ordered_blocks) - k_blk :]
    elif mode == "stride":
        chosen_blks = [b for i, b in enumerate(ordered_blocks) if i % 2 == 0][:k_blk]
    else:
        chosen_blks = ordered_blocks[:k_blk]

    chosen_sectors: list[int] = []
    for idx, blk_secs in enumerate(chosen_blks):
        if tear_4k_block and idx == len(chosen_blks) - 1 and len(blk_secs) > 1:
            # Realistic 4KiB block tear: only the first half of atomic 512B sectors hit media
            chosen_sectors.extend(blk_secs[: max(1, len(blk_secs) // 2)])
        else:
            chosen_sectors.extend(blk_secs)
    return chosen_sectors


def apply_atomic_sectors(dev_dst: str, dev_src: str, sectors_to_apply: list[int]):
    with open(dev_src, "rb") as src, open(dev_dst, "r+b", buffering=0) as dst:
        for sec in sectors_to_apply:
            off = sec * SECTOR_SIZE
            src.seek(off)
            data = src.read(SECTOR_SIZE)
            dst.seek(off)
            dst.write(data)
        dst.flush()
        os.fsync(dst.fileno())


def run_recovery_and_verify(dev_target: str, witness_url: str, do_checkpoint: bool) -> dict:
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
            if do_checkpoint:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            conn.close()
        except Exception as e:
            integrity = "SQLITE_ERROR"
            sqlite_err = str(e)
        run(["sync"], check=False)
        run(["umount", MNT], check=False)

    fsck_res = run(["fsck.ext4", "-n", "-f", dev_target], check=False)
    witness = http_json(f"{witness_url}/verify", method="POST", payload={"rows": rows})
    state_hash = hashlib.sha256(
        json.dumps({"integrity": integrity, "rows": rows}, sort_keys=True).encode("utf-8")
    ).hexdigest()[:16]

    return {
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
    }


def cmd_probe_crash(
    dev_target: str,
    dev_source: str,
    sectors_json: str,
    witness_url: str,
    mode: str,
    frac: float,
    tear_4k: bool,
    capture_recovery_diff_dev: str | None = None,
):
    with open(sectors_json, "r", encoding="utf-8") as f:
        sectors: list[int] = json.load(f)["sectors"]

    chosen = build_fault_sector_subset(sectors, mode=mode, frac=frac, tear_4k_block=tear_4k)
    apply_atomic_sectors(dev_target, dev_source, chosen)

    if capture_recovery_diff_dev:
        total_mb = max(1, device_size_bytes(dev_target) // (1024 * 1024))
        run(
            [
                "dd",
                f"if={dev_target}",
                f"of={capture_recovery_diff_dev}",
                "bs=1M",
                f"count={total_mb}",
                "status=none",
            ]
        )

    rec = run_recovery_and_verify(dev_target, witness_url, do_checkpoint=bool(capture_recovery_diff_dev))

    recovery_sectors: list[int] | None = None
    if capture_recovery_diff_dev:
        recovery_sectors = diff_devices(capture_recovery_diff_dev, dev_target)

    out = {
        "mode": mode,
        "frac": frac,
        "tear_4k_block": tear_4k,
        "applied_sectors": len(chosen),
        "total_sectors": len(sectors),
        "applied_sector_list": chosen,
        **rec,
        "recovery_wrote_sectors": len(recovery_sectors) if recovery_sectors is not None else None,
        "recovery_sectors": recovery_sectors,
    }
    print(json.dumps(out))


def cmd_probe_subset(
    dev_target: str,
    dev_source: str,
    subset_json: str,
    witness_url: str,
    expected_state_hash: str,
):
    with open(subset_json, "r", encoding="utf-8") as f:
        chosen: list[int] = json.load(f)["sectors"]

    apply_atomic_sectors(dev_target, dev_source, chosen)
    rec = run_recovery_and_verify(dev_target, witness_url, do_checkpoint=False)
    idempotent = (
        rec["mount_ok"]
        and rec["sqlite_integrity"] == "ok"
        and rec["witness_ok"]
        and rec["state_hash"] == expected_state_hash
    )
    print(
        json.dumps(
            {
                "subset_len": len(chosen),
                "sectors": chosen,
                **rec,
                "idempotent": idempotent,
                "failed": not idempotent,
            }
        )
    )


if __name__ == "__main__":
    action = sys.argv[1]
    if action == "init_disk":
        cmd_init_disk(sys.argv[2])
    elif action == "workload_dirty":
        cmd_workload_dirty(sys.argv[2], sys.argv[3], int(sys.argv[4]), sys.argv[5])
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
            tear_4k=(sys.argv[8].lower() == "true"),
            capture_recovery_diff_dev=(sys.argv[9] if len(sys.argv) > 9 and sys.argv[9] != "none" else None),
        )
    elif action == "probe_subset":
        cmd_probe_subset(
            dev_target=sys.argv[2],
            dev_source=sys.argv[3],
            subset_json=sys.argv[4],
            witness_url=sys.argv[5],
            expected_state_hash=sys.argv[6],
        )
    else:
        raise SystemExit(f"Unknown action: {action}")
