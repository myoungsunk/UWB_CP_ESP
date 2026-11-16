"""Bounded Pi-side USB clock samples for Mode 8, using existing serial capture."""
from collections import Counter
import json
import os
from pathlib import Path
import secrets
from threading import Lock
import time
import struct
import zlib

from rfb8 import HEADER as RFB_HEADER, MAGIC as RFB_MAGIC
from uart_fragments import CHUNK, HEADER as FRAG_HEADER, MAGIC as FRAG_MAGIC, valid_record


SAMPLES_PER_RADIO = 6
MAX_DURING_MARKERS = 34
TIMEOUT_NS = 500_000_000
MARK_FIELDS = dict(m="marker", r="radio", b="boot", s="session", d="sys_time",
                   p="esp_before_us", q="esp_after_us", i="esp_rx_us", o="esp_tx_us",
                   n="txn", a="active")
SYNC_TOKEN = struct.Struct("<4sIIQ8xI")
SYNC_MAGIC = b"S8T1"
SYNC_TIMED_COMMAND = "SYNC_MARK2"
SYNC_TIMED_CAPABILITY = 2


def normalize_marker(event):
    if event.get("event") != "SYNC_MARK" or set(event) != {"event", "role", *MARK_FIELDS}:
        return event
    return {"event": event["event"], "role": event["role"],
            **{name: event[key] for key, name in MARK_FIELDS.items()}}


class MarkerWireTap:
    """Timestamp a CRC-valid whole marker at the read containing its last byte."""
    def __init__(self, sampler):
        self.sampler = sampler
        self.buffer = bytearray()
        self.tokens = bytearray()
        self.baud = None

    def feed_tokens(self, wire, read_ns):
        self.tokens.extend(wire)
        while self.tokens:
            start = self.tokens.find(SYNC_MAGIC)
            if start < 0:
                del self.tokens[:max(0, len(self.tokens) - 3)]
                return
            if start:
                del self.tokens[:start]
            if len(self.tokens) < SYNC_TOKEN.size:
                return
            _, sequence, marker, dispatch_us, crc = SYNC_TOKEN.unpack_from(self.tokens)
            if zlib.crc32(self.tokens[:SYNC_TOKEN.size - 4]) == crc:
                self.sampler.observe_token(sequence, marker, dispatch_us, read_ns)
                del self.tokens[:SYNC_TOKEN.size]
            else:
                del self.tokens[:1]

    def feed(self, wire, baud, read_ns, *, tokens_only=False):
        if baud != self.baud:
            self.buffer.clear()
            self.tokens.clear()
            self.baud = baud
        fragment = baud == 2000000
        if fragment:
            self.feed_tokens(wire, read_ns)
            if tokens_only:
                return
        self.buffer.extend(wire)
        magic = FRAG_MAGIC if fragment else RFB_MAGIC
        while self.buffer:
            start = self.buffer.find(magic)
            if start < 0:
                del self.buffer[:max(0, len(self.buffer) - 3)]
                break
            if start:
                del self.buffer[:start]
            header = FRAG_HEADER if fragment else RFB_HEADER
            if len(self.buffer) < header.size:
                break
            if fragment:
                _, seq, index, count, size, crc = header.unpack_from(self.buffer)
                if index != 0 or count != 1 or not RFB_HEADER.size < size <= CHUNK:
                    del self.buffer[:1]
                    continue
                end = header.size + CHUNK
                if len(self.buffer) < end:
                    break
                if zlib.crc32(self.buffer[header.size:end], zlib.crc32(self.buffer[:12])) != crc:
                    del self.buffer[:1]
                    continue
                record = bytes(self.buffer[header.size:header.size + size])
            else:
                _, version, kind, size, seq, meta, raw, _ = header.unpack_from(self.buffer)
                if version != 1 or kind != 1 or size != header.size or raw or not 0 < meta <= 768:
                    del self.buffer[:1]
                    continue
                end = header.size + meta
                if len(self.buffer) < end:
                    break
                record = bytes(self.buffer[:end])
            if valid_record(record, seq):
                _, _, kind, size, _, meta, raw, _ = RFB_HEADER.unpack_from(record)
                if kind == 1 and not raw:
                    try:
                        event = json.loads(record[size:size + meta])
                    except (UnicodeError, ValueError):
                        event = None
                    if isinstance(event, dict) and event.get("event") == "SYNC_MARK" and "i" in event:
                        self.sampler.observe_wire(seq, event, read_ns)
                del self.buffer[:end]
            else:
                del self.buffer[:1]


