#!/usr/bin/env python3
"""
Virtax V5-C — Double-Power-Cut Causal DAG Orchestrator (Crash-During-Recovery).
Exploits all 4 native Virtax primitives:
  - Machines (Linux 6.18.66 KVM OCI guests)
  - Disks    (CoW block copies + sub-10ms hot-plug `vx machine plug`)
  - Networks (isolated private eBPF network connecting workers to Witness Machine O)
  - Points   (sub-100ms CoW-RAM warm clones from Point P0)
"""
import concurrent.futures
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

DISK_COPY_LOCK = threading.Lock()

VX = os.path.expanduser("~/.local/bin/vx")
ENV = {
    **os.environ,
    "PATH": f"{os.path.expanduser('~/.local/bin')}:{os.environ.get('PATH', '')}",
    "VIRTAX_API": os.environ.get("VIRTAX_API", "10.132.0.3"),
    "VIRTAX_INSECURE": "1",
}
if "VIRTAX_API_KEY" not in ENV:
    key_path = Path.home() / ".virtax-state" / "api-key"
    ENV["VIRTAX_API_KEY"] = key_path.read_text(encoding="utf-8").strip()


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


def disk_copy(src_disk: str, name: str) -> str:
    with DISK_COPY_LOCK:
        last_err = None
        for _ in range(30):
            try:
                d = vx("disk", "copy", src_disk, "--name", name)["id"]
                vx("disk", "wait", d, parse_json=False)
                return d
            except RuntimeError as e:
                if "not let the disk go yet" in str(e) or "conflict" in str(e):
                    last_err = e
                    time.sleep(0.35)
                    continue
                raise
        raise last_err or RuntimeError("disk_copy retry exhausted")


def cleanup_machine(mid: str):
    try:
        vx("machine", "stop", mid, parse_json=False, check=False)
        vx("machine", "remove", mid, parse_json=False, check=False)
    except Exception:
        pass


def cleanup_disk(did: str):
    try:
        vx("disk", "remove", did, parse_json=False, check=False)
    except Exception:
        pass


