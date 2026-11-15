"""Durable tag staging and route identity checks."""
from contextlib import nullcontext
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "host"))
import ops_route
import ops_session


class TagSpoolTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name).resolve()
        self.spool = base / "spool"
        self.out = base / "out"
        self.spool.mkdir()
        self.out.mkdir()
        self.payloads = {name: bytes(range(256)) + name.encode()
                         for name in ops_session.TAG_CAPTURE_FILES}
        for name, raw in self.payloads.items():
            (self.spool / name).write_bytes(raw)

    def test_identity_rejects_same_physical_disk(self):
        with patch.object(ops_session.sys, "platform", "linux"), \
             patch.object(ops_session, "physical_disk", return_value=Path("/same-disk")):
            with self.assertRaisesRegex(ValueError, "different physical disks"):
                ops_session.tag_spool_identity(self.spool, self.out)

    def test_identity_accepts_independent_physical_disk(self):
        with patch.object(ops_session.sys, "platform", "linux"), \
             patch.object(ops_session, "physical_disk", side_effect=[Path("/spool"), Path("/out")]):
            identity = ops_session.tag_spool_identity(self.spool, self.out)
        self.assertEqual(identity, {"root": str(self.spool), "device": self.spool.stat().st_dev,
                                    "inode": self.spool.stat().st_ino})

    def test_publish_preserves_original_and_copies_exact_bytes(self):
        with patch.object(ops_session, "sync_directory") as sync, \
             patch.object(ops_session.os, "fsync", wraps=ops_session.os.fsync) as fsync:
            hashes = ops_session.publish_tag_spool(self.spool, self.out)
        self.assertEqual(fsync.call_count, len(self.payloads))
        self.assertEqual([call.args[0] for call in sync.call_args_list], [self.out, self.out.parent])
        for name, raw in self.payloads.items():
            self.assertEqual((self.spool / name).read_bytes(), raw)
            self.assertEqual((self.out / name).read_bytes(), raw)
            self.assertEqual(hashes[name], sha256(raw).hexdigest())

    def test_publish_never_replaces_old_evidence(self):
        previous = self.out / "tag.rfb8"
        previous.write_bytes(b"historical capture")
        with self.assertRaises(FileExistsError):
            ops_session.publish_tag_spool(self.spool, self.out)
        self.assertEqual(previous.read_bytes(), b"historical capture")
        self.assertEqual((self.spool / "tag.rfb8").read_bytes(), self.payloads["tag.rfb8"])

    def test_publish_fsync_failure_keeps_spool(self):
        with patch.object(ops_session.os, "fsync", side_effect=OSError("storage failed")):
            with self.assertRaisesRegex(OSError, "storage failed"):
                ops_session.publish_tag_spool(self.spool, self.out)
        for name, raw in self.payloads.items():
            self.assertEqual((self.spool / name).read_bytes(), raw)

    def test_route_resume_holds_when_spool_identity_missing_or_changed(self):
        plan = {"mode": 8, "stage": 6, "period_us": 200000,
                "route_id": 1, "points": [{"point_id": "STOP01", "count": 32}]}
        identity = {"root": str(self.spool), "device": 101, "inode": 2}
        args = (plan, self.out / "route", "127.0.0.1", "tag", b"x" * 32)
        with patch.object(ops_session, "tag_spool_identity", return_value=identity):
            route = ops_route.RouteController(*args, tag_durable_spool=self.spool)
            self.assertEqual(route.data["tag_durable_spool"], identity)
            ops_route.RouteController(*args, resume=True, tag_durable_spool=self.spool)
        with self.assertRaisesRegex(ops_route.RouteHold, "spool configuration changed"):
            ops_route.RouteController(*args, resume=True)
        with patch.object(ops_session, "tag_spool_identity", return_value={**identity, "inode": 3}):
            with self.assertRaisesRegex(ops_route.RouteHold, "spool configuration changed"):
                ops_route.RouteController(*args, resume=True, tag_durable_spool=self.spool)

    def test_failed_spool_mirror_cannot_reach_the_archive_ack(self):
        args = ["ops_session.py", "--anchor-ip", "127.0.0.1", "--tag-port", "unused",
                "--session", "789", "--count", "1", "--out", str(self.out / "run"),
                "--tag-durable-spool", str(self.spool)]
        spool = {"root": str(self.spool), "device": 101, "inode": 2}
        anchor_fw, tag_fw = ops_session.OPERATIONAL_DRAIN_FIRMWARES
        ident = {"boot": 7, "config_id": 8, "firmware": tag_fw}
        status = {"boot": 9, "config": 8, "phase": "IDLE", "file": False,
                  "firmware": anchor_fw, "hw_ok": True, "fault_latched": False,
                  "stage": 6, "period_us": 200000, "baud": 2000000,
                  "drained": True, "start_ack_protocol": 1}
        ctl = Mock(boot=9)
        ctl.command.return_value = json.dumps(status)
        ctl.request_start.return_value = "START_READY 789 ABCDEF01", "ABCDEF01"
        link = Mock(records=1, exception=None, fault_events=0, files_finalized=True)
        link.wait.return_value = ident

        def open_link(name, port, capture, **options):
            self.assertEqual(capture.parent, self.spool)
            self.assertTrue(options["durable_group_commit"])
            for filename, raw in self.payloads.items():
                (capture / filename).write_bytes(raw)
            return link

        with patch.object(sys, "argv", args), \
             patch.dict(os.environ, {"MODE8_AUTH_KEY_HEX": "00" * 32,
                                     "MODE8_APPROVAL_KEY_HEX": "11" * 32}), \
             patch.object(ops_session, "tag_spool_identity", return_value=spool), \
             patch.object(ops_session, "sync_directory"), \
             patch.object(ops_session, "prepare_tag", return_value=ident), \
             patch.object(ops_session, "Link", side_effect=open_link), \
             patch.object(ops_session, "OperationalClient", side_effect=lambda *args: nullcontext(ctl)), \
             patch.object(ops_session.time, "sleep"), \
             patch.object(ops_session, "stop_and_drain_tag", return_value=({}, {"status_proof": {"hello": {}}})), \
             patch.object(ops_session, "validate_tag_completion"), \
             patch.object(ops_session, "publish_tag_spool", side_effect=OSError("mirror failure")), \
             patch.object(ops_session, "wait_for_anchor") as wait, \
             patch.object(ops_session, "open_stored_archive") as archive:
            self.assertEqual(ops_session.main(), 2)
        wait.assert_not_called()
        archive.assert_not_called()
        ctl.acknowledge_archive.assert_not_called()
        receipt = json.loads((self.out / "run" / "operational_receipt.json").read_bytes())
        self.assertEqual(receipt["status"], "INCOMPLETE")
        self.assertIn("mirror failure", receipt["error"])
        capture = Path(receipt["tag_durable_spool"]["capture"])
        for filename, raw in self.payloads.items():
            self.assertEqual((capture / filename).read_bytes(), raw)


if __name__ == "__main__":
    unittest.main()
