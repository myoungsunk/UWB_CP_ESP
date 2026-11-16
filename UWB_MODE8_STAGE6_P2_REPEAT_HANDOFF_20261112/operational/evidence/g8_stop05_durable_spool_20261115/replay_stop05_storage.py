"""Replay the observed SD commit stalls with the normal durable tag writer."""
from hashlib import sha256
import json
import os
from pathlib import Path
from queue import Empty, Queue
import sys
import threading
import time
from unittest.mock import patch

import serial

root = Path(__file__).resolve().parent
sys.path.insert(0, str(root.parents[1] / "host"))
from ops_session import publish_tag_spool, sync_directory, tag_spool_identity
from rfb8 import Decoder, encode
from run_pair import Link


class TagSerial:
    """Release one of nine simulated firmware slots only on its REC_ACK."""

    def __init__(self, **options):
        self.baudrate = options["baudrate"]
        self.input = Queue()
        self.lock = threading.Lock()
        self.slots = set()
        self.drops = []
        self.peak = 0

    def open(self):
        pass

    def close(self):
        pass

    @property
    def in_waiting(self):
        return 0

    def read(self, _size):
        try:
            return self.input.get(timeout=.025)
        except Empty:
            return b""

    def poll(self, txn, sequence, frame):
        with self.lock:
            if len(self.slots) == 9:
                self.drops.append(txn)
                return
            self.slots.add(sequence)
            self.peak = max(self.peak, len(self.slots))
            self.input.put_nowait(frame)

    def write(self, data):
        verb, _, _, sequence = data.decode("ascii").split()
        if verb != "REC_ACK":
            raise AssertionError(f"Unexpected serial write: {verb}")
        with self.lock:
            self.slots.discard(int(sequence))
        return len(data)


class RecordLink(Link):
    """Exercise RFB8 decode, batching, durable fsync and ACK on intact frames."""

    def __init__(self, directory, delays):
        self.delays = dict(delays)
        self.injected = {}
        self.group_txns = set()
        super().__init__("tag", "simulated-tag", directory, 2000000, durable_group_commit=True)

    def filter_wire(self, wire):
        return wire

    def _commit_records(self, group):
        self.group_txns = {meta["txn"] for _, _, meta in group}
        return super()._commit_records(group)

    def _timed(self, operation, action, *args):
        if operation != "rfb8_fsync":
            return super()._timed(operation, action, *args)

        def fsync_with_stall(fd):
            for txn in sorted(self.group_txns & self.delays.keys()):
                delay = self.delays.pop(txn)
                time.sleep(delay)
                self.injected[txn] = delay
            action(fd)

        return super()._timed(operation, fsync_with_stall, *args)


def exercise(directory, frames, identity, delays, concurrent_disk=None):
    directory.mkdir()
    with patch.object(serial, "Serial", TagSerial):
        link = RecordLink(directory, delays)
    try:
        sync_directory(directory)
        sync_directory(directory.parent)
        # The fixture starts at the first verified, already defragmented frame.
        link.replay.expected = 0
        link.begin_capture(*identity)
        start = time.monotonic()
        for txn, frame in enumerate(frames):
            time.sleep(max(0, start + txn * .2 - time.monotonic()))
            link.serial.poll(txn, txn, frame)
            if txn == 12 and concurrent_disk is not None:
                concurrent_disk.start()
    finally:
        link.close()
    if concurrent_disk is not None:
        concurrent_disk.join()
    stats = link.stats()
    kept = b"".join(frame for i, frame in enumerate(frames) if i not in link.serial.drops)
    raw = (directory / "tag.rfb8").read_bytes()
    if raw != kept or link.serial.slots or stats["records"] != len(frames) - len(link.serial.drops):
        raise RuntimeError("Capture bytes, counts or slot retirement disagree")
    timeline = stats["durable_ack_timeline"]
    if not all(row["handoff_ns"] <= row["fsync_start_ns"] <= row["fsync_end_ns"] <= row["ack_write_end_ns"]
               for row in timeline):
        raise RuntimeError("ACK appeared before successful fsync")
    return {"records": stats["records"], "poll_drops": link.serial.drops, "peak_slots": link.serial.peak,
            "injected_s": link.injected, "raw_sha256": sha256(raw).hexdigest(),
            "storage_io": stats["storage_io"], "durable_ack_timeline": timeline}