def main():
    t_start = time.monotonic()
    run_id = int(time.time())
    print(f"=== Virtax V5-C Double-Power-Cut Causal DAG (run {run_id}) ===", flush=True)

    # 1. Create private Virtax Network
    net = vx("network", "create", "--name", f"v5c-net-{run_id}")
    net_id = net["id"]
    print(f"[1/6] Private Virtax Network ready: {net_id}", flush=True)

    # 2. Build base OCI disk from python:3.12-slim-bookworm (includes python3 + sqlite3 + e2fsprogs, zero apt!)
    base_disk = vx("disk", "from-image", "python:3.12-slim-bookworm", "--name", f"v5c-base-{run_id}")["id"]
    vx("disk", "wait", base_disk, parse_json=False)

    prep_m = vx("machine", "create", base_disk, "--name", f"v5c-prep-{run_id}", "--", "sleep", "3600")["id"]
    time.sleep(2)
    print(f"[2/6] Baking witness.py & guest_ops.py into {prep_m} (python:3.12-slim-bookworm)...", flush=True)

    # Copy witness.py and guest_ops.py into the base machine
    for fname in ("witness.py", "guest_ops.py"):
        content = Path(f"/tmp/{fname}").read_text(encoding="utf-8")
        # Write via base64 to avoid escaping issues
        import base64

        b64 = base64.b64encode(content.encode("utf-8")).decode("ascii")
        vx_exec(prep_m, f"echo '{b64}' | base64 -d > /usr/local/bin/{fname} && chmod +x /usr/local/bin/{fname}")

    # Capture warm-RAM Point P0 (boot disk only; net & CoW disks are hot-plugged per clone)!
    t_cap0 = time.monotonic()
    p0 = vx("machine", "capture", prep_m, "--name", f"v5c-p0-{run_id}")
    p0_id = p0["id"]
    vx("point", "wait", p0_id, parse_json=False)
    p0_ms = round((time.monotonic() - t_cap0) * 1000, 1)
    p0_info = vx("point", "get", p0_id)
    p0_boot_disk = p0_info["disks"][0]["disk"]
    print(f"[3/6] Warm-RAM Point P0 captured: {p0_id} ({p0_ms} ms), frozen boot disk={p0_boot_disk}", flush=True)

    # Start Witness Machine O from Point P0 on the private Virtax Network (kept alive via Popen)
    wit_disk = disk_copy(p0_boot_disk, f"v5c-wit-boot-{run_id}")
    wit_m = vx("machine", "create", wit_disk, "--point", p0_id, "--name", f"v5c-witness-{run_id}")["id"]
    vx("machine", "wait", wit_m, "running", parse_json=False)
    vx("machine", "plug", wit_m, "net", "eth0", net_id, "--known-as", "witness", parse_json=False)
    wit_proc = subprocess.Popen(
        [VX, "machine", "exec", wit_m, "--", "python3", "/usr/local/bin/witness.py"],
        env=ENV,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    time.sleep(1.2)
    wit_info = vx("machine", "get", wit_m)
    wit_ip = ""
    for dev in wit_info.get("shape", {}).get("devices", []) + wit_info.get("devices", []):
        if dev.get("kind") == "net" and dev.get("address"):
            wit_ip = str(dev["address"]).split("/")[0]
            break
    if not wit_ip:
        wit_ip = vx_exec(
            wit_m,
            "python3 -c \"import socket; print(socket.gethostbyname(socket.gethostname()))\"",
        ).strip()
    witness_url = f"http://{wit_ip}:8080"
    print(f"      Witness Machine O live on {net_id} at {witness_url}", flush=True)

    # 4. Gen-0: Record real SQLite WAL workload on ext4 VirtIO disk
    d_base = vx("disk", "create", "64M", "--name", f"v5c-db-{run_id}")["id"]
    vx("disk", "wait", d_base, parse_json=False)

    w_disk = disk_copy(p0_boot_disk, f"v5c-w-boot-{run_id}")
    writer_m = vx("machine", "create", w_disk, "--point", p0_id, "--name", f"v5c-writer-{run_id}")["id"]
    vx("machine", "wait", writer_m, "running", parse_json=False)
    vx("machine", "plug", writer_m, "net", "eth0", net_id, parse_json=False)
    vx("machine", "plug", writer_m, "block", "target", d_base, parse_json=False)
    time.sleep(1)

    vx_exec(writer_m, "python3 /usr/local/bin/guest_ops.py init_disk /dev/vdb")
    vx("machine", "unplug", writer_m, "target", parse_json=False)
    d_snap_0 = disk_copy(d_base, f"v5c-snap0-{run_id}")

    vx("machine", "plug", writer_m, "block", "target", d_base, parse_json=False)
    vx_exec(writer_m, f"python3 /usr/local/bin/guest_ops.py workload /dev/vdb {witness_url} 25 NORMAL")
    vx("machine", "unplug", writer_m, "target", parse_json=False)
    d_snap_1 = disk_copy(d_base, f"v5c-snap1-{run_id}")

    # Compute exact 512B sector diff S_0 between D_snap_0 and D_snap_1
    vx("machine", "plug", writer_m, "block", "old", d_snap_0, parse_json=False)
    vx("machine", "plug", writer_m, "block", "new", d_snap_1, parse_json=False)
    diff_out = json.loads(vx_exec(writer_m, "python3 /usr/local/bin/guest_ops.py diff /dev/vdb /dev/vdc /tmp/s0.json"))
    s0_json_str = vx_exec(writer_m, "cat /tmp/s0.json")
    Path("/tmp/s0_host.json").write_text(s0_json_str, encoding="utf-8")
    vx("machine", "unplug", writer_m, "old", parse_json=False)
    vx("machine", "unplug", writer_m, "new", parse_json=False)
    cleanup_machine(writer_m)
    print(f"[4/6] Gen-0 recorded: 25 SQLite WAL commits -> {diff_out['changed_count']} modified 512B sectors", flush=True)

    # 5. Gen-1: Parallel First Power-Cut Fanout from warm Point P0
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

    def run_worker(gen: int, idx: int, src_disk_0: str, src_disk_1: str, sectors_payload: str, spec: tuple[str, float, bool], capture_rec: bool):
        mode, frac, tear = spec
        tw0 = time.monotonic()
        boot_c = disk_copy(p0_boot_disk, f"v5c-g{gen}-b{idx}-{run_id}")
        tgt_c = disk_copy(src_disk_0, f"v5c-g{gen}-t{idx}-{run_id}")
        src_c = disk_copy(src_disk_1, f"v5c-g{gen}-s{idx}-{run_id}")
        ref_c = disk_copy(src_disk_0, f"v5c-g{gen}-r{idx}-{run_id}") if capture_rec else None

        tc0 = time.monotonic()
        m_id = vx("machine", "create", boot_c, "--point", p0_id, "--name", f"v5c-g{gen}-w{idx}-{run_id}")["id"]
        vx("machine", "wait", m_id, "running", parse_json=False)
        clone_ms = round((time.monotonic() - tc0) * 1000, 1)

        tp0 = time.monotonic()
        vx("machine", "plug", m_id, "net", "eth0", net_id, parse_json=False)
        vx("machine", "plug", m_id, "block", "tgt", tgt_c, parse_json=False)
        vx("machine", "plug", m_id, "block", "src", src_c, parse_json=False)
        if ref_c:
            vx("machine", "plug", m_id, "block", "ref", ref_c, parse_json=False)
        plug_ms = round((time.monotonic() - tp0) * 1000, 1)

        import base64
        b64_s = base64.b64encode(sectors_payload.encode("utf-8")).decode("ascii")
        vx_exec(m_id, f"echo '{b64_s}' | base64 -d > /tmp/sectors.json")
        ref_arg = "/dev/vdd" if ref_c else "none"
        raw = vx_exec(
            m_id,
            f"python3 /usr/local/bin/guest_ops.py probe_crash /dev/vdb /dev/vdc /tmp/sectors.json {witness_url} {mode} {frac} {str(tear).lower()} {ref_arg}",
        )
        res = json.loads(raw)
        res["gen"] = gen
        res["worker_idx"] = idx
        res["clone_ms"] = clone_ms
        res["plug_ms"] = plug_ms
        res["total_ms"] = round((time.monotonic() - tw0) * 1000, 1)

        # Keep crashed+recovered disks if capture_rec and recovery wrote sectors (for Gen-2!)
        if capture_rec and res["recovery_wrote_sectors"] > 0 and res["mount_ok"]:
            vx("machine", "unplug", m_id, "tgt", parse_json=False)
            vx("machine", "unplug", m_id, "ref", parse_json=False)
            res["_pre_rec_disk"] = ref_c
            res["_post_rec_disk"] = tgt_c
        else:
            cleanup_machine(m_id)
            cleanup_disk(boot_c)
            cleanup_disk(tgt_c)
            cleanup_disk(src_c)
            if ref_c:
                cleanup_disk(ref_c)
            return res

        cleanup_machine(m_id)
        cleanup_disk(boot_c)
        cleanup_disk(src_c)
        return res

    print(f"[5/6] Running Gen-1 fanout ({len(gen1_specs)} parallel warm-RAM Virtax clones)...", flush=True)
    t_g1 = time.monotonic()
    gen1_results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        futs = [
            ex.submit(run_worker, 1, i, d_snap_0, d_snap_1, s0_json_str, spec, True)
            for i, spec in enumerate(gen1_specs)
        ]
        for f in concurrent.futures.as_completed(futs):
            gen1_results.append(f.result())
    gen1_results.sort(key=lambda r: r["worker_idx"])
    g1_sec = round(time.monotonic() - t_g1, 2)

    for r in gen1_results:
        status = "GREEN" if (r["witness_ok"] and r["sqlite_integrity"] == "ok" and r["recovery_wrote_sectors"] == 0) else (
            "AMBER" if (r["witness_ok"] and r["sqlite_integrity"] == "ok") else "RED"
        )
        r["status"] = status
        print(
            f"   Gen-1 #{r['worker_idx']:02d} [{status:5s}] {r['mode']:9s} frac={r['frac']:.2f} tear={str(r['tear_last']):5s} "
            f"clone={r['clone_ms']:5.1f}ms plug={r['plug_ms']:4.1f}ms rows={r['observed_rows']}/{r['expected_rows']} "
            f"rec_writes={r['recovery_wrote_sectors']} integrity={r['sqlite_integrity']}",
            flush=True,
        )

    # 6. Gen-2: Recursive Crash-DURING-Recovery on AMBER Gen-1 survivors (passed Gen-1 100%, rewrote journal)!
    gen2_parents = [
        r for r in gen1_results
        if "_pre_rec_disk" in r and r["status"] == "AMBER"
    ][:2]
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
        print(f"[6/6] Running Gen-2 Crash-DURING-Recovery ({len(gen2_parents)} parents x {len(gen2_specs)} = {len(gen2_parents)*len(gen2_specs)} clones)...", flush=True)
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
            futs = []
            g2_idx = 0
            for p in gen2_parents:
                s1_payload = json.dumps({"sectors": p["recovery_sectors"]})
                for spec in gen2_specs:
                    futs.append(
                        (
                            p["worker_idx"],
                            p["state_hash"],
                            ex.submit(run_worker, 2, g2_idx, p["_pre_rec_disk"], p["_post_rec_disk"], s1_payload, spec, False),
                        )
                    )
                    g2_idx += 1
            for parent_idx, parent_hash, f in futs:
                r = f.result()
                r["parent_gen1_idx"] = parent_idx
                r["idempotent"] = r["state_hash"] == parent_hash and r["witness_ok"] and r["sqlite_integrity"] == "ok"
                r["status"] = "GREEN" if r["idempotent"] else "RED"
                gen2_results.append(r)
                print(
                    f"   Gen-2 #{r['worker_idx']:02d} (<-G1#{parent_idx:02d}) [{r['status']:5s}] {r['mode']:9s} frac={r['frac']:.2f} "
                    f"clone={r['clone_ms']:5.1f}ms rows={r['observed_rows']}/{r['expected_rows']} "
                    f"idempotent={r['idempotent']} integrity={r['sqlite_integrity']}",
                    flush=True,
                )
    g2_sec = round(time.monotonic() - t_g2, 2)

    # 7. Delta-Debugging (ddmin) on first RED Gen-2 branch to isolate minimal offending sector(s)!
    ddmin_report = None
    first_red_g2 = next((r for r in gen2_results if r["status"] == "RED"), None)
    if first_red_g2 is not None:
        parent_rec = next((p for p in gen2_parents if p["worker_idx"] == first_red_g2["parent_gen1_idx"]), None)
        if parent_rec is not None:
            t_dd = time.monotonic()
            # Reconstruct the exact sector subset that caused first_red_g2 to fail
            all_s = parent_rec["recovery_sectors"]
            k = max(1, min(len(all_s), int(round(len(all_s) * first_red_g2["frac"]))))
            m = first_red_g2["mode"]
            if m == "prefix":
                cur_set = all_s[:k]
            elif m == "reverse":
                cur_set = list(reversed(all_s))[:k]
            elif m == "stride":
                cur_set = [s for i, s in enumerate(all_s) if i % 2 == 0][:k]
            else:
                cur_set = all_s[len(all_s) - k :]

            dd_steps = 0

            def test_subset(sub: list[int]) -> bool:
                nonlocal dd_steps
                dd_steps += 1
                bc = disk_copy(p0_boot_disk, f"v5c-dd-b{dd_steps}-{run_id}")
                tc = disk_copy(parent_rec["_pre_rec_disk"], f"v5c-dd-t{dd_steps}-{run_id}")
                sc = disk_copy(parent_rec["_post_rec_disk"], f"v5c-dd-s{dd_steps}-{run_id}")
                mid = vx("machine", "create", bc, "--point", p0_id, "--name", f"v5c-dd-{dd_steps}-{run_id}")["id"]
                vx("machine", "wait", mid, "running", parse_json=False)
                vx("machine", "plug", mid, "net", "eth0", net_id, parse_json=False)
                vx("machine", "plug", mid, "block", "tgt", tc, parse_json=False)
                vx("machine", "plug", mid, "block", "src", sc, parse_json=False)
                import base64
                b64 = base64.b64encode(json.dumps({"sectors": sub}).encode("utf-8")).decode("ascii")
                vx_exec(mid, f"echo '{b64}' | base64 -d > /tmp/sub.json")
                out = json.loads(
                    vx_exec(
                        mid,
                        f"python3 /usr/local/bin/guest_ops.py probe_subset /dev/vdb /dev/vdc /tmp/sub.json {witness_url} {str(first_red_g2['tear_last']).lower()}",
                    )
                )
                cleanup_machine(mid)
                cleanup_disk(bc)
                cleanup_disk(tc)
                cleanup_disk(sc)
                return bool(out["failed"])

            initial_len = len(cur_set)
            n = 2
            while len(cur_set) >= 2 and dd_steps < 12:
                chunk_sz = max(1, len(cur_set) // n)
                reduced = False
                for start in range(0, len(cur_set), chunk_sz):
                    part = cur_set[start : start + chunk_sz]
                    if part and len(part) < len(cur_set) and test_subset(part):
                        cur_set = part
                        n = 2
                        reduced = True
                        break
                if not reduced:
                    if n >= len(cur_set):
                        break
                    n = min(len(cur_set), n * 2)

            ddmin_report = {
                "target_gen2_idx": first_red_g2["worker_idx"],
                "parent_gen1_idx": first_red_g2["parent_gen1_idx"],
                "initial_sector_count": initial_len,
                "minimal_sector_count": len(cur_set),
                "minimal_sectors": cur_set,
                "minimal_byte_offsets": [s * 512 for s in cur_set],
                "ddmin_probes": dd_steps,
                "ddmin_wall_sec": round(time.monotonic() - t_dd, 2),
            }
            print(
                f"[ddmin] Shrunk Gen-2 #{first_red_g2['worker_idx']:02d} failure from {initial_len} -> "
                f"{len(cur_set)} minimal sector(s) {cur_set} (byte offsets {[s*512 for s in cur_set]}) "
                f"in {dd_steps} warm-RAM probes ({ddmin_report['ddmin_wall_sec']}s)!",
                flush=True,
            )

    # Cleanup remaining resources
    for p in gen2_parents:
        cleanup_disk(p.pop("_pre_rec_disk", ""))
        cleanup_disk(p.pop("_post_rec_disk", ""))
    for r in gen1_results:
        r.pop("_pre_rec_disk", None)
        r.pop("_post_rec_disk", None)
    wit_proc.terminate()
    cleanup_machine(wit_m)
    cleanup_machine(prep_m)

    total_clones = len(gen1_results) + len(gen2_results)
    total_sec = round(time.monotonic() - t_start, 2)
    avg_clone_ms = round(
        sum(r["clone_ms"] for r in gen1_results + gen2_results) / max(1, total_clones), 1
    )
    avg_plug_ms = round(
        sum(r["plug_ms"] for r in gen1_results + gen2_results) / max(1, total_clones), 1
    )

    dag = {
        "run_id": run_id,
        "engine": "Virtax V5-C Double-Power-Cut Causal DAG",
        "virtax_version": "0.1.21",
        "guest_kernel": "Linux 6.18.66 KVM",
        "p0_capture_ms": p0_ms,
        "gen0_modified_sectors": diff_out["changed_count"],
        "total_real_kernel_clones": total_clones,
        "avg_point_clone_ms": avg_clone_ms,
        "avg_cow_disk_plug_ms": avg_plug_ms,
        "gen1_wall_sec": g1_sec,
        "gen2_wall_sec": g2_sec,
        "total_wall_sec": total_sec,
        "gen1_results": gen1_results,
        "gen2_results": gen2_results,
        "ddmin_report": ddmin_report,
    }
    Path("/tmp/virtax-v5c-dag.json").write_text(json.dumps(dag, indent=2), encoding="utf-8")
    print(
        f"\n=== DONE: {total_clones} real-kernel clones in {g1_sec + g2_sec:.2f}s "
        f"(avg Point clone={avg_clone_ms}ms, avg CoW hot-plug={avg_plug_ms}ms) ===",
        flush=True,
    )


if __name__ == "__main__":
    main()
