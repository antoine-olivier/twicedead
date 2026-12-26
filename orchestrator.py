#!/usr/bin/env python3
"""
TwiceDead — Recursive Crash-During-Recovery Causal DAG Orchestrator on Virtax.
Exploits all 4 native Virtax primitives:
  - Machines (Linux KVM OCI guests + real hard power-cut via `vx machine stop`)
  - Disks    (CoW block copies + hot-plug `vx machine plug`)
  - Networks (isolated private eBPF network connecting workers to Witness Machine O)
  - Points   (sub-100ms CoW-RAM warm clones from Point P0)
"""
import argparse
import base64
import concurrent.futures
import json
import os
import shlex
import shutil
import subprocess
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
VX = shutil.which("vx") or os.path.expanduser("~/.local/bin/vx")
DISK_COPY_LOCK = threading.Lock()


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


def vx(*args: str, parse_json: bool = True, check: bool = True):
    cmd = [VX, *args]
    if parse_json and "--json" not in args:
        if "--" in cmd:
            idx = cmd.index("--")
            cmd.insert(idx, "--json")
        else:
            cmd.append("--json")
    p = subprocess.run(cmd, env=ENV, capture_output=True, text=True, timeout=60)
    if check and p.returncode != 0:
        raise RuntimeError(f"vx {' '.join(args)} failed ({p.returncode}): {p.stderr or p.stdout}")
    if not parse_json:
        return p.stdout.strip()
    out = p.stdout.strip()
    return json.loads(out) if out else {}


def vx_exec(machine_id: str, shell_cmd: str) -> str:
    return vx("machine", "exec", machine_id, "--", "sh", "-c", shell_cmd, parse_json=False)


class ResourceTracker:
    """Tracks every created Virtax resource and tears down cleanly in finally:."""

    def __init__(self):
        self._lock = threading.Lock()
        self.machines: list[str] = []
        self.points: list[str] = []
        self.disks: list[str] = []
        self.networks: list[str] = []

    def add_machine(self, mid: str) -> str:
        with self._lock:
            self.machines.append(mid)
        return mid

    def add_point(self, pid: str) -> str:
        with self._lock:
            self.points.append(pid)
        return pid

    def add_disk(self, did: str) -> str:
        with self._lock:
            self.disks.append(did)
        return did

    def add_network(self, nid: str) -> str:
        with self._lock:
            self.networks.append(nid)
        return nid

    def release_machine(self, mid: str):
        try:
            vx("machine", "stop", mid, parse_json=False, check=False)
            vx("machine", "wait", mid, "stopped", parse_json=False, check=False)
            vx("machine", "remove", mid, parse_json=False, check=False)
        except Exception:
            pass
        with self._lock:
            if mid in self.machines:
                self.machines.remove(mid)

    def release_disk(self, did: str):
        try:
            vx("disk", "remove", did, parse_json=False, check=False)
        except Exception:
            pass
        with self._lock:
            if did in self.disks:
                self.disks.remove(did)

    def cleanup_all(self):
        for mid in list(self.machines):
            self.release_machine(mid)
        for pid in list(self.points):
            try:
                vx("point", "remove", pid, parse_json=False, check=False)
            except Exception:
                pass
        for did in list(self.disks):
            self.release_disk(did)
        for nid in list(self.networks):
            try:
                vx("network", "remove", nid, parse_json=False, check=False)
            except Exception:
                pass


def disk_copy(tracker: ResourceTracker, src_disk: str, name: str) -> str:
    with DISK_COPY_LOCK:
        last_err = None
        for _ in range(30):
            try:
                d = tracker.add_disk(vx("disk", "copy", src_disk, "--name", name)["id"])
                vx("disk", "wait", d, parse_json=False)
                return d
            except RuntimeError as e:
                if "not let the disk go yet" in str(e) or "conflict" in str(e):
                    last_err = e
                    time.sleep(0.35)
                    continue
                raise
        raise last_err or RuntimeError("disk_copy retry exhausted")