def main():
    fresh = Path(sys.argv[1])
    usb = Path(sys.argv[2])
    old_receipt = Path(sys.argv[3])
    valid_capture = Path(sys.argv[4])
    fresh.mkdir()
    device = tag_spool_identity(usb, fresh)
    receipt = json.loads(old_receipt.read_bytes())
    if receipt["requested_session"] != 2449506072:
        raise RuntimeError("Wrong STOP05 regression input")
    original = receipt["tag_capture_diagnostics"]["durable_ack_timeline"]
    delays = {}
    for row in original:
        span = (row["fsync_end_ns"] - row["fsync_start_ns"]) / 1e9
        if span > .4 and row["fsync_start_ns"] not in {value[0] for value in delays.values()}:
            delays[row["txn"]] = (row["fsync_start_ns"], span)
    if list(delays) != [12, 14, 19] or not 3.542 <= delays[12][1] <= 3.544:
        raise RuntimeError("STOP05 stalled commit groups differ")
    replay_delay = {txn: item[1] for txn, item in delays.items()}
    raw_fixture = valid_capture.read_bytes()
    packets = [packet for packet in Decoder().feed(raw_fixture) if packet.kind == 2]
    if [p.meta["txn"] for p in packets] != list(range(32)):
        raise RuntimeError("Need 32 complete recorded RFB8 transactions")
    ident = (packets[0].meta["boot"], packets[0].meta["session"])
    frames = [encode(p.meta, p.raw, sequence=i) for i, p in enumerate(packets)]
    baseline = exercise(fresh / "baseline_ext4", frames, ident, replay_delay)
    if not baseline["poll_drops"] or 12 not in baseline["injected_s"]:
        raise RuntimeError("Single-device baseline did not reproduce the failure")

    concurrent_delay = {}

    def stall_ext4():
        try:
            with (fresh / "ext4_delay_probe").open("xb") as stream:
                for txn, delay in replay_delay.items():
                    stream.write(bytes(65536))
                    stream.flush()
                    start = time.monotonic()
                    time.sleep(delay)
                    os.fsync(stream.fileno())
                    concurrent_delay[txn] = time.monotonic() - start
        except OSError as error:
            concurrent_delay["error"] = str(error)

    external = usb / fresh.name
    fixed = exercise(external, frames, ident, {}, threading.Thread(target=stall_ext4))
    if fixed["records"] != 32 or fixed["poll_drops"] or concurrent_delay.keys() != replay_delay.keys():
        raise RuntimeError("USB durability path failed under concurrent ext4 delay")
    mirrored = fresh / "verified_ext4"
    mirrored.mkdir()
    hashes = publish_tag_spool(external, mirrored)
    if fixed["raw_sha256"] != hashes["tag.rfb8"]:
        raise RuntimeError("Internal ext4 mirror changed the capture")
    result = {"pass": True, "session": 2449506072, "period_us": 200000, "capacity": 9,
              "historical_delay_s": replay_delay, "concurrent_ext4_delay_s": concurrent_delay,
              "historical_receipt_sha256": sha256(old_receipt.read_bytes()).hexdigest(),
              "reread_fixture_sha256": sha256(raw_fixture).hexdigest(), "spool": device,
              "baseline": baseline, "fixed": fixed, "mirrored_sha256": hashes}
    report = fresh / "receipt.json"
    with report.open("x", encoding="utf-8") as stream:
        json.dump(result, stream, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    sync_directory(fresh)
    print(json.dumps({"pass": True, "baseline": baseline["records"], "fixed": fixed["records"],
                      "baseline_drops": baseline["poll_drops"], "fixed_drops": fixed["poll_drops"],
                      "fixed_peak_slots": fixed["peak_slots"], "historical_delay_s": replay_delay}))


if __name__ == "__main__":
    main()
