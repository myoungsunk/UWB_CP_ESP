from pathlib import Path
from queue import Empty, Queue
import json
import os
import re
import select
import time
import sys
from threading import Event, Thread

import serial

PI_BOOT_ID = Path("/proc/sys/kernel/random/boot_id").read_text().strip()

# Use the pinned tools in a source checkout or stage those same files beside the bridge.
tools = Path(__file__).resolve().parents[2] / "firmware" / "tag_p2_repeat" / "tools"
if tools.is_dir():
    sys.path.insert(0, str(tools))
from run_pair_sync import Link
from pi_sync import MarkerWireTap, SyncLinkMixin, SyncSampler


class TimedLink(SyncLinkMixin, Link):
    max_persist_ns = 0

    def _persist_batch(self, *batch):
        started = time.monotonic_ns()
        wall = time.time_ns()
        for packet in batch[2]:
            if batch[4] and packet.kind == 2:
                row = packet.meta
                arrivals.write(json.dumps({"session": row["session"], "boot": row["boot"],
                    "txn": row["txn"], "sequence": packet.sequence,
                    "pi_boot_id": PI_BOOT_ID, "pi_realtime_ns": wall,
                    "pi_mono_ns": started}) + "\n")
        try:
            return super()._persist_batch(*batch)
        finally:
            self.max_persist_ns = max(self.max_persist_ns, time.monotonic_ns() - started)


class MirroredSerial(serial.Serial):
    def open(self):
        super().open()
        self.chunks = Queue(maxsize=2048)
        self.rx_closing = Event()
        self.rx_error = None
        self.raw_reader = Thread(target=self.read_raw, daemon=True)
        self.raw_offset = 0
        self.raw_reader.start()

    def read_raw(self):
        fd = self.fileno()
        try:
            while not self.rx_closing.is_set():
                if not select.select([fd], [], [], 0.05)[0]:
                    continue
                try:
                    ready_ns = time.monotonic_ns()
                    data = os.read(fd, 4096)
                    stamp = time.monotonic_ns()
                except BlockingIOError:
                    continue
                if not data:
                    raise OSError("Tag USB disconnected")
                tap.feed(data, self.baudrate, stamp, tokens_only=True)
                self.chunks.put_nowait((data, self.raw_offset, ready_ns, stamp))
                self.raw_offset += len(data)
        except Exception as exc:
            self.rx_error = exc

    def read(self, size=1):
        if self.rx_error:
            raise self.rx_error
        try:
            first = self.chunks.get(timeout=0.05)
        except Empty:
            return b""
        # Group disk and decoder work after the raw reader has timestamped it.
        if self.baudrate == 2000000:
            time.sleep(0.008)
        data = bytearray()
        append_read(first, data)
        while len(data) < 61_440:
            try:
                append_read(self.chunks.get_nowait(), data)
            except Empty:
                break
        wire = bytes(data)
        mirror.put_nowait(wire)
        return wire

    def close(self):
        if hasattr(self, "raw_reader"):
            self.rx_closing.set()
            self.raw_reader.join(timeout=0.2)
        super().close()


def append_read(chunk, output):
    data, offset, ready_ns, read_ns = chunk
    usb_reads.write(f"{offset},{len(data)},{ready_ns},{read_ns}\n")
    output.extend(data)


def transmit():
    while (data := mirror.get()) is not None:
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()


port, capture = sys.argv[1:]
if not port.startswith("/dev/serial/by-id/") or not Path(port).is_symlink():
    raise SystemExit("Provide the Pi tag's persistent USB serial path")
if not re.fullmatch(r"(?:idle|rf)_[a-zA-Z0-9_-]{1,72}", capture):
    raise SystemExit("Use a fresh idle_ or rf_ capture directory")
root = Path(__file__).resolve().parent / capture
root.mkdir()
sampler = SyncSampler(root)
tap = MarkerWireTap(sampler)
# Bound scheduling interference from the pure-Python FEC decoder.
sys.setswitchinterval(0.0005)
TimedLink.sync_sampler = sampler
arrivals = (root/"tag_record_host_observation.jsonl").open("x", encoding="utf-8", buffering=1)
usb_reads = (root/"usb_reads.csv").open("x", encoding="ascii", buffering=65536)
usb_reads.write("offset,length,ready_mono_ns,read_mono_ns\n")
mirror = Queue(maxsize=2048)
native = serial.Serial
serial.Serial = MirroredSerial
try:
    link = TimedLink("tag", port, root, 921600)
finally:
    serial.Serial = native
mirror_sender = Thread(target=transmit, daemon=True)
sys.stdout.buffer.write(b"PI_SERIAL_READY\n")
sys.stdout.buffer.flush()
mirror_sender.start()
final_transport = None
try:
    # Poll the underlying unbuffered pipe so capture faults surface even when
    # the controller has no commands to send.
    pending = b""
    while True:
        sampler.pump(link)
        if link.exception:
            raise RuntimeError(link.exception)
        if b"\n" not in pending:
            readable, _, _ = select.select([sys.stdin.fileno()], [], [], 0.02)
            if not readable:
                continue
            incoming = os.read(sys.stdin.fileno(), 4096)
            if not incoming:
                break
            pending += incoming
            if len(pending) > 8192:
                raise ValueError("Bridge command exceeded its input limit")
            continue
        incoming, pending = pending.split(b"\n", 1)
        line = incoming.decode("ascii")
        if line.startswith("\0BEGIN "):
            _, boot, session = line.split()
            link.begin_capture(int(boot), int(session))
        elif line == "\0SEAL":
            final_transport = link.seal_capture()["transport"]
        elif line in ("\0BAUD 921600","\0BAUD 2000000"):
            baud = int(line.split()[1])
            if baud == 2000000:
                link.enable_replay()
            elif link.replay is not None:
                link.disable_replay()
            with link.write_lock:
                link.serial.baudrate = baud
        elif line.startswith("\0SYNC "):
            sampler.control(line)
        elif line.startswith("\0"):
            raise RuntimeError("Unknown bridge control")
        else:
            link.send(line)
finally:
    try:
        try:
            link.close()
        finally:
            stats = link.stats()
            stats["pi_peak_handoff_batches"] = link.handoff_peak
            stats["pi_max_persist_batch_us"] = link.max_persist_ns // 1000
            if final_transport is not None:
                stats["transport"] = final_transport
            (root/"pi_durable_capture.json").write_text(json.dumps(stats,indent=2)+"\n",encoding="utf-8")
    finally:
        sampler.close()
        arrivals.close()
        usb_reads.close()
        mirror.put(None,timeout=2)
        mirror_sender.join(timeout=5)
