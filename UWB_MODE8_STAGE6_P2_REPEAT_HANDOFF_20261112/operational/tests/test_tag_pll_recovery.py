import argparse
from collections import deque
from copy import deepcopy
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "firmware/tag_p2_repeat/tools"))
import run_pair


def g11_fault():
    sample = dict(check="RX_SYS_STATUS", reg=15, offset=-1, bytes=5, txn=1776,
                  at_us=359165399, expected=0, first=0x02810F02, reread=0x02810F02,
                  reread_2mhz=0x02810F02)
    event = dict(event="HARDWARE_FAULT_LATCHED", boot=1868849795, session=1756736915,
                 next_txn=1777, fault_a=sample, fault_b=None)
    receipt = dict(session=event["session"], requested_count=18001,
                   hardware_fault=dict(role="tag", event=event))
    shutdown = {
        "tag": dict(host_sealed=True, session=event["session"], stopped=deepcopy(event)),
        "anchor": dict(host_sealed=True, session=event["session"], stopped={}),
    }
    return receipt, shutdown


class TagPllRecoveryTests(unittest.TestCase):
    def test_g11_fault_needs_both_saved_drains_and_matching_clock_evidence(self):
        receipt, shutdown = g11_fault()
        self.assertEqual(run_pair.recoverable_tag_clock_fault(receipt, shutdown)["txn"], 1776)
        receipt["hardware_fault"]["event"]["fault_a"]["reread_2mhz"] = 0
        shutdown["tag"]["stopped"]["fault_a"]["reread_2mhz"] = 0
        self.assertIsNone(run_pair.recoverable_tag_clock_fault(receipt, shutdown))
        receipt, shutdown = g11_fault()
        for role in shutdown:
            with self.subTest(role=role):
                unsealed = deepcopy(shutdown)
                unsealed[role]["host_sealed"] = False
                self.assertIsNone(run_pair.recoverable_tag_clock_fault(receipt, unsealed))
        shutdown["anchor"]["stopped"]["fault_a"] = {"first": run_pair.CLKPLL_LL}
        self.assertIsNone(run_pair.recoverable_tag_clock_fault(receipt, shutdown))

    def test_other_session_and_mismatching_stopped_event_are_rejected(self):
        receipt, shutdown = g11_fault()
        bad_receipt = deepcopy(receipt)
        bad_receipt["hardware_fault"]["event"]["session"] += 1
        self.assertIsNone(run_pair.recoverable_tag_clock_fault(bad_receipt, shutdown))
        shutdown["tag"]["stopped"]["fault_a"]["txn"] -= 1
        self.assertIsNone(run_pair.recoverable_tag_clock_fault(receipt, shutdown))

    def test_clock_loss_while_awaiting_next_poll_uses_firmware_cursor(self):
        receipt, shutdown = g11_fault()
        event = receipt["hardware_fault"]["event"]
        event["next_txn"] = 20
        event["fault_a"].update(txn=-1, at_us=8147637, first=0x02800F02,
                                reread=0x02800F02, reread_2mhz=0x02800F02)
        shutdown["tag"]["stopped"]["fault_a"] = deepcopy(event["fault_a"])
        fault = run_pair.recoverable_tag_clock_fault(receipt, shutdown)
        self.assertEqual((fault["txn"], fault["next_txn"]), (-1, 20))
        event["next_txn"] = -1
        self.assertIsNone(run_pair.recoverable_tag_clock_fault(receipt, shutdown))

    def test_reset_consumes_only_known_latch_and_requires_both_valid_devices(self):
        receipt, _ = g11_fault()
        event = receipt["hardware_fault"]["event"]
        identity = dict(firmware="tag-image", boot=event["boot"])
        link = Mock()
        link.serial.baudrate = 2000000
        link.condition = threading.Condition()
        link.events = deque([dict(event="HELLO", hello_request=0), event])
        hello = dict(event="HELLO", role="tag", firmware="tag-image", boot=event["boot"],
                     session=event["session"], baud=2000000, hello_request=0,
                     hw_ok=True, fault_latched=False, active=False)
        link.wait.return_value = dict(event="SELFTEST", role="tag", dev_a=0xDECA0130,
                                      dev_b=0xDECA0130, **{"pass": True})

        def reset(link_arg, command, predicate):
            self.assertIs(link_arg, link)
            self.assertEqual(command, "RESET")
            self.assertFalse(link.events)
            self.assertTrue(predicate(hello))
            self.assertFalse(predicate(dict(hello, boot=19)))
            return hello

        with (patch.object(run_pair, "send_while_drained", side_effect=reset),
              patch.object(run_pair, "fresh_hello", return_value={"hello": hello}),
              patch.object(run_pair, "verify_pll_calibration",
                           return_value=[{"trigger": "reset"}] * 2)):
            recovered = run_pair.reset_drained_tag(link, identity, event["session"], event)
            self.assertTrue(recovered["selftest"]["pass"])
            link.send.assert_called_once_with("SELFTEST")
            link.wait.return_value["dev_b"] = 0
            with self.assertRaisesRegex(RuntimeError, "SELFTEST failed"):
                run_pair.reset_drained_tag(link, identity, event["session"], event)

    def test_separate_session_and_new_files_preserve_failed_slot(self):
        options = dict(stage=6, baud=2000000, rf_remeasure_limit=0, count=18001,
                       tag_pll_recovery_limit=1)
        failed = {"pass": False, "error": "tag: hardware integrity fault",
                  "tag_pll_recovery": {"pass": True, "fault": {"txn": 1776, "next_txn": 1777}},
                  "shutdown": {"pass": True}, "file_sha256": {"tag.rfb8": "a", "anchor.rfb8": "b"}}
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "long"
            args = argparse.Namespace(out=out, **options)
            with patch.object(run_pair, "capture", side_effect=[failed, {"pass": True}]) as capture:
                result = run_pair.capture_with_pll_recovery(args, None)
            first, second = capture.call_args_list
            self.assertNotEqual(first.kwargs["session"], second.kwargs["session"])
            self.assertEqual(second.args[0].count, 16224)
            self.assertEqual(second.args[0].tag_initial_baud, 921600)
            self.assertTrue(first.kwargs["reset_on_tag_clkpll"])
            self.assertFalse(second.kwargs["reset_on_tag_clkpll"])
            self.assertFalse(result["pass"])
            self.assertTrue(result["completed_after_recovery"])
            self.assertTrue((out / "pll_recovery_receipt.json").is_file())
            with patch.object(run_pair, "capture", return_value=dict(
                    failed, shutdown={"pass": False})) as capture:
                result = run_pair.capture_with_pll_recovery(
                    argparse.Namespace(out=Path(tmp) / "hold", **options), None)
            capture.assert_called_once()
            self.assertFalse(result["completed_after_recovery"])


if __name__ == "__main__":
    unittest.main()