def wait_for_block_dev(machine_id: str, dev: str = "/dev/vdb"):
    vx_exec(machine_id, f"for i in $(seq 1 30); do [ -b {dev} ] && exit 0; sleep 0.1; done; exit 1")


def wait_for_witness(machine_id: str, witness_url: str):
    vx_exec(
        machine_id,
        f"python3 -c \"import time,urllib.request\n"
        f"for _ in range(30):\n"
        f" try:\n"
        f"  urllib.request.urlopen('{witness_url}/health',timeout=2); break\n"
        f" except Exception: time.sleep(0.2)\n"
        f"else: raise SystemExit(1)\"",
    )


def zeller_ddmin(
    initial_set: list[int],
    test_fn,
    max_probes: int = 16,
) -> tuple[list[int], int, bool, bool]:
    """
    Full Zeller ddmin (subsets + complements) with strict inner-loop probe cap.
    Returns (minimal_set, probes_used, minimality_proven, truncated).
    """
    cur_set = list(initial_set)
    probes = 0
    truncated = False
    n = 2

    while len(cur_set) >= 2:
        if probes >= max_probes:
            truncated = True
            break
        chunk_sz = max(1, len(cur_set) // n)
        parts = [cur_set[i : i + chunk_sz] for i in range(0, len(cur_set), chunk_sz)]
        reduced = False
        for part in parts:
            if probes >= max_probes:
                truncated = True
                break
            if part and len(part) < len(cur_set):
                probes += 1
                if test_fn(part):
                    cur_set = part
                    n = 2
                    reduced = True
                    break
        if truncated or reduced:
            continue
        if len(parts) > 2:
            for idx_p in range(len(parts)):
                if probes >= max_probes:
                    truncated = True
                    break
                comp = [s for j, p2 in enumerate(parts) if j != idx_p for s in p2]
                if comp and len(comp) < len(cur_set):
                    probes += 1
                    if test_fn(comp):
                        cur_set = comp
                        n = max(n - 1, 2)
                        reduced = True
                        break
        if truncated:
            break
        if not reduced:
            if n >= len(cur_set):
                break
            n = min(len(cur_set), n * 2)

    minimality_proven = (len(cur_set) == 1) or (not truncated)
    return cur_set, probes, minimality_proven, truncated


def main():
    parser = argparse.ArgumentParser(description="TwiceDead: Virtax Double-Power-Cut Causal DAG")
    parser.add_argument("--out", default="./twicedead-dag.json", help="Output DAG JSON path")
    parser.add_argument("--workers", type=int, default=4, help="Parallel Virtax worker count")
    parser.add_argument("--txs", type=int, default=25, help="Number of committed transactions in Gen-0")
    parser.add_argument("--engine", choices=["sqlite", "posix-kv"], default="sqlite", help="Storage engine target")
    parser.add_argument("--sync", default="", help="Sync mode (sqlite: NORMAL|FULL; posix-kv: buggy|strict)")
    parser.add_argument(
        "--suite",
        action="store_true",
        help="Run multi-engine suite (sqlite:NORMAL + posix-kv:buggy) reusing one warm-RAM Point P0",
    )
    args = parser.parse_args()

    if args.suite:
        targets = [("sqlite", "NORMAL", "sq"), ("posix-kv", "buggy", "kv")]
    else:
        default_sync = "NORMAL" if args.engine == "sqlite" else "buggy"
        sync_val = args.sync or default_sync
        tag = "sq" if args.engine == "sqlite" else "kv"
        targets = [(args.engine, sync_val, tag)]

    t_start = time.monotonic()
    run_id = int(time.time())
    tracker = ResourceTracker()
    wit_proc = None

    print(f"=== TwiceDead: Virtax Double-Power-Cut Causal DAG (run {run_id}) ===", flush=True)
    vx_version = vx("version", parse_json=False, check=False) or "unknown"

    try:
        # 1. Private Virtax eBPF Network
        net_id = tracker.add_network(vx("network", "create", "--name", f"v5c-net-{run_id}")["id"])
        print(f"[1/6] Private Virtax Network ready: {net_id}", flush=True)

        # 2. Base OCI disk (python:3.12-slim-bookworm includes python3, sqlite3, e2fsprogs)
        base_disk = tracker.add_disk(
            vx("disk", "from-image", "python:3.12-slim-bookworm", "--name", f"v5c-base-{run_id}")["id"]
        )
        vx("disk", "wait", base_disk, parse_json=False)

        prep_m = tracker.add_machine(
            vx("machine", "create", base_disk, "--name", f"v5c-prep-{run_id}", "--", "sleep", "3600")["id"]
        )
        vx("machine", "wait", prep_m, "running", parse_json=False)
        guest_kernel = vx_exec(prep_m, "uname -sr").strip()
        print(f"[2/6] Baking witness.py & guest_ops.py into {prep_m} ({guest_kernel})...", flush=True)

        for fname in ("witness.py", "guest_ops.py"):
            src_file = HERE / fname
            b64 = base64.b64encode(src_file.read_bytes()).decode("ascii")
            vx_exec(prep_m, f"echo '{b64}' | base64 -d > /usr/local/bin/{fname} && chmod +x /usr/local/bin/{fname}")

        # 3. Capture warm-RAM Point P0 (boot disk only; net & CoW disks hot-plugged per clone)
        t_cap0 = time.monotonic()
        p0_id = tracker.add_point(vx("machine", "capture", prep_m, "--name", f"v5c-p0-{run_id}")["id"])
        vx("point", "wait", p0_id, parse_json=False)
        p0_ms = round((time.monotonic() - t_cap0) * 1000, 1)
        p0_info = vx("point", "get", p0_id)
        p0_boot_disk = p0_info["disks"][0]["disk"]
        print(f"[3/6] Warm-RAM Point P0 captured: {p0_id} ({p0_ms} ms)", flush=True)

        # Start isolated Witness Machine O on the private Virtax Network
        wit_disk = disk_copy(tracker, p0_boot_disk, f"v5c-wit-boot-{run_id}")
        wit_m = tracker.add_machine(
            vx("machine", "create", wit_disk, "--point", p0_id, "--name", f"v5c-witness-{run_id}")["id"]
        )
        vx("machine", "wait", wit_m, "running", parse_json=False)
        vx("machine", "plug", wit_m, "net", "eth0", net_id, "--known-as", "witness", parse_json=False)
        wit_proc = subprocess.Popen(
            [VX, "machine", "exec", wit_m, "--", "python3", "/usr/local/bin/witness.py"],
            env=ENV,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        wit_info = vx("machine", "get", wit_m)
        wit_ip = ""
        for dev in wit_info.get("shape", {}).get("devices", []) + wit_info.get("devices", []):
            if dev.get("kind") == "net" and dev.get("address"):
                wit_ip = str(dev["address"]).split("/")[0]
                break
        if not wit_ip:
            raise RuntimeError(f"Failed to resolve Witness Machine O IP on network {net_id}")
        witness_url = f"http://{wit_ip}:8080"
        print(f"      Witness Machine O live on {net_id} at {witness_url}", flush=True)

        def run_target_engine(engine_name: str, sync_mode: str, tag: str) -> dict:
            t_eng = time.monotonic()
            print(f"\n--- Target engine: {engine_name} (sync={sync_mode}) ---", flush=True)

            # 4. Gen-0: Real dirty power-cut via `vx machine stop` while ext4 & engine state are live!
            d_base = tracker.add_disk(vx("disk", "create", "64M", "--name", f"v5c-{tag}-db-{run_id}")["id"])
            vx("disk", "wait", d_base, parse_json=False)

            w_disk = disk_copy(tracker, p0_boot_disk, f"v5c-{tag}-wb-{run_id}")
            writer_m = tracker.add_machine(
                vx("machine", "create", w_disk, "--point", p0_id, "--name", f"v5c-{tag}-w-{run_id}")["id"]
            )
            vx("machine", "wait", writer_m, "running", parse_json=False)
            vx("machine", "plug", writer_m, "net", "eth0", net_id, parse_json=False)
            vx("machine", "plug", writer_m, "block", "target", d_base, parse_json=False)
            wait_for_block_dev(writer_m, "/dev/vdb")
            wait_for_witness(writer_m, witness_url)

            vx_exec(writer_m, f"python3 /usr/local/bin/guest_ops.py init_disk /dev/vdb {shlex.quote(engine_name)}")
            vx("machine", "unplug", writer_m, "target", parse_json=False)
            d_snap_0 = disk_copy(tracker, d_base, f"v5c-{tag}-s0-{run_id}")

            vx("machine", "plug", writer_m, "block", "target", d_base, parse_json=False)
            wait_for_block_dev(writer_m, "/dev/vdb")
            wl_out = json.loads(
                vx_exec(
                    writer_m,
                    f"python3 /usr/local/bin/guest_ops.py workload_dirty /dev/vdb {shlex.quote(witness_url)} "
                    f"{int(args.txs)} {shlex.quote(sync_mode)} {shlex.quote(engine_name)}",
                )
            )
            tracker.release_machine(writer_m)
            tracker.release_disk(w_disk)
            d_snap_1 = disk_copy(tracker, d_base, f"v5c-{tag}-s1-{run_id}")
            tracker.release_disk(d_base)

            diff_disk = disk_copy(tracker, p0_boot_disk, f"v5c-{tag}-db2-{run_id}")
            diff_m = tracker.add_machine(
                vx("machine", "create", diff_disk, "--point", p0_id, "--name", f"v5c-{tag}-df-{run_id}")["id"]
            )
            vx("machine", "wait", diff_m, "running", parse_json=False)
            vx("machine", "plug", diff_m, "block", "old", d_snap_0, parse_json=False)
            vx("machine", "plug", diff_m, "block", "new", d_snap_1, parse_json=False)
            wait_for_block_dev(diff_m, "/dev/vdc")
            diff_out = json.loads(vx_exec(diff_m, "python3 /usr/local/bin/guest_ops.py diff /dev/vdb /dev/vdc /tmp/s0.json"))
            s0_json_str = vx_exec(diff_m, "cat /tmp/s0.json")
            vx("machine", "unplug", diff_m, "old", parse_json=False)
            vx("machine", "unplug", diff_m, "new", parse_json=False)
            tracker.release_machine(diff_m)
            tracker.release_disk(diff_disk)
            print(
                f"[4/6] Gen-0 dirty power-cut ({engine_name}/{sync_mode}): {args.txs} commits "
                f"(live={wl_out.get('wal_bytes_live', 0)} B) -> {diff_out['changed_count']} modified 512B sectors",
                flush=True,
            )

            gen1_specs = [
                ("prefix", 0.25, False),
                ("prefix", 0.50, False),
                ("prefix", 0.75, True),
                ("prefix", 0.90, True),
                ("prefix", 1.00, False),
                ("reverse", 0.50, False),
                ("reverse", 0.80, True),
                ("drop_head", 0.60, False),
                ("drop_head", 0.85, True),
                ("stride", 0.50, True),
            ]

            def run_worker(
                gen: int,
                idx: int,
                src_disk_0: str,
                src_disk_1: str,
                sectors_payload: str,
                spec: tuple[str, float, bool],
                capture_rec: bool,
            ):
                mode, frac, tear_4k = spec
                tw0 = time.monotonic()
                boot_c = disk_copy(tracker, p0_boot_disk, f"v5c-{tag}-g{gen}-b{idx}-{run_id}")
                tgt_c = disk_copy(tracker, src_disk_0, f"v5c-{tag}-g{gen}-t{idx}-{run_id}")
                src_c = disk_copy(tracker, src_disk_1, f"v5c-{tag}-g{gen}-s{idx}-{run_id}")
                ref_c = disk_copy(tracker, src_disk_0, f"v5c-{tag}-g{gen}-r{idx}-{run_id}") if capture_rec else None

                tc0 = time.monotonic()
                m_id = tracker.add_machine(
                    vx("machine", "create", boot_c, "--point", p0_id, "--name", f"v5c-{tag}-g{gen}-w{idx}-{run_id}")["id"]
                )
                vx("machine", "wait", m_id, "running", parse_json=False)
                clone_ms = round((time.monotonic() - tc0) * 1000, 1)

                tp0 = time.monotonic()
                vx("machine", "plug", m_id, "net", "eth0", net_id, parse_json=False)
                vx("machine", "plug", m_id, "block", "tgt", tgt_c, parse_json=False)
                vx("machine", "plug", m_id, "block", "src", src_c, parse_json=False)
                if ref_c:
                    vx("machine", "plug", m_id, "block", "ref", ref_c, parse_json=False)
                plug_ms = round((time.monotonic() - tp0) * 1000, 1)
                wait_for_block_dev(m_id, "/dev/vdd" if ref_c else "/dev/vdc")

                b64_s = base64.b64encode(sectors_payload.encode("utf-8")).decode("ascii")
                vx_exec(m_id, f"echo '{b64_s}' | base64 -d > /tmp/sectors.json")
                ref_arg = "/dev/vdd" if ref_c else "none"
                raw = vx_exec(
                    m_id,
                    f"python3 /usr/local/bin/guest_ops.py probe_crash /dev/vdb /dev/vdc /tmp/sectors.json "
                    f"{shlex.quote(witness_url)} {shlex.quote(mode)} {float(frac)} {str(tear_4k).lower()} {shlex.quote(ref_arg)} {shlex.quote(engine_name)}",
                )
                res = json.loads(raw)
                res["gen"] = gen
                res["worker_idx"] = idx
                res["clone_ms"] = clone_ms
                res["plug_ms"] = plug_ms
                res["total_ms"] = round((time.monotonic() - tw0) * 1000, 1)

                if capture_rec and (res["recovery_wrote_sectors"] or 0) > 0 and res["mount_ok"]:
                    vx("machine", "unplug", m_id, "tgt", parse_json=False)
                    vx("machine", "unplug", m_id, "ref", parse_json=False)
                    res["_pre_rec_disk"] = ref_c
                    res["_post_rec_disk"] = tgt_c
                else:
                    tracker.release_machine(m_id)
                    tracker.release_disk(boot_c)
                    tracker.release_disk(tgt_c)
                    tracker.release_disk(src_c)
                    if ref_c:
                        tracker.release_disk(ref_c)
                    return res

                tracker.release_machine(m_id)
                tracker.release_disk(boot_c)
                tracker.release_disk(src_c)
                return res

            print(f"[5/6] Running Gen-1 fanout ({len(gen1_specs)} parallel warm-RAM Virtax clones)...", flush=True)
            t_g1 = time.monotonic()
            gen1_results = []
            with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as ex:
                futs = [
                    ex.submit(run_worker, 1, i, d_snap_0, d_snap_1, s0_json_str, spec, True)
                    for i, spec in enumerate(gen1_specs)
                ]
                for f in concurrent.futures.as_completed(futs):
                    gen1_results.append(f.result())
            gen1_results.sort(key=lambda r: r["worker_idx"])
            g1_sec = round(time.monotonic() - t_g1, 2)

            for r in gen1_results:
                rec_w = r["recovery_wrote_sectors"] or 0
                integ = r.get("engine_integrity", r.get("sqlite_integrity"))
                clean_fs = r.get("fsck_rc", -1) == 0
                status = (
                    "GREEN"
                    if (r["witness_ok"] and integ == "ok" and clean_fs and rec_w == 0)
                    else ("AMBER" if (r["witness_ok"] and integ == "ok" and clean_fs) else "RED")
                )
                r["status"] = status
                print(
                    f"   Gen-1 #{r['worker_idx']:02d} [{status:5s}] {r['mode']:9s} frac={r['frac']:.2f} tear4k={str(r['tear_4k_block']):5s} "
                    f"clone={r['clone_ms']:5.1f}ms plug={r['plug_ms']:4.1f}ms rows={r['observed_rows']}/{r['expected_rows']} "
                    f"rec_writes={rec_w} fsck={r.get('fsck_rc', -1)} class={r.get('failure_class', '?')} integrity={integ}",
                    flush=True,
                )

            gen2_parents = [r for r in gen1_results if "_pre_rec_disk" in r and r["status"] == "AMBER"][:2]
            gen2_specs = [
                ("prefix", 0.20, True),
                ("prefix", 0.50, True),
                ("prefix", 0.80, True),
                ("reverse", 0.40, True),
                ("drop_head", 0.50, True),
                ("stride", 0.50, True),
            ]
            gen2_results = []
            t_g2 = time.monotonic()
            if gen2_parents:
                print(
                    f"[6/6] Running Gen-2 Crash-DURING-Recovery ({len(gen2_parents)} parents x {len(gen2_specs)} = "
                    f"{len(gen2_parents) * len(gen2_specs)} clones)...",
                    flush=True,
                )
                with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as ex:
                    futs = []
                    g2_idx = 0
                    for p in gen2_parents:
                        s1_payload = json.dumps({"sectors": p["recovery_sectors"]})
                        for spec in gen2_specs:
                            futs.append(
                                (
                                    p["worker_idx"],
                                    p["state_hash"],
                                    ex.submit(
                                        run_worker,
                                        2,
                                        g2_idx,
                                        p["_pre_rec_disk"],
                                        p["_post_rec_disk"],
                                        s1_payload,
                                        spec,
                                        False,
                                    ),
                                )
                            )
                            g2_idx += 1
                    for parent_idx, parent_hash, f in futs:
                        r = f.result()
                        integ = r.get("engine_integrity", r.get("sqlite_integrity"))
                        clean_fs = r.get("fsck_rc", -1) == 0
                        r["parent_gen1_idx"] = parent_idx
                        r["idempotent"] = (
                            r["state_hash"] == parent_hash and r["witness_ok"] and integ == "ok" and clean_fs
                        )
                        r["status"] = "GREEN" if r["idempotent"] else "RED"
                        gen2_results.append(r)
                        print(
                            f"   Gen-2 #{r['worker_idx']:02d} (<-G1#{parent_idx:02d}) [{r['status']:5s}] {r['mode']:9s} frac={r['frac']:.2f} "
                            f"clone={r['clone_ms']:5.1f}ms rows={r['observed_rows']}/{r['expected_rows']} "
                            f"idempotent={r['idempotent']} fsck={r.get('fsck_rc', -1)} class={r.get('failure_class', '?')} integrity={integ}",
                            flush=True,
                        )
            g2_sec = round(time.monotonic() - t_g2, 2)

            ddmin_report = None
            red_g2 = [r for r in gen2_results if r["status"] == "RED"]
            # Prioritize corruption/error clones so ddmin target matches the primary report witness 1-to-1
            corrupt_g2 = [r for r in red_g2 if r.get("failure_class") in ("ENGINE_CORRUPT", "EXT4_CORRUPT")]
            target_red_g2 = corrupt_g2[0] if corrupt_g2 else (red_g2[0] if red_g2 else None)
            if target_red_g2 is not None:
                parent_rec = next((p for p in gen2_parents if p["worker_idx"] == target_red_g2["parent_gen1_idx"]), None)
                if parent_rec is not None:
                    t_dd = time.monotonic()
                    initial_set = list(target_red_g2.get("applied_sector_list", []))
                    initial_len = len(initial_set)
                    probe_counter = 0
                    max_probes = 16
                    target_fclass = target_red_g2.get("failure_class", "UNKNOWN")
                    target_integ = target_red_g2.get("engine_integrity", target_red_g2.get("sqlite_integrity"))
                    target_witness_ok = bool(target_red_g2.get("witness_ok", False))
                    last_failing_probe: dict | None = None

                    def test_subset(sub: list[int]) -> bool:
                        nonlocal probe_counter, last_failing_probe
                        probe_counter += 1
                        bc = disk_copy(tracker, p0_boot_disk, f"v5c-{tag}-ddb{probe_counter}-{run_id}")
                        tc = disk_copy(tracker, parent_rec["_pre_rec_disk"], f"v5c-{tag}-ddt{probe_counter}-{run_id}")
                        sc = disk_copy(tracker, parent_rec["_post_rec_disk"], f"v5c-{tag}-dds{probe_counter}-{run_id}")
                        mid = tracker.add_machine(
                            vx("machine", "create", bc, "--point", p0_id, "--name", f"v5c-{tag}-dd{probe_counter}-{run_id}")["id"]
                        )
                        vx("machine", "wait", mid, "running", parse_json=False)
                        vx("machine", "plug", mid, "net", "eth0", net_id, parse_json=False)
                        vx("machine", "plug", mid, "block", "tgt", tc, parse_json=False)
                        vx("machine", "plug", mid, "block", "src", sc, parse_json=False)
                        wait_for_block_dev(mid, "/dev/vdc")
                        b64 = base64.b64encode(json.dumps({"sectors": sub}).encode("utf-8")).decode("ascii")
                        vx_exec(mid, f"echo '{b64}' | base64 -d > /tmp/sub.json")
                        out = json.loads(
                            vx_exec(
                                mid,
                                f"python3 /usr/local/bin/guest_ops.py probe_subset /dev/vdb /dev/vdc /tmp/sub.json "
                                f"{shlex.quote(witness_url)} {shlex.quote(parent_rec['state_hash'])} {shlex.quote(engine_name)}",
                            )
                        )
                        tracker.release_machine(mid)
                        tracker.release_disk(bc)
                        tracker.release_disk(tc)
                        tracker.release_disk(sc)
                        out_integ = out.get("engine_integrity", out.get("sqlite_integrity"))
                        # Strict predicate: preserve exact (failure_class, engine_integrity, witness_ok)
                        matched = (
                            bool(out["failed"])
                            and out.get("failure_class") == target_fclass
                            and out_integ == target_integ
                            and bool(out.get("witness_ok", False)) == target_witness_ok
                        )
                        if matched:
                            last_failing_probe = out
                        return matched

                    cur_set, dd_steps, minimality_proven, truncated = zeller_ddmin(
                        initial_set, test_subset, max_probes=max_probes
                    )

                    min_probe = last_failing_probe or target_red_g2
                    ddmin_report = {
                        "predicate": "strict(failure_class,engine_integrity,witness_ok)",
                        "target_gen2_idx": target_red_g2["worker_idx"],
                        "parent_gen1_idx": target_red_g2["parent_gen1_idx"],
                        "target_failure_class": target_fclass,
                        "target_integrity": target_red_g2.get("engine_integrity", target_red_g2.get("sqlite_integrity")),
                        "target_fsck_rc": target_red_g2.get("fsck_rc", -1),
                        "minimal_failure_class": min_probe.get("failure_class", "UNKNOWN"),
                        "minimal_integrity": min_probe.get("engine_integrity", min_probe.get("sqlite_integrity")),
                        "minimal_fsck_rc": min_probe.get("fsck_rc", -1),
                        "minimal_observed_rows": min_probe.get("observed_rows", 0),
                        "sector_attribution": min_probe.get("sector_attribution", {}),
                        "initial_sector_count": initial_len,
                        "minimal_sector_count": len(cur_set),
                        "minimal_sectors": cur_set,
                        "minimal_byte_offsets": [s * 512 for s in cur_set],
                        "ddmin_probes": dd_steps,
                        "max_probes": max_probes,
                        "minimality_proven": minimality_proven,
                        "truncated": truncated,
                        "ddmin_wall_sec": round(time.monotonic() - t_dd, 2),
                    }
                    print(
                        f"[ddmin] Shrunk {engine_name} Gen-2 #{target_red_g2['worker_idx']:02d} "
                        f"({ddmin_report['minimal_failure_class']}, fsck={ddmin_report['minimal_fsck_rc']}) "
                        f"from {initial_len} -> {len(cur_set)} sector(s) {cur_set} in {dd_steps} probes "
                        f"(proven={minimality_proven}, attr={ddmin_report['sector_attribution']}, {ddmin_report['ddmin_wall_sec']}s)",
                        flush=True,
                    )

            for r in gen1_results:
                pre_d = r.pop("_pre_rec_disk", None)
                post_d = r.pop("_post_rec_disk", None)
                if pre_d:
                    tracker.release_disk(pre_d)
                if post_d:
                    tracker.release_disk(post_d)
                r.pop("applied_sector_list", None)
            for r in gen2_results:
                r.pop("applied_sector_list", None)
            tracker.release_disk(d_snap_0)
            tracker.release_disk(d_snap_1)

            clones = len(gen1_results) + len(gen2_results)
            return {
                "target_engine": engine_name,
                "sync_mode": sync_mode,
                "gen0_wal_bytes_live": wl_out.get("wal_bytes_live", 0),
                "gen0_modified_sectors": diff_out["changed_count"],
                "total_real_kernel_clones": clones,
                "avg_point_clone_ms": round(
                    sum(r["clone_ms"] for r in gen1_results + gen2_results) / max(1, clones), 1
                ),
                "gen1_avg_plug_ms": round(
                    sum(r["plug_ms"] for r in gen1_results) / max(1, len(gen1_results)), 1
                ),
                "gen2_avg_plug_ms": round(
                    sum(r["plug_ms"] for r in gen2_results) / max(1, len(gen2_results)), 1
                ),
                "gen1_wall_sec": g1_sec,
                "gen2_wall_sec": g2_sec,
                "engine_wall_sec": round(time.monotonic() - t_eng, 2),
                "gen1_results": gen1_results,
                "gen2_results": gen2_results,
                "ddmin_report": ddmin_report,
            }

        engine_runs = [run_target_engine(eng, sm, tag) for eng, sm, tag in targets]
        all_clones = sum(er["total_real_kernel_clones"] for er in engine_runs)
        all_workers = [w for er in engine_runs for w in (er["gen1_results"] + er["gen2_results"])]
        total_sec = round(time.monotonic() - t_start, 2)
        avg_clone_ms = round(sum(w["clone_ms"] for w in all_workers) / max(1, len(all_workers)), 1)

        primary = engine_runs[0]
        total_ddmin_probes = sum(
            (er.get("ddmin_report") or {}).get("ddmin_probes", 0) for er in engine_runs
        )
        dag = {
            "run_id": run_id,
            "engine": "TwiceDead (Virtax Double-Power-Cut Causal DAG)",
            "virtax_version": vx_version,
            "guest_kernel": guest_kernel,
            "p0_capture_ms": p0_ms,
            "suite_mode": bool(args.suite),
            "total_real_kernel_clones": all_clones,
            "total_ddmin_probes": total_ddmin_probes,
            "avg_point_clone_ms": avg_clone_ms,
            "total_wall_sec": total_sec,
            "engine_runs": engine_runs,
            "gen0_wal_bytes_live": primary["gen0_wal_bytes_live"],
            "gen0_modified_sectors": primary["gen0_modified_sectors"],
            "gen1_avg_plug_ms": primary["gen1_avg_plug_ms"],
            "gen2_avg_plug_ms": primary["gen2_avg_plug_ms"],
            "gen1_wall_sec": primary["gen1_wall_sec"],
            "gen2_wall_sec": primary["gen2_wall_sec"],
            "gen1_results": primary["gen1_results"],
            "gen2_results": primary["gen2_results"],
            "ddmin_report": primary["ddmin_report"],
        }
        out_path = Path(args.out)
        out_path.write_text(json.dumps(dag, indent=2), encoding="utf-8")
        print(
            f"\n=== DONE: {all_clones} clones across {len(engine_runs)} engine(s) "
            f"(total wall {total_sec:.2f}s, avg clone={avg_clone_ms}ms) -> {out_path} ===",
            flush=True,
        )
    finally:
        if wit_proc is not None:
            wit_proc.terminate()
            try:
                wit_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                wit_proc.kill()
        tracker.cleanup_all()


if __name__ == "__main__":
    main()
