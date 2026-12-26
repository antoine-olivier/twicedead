# DoubleCut

**Recursive crash-during-recovery fuzzer built natively on Virtax.**

DoubleCut tests what happens when power fails a second time right in the middle of database and filesystem recovery.

Built for the **Virtax Holiday Hackathon**, DoubleCut uses all four Virtax primitives to run dozens of real Linux kernel crash-recovery tests in under a minute.

---

## Why DoubleCut exists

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
| `orchestrator.py` | End-to-end Virtax coordinator: Gen-0 dirty stop, Gen-1 fanout, Gen-2 recursive crashes, and sequential `ddmin` |
| `guest_ops.py` | Guest ext4 + SQLite workload, full-device 512-byte diffing, 4 KiB block tears, and recovery checks |
| `witness.py` | Thread-safe isolated Witness server verifying committed transactions over the private Virtax network |
| `cleanup_virtax.py` | Safe cleanup helper removing only `v5c-*` resources on the target cluster |

---

## Measured performance on Virtax 0.1.21

Measured live on a single-node Virtax 0.1.21 cluster running Linux 6.18.66 guests, run `1798297055`:

| Metric | Live measurement |
|---|---|
| Gen-0 dirty power cut | 25 SQLite WAL commits, 115,392 B live WAL, 190 modified 512 B sectors |
| Warm Point P0 capture | 478.9 ms |
| Clone speed | 59.1 ms average per Point clone, 36.0 ms minimum |
| Hot-plug speed | 41.0 ms average in Gen-1, 31.1 ms average in Gen-2 |
| Execution wall time | 62.82 s for 16 real-kernel clones, 143.13 s total including setup and `ddmin` |

Gen-2 triggered both silent data loss and `SQLITE_ERROR` corruption against Witness O. Sequential `ddmin` shrank the failing branch from 8 sectors to 1 minimal 512-byte sector, `[80]`, in 4 probes.

---

## Quick start

Configure `VIRTAX_API` and `VIRTAX_API_KEY` for your Virtax cluster, then run:

```bash
python3 orchestrator.py --out ./doublecut-dag.json
python3 cleanup_virtax.py
```

## License

MIT — see [LICENSE](./LICENSE).
