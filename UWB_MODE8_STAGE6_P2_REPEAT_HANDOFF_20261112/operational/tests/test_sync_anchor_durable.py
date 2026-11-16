"""Exercise local sync anchor durable selection without serial hardware."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "host"))
import run_usb_sync as usb_sync
from run_pair_sync import anchor_ack_latency


class SyncAnchorDurableTests(unittest.TestCase):
    def test_sync_anchor_enables_canonical_group_commit(self):
        directory = Path("capture")
        with (patch.object(usb_sync.DurableLink, "__init__", return_value=None) as init,
              patch.object(usb_sync.SyncPreflight, "preflight") as preflight):
            usb_sync.AnchorLink("anchor", "COM4", directory, initial_baud=921600)
        init.assert_called_once_with("anchor", "COM4", directory, 921600, durable_group_commit=True)
        preflight.assert_called_once_with("anchor", directory)
        self.assertIs(usb_sync.serial.Serial, usb_sync.Serial)
        self.assertNotIn(usb_sync.DurableLink, usb_sync.SplitLink.__mro__)

    def test_ack_gate_requires_all_records_strictly_under_firmware_lease(self):
        def measured(count, maximum):
            return {"storage_io": {"record_to_ack": {"count": count, "max_us": maximum}}}

        self.assertTrue(anchor_ack_latency(measured(72, 1_499_999), 72)["pass"])
        for stats in ({}, measured(71, 200_000), measured(72, 1_500_000),
                      measured(72, float("nan"))):
            with self.subTest(stats=stats):
                self.assertFalse(anchor_ack_latency(stats, 72)["pass"])
