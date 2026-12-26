#!/usr/bin/env python3
"""
Guest-side real-kernel ext4 + SQLite WAL workload, full-device 512-byte sector diffing,
hardware-realistic 4KiB->512B atomic sector fault injection (no sub-sector 256B tears),
and Witness O verification. Runs inside Virtax Linux KVM Machines.
"""
import hashlib
import json
import math
import os
import re
import sqlite3
import subprocess
import sys
import urllib.request

SECTOR_SIZE = 512
SECTORS_PER_BLOCK = 8  # 4 KiB filesystem block = 8 x 512B atomic disk sectors
MNT = "/mnt/target"
DB_PATH = f"{MNT}/ledger.db"
KV_DIR = f"{MNT}/kv"
KV_COMPACT = f"{KV_DIR}/compacted.json"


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


def fsync_dir(path: str):
    dfd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


def cmd_init_disk(dev: str, engine: str = "sqlite"):
    run(["mkfs.ext4", "-F", "-q", "-b", "4096", dev])
    os.makedirs(MNT, exist_ok=True)
    run(["mount", "-t", "ext4", dev, MNT])
    if engine == "sqlite":
        conn = sqlite3.connect(DB_PATH)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS ledger ("
            "tx_id INTEGER PRIMARY KEY, amount INTEGER NOT NULL, payload TEXT NOT NULL, payload_sha256 TEXT NOT NULL)"
        )
        conn.commit()
        conn.close()
    elif engine == "posix-kv":
        os.makedirs(KV_DIR, exist_ok=True)
        with open(f"{KV_DIR}/manifest.json", "w", encoding="utf-8") as f:
            json.dump({"schema": "twicedead-posix-kv/1"}, f)
            f.flush()
            os.fsync(f.fileno())
        fsync_dir(KV_DIR)
    else:
        raise SystemExit(f"Unsupported engine: {engine}")
    run(["sync"])
    run(["umount", MNT])
    print(json.dumps({"ok": True, "action": "init_disk", "engine": engine, "dev": dev}))


def cmd_workload_dirty(dev: str, witness_url: str, num_tx: int, sync_mode: str, engine: str = "sqlite"):
    """
    Commit live transactions and ACK each to Witness O, then leave ext4 mounted and
    active state uncheckpointed so the orchestrator triggers a real hardware power-cut
    (`vx machine stop`) without clean umount.
    """
    os.makedirs(MNT, exist_ok=True)
    run(["mount", "-t", "ext4", dev, MNT])
    http_json(f"{witness_url}/reset", method="POST", payload={})

    live_bytes = 0
    if engine == "sqlite":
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

        run(["sync"])
        live_bytes = os.path.getsize(f"{DB_PATH}-wal") if os.path.exists(f"{DB_PATH}-wal") else 0
    elif engine == "posix-kv":
        os.makedirs(KV_DIR, exist_ok=True)
        for tx_id in range(1, num_tx + 1):
            payload = f"twicedead-kv-{tx_id}-" + ("Y" * 180)
            digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
            amount = tx_id * 100
            rec = {"tx_id": tx_id, "amount": amount, "payload": payload, "payload_sha256": digest}
            tmp_path = f"{KV_DIR}/.tmp_{tx_id}.json"
            final_path = f"{KV_DIR}/tx_{tx_id:04d}.json"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(rec, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, final_path)
            if sync_mode.lower() == "strict":
                fsync_dir(KV_DIR)
            http_json(
                f"{witness_url}/ack",
                method="POST",
                payload={"tx_id": tx_id, "amount": amount, "payload_sha256": digest},
            )
        # Leave one orphan tmp file so recovery has real cleanup + compaction work
        with open(f"{KV_DIR}/.tmp_orphan.json", "w", encoding="utf-8") as f:
            f.write('{"partial": true')
            f.flush()
        # Only call global sync in strict mode; buggy mode intentionally leaves dir entries unflushed!
        if sync_mode.lower() == "strict":
            run(["sync"])
        live_bytes = sum(
            os.path.getsize(os.path.join(KV_DIR, fn))
            for fn in os.listdir(KV_DIR)
            if fn.startswith("tx_") and fn.endswith(".json")
        )
    else:
        raise SystemExit(f"Unsupported engine: {engine}")

    print(
        json.dumps(
            {
                "ok": True,
                "action": "workload_dirty",
                "engine": engine,
                "acked": num_tx,
                "sync_mode": sync_mode,
                "wal_bytes_live": live_bytes,
            }
        ),
        flush=True,
    )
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


