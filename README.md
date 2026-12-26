# TwiceDead

**Recursive crash-during-recovery fuzzer built natively on Virtax.**

TwiceDead tests what happens when power fails a second time right in the middle of database and filesystem recovery.

Built for the **Virtax Holiday Hackathon**, TwiceDead uses all four Virtax primitives to run dozens of real Linux kernel crash-recovery clones in minutes.

---

## Why TwiceDead exists

Single power-cut tests can hide dangerous durability bugs. A database can survive the first crash while still rewriting journal and metadata blocks during recovery.

Testing a second power cut during recovery is hard with classic tools:

- **Containers fail**: Mounting corrupted ext4 block devices inside containers risks panicking the shared host kernel.
- **Cold virtualization stalls**: Running recursive crash trees with full guest reboots takes hours.
- **Virtax unlocks it**: Warm-memory clones averaging 68 milliseconds and hot-plugged copy-on-write disks make real-kernel double-crash testing fast.

---

## How it works

```mermaid
flowchart LR
  Writer["Writer Machine\nLive SQLite WAL + ext4"] -->|hard vx machine stop| Snap["Dirty Disk Snapshots\nD_snap_0 vs D_snap_1"]
  Writer -->|tx ACKs over private Network| Witness["Witness Machine O\nIsolated Ground Truth"]
  P0["Warm-RAM Point P0\n479 ms capture"] -->|68 ms avg clones| Gen1["Gen-1 Crash Fanout\n10 VMs per engine"]
  Snap -->|CoW disk hot-plug| Gen1
  Gen1 -->|recovery write diff S1| Gen2["Gen-2 Crash-During-Recovery\n6 VMs per engine"]
  Gen2 -->|verify idempotence + fsck| Witness
  Gen2 -->|RED branch| Ddmin["Strict Zeller ddmin\nMinimal 512B sector + dumpe2fs"]
```

### All four Virtax primitives in action

1. **Machines**: Runs unmodified Linux guests and triggers real hardware power cuts via `vx machine stop` while SQLite or the file key-value store stays mounted and uncheckpointed.
2. **Points**: Captures warm guest memory once into `Point P0` via `vx machine capture`, then clones isolated worker machines in ~68 milliseconds on average.
3. **Disks**: Snapshots block devices via `vx disk copy` and hot-plugs copy-on-write forks into running clones via `vx machine plug`, modeling realistic 4 KiB to 512-byte atomic sector tears.
4. **Networks**: Isolates **Witness Machine O** on a private Virtax network outside every worker disk blast radius to verify exact committed transaction durability.

---

## Repository map

| File | Role |
|---|---|
| `orchestrator.py` | Multi-engine Virtax coordinator for `sqlite` and `posix-kv`: Gen-0 dirty stop, Gen-1 fanout, Gen-2 recursive crashes, and sequential `ddmin` |
| `guest_ops.py` | Guest ext4 workloads for `sqlite` WAL and `posix-kv` atomic rename with compaction, full-device 512-byte diffing, and 4 KiB block tears |
| `witness.py` | Thread-safe isolated Witness server verifying committed transactions over the private Virtax network |
| `report.py` | Single-file HTML incident report generator comparing engines side by side with `fsck_rc`, failure classes, and `ddmin` offsets |
| `cleanup_virtax.py` | Safe cleanup helper removing only `v5c-*` resources with timeout guards and explicit exit codes |
| `test_twicedead.py` | Zero-dependency `unittest` suite covering sector tearing, Zeller `ddmin` complements, report escaping, and cleanup safety |

---

## Measured performance on Virtax 0.1.21

Measured live on Virtax 0.1.21 running Linux 6.18.66 guests, multi-engine suite run `1798303388`:

| Metric | Live measurement |
|---|---|
| Warm Point P0 capture | 478.8 ms, reused across both storage engines |
| Multi-engine suite | 32 DAG clones plus 20 `ddmin` probes across `sqlite` and `posix-kv`, 67.7 ms avg DAG clone, 411.22 s total wall |
| SQLite WAL, `NORMAL` | 1 of 10 Gen-1 survived; Gen-2 #01/#02 hit `SILENT_DATA_LOSS` with `fsck=0`; Gen-2 #00 hit `EXT4_CORRUPT`, strict `ddmin` shrank 7 -> 5 sectors in 16 probes, `truncated=True` |
| POSIX-KV, `buggy` rename | Gen-1 #03 hit `ENGINE_CORRUPT` with `fsck=0`; Gen-2 #00 hit `EXT4_CORRUPT` + `KV_CORRUPT` 0/25, strict `ddmin` shrank 11 -> 1 sector `[334]` at `0x29C00` in 4 probes, `proven=True` |
| Physical ext4 attribution | `dumpe2fs` mapped minimal sector `[334]` to `ext4 Group 0 Inode table`, 4 KiB block 41, while preserving `KV_CORRUPT` and 0/25 rows |

Gen-2 replays unordered 512-byte sector subsets of post-journal recovery writes against ext4. Every `GREEN` clone passed `fsck.ext4 -n -f` with exit code 0, Witness O row equality, and state-hash idempotence.

---

## Quick start

Configure `VIRTAX_API` and `VIRTAX_API_KEY` for your Virtax cluster, then run the unit tests, multi-engine suite, and single-file HTML report:

```bash
python3 -m unittest discover -v
python3 orchestrator.py --suite --out ./twicedead-suite.json
python3 report.py ./twicedead-suite.json --out ./twicedead-report.html
python3 cleanup_virtax.py
```

## License

MIT — see [LICENSE](./LICENSE).