def cross_stamp():
    """Bracket CLOCK_REALTIME with CLOCK_MONOTONIC on the same Pi."""
    before = time.monotonic_ns()
    realtime = time.time_ns()
    after = time.monotonic_ns()
    return {"mono_before_ns": before, "realtime_ns": realtime, "mono_after_ns": after}


def uint(value, bits):
    return type(value) is int and 0 <= value < 1 << bits


def phase_receipt(path, row):
    tmp = path.with_suffix(".tmp")
    with tmp.open("x", encoding="utf-8") as out:
        json.dump(row, out, indent=2)
        out.write("\n")
    os.replace(tmp, path)


class SyncSampler:
    """One outstanding marker, with validated responses timestamped by the reader.

    pump() and control() run on the Pi bridge's control thread. observe() runs
    immediately after RFB8 decoding. tag_persisted() runs on the durable writer.
    Marker logging must stay out of both the incoming-data and ACK write paths.
    """
    def __init__(self, directory):
        self.directory = Path(directory)
        self.out = (self.directory / "sync_markers.jsonl").open("x", encoding="utf-8")
        self.lock = Lock()
        self.markers = set()
        self.pending = None
        self.completed = []
        self.jobs = {}
        self.job = None
        self.last_persisted = None
        self.pi_boot_id = Path("/proc/sys/kernel/random/boot_id").read_text().strip()

    def control(self, command):
        parts = command.split()
        if len(parts) < 2 or parts[0] != "\0SYNC":
            raise ValueError("Invalid Pi clock sync control")
        phase = parts[1].lower()
        if phase not in {"idle", "before", "during", "after"}:
            raise ValueError(f"Unknown marker phase {phase}")
        if len(parts) != {"idle": 4, "during": 6}.get(phase, 5):
            raise ValueError(f"Incorrect identity for marker phase {phase}")
        boot, session = map(int, parts[2:4])
        rf_session = int(parts[4]) if len(parts) >= 5 else None
        count = int(parts[5]) if phase == "during" else None
        if count is not None and not 64 <= count <= 1000:
            raise ValueError("Invalid active transaction count for marker schedule")
        if not uint(boot, 32) or not boot or not uint(session, 32):
            raise ValueError("Invalid board identity for marker request")
        if rf_session is not None and (not uint(rf_session, 32) or not rf_session):
            raise ValueError("Invalid paired RF session for marker request")
        if phase in {"during", "after"} and rf_session != session:
            raise ValueError("Invalid during/after marker session")
        with self.lock:
            if phase in self.jobs:
                raise ValueError(f"Marker phase {phase} was already requested")
            if self.job and self.job["phase"] != "during":
                raise ValueError("Current marker phase must finish before changing phases")
            if self.job and phase != "after":
                raise ValueError("Only after-markers may follow active markers")
            if self.job:
                self._finish_pending_locked("cancelled")
                self._finish_job_locked()
            self.job = {
                "phase": phase, "boot": boot, "session": session, "rf_session": rf_session,
                "requested_mono_ns": time.monotonic_ns(), "starts": 0, "outcomes": [],
                "last_trigger_txn": -1, "count": count,
            }
            self.jobs[phase] = self.job

    def should_coalesce(self):
        with self.lock:
            return self.pending is None

    def observe_wire(self, sequence, event, read_ns):
        with self.lock:
            if (self.pending and event.get("m") == self.pending["marker"]
                    and self.pending["send_mono_ns"] < read_ns
                    and "first_wire" not in self.pending):
                self.pending["first_wire"] = (sequence, event, read_ns)

    def observe_token(self, sequence, marker, dispatch_us, read_ns):
        with self.lock:
            if (self.pending and marker == self.pending["marker"]
                    and self.pending["send_mono_ns"] < read_ns
                    and "first_token" not in self.pending):
                self.pending["first_token"] = (sequence, dispatch_us, read_ns)

    def tag_persisted(self, packet):
        if packet.kind == 2:
            meta = packet.meta
            with self.lock:
                self.last_persisted = (meta.get("boot"), meta.get("session"), meta.get("txn"))

    def _finish_pending_locked(self, status, event=None, sequence=None, receive_ns=None):
        if self.pending is None:
            return
        row = self.pending
        self.pending = None
        row.pop("first_wire", None)
        row.pop("first_token", None)
        if event is not None:
            row["event"] = event
            row["sequence"] = sequence
            row["validated_mono_ns"] = time.monotonic_ns()
            row["recv_mono_ns"] = receive_ns if receive_ns is not None else row["validated_mono_ns"]
            row["recv_clock"] = cross_stamp()
            if status == "ok" and row["recv_mono_ns"] - row["send_mono_ns"] >= TIMEOUT_NS:
                status = "late"
            for key in ("sys_time", "esp_before_us", "esp_after_us", "esp_rx_us", "esp_tx_us", "txn", "active"):
                if key in event:
                    row[key] = event[key]
        row["status"] = status
        self.job["outcomes"].append((row["radio"], status))
        self.completed.append(row)

    def observe(self, packet):
        if packet.kind != 1:
            return
        original = packet.meta
        event = normalize_marker(original)
        if event.get("event") not in {"SYNC_MARK", "SYNC_MARK_REJECT"}:
            return
        with self.lock:
            if self.pending is None or event.get("marker") != self.pending["marker"]:
                self.completed.append({
                    "status": "unmatched", "event": event, "sequence": packet.sequence,
                    "recv_mono_ns": time.monotonic_ns(), "recv_clock": cross_stamp(),
                })
                return
            row = self.pending
            identity = all(
                type(event.get(key)) is int and event[key] == row[key]
                for key in ("marker", "radio", "boot", "session")
            ) and event.get("role") == "tag"
            if not identity:
                self._finish_pending_locked("invalid", event, packet.sequence)
                return
            if event["event"] == "SYNC_MARK_REJECT":
                self._finish_pending_locked("rejected", event, packet.sequence)
                return
            good_clock = (
                uint(event.get("sys_time"), 40)
                and uint(event.get("esp_before_us"), 64)
                and uint(event.get("esp_after_us"), 64)
                and event["esp_before_us"] <= event["esp_after_us"]
            )
            proper_gap = uint(event.get("txn"), 32) and event.get("active") is (row["phase"] == "during")
            if proper_gap and row["trigger_txn"] is not None:
                # The last durable record is a lower bound. UART and fsync may
                # delay a command into a later gap. The board reports that gap.
                proper_gap = event["txn"] > row["trigger_txn"]
            receive_ns = None
            if event is not original:
                receive = row.get("first_wire")
                token = row.get("first_token")
                if receive and receive[:2] == (packet.sequence, original):
                    receive_ns = receive[2]
                row["first_wire_validated"] = receive_ns is not None
                if token and token[:2] == (packet.sequence, event.get("esp_tx_us")):
                    receive_ns = min(token[2], receive_ns) if receive_ns is not None else token[2]
                    row["timing_token_validated"] = True
                else:
                    row["timing_token_validated"] = False
                good_clock &= (uint(event.get("esp_rx_us"), 64)
                    and uint(event.get("esp_tx_us"), 64)
                    and event["esp_rx_us"] <= event["esp_before_us"] <= event["esp_after_us"] <= event["esp_tx_us"])
                row["timing_protocol"] = "usb_residence_v1"
            self._finish_pending_locked(
                "ok" if good_clock and proper_gap else "invalid",
                event,
                packet.sequence,
                receive_ns,
            )

    def _finish_job_locked(self):
        job = self.job
        if job is None:
            return
        if "ended_mono_ns" not in job:
            job["ended_mono_ns"] = time.monotonic_ns()
        self.job = None

    def _eligible_locked(self):
        job = self.job
        if not job or self.pending:
            return False
        phase = job["phase"]
        if phase != "during":
            return job["starts"] < 2*SAMPLES_PER_RADIO
        if job["starts"] >= MAX_DURING_MARKERS or self.last_persisted is None:
            return False
        boot, session, txn = self.last_persisted
        return (
            (boot, session) == (job["boot"], job["session"])
            and uint(txn, 32) and txn <= job["count"] - 5
            and txn >= job["last_trigger_txn"] + (
                1 if not job["starts"] else max(1, (job["count"] - 5) // (MAX_DURING_MARKERS - 1)))
        )

    def _send(self, link):
        with link.write_lock:
            with self.lock:
                if not self._eligible_locked():
                    return
                job = self.job
                marker = secrets.randbelow(0xffffffff)+1
                while marker in self.markers:
                    marker = secrets.randbelow(0xffffffff)+1
                self.markers.add(marker)
                radio = job["starts"] % 2
                job["starts"] += 1
                trigger = None
                if job["phase"] == "during":
                    trigger = self.last_persisted[2]
                    job["last_trigger_txn"] = trigger
                wire = f"{SYNC_TIMED_COMMAND} {marker} {'AB'[radio]}\n".encode("ascii")
                stamp = cross_stamp()
                self.pending = {
                    "phase": job["phase"], "marker": marker, "radio": radio,
                    "boot": job["boot"], "session": job["session"],
                    "rf_session": job["rf_session"], "trigger_txn": trigger,
                    "pi_boot_id": self.pi_boot_id,
                    "request_ascii": wire.decode("ascii").rstrip("\n"),
                    "send_clock": stamp, "send_mono_ns": time.monotonic_ns(),
                }
            try:
                if link.serial.write(wire) != len(wire):
                    raise OSError("Incomplete marker command write")
            except (OSError, ValueError) as error:
                with self.lock:
                    if self.pending and self.pending["marker"] == marker:
                        self.pending["send_error"] = str(error)
                        self._finish_pending_locked("send_error")

    def _flush(self):
        with self.lock:
            rows, self.completed = self.completed, []
            jobs = [job for job in self.jobs.values() if "ended_mono_ns" in job and not job.get("published")]
            for job in jobs:
                job["published"] = True
        for row in rows:
            self.out.write(json.dumps(row) + "\n")
        if rows:
            self.out.flush()
        for job in jobs:
            results = Counter(status for _, status in job["outcomes"])
            accepted = Counter(radio for radio, status in job["outcomes"] if status == "ok")
            detail = {k: v for k, v in job.items() if k not in {"outcomes", "published"}}
            detail["outcomes"] = dict(results)
            detail["ok_by_radio"] = {str(r): accepted[r] for r in range(2)}
            phase_receipt(self.directory / f"sync_{job['phase']}.json", detail)

    def pump(self, link):
        with self.lock:
            if self.pending and time.monotonic_ns() >= self.pending["send_mono_ns"] + TIMEOUT_NS:
                self._finish_pending_locked("timeout")
            if self.job and not self.pending:
                limit = MAX_DURING_MARKERS if self.job["phase"] == "during" else 2*SAMPLES_PER_RADIO
                if self.job["starts"] >= limit:
                    self._finish_job_locked()
        self._flush()
        self._send(link)

    def close(self):
        with self.lock:
            self._finish_pending_locked("cancelled")
            self._finish_job_locked()
        self._flush()
        os.fsync(self.out.fileno())
        self.out.close()


class _ObservedDecoder:
    def __init__(self, original, sampler):
        self.original = original
        self.sampler = sampler

    def __getattr__(self, key):
        return getattr(self.original, key)

    def feed(self, wire):
        packets = self.original.feed(wire)
        for packet in packets:
            self.sampler.observe(packet)
        return packets


class SyncLinkMixin:
    """Declare sync_sampler before Link starts its reader or writer threads."""
    def _read(self):
        self.decoder = _ObservedDecoder(self.decoder, self.sync_sampler)
        return super()._read()

    def _persist_batch(self, *batch):
        result = super()._persist_batch(*batch)
        if batch[4]:
            for packet in batch[2]:
                self.sync_sampler.tag_persisted(packet)
        return result


def ros_clock_check(path):
    """Record actual odom/IMU headers and cross-stamps for their Pi system clock."""
    import subprocess
    import rclpy
    from rclpy.node import Node
    from rclpy.qos import qos_profile_sensor_data
    from nav_msgs.msg import Odometry
    from sensor_msgs.msg import Imu

    publishers = {"/odom": "/diff_drive_controller", "/imu": "/turtlebot3_node"}
    param_output = {}
    for driver in sorted(set(publishers.values())):
        result = subprocess.run(["ros2", "param", "get", driver, "use_sim_time"],
                                capture_output=True, text=True, timeout=8, check=True)
        param_output[driver] = result.stdout.strip()
        if param_output[driver] != "Boolean value is: False":
            raise RuntimeError(f"{driver} use_sim_time is not confirmed false: {result.stdout!r}")
    rclpy.init()
    node = Node("mode8_g12_usb_clock_check")
    rows = {"/odom": [], "/imu": []}
    count = 5
    try:
        if node.get_parameter("use_sim_time").value is not False:
            raise RuntimeError("Recorder ROS clock uses simulated time")
        def consume(topic, msg):
            if len(rows[topic]) >= count:
                return
            before = cross_stamp()
            ros_ns = node.get_clock().now().nanoseconds
            after = cross_stamp()
            if not 0 <= msg.header.stamp.nanosec < 1_000_000_000 or msg.header.stamp.sec < 0:
                raise ValueError(f"{topic} has an invalid ROS header")
            stamp = msg.header.stamp.sec*1_000_000_000 + msg.header.stamp.nanosec
            rows[topic].append({
                "stamp_ns": stamp, "frame_id": msg.header.frame_id,
                "ros_clock_ns": ros_ns, "before": before, "after": after,
            })
        odom = node.create_subscription(Odometry, "/odom", lambda msg: consume("/odom", msg), qos_profile_sensor_data)
        imu = node.create_subscription(Imu, "/imu", lambda msg: consume("/imu", msg), qos_profile_sensor_data)
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline and any(len(values) < count for values in rows.values()):
            rclpy.spin_once(node, timeout_sec=0.1)
        publisher_nodes = {}
        for topic, samples in rows.items():
            publisher_nodes[topic] = sorted(
                info.node_namespace.rstrip("/") + "/" + info.node_name
                for info in node.get_publishers_info_by_topic(topic)
            )
            if publisher_nodes[topic] != [publishers[topic]] or len(samples) != count:
                raise RuntimeError(f"Invalid driver provenance or sample count for {topic}")
            stamps = [s["stamp_ns"] for s in samples]
            if not stamps[0] > 0 or any(b <= a for a, b in zip(stamps, stamps[1:])):
                raise RuntimeError(f"Invalid header sequence for {topic}")
            for s in samples:
                if not s["before"]["realtime_ns"] <= s["ros_clock_ns"] <= s["after"]["realtime_ns"]:
                    raise RuntimeError("ROS system clock did not land in the Pi realtime bracket")
                if s["stamp_ns"] > s["after"]["realtime_ns"]:
                    raise RuntimeError(f"{topic} header lies after its Pi callback")
        report = {
            "clock_domain": "ROS_TIME_SYSTEM_WALL",
            "driver_use_sim_time": False, "recorder_use_sim_time": False,
            "driver_parameter_output": param_output,
            "publisher_nodes": publisher_nodes,
            "pi_boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
            "topic_header_clock_checks": rows,
            "max_clock_read_bracket_ns": max(
                s["after"]["realtime_ns"]-s["before"]["realtime_ns"] for v in rows.values() for s in v
            ),
            "header_to_ros_callback_lag_ns": {
                topic: {
                    "min": min(s["ros_clock_ns"]-s["stamp_ns"] for s in samples),
                    "max": max(s["ros_clock_ns"]-s["stamp_ns"] for s in samples),
                }
                for topic, samples in rows.items()
            },
        }
        with Path(path).open("x", encoding="utf-8") as file:
            json.dump(report, file, indent=2)
            file.write("\n")
    finally:
        node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ros-check", type=Path, required=True)
    ros_clock_check(parser.parse_args().ros_check)