def run_recovery_and_verify(
    dev_target: str, witness_url: str, do_checkpoint: bool, engine: str = "sqlite"
) -> dict:
    os.makedirs(MNT, exist_ok=True)
    mount_res = run(["mount", "-t", "ext4", dev_target, MNT], check=False)
    mount_ok = mount_res.returncode == 0

    integrity = "MOUNT_FAILED"
    rows: list[dict] = []
    engine_err = ""
    if mount_ok:
        if engine == "sqlite":
            conn = None
            try:
                conn = sqlite3.connect(DB_PATH, timeout=5.0)
                integrity = str(conn.execute("PRAGMA integrity_check;").fetchone()[0])
                cur = conn.execute("SELECT tx_id, amount, payload, payload_sha256 FROM ledger ORDER BY tx_id;")
                for r in cur.fetchall():
                    calc = hashlib.sha256(str(r[2]).encode("utf-8")).hexdigest()
                    if calc != str(r[3]):
                        integrity = "SQLITE_CHECKSUM_MISMATCH"
                    rows.append({"tx_id": r[0], "amount": r[1], "payload_sha256": r[3]})
                if do_checkpoint:
                    conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            except Exception as e:
                integrity = "SQLITE_ERROR"
                engine_err = str(e)
            finally:
                if conn is not None:
                    conn.close()
        elif engine == "posix-kv":
            try:
                by_id: dict[int, dict] = {}
                integrity = "ok"
                if os.path.exists(KV_COMPACT):
                    with open(KV_COMPACT, "r", encoding="utf-8") as f:
                        comp = json.load(f)
                    for r in comp.get("rows", []):
                        by_id[int(r["tx_id"])] = r
                if os.path.isdir(KV_DIR):
                    for fn in sorted(os.listdir(KV_DIR)):
                        if fn.startswith("tx_") and fn.endswith(".json"):
                            p = os.path.join(KV_DIR, fn)
                            with open(p, "r", encoding="utf-8") as f:
                                rec = json.load(f)
                            calc = hashlib.sha256(str(rec["payload"]).encode("utf-8")).hexdigest()
                            if calc != rec["payload_sha256"]:
                                integrity = "KV_CHECKSUM_MISMATCH"
                            by_id[int(rec["tx_id"])] = {
                                "tx_id": int(rec["tx_id"]),
                                "amount": int(rec["amount"]),
                                "payload_sha256": str(rec["payload_sha256"]),
                            }
                rows = [by_id[k] for k in sorted(by_id.keys())]
                if do_checkpoint and integrity == "ok" and os.path.isdir(KV_DIR):
                    # Real recovery compaction: write compacted snapshot, unlink per-tx files & orphans
                    tmp_comp = f"{KV_DIR}/.compacted.tmp"
                    with open(tmp_comp, "w", encoding="utf-8") as f:
                        json.dump({"rows": rows}, f)
                        f.flush()
                        os.fsync(f.fileno())
                    os.replace(tmp_comp, KV_COMPACT)
                    for fn in list(os.listdir(KV_DIR)):
                        if (fn.startswith("tx_") or fn.startswith(".tmp_")) and fn.endswith(".json"):
                            os.unlink(os.path.join(KV_DIR, fn))
                    fsync_dir(KV_DIR)
            except Exception as e:
                integrity = "KV_CORRUPT"
                engine_err = str(e)
        run(["sync"], check=False)
        umount_res = run(["umount", MNT], check=False)
        umount_ok = umount_res.returncode == 0
    else:
        umount_ok = True

    if mount_ok and not umount_ok:
        fsck_rc = -2
        umount_err = umount_res.stderr.strip()
    else:
        umount_err = ""
        fsck_res = run(["fsck.ext4", "-n", "-f", dev_target], check=False)
        fsck_rc = fsck_res.returncode
    witness = http_json(f"{witness_url}/verify", method="POST", payload={"rows": rows})
    state_hash = hashlib.sha256(
        json.dumps({"integrity": integrity, "fsck_rc": fsck_rc, "rows": rows}, sort_keys=True).encode("utf-8")
    ).hexdigest()[:16]

    if not mount_ok:
        failure_class = "EXT4_CORRUPT"
    elif not umount_ok:
        failure_class = "UMOUNT_FAILED"
    elif fsck_rc != 0:
        failure_class = "EXT4_CORRUPT"
    elif integrity != "ok":
        failure_class = "ENGINE_CORRUPT"
    elif not witness["ok"]:
        failure_class = "SILENT_DATA_LOSS"
    else:
        failure_class = "OK"

    return {
        "engine": engine,
        "mount_ok": mount_ok,
        "mount_err": mount_res.stderr.strip() if not mount_ok else "",
        "umount_ok": umount_ok,
        "umount_err": umount_err,
        "fsck_rc": fsck_rc,
        "sqlite_integrity": integrity,
        "engine_integrity": integrity,
        "failure_class": failure_class,
        "sqlite_err": engine_err,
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
    engine: str = "sqlite",
):
    with open(sectors_json, "r", encoding="utf-8") as f:
        sectors: list[int] = json.load(f)["sectors"]

    chosen = build_fault_sector_subset(sectors, mode=mode, frac=frac, tear_4k_block=tear_4k)
    apply_atomic_sectors(dev_target, dev_source, chosen)

    if capture_recovery_diff_dev:
        # First mount+umount cleanly replays ext4 journal so baseline isolates engine recovery writes
        os.makedirs(MNT, exist_ok=True)
        pre_mnt = run(["mount", "-t", "ext4", dev_target, MNT], check=False)
        if pre_mnt.returncode == 0:
            run(["sync"], check=False)
            um_pre = run(["umount", MNT], check=False)
            if um_pre.returncode != 0:
                raise RuntimeError(f"pre-recovery umount failed (rc={um_pre.returncode}): {um_pre.stderr.strip()}")
        total_mb = max(1, math.ceil(device_size_bytes(dev_target) / (1024 * 1024)))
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

    rec = run_recovery_and_verify(dev_target, witness_url, do_checkpoint=bool(capture_recovery_diff_dev), engine=engine)

    recovery_sectors: list[int] | None = None
    if capture_recovery_diff_dev:
        # Keep full post-journal-replay sector diff (including block 1 Group Descriptors)
        # Exclude only block 0 (sectors 0..7: boot sector + primary superblock mount-time)
        raw_rec_sectors = diff_devices(capture_recovery_diff_dev, dev_target)
        recovery_sectors = [s for s in raw_rec_sectors if s >= 8]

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


