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
  P0["Warm-RAM Point P0\n490 ms capture"] -->|97 ms clones| Gen1["Gen-1 Crash Fanout\n10 real-kernel VMs"]
  Snap -->|CoW disk hot-plug| Gen1
  Gen1 -->|recovery write diff S1| Gen2["Gen-2 Crash-During-Recovery\n12 real-kernel VMs"]
  Gen2 -->|verify idempotence| Witness
  Gen2 -->|RED branch| Ddmin["Sequential ddmin\nMinimal atomic 512B sectors"]
```

### All four Virtax primitives in action

1. **Machines**: Runs unmodified Linux guests and triggers real hardware power cuts via `vx machine stop` while SQLite write-ahead logging and ext4 stay mounted and dirty.
2. **Points**: Captures warm guest memory once into `Point P0` via `vx machine capture`, then clones isolated worker machines in ~97 milliseconds each.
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

Measured on a single-node Virtax 0.1.21 cluster running Linux 6.18.66 guests:

- **Warm Point P0 capture**: 490.4 milliseconds.
- **22 real-kernel clones**: 27.78 seconds for Gen-1 + Gen-2 combined, and 40.05 seconds total wall time including setup and bisection.
- **Clone speed**: 97.1 milliseconds average per Point clone.
- **Hot-plug speed**: 49.3 milliseconds average in Gen-1 and 34.8 milliseconds average in Gen-2.

---

## Quick start

Configure `VIRTAX_API` and `VIRTAX_API_KEY` for your Virtax cluster, then run:

```bash
python3 orchestrator.py --out ./doublecut-dag.json
python3 cleanup_virtax.py
```

## License

MIT — see [LICENSE](./LICENSE).
