# TwiceDead

**Recursive crash-during-recovery fuzzer built natively on Virtax.**

TwiceDead tests what happens when power fails a second time right in the middle of database and filesystem recovery.

Built for the **Virtax Holiday Hackathon**, TwiceDead uses all four Virtax primitives to run dozens of real Linux kernel crash-recovery tests in under a minute.

---

## Why TwiceDead exists

Single power-cut tests can hide dangerous durability bugs. A database can survive the first crash while still rewriting journal and metadata blocks during recovery.

Testing a second power cut during recovery is hard with classic tools:

- **Containers fail**: Mounting corrupted ext4 block devices inside containers risks panicking the shared host kernel.
- **Cold virtualization stalls**: Running recursive crash trees with full guest reboots takes hours.
- **Virtax unlocks it**: Sub-100 millisecond memory clones and hot-plugged copy-on-write disks make real-kernel double-crash testing fast.

---

## How it works

```mermaid
flowchart LR
  Writer["Writer Machine\nLive SQLite WAL + ext4"] -->|hard vx machine stop| Snap["Dirty Disk Snapshots\nD_snap_0 vs D_snap_1"]
  Writer -->|tx ACKs over private Network| Witness["Witness Machine O\nIsolated Ground Truth"]
  P0["Warm-RAM Point P0\n479 ms capture"] -->|59 ms avg clones| Gen1["Gen-1 Crash Fanout\n10 real-kernel VMs"]
  Snap -->|CoW disk hot-plug| Gen1
  Gen1 -->|recovery write diff S1| Gen2["Gen-2 Crash-During-Recovery\n6 real-kernel VMs"]
  Gen2 -->|verify idempotence| Witness
  Gen2 -->|RED branch| Ddmin["Sequential ddmin\n8 -> 1 minimal 512B sector"]
```

### All four Virtax primitives in action

1. **Machines**: Runs unmodified Linux guests and triggers real hardware power cuts via `vx machine stop` while SQLite write-ahead logging and ext4 stay mounted and dirty.
2. **Points**: Captures warm guest memory once into `Point P0` via `vx machine capture`, then clones isolated worker machines in ~59 milliseconds on average.
3. **Disks**: Snapshots block devices via `vx disk copy` and hot-plugs copy-on-write forks into running clones via `vx machine plug`, modeling realistic 4 KiB to 512-byte atomic sector tears.
4. **Networks**: Isolates **Witness Machine O** on a private Virtax network outside every worker disk blast radius to verify exact committed transaction durability.

---

## Repository map

| File | Role |
|---|---|
| `orchestrator.py` | Multi-engine Virtax coordinator for `sqlite` and `posix-kv`: Gen-0 dirty stop, Gen-1 fanout, Gen-2 recursive crashes, and sequential `ddmin` |
| `guest_ops.py` | Guest ext4 workloads for `sqlite` WAL and `posix-kv` atomic rename with compaction, full-device 512-byte diffing, and 4 KiB block tears |
| `witness.py` | Thread-safe isolated Witness server verifying committed transactions over the private Virtax network |
| `report.py` | Standalone offline HTML incident report generator comparing engines side by side with `ddmin` sector offsets |
| `cleanup_virtax.py` | Safe cleanup helper removing only `v5c-*` resources on the target cluster |

---

## Measured performance on Virtax 0.1.21

Measured live on a single-node Virtax 0.1.21 cluster running Linux 6.18.66 guests, multi-engine suite run `1798297941`:

| Metric | Live measurement |
|---|---|
| Warm Point P0 capture | 473.1 ms, reused across both storage engines |
| Multi-engine suite | 32 real-kernel clones across `sqlite` WAL and `posix-kv` atomic rename, 68.2 ms avg clone |
| SQLite WAL, `NORMAL` | Gen-2 triggered `SQLITE_ERROR`, `ddmin` shrank 8 -> 1 sector `[80]` at `0xA000` in 4 probes |
| POSIX-KV, `buggy` rename | Gen-2 triggered `KV_CORRUPT`, `ddmin` shrank 51 -> 1 sector `[334]` at `0x29C00` in 7 probes |
| Cleanup hygiene | 0 leaked Virtax machines after run |

Both engines survived Gen-1 recovery and then failed idempotence under a second power cut during recovery.

---

## Quick start

Configure `VIRTAX_API` and `VIRTAX_API_KEY` for your Virtax cluster, then run the multi-engine suite and generate the offline HTML report:

```bash
python3 orchestrator.py --suite --out ./twicedead-suite.json
python3 report.py ./twicedead-suite.json --out ./twicedead-report.html
python3 cleanup_virtax.py
```

## License

MIT — see [LICENSE](./LICENSE).