def attribute_ext4_sector(dev: str, sector: int) -> str:
    """Map a 512B sector on an ext4 block device to its physical ext4 structure or file path."""
    blk = sector // SECTORS_PER_BLOCK
    dump = run(["dumpe2fs", dev], check=False).stdout
    cur_group = "0"
    for line in dump.splitlines():
        m_grp = re.match(r"^Group\s+(\d+):", line)
        if m_grp:
            cur_group = m_grp.group(1)
            continue
        for label, pat in (
            ("Primary superblock", r"Primary superblock at (\d+)"),
            ("Backup superblock", r"Backup superblock at (\d+)"),
            ("Group descriptors", r"Group descriptors at (\d+)(?:-(\d+))?"),
            ("Reserved GDT blocks", r"Reserved GDT blocks at (\d+)(?:-(\d+))?"),
            ("Block bitmap", r"Block bitmap at (\d+)"),
            ("Inode bitmap", r"Inode bitmap at (\d+)"),
            ("Inode table", r"Inode table at (\d+)(?:-(\d+))?"),
        ):
            m = re.search(pat, line)
            if not m:
                continue
            lo = int(m.group(1))
            hi = int(m.group(2)) if m.lastindex and m.lastindex >= 2 else lo
            if lo <= blk <= hi:
                span = f"{lo}-{hi}" if lo != hi else str(lo)
                return f"ext4 Group {cur_group} {label} (4KiB block {blk} in {span})"

    ichk = run(["debugfs", "-R", f"icheck {blk}", dev], check=False).stdout
    for line in ichk.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] == str(blk) and parts[1].isdigit():
            ino = parts[1]
            nchk = run(["debugfs", "-R", f"ncheck {ino}", dev], check=False).stdout
            for nline in nchk.splitlines():
                nparts = nline.split(None, 1)
                if len(nparts) == 2 and nparts[0] == ino:
                    return f"ext4 file data: inode {ino} ({nparts[1].strip()}, 4KiB block {blk})"
            return f"ext4 inode {ino} data/metadata (4KiB block {blk})"
    return f"ext4 unallocated/journal block {blk} (sector {sector})"


def cmd_probe_subset(
    dev_target: str,
    dev_source: str,
    subset_json: str,
    witness_url: str,
    expected_state_hash: str,
    engine: str = "sqlite",
):
    with open(subset_json, "r", encoding="utf-8") as f:
        chosen: list[int] = json.load(f)["sectors"]

    apply_atomic_sectors(dev_target, dev_source, chosen)
    rec = run_recovery_and_verify(dev_target, witness_url, do_checkpoint=False, engine=engine)
    idempotent = (
        rec["mount_ok"]
        and rec["umount_ok"]
        and rec["fsck_rc"] == 0
        and rec["engine_integrity"] == "ok"
        and rec["witness_ok"]
        and rec["state_hash"] == expected_state_hash
    )
    attribution: dict[str, str] = {}
    if not idempotent and 1 <= len(chosen) <= 4:
        for sec in chosen:
            attribution[str(sec)] = attribute_ext4_sector(dev_source, sec)
    print(
        json.dumps(
            {
                "subset_len": len(chosen),
                "sectors": chosen,
                **rec,
                "idempotent": idempotent,
                "failed": not idempotent,
                "sector_attribution": attribution,
            }
        )
    )


if __name__ == "__main__":
    action = sys.argv[1]
    if action == "init_disk":
        cmd_init_disk(sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else "sqlite")
    elif action == "workload_dirty":
        cmd_workload_dirty(
            sys.argv[2],
            sys.argv[3],
            int(sys.argv[4]),
            sys.argv[5],
            sys.argv[6] if len(sys.argv) > 6 else "sqlite",
        )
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
            engine=(sys.argv[10] if len(sys.argv) > 10 else "sqlite"),
        )
    elif action == "probe_subset":
        cmd_probe_subset(
            dev_target=sys.argv[2],
            dev_source=sys.argv[3],
            subset_json=sys.argv[4],
            witness_url=sys.argv[5],
            expected_state_hash=sys.argv[6],
            engine=(sys.argv[7] if len(sys.argv) > 7 else "sqlite"),
        )
    else:
        raise SystemExit(f"Unknown action: {action}")
