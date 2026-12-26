# DoubleCut

**Recursive *Crash-During-Recovery* Causal DAG Fuzzer built on Virtax (`Machines`, CoW `Disks`, Private `Networks`, and sub-100ms Warm-RAM `Points`).**

Built for the **Virtax Holiday Hackathon (2026–2027)**.

## The Engineering Problem

Single power-cut tests lie: a database/filesystem can pass **100 %** of Gen-1 power cuts (`Recover(Crash₁(D))` returns `integrity=ok` and `25/25` rows) while still rewriting journal/superblock sectors during recovery. What happens if power fails **a second time right in the middle of recovery (`Crash₂(Recover(Crash₁(D)))`)**?

- **Impossible in Docker**: mounting corrupted ext4/WAL block devices risks panicking the shared host kernel.
- **Impractical on cold QEMU**: exploring `N × M` recursive crash states across real guest kernels takes hours of cold reboots.
- **Native on Virtax**: sub-100ms CoW-RAM `Point` clones + sub-50ms hot-plugged CoW `Disks` turn recursive real-kernel crash-during-recovery fuzzing into a **30-second** command.

## Architecture (All 4 Virtax Primitives)

1. **`Points` (`vx machine capture` + `--point`)**: Boot one `python:3.12-slim-bookworm` Linux `6.18.66` KVM guest, capture warm-RAM `Point P0` (`490.4 ms`), and fan out parallel clones averaging **`97.1 ms`** per real-kernel VM (min `50.7 ms`).
2. **`Networks` (`vx network create` + `vx machine plug net`)**: Run an isolated out-of-band **Witness Machine `O`** (`witness.py`) on a private Virtax eBPF network — physically outside every database disk's blast radius — recording every ACKed SQLite WAL transaction and verifying exact durability invariants.
3. **`Disks` (`vx disk copy` + `vx machine plug block` / `unplug`)**: Snapshot base/post-workload ext4 VirtIO disks (`D_snap_0` vs `D_snap_1`), extract exact 512-byte modified sector sets (`242` sectors for 25 SQLite WAL commits), and hot-plug isolated CoW forks into every parallel recovery clone (`41.4 ms` avg for net + 3 block devices).
4. **Gen-1 -> Gen-2 Causal DAG + Parallel `ddmin` Bisection**:
   - **Gen-1**: Injects hardware-realistic power cuts (`prefix`, `reverse`, `drop_head`, `stride`, 512B torn writes), runs real Linux `6.18.66` `mount -t ext4` + `sqlite3 PRAGMA integrity_check` + `PRAGMA wal_checkpoint(TRUNCATE)` + Witness `O` check, and captures **recovery's own write set `S_1,i`** (`26` sectors).
   - **Gen-2 (*Crash-During-Recovery*)**: Takes `AMBER` Gen-1 survivors (passed Gen-1 100 %!) and cuts power **mid-recovery**, asserting the fixed-point idempotence oracle `Recover(Crash₂(Recover(Crash₁(D)))) == Recover(Crash₁(D))`.
   - **`ddmin` Delta-Debugging**: Automatically shrinks any `RED` Gen-2 failure down to the **exact minimal offending 512-byte sector(s)**.

## Measured Live Results (Virtax `0.1.21` on GCP Nested-KVM `Linux 7.0.0`)

From `runs/virtax-v5c-dag.json` (run `1798295643`):
- **Warm-RAM `Point P0` capture**: `490.4 ms`
- **22 real Linux `6.18.66` KVM clones (10 Gen-1 + 12 Gen-2)**: **`27.78 s`** total
  - Average `Point` clone: **`97.1 ms`** (min **`50.7 ms`**)
  - Average CoW `Disk` + `Network` hot-plug: **`41.4 ms`**
- **Caught Real Gen-2 Failure**:
  - `Gen-1 #01 [AMBER]` (`prefix 0.50`): **PASSED 100 %** (`25/25` rows, `integrity=ok`, `witness_ok=True`), rewrote `26` sectors during recovery.
  - `Gen-2 #05 (<- G1 #01) [RED]` (`stride 0.50 + tear`): **BRICKED ext4 (`MOUNT_FAILED`, `0/25` rows, `idempotent=False`)**.
- **Automatic `ddmin` Root-Cause Isolation**:
  - Shrunk `13` recovery sectors -> **`1` minimal offending sector: `[sector 2]` (byte offset `1024` = `0x400`, the ext4 Primary Superblock!)** in **`3` warm-RAM probes (`2.96 s`)**.

## Quick Start (On Any Virtax Linux >= 6.17 KVM Host)

```bash
# Requires Virtax 0.1.21+ cluster running and `vx` installed
python3 orchestrator.py     # Runs Gen-0 -> Gen-1 -> Gen-2 -> ddmin and writes /tmp/virtax-v5c-dag.json
python3 cleanup_virtax.py   # Cleans up all v5c-* machines, points, disks, and networks
```

## License

MIT — see [LICENSE](./LICENSE).
