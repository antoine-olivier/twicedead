#!/usr/bin/env python3
"""Unit tests for TwiceDead core logic (stdlib unittest, zero external dependencies)."""
import subprocess
import unittest
from unittest import mock

import guest_ops
import orchestrator
import report


class TestFaultSectorSubset(unittest.TestCase):
    def test_4k_tear_keeps_atomic_512b_sectors(self):
        # 2 full 4KiB blocks (8 sectors each): block 10 (80..87), block 11 (88..95)
        sectors = list(range(80, 96))
        chosen = guest_ops.build_fault_sector_subset(sectors, mode="prefix", frac=1.0, tear_4k_block=True)
        # First block intact (8 sectors), last block torn to first half (4 sectors) -> 12 atomic 512B sectors
        self.assertEqual(len(chosen), 12)
        self.assertEqual(chosen[:8], list(range(80, 88)))
        self.assertEqual(chosen[8:], [88, 89, 90, 91])

    def test_modes_produce_non_empty_valid_subsets(self):
        sectors = list(range(16, 48))
        for mode in ("prefix", "reverse", "drop_head", "stride"):
            chosen = guest_ops.build_fault_sector_subset(sectors, mode=mode, frac=0.5, tear_4k_block=False)
            self.assertTrue(len(chosen) > 0)
            self.assertTrue(set(chosen).issubset(set(sectors)))


class TestZellerDdmin(unittest.TestCase):
    def test_single_culprit_sector_reduction(self):
        culprit = 72
        initial = [16, 24, 32, 40, 48, 56, 64, 72, 80]
        res, probes, proven, truncated = orchestrator.zeller_ddmin(
            initial, lambda sub: culprit in sub, max_probes=16
        )
        self.assertEqual(res, [culprit])
        self.assertTrue(proven)
        self.assertFalse(truncated)
        self.assertLessEqual(probes, 16)

    def test_two_sector_split_requires_complements(self):
        # Fails only when BOTH 10 and 90 are present (split across halves!)
        initial = [10, 20, 30, 40, 50, 60, 70, 80, 90]
        res, probes, proven, truncated = orchestrator.zeller_ddmin(
            initial, lambda sub: 10 in sub and 90 in sub, max_probes=32
        )
        self.assertEqual(sorted(res), [10, 90])
        self.assertTrue(proven)
        self.assertFalse(truncated)

    def test_probe_cap_strictly_enforced(self):
        initial = list(range(100))
        res, probes, proven, truncated = orchestrator.zeller_ddmin(
            initial, lambda sub: False, max_probes=5
        )
        self.assertEqual(probes, 5)
        self.assertTrue(truncated)
        self.assertFalse(proven)


class TestReportSafetyAndAlignment(unittest.TestCase):
    def test_xss_escaped_and_multi_parent_aligned(self):
        dag = {
            "run_id": 1,
            "virtax_version": "vx 0.1.21",
            "guest_kernel": "Linux 6.18.66",
            "p0_capture_ms": 480.0,
            "avg_point_clone_ms": 60.0,
            "total_real_kernel_clones": 2,
            "total_wall_sec": 10.0,
            "engine_runs": [
                {
                    "target_engine": "sqlite</script><img src=x onerror=alert(1)>",
                    "sync_mode": "NORMAL",
                    "gen0_wal_bytes_live": 100,
                    "gen0_modified_sectors": 10,
                    "total_real_kernel_clones": 2,
                    "avg_point_clone_ms": 60.0,
                    "gen1_results": [
                        {"worker_idx": 0, "status": "AMBER", "observed_rows": 25, "expected_rows": 25, "recovery_wrote_sectors": 10, "fsck_rc": 0, "clone_ms": 50.0, "plug_ms": 30.0, "mode": "prefix", "frac": 1.0},
                        {"worker_idx": 4, "status": "AMBER", "observed_rows": 25, "expected_rows": 25, "recovery_wrote_sectors": 88, "fsck_rc": 0, "clone_ms": 55.0, "plug_ms": 31.0, "mode": "prefix", "frac": 1.0},
                    ],
                    "gen2_results": [
                        {"worker_idx": 0, "parent_gen1_idx": 4, "status": "RED", "failure_class": "EXT4_CORRUPT", "engine_integrity": "SQLITE_ERROR", "fsck_rc": 4, "observed_rows": 0, "expected_rows": 25, "clone_ms": 45.0, "plug_ms": 28.0, "mode": "prefix", "frac": 0.2},
                    ],
                    "ddmin_report": {
                        "target_gen2_idx": 0,
                        "parent_gen1_idx": 4,
                        "target_failure_class": "EXT4_CORRUPT",
                        "minimal_failure_class": "EXT4_CORRUPT",
                        "minimal_fsck_rc": 4,
                        "sector_attribution": {"72": "ext4 Group 0 Inode table (4KiB block 9 in 4-259)"},
                        "initial_sector_count": 9,
                        "minimal_sector_count": 1,
                        "minimal_sectors": [72],
                        "minimal_byte_offsets": [36864],
                        "ddmin_probes": 3,
                        "minimality_proven": True,
                        "ddmin_wall_sec": 30.0,
                    },
                }
            ],
        }
        summary = report.summarize_engine(dag["engine_runs"][0])
        # Must match parent_gen1_idx == 4, NOT amber_parents[0] (idx 0)
        self.assertEqual(summary["parent_g1"]["worker_idx"], 4)
        html_out = report.render_html(dag)
        self.assertNotIn("</script><img", html_out)
        self.assertIn("<\\/script>", html_out)

    def test_zero_parent_adverse_state(self):
        run = {
            "target_engine": "posix-kv",
            "sync_mode": "buggy",
            "gen1_results": [{"worker_idx": 0, "status": "RED", "observed_rows": 0, "expected_rows": 25}],
            "gen2_results": [],
            "ddmin_report": None,
        }
        summary = report.summarize_engine(run)
        self.assertEqual(summary["verdict"], "GEN-2 NOT RUN (0 PARENT)")
        self.assertEqual(summary["sector_label"], "UNAVAILABLE")


class TestCleanupSafety(unittest.TestCase):
    def test_timeout_and_bad_json_do_not_crash(self):
        import cleanup_virtax

        cleanup_virtax.ERRORS.clear()
        with mock.patch.object(
            subprocess, "run", side_effect=subprocess.TimeoutExpired(cmd=["vx"], timeout=30)
        ):
            rc, out, err = cleanup_virtax.vx("machine", "list", "--json")
            self.assertEqual(rc, 124)
            self.assertIn("timed out", err)
            self.assertEqual(len(cleanup_virtax.ERRORS), 1)

        parsed = cleanup_virtax.items(0, "not-valid-json", "machines")
        self.assertEqual(parsed, [])
        self.assertEqual(len(cleanup_virtax.ERRORS), 2)


class TestExt4AttributionRegex(unittest.TestCase):
    def test_single_block_group_descriptor_and_bitmap_match(self):
        fake_dump = (
            "Group 0: (Blocks 0-16383)\n"
            "  Primary superblock at 0, Group descriptors at 1\n"
            "  Block bitmap at 9 (+9), csum 0x1234\n"
            "  Inode table at 11-266 (+11)\n"
        )
        fake_cp = subprocess.CompletedProcess(args=["dumpe2fs"], returncode=0, stdout=fake_dump, stderr="")
        with mock.patch.object(guest_ops, "run", return_value=fake_cp):
            self.assertIn("Group descriptors", guest_ops.attribute_ext4_sector("/dev/null", 8))
            self.assertIn("Block bitmap", guest_ops.attribute_ext4_sector("/dev/null", 72))
            self.assertIn("Inode table", guest_ops.attribute_ext4_sector("/dev/null", 88))


if __name__ == "__main__":
    unittest.main()
