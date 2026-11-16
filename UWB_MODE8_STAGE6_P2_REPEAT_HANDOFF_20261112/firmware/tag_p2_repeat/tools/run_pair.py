#!/usr/bin/env python3
"""USB serial bring-up/capture for two Mode-8 boards. Does NOT flash firmware."""
from __future__ import annotations
import argparse
from collections import deque
from dataclasses import dataclass
import hashlib
import json
import os
from copy import copy
import zlib
from pathlib import Path
from queue import Full
import secrets
import threading
import time
import sys
from rfb8 import Decoder, CIR_BYTES, RAW_BYTES, read_file
from capture_audit import diagnostic_period_us, verify_capture, stage6_accounting, strict_shutdown_ok
from uart_fragments import ReplayReceiver
from calibration_profile import load_profile, check_record_calibration

STOP_ACK_TIMEOUT_S = 5
FINAL_UART_QUIET_S = 0.04
FINAL_STORAGE_TIMEOUT_S = 5
# Bound the storage handoff, including copies of UART, restored RFB8 and
# decoded payloads, while the tag waits for durable ACKs.
HANDOFF_MAX_BYTES = 1024 * 1024
HANDOFF_COALESCE_BYTES = 32 * 1024
DURABLE_GROUP_NORMAL_RECORDS = 3
DURABLE_GROUP_MAX_RECORDS = 5
DURABLE_GROUP_WAIT_NS = 220_000_000
BOOT_PREAMBLE_MAX_BYTES = 4096
CLKPLL_LL = 1 << 25
RFPLL_LL = 1 << 24


@dataclass
class CaptureBatch:
    wire: bytearray
    restored: bytearray
    packets: list
    duplicates: list
    context: tuple
    charge: int
    received_ns: int


class CaptureHandoff:
    """Byte budget for queued and in-flight storage, guarded by Link.condition."""

    def __init__(self, condition, limit=HANDOFF_MAX_BYTES):
        self.condition = condition
        self.limit = limit
        self.batches = deque()
        self.unfinished_tasks = self.peak_batches = 0
        self.pending_bytes = self.peak_bytes = 0
        self.rejected_bytes = 0

    def put(self, wire, restored, packets, duplicates, context):
        # Charge both streams, decoded raw payloads and an allowance for batch
        # and event bookkeeping. A coalesced batch pays the allowance once.
        payload_charge = (len(wire) + len(restored)
                          + sum(len(p.raw) + 256 for p in packets)
                          + 16 * len(duplicates))
        with self.condition:
            tail = self.batches[-1] if self.batches else None
            merge = (tail is not None and tail.context == context
                     and not tail.packets and not tail.duplicates
                     and tail.charge + payload_charge <= HANDOFF_COALESCE_BYTES)
            charge = payload_charge if merge else payload_charge + 256
            if self.pending_bytes + charge > self.limit:
                self.rejected_bytes = charge
                raise Full
            received_ns = time.perf_counter_ns()
            if merge:
                tail.wire.extend(wire)
                tail.restored.extend(restored)
                tail.packets, tail.duplicates = packets, duplicates
                tail.charge += charge
                tail.received_ns = received_ns
            else:
                self._append(CaptureBatch(bytearray(wire), bytearray(restored),
                                          packets, duplicates, context, charge, received_ns))
            self.pending_bytes += charge
            self.peak_bytes = max(self.peak_bytes, self.pending_bytes)
            self.condition.notify_all()

    def _append(self, batch):
        self.batches.append(batch)
        self.unfinished_tasks += 1
        self.peak_batches = max(self.peak_batches, self.unfinished_tasks)

    def forward(self, batch):
        # The batch has already left the coalescing queue and is read-only.
        # Charge the shared reference until this consumer has finished with it.
        with self.condition:
            if self.pending_bytes + batch.charge > self.limit:
                self.rejected_bytes = batch.charge
                raise Full
            self._append(batch)
            self.pending_bytes += batch.charge
            self.peak_bytes = max(self.peak_bytes, self.pending_bytes)
            self.condition.notify_all()

    def take(self, timeout=0):
        with self.condition:
            if self.condition.wait_for(lambda: bool(self.batches), timeout):
                return self.batches.popleft()
            return None

    def done(self, batch):
        with self.condition:
            self.pending_bytes -= batch.charge
            self.unfinished_tasks -= 1
            self.condition.notify_all()


class TagBootPreamble:
    """Keep the USB boot prefix out of RFB8 only at a validated boot HELLO."""

    def __init__(self):
        self.pending = bytearray()
        self.frame_offset = None

    def framed_bytes(self, restored, packets, decoder):
        self.pending.extend(restored)
        if not packets and len(self.pending) <= BOOT_PREAMBLE_MAX_BYTES:
            return b""
        first = packets[0] if packets else None
        offset = decoder.first_packet_offset
        if (first and first.kind == 1 and first.sequence == 0
                and first.meta.get("event") == "HELLO"
                and first.meta.get("hello_request") == 0
                and first.meta.get("role") == "tag" and first.meta.get("mode") == 8
                and first.meta.get("wire") == "RFB8" and first.meta.get("active") is False
                and first.meta.get("baud") == 921600
                and offset is not None and 0 < offset <= BOOT_PREAMBLE_MAX_BYTES
                and not decoder.crc_errors and not decoder.schema_errors):
            self.frame_offset = offset
        else:
            self.frame_offset = 0
        data = bytes(self.pending[self.frame_offset:])
        self.pending.clear()
        return data


def send_while_drained(link, command, accept=None):
    """Retry only the firmware's explicit pre-execution transport rejection."""
    def rejected(row):
        return row.get("event") == "ERROR" and row.get("reason") == "RECORD_DRAIN_PENDING"

    with link.condition:
        for row in list(link.events):
            if rejected(row):
                link.events.remove(row)
    for _ in range(4):
        link.send(command)
        try:
            response = link.wait(lambda m: m.get("event") in ("ERROR", "HARDWARE_FAULT_LATCHED")
                                 or accept is not None and accept(m),
                0.12 if accept is None else STOP_ACK_TIMEOUT_S, check_faults=False)
        except TimeoutError:
            if accept is None:  # BAUD success changes the wire before its HELLO.
                return None
            raise
        if response.get("event") not in ("ERROR", "HARDWARE_FAULT_LATCHED"):
            return response
        if not rejected(response):
            raise RuntimeError(f"{link.name}: {response}")
        time.sleep(FINAL_UART_QUIET_S)
    raise RuntimeError(f"{link.name}: transport still busy for {command.partition(' ')[0]}")

def fresh_hello(link, identity, session, *, baud, period_us=None):
    request = secrets.randbits(32) or 1
    link.send(f"HELLO {request}")
    proof = link.wait(lambda m: (
        m.get("event") == "HELLO" and m.get("hello_request") == request
        and m.get("role") == link.name and m.get("boot") == identity["boot"]
        and m.get("firmware") == identity["firmware"] and m.get("drain_protocol") == 1
        and m.get("hw_ok") is True and m.get("fault_latched") is False
        and m.get("active") is False and m.get("session") == session
        and m.get("baud") == baud and (period_us is None or m.get("period_us") == period_us)),
        STOP_ACK_TIMEOUT_S, check_faults=False)
    return {"request": request, "hello": proof}


def recoverable_tag_clock_fault(receipt, shutdown):
    """Accept only a live tag CLKPLL_LL and paired, sealed shutdown of that session."""
    fault = receipt.get("hardware_fault", {})
    if fault.get("role") != "tag" or set(shutdown) != {"tag", "anchor"}:
        return None
    session = receipt["session"]
    for role, state in shutdown.items():
        if not state.get("host_sealed") or state.get("session") != session:
            return None
        stopped = state["stopped"]
        if role == "anchor" and any(stopped.get(key) for key in ("fault_a", "fault_b")):
            return None
    event = fault["event"]
    tag = shutdown["tag"]["stopped"]
    if (event.get("event"), event.get("session"), event.get("boot")) != (
            "HARDWARE_FAULT_LATCHED", session, tag["boot"]):
        return None
    radios = [(key, event[key]) for key in ("fault_a", "fault_b") if event.get(key) is not None]
    if len(radios) != 1 or any(event.get(key) != tag.get(key) for key in ("fault_a", "fault_b")):
        return None
    key, sample = radios[0]
    if not isinstance(sample, dict):
        return None
    txn, next_txn = sample.get("txn"), event.get("next_txn")
    if (type(txn) is not int or not -1 <= txn < receipt["requested_count"]
            or type(next_txn) is not int or not 0 <= next_txn <= receipt["requested_count"]
            or txn >= 0 and next_txn != txn + 1
            or (sample.get("reg"), sample.get("offset"), sample.get("bytes")) != (0x0F, -1, 5)):
        return None
    readings = (sample.get(key) for key in ("first", "reread", "reread_2mhz"))
    if any(type(value) is not int or not 0 <= value < (1 << 40) - 1
           or value & (CLKPLL_LL | RFPLL_LL) != CLKPLL_LL for value in readings):
        return None
    return {"radio": "A" if key == "fault_a" else "B", "txn": txn,
            "next_txn": next_txn, "register": sample}


def reset_drained_tag(link, identity, session, event):
    """Reset once on the existing serial connection and requalify both radios."""
    with link.condition:
        for row in list(link.events):
            if row == event or row.get("event") == "HELLO":
                link.events.remove(row)
    baud = link.serial.baudrate
    reset_hello = send_while_drained(link, "RESET", lambda m: (
        m.get("event") == "HELLO" and m.get("hello_request") == 0
        and (m.get("role"), m.get("firmware"), m.get("boot"), m.get("session"), m.get("baud"))
        == ("tag", identity["firmware"], identity["boot"], session, baud)))
    if (reset_hello.get("hw_ok"), reset_hello.get("fault_latched"), reset_hello.get("active")) != (
            True, False, False):
        raise RuntimeError("Tag PLL recovery RESET did not restore hardware readiness")
    hello = fresh_hello(link, identity, session, baud=baud)
    link.send("SELFTEST")
    test = link.wait(lambda m: m.get("event") == "SELFTEST" and m.get("role") == "tag")
    if test.get("pass") is not True or (test.get("dev_a"), test.get("dev_b")) != (0xDECA0130, 0xDECA0130):
        raise RuntimeError("Tag PLL recovery SELFTEST failed")
    calibration = verify_pll_calibration(link, identity["boot"])
    if any(row.get("trigger") != "reset" for row in calibration):
        raise RuntimeError("Tag PLL recovery lacks fresh calibration evidence")
    return {"reset_hello": reset_hello, "hello_proof": hello, "selftest": test,
            "pll_calibration": calibration}


def capture_with_pll_recovery(args, profile):
    """Keep every session intact and resume remaining slots after a proven recovery."""
    if (args.stage, args.baud) != (6, 2000000) or args.rf_remeasure_limit:
        raise ValueError("Tag PLL recovery requires Stage 6 at 2 Mbps with RF remeasurement disabled")
    args.out.mkdir(parents=True, exist_ok=False)
    remaining = args.count
    limit = args.tag_pll_recovery_limit
    result = {"requested_count": args.count, "recovery_limit": limit, "remaining_slots": remaining,
              "pass": False, "completed_after_recovery": False, "segments": []}
    segments = result["segments"]
    sessions = set()
    while remaining:
        session = secrets.randbelow(0xffffffff) + 1
        while session in sessions:
            session = secrets.randbelow(0xffffffff) + 1
        sessions.add(session)
        attempt = copy(args)
        attempt.out = args.out / f"segment_{len(segments) + 1:02d}"
        attempt.count = remaining
        if segments:
            attempt.tag_initial_baud = attempt.anchor_initial_baud = 921600
        captured = capture(attempt, profile, session=session, reset_on_tag_clkpll=limit > 0)
        recovery = captured.get("tag_pll_recovery")
        segment = {"session": session, "receipt": f"{attempt.out.name}/capture_receipt.json",
                   "requested_count": remaining, "pass": captured["pass"],
                   "error": captured.get("error"), "recovery": recovery,
                   "records": {role: captured.get(f"{role}_capture", {}).get("records", 0)
                               for role in ("anchor", "tag")},
                   "common_axis_and_power": captured.get("stage6", {}).get("common_axis_and_power", {})}
        segments.append(segment)
        resumed = (recovery is not None and recovery.get("pass") is True
                   and captured["shutdown"]["pass"] is True
                   and all(f"{role}.rfb8" in captured.get("file_sha256", {})
                           for role in ("tag", "anchor")))
        if captured["pass"]:
            remaining = 0
            result["pass"] = len(segments) == 1
            result["completed_after_recovery"] = len(segments) > 1
        elif resumed:
            # The cursor advances only for a tag transaction. A fault while listening for
            # the next POLL can leave an unmatched anchor record in the failed session.
            remaining -= recovery["fault"]["next_txn"]
            limit -= 1
        result["remaining_slots"] = remaining
        receipt = args.out / "pll_recovery_receipt.json"
        temporary = receipt.with_suffix(".tmp")
        with temporary.open("x", encoding="utf-8") as output:
            json.dump(result, output, indent=2)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        temporary.replace(receipt)
        if not resumed:
            break
    return result



def read_clock_history(link, stopped):
    """Read the frozen Stage 6 history after correlated STOP, including on faults."""
    boot, session = stopped["boot"], stopped["session"]
    result = {}
    for radio in range(2):
        samples = []
        expected = None
        for offset in range(0, 16, 4):
            link.send(f"CLOCKTRACE {radio} {offset}")
            row = link.wait(lambda m: (
                m.get("event") == "CLOCK_TRACE" and m.get("boot") == boot
                and m.get("session") == session and m.get("radio") == radio
                and m.get("offset") == offset), timeout=1, check_faults=False)
            count, fault, fault_radio = (row.get(k) for k in ("count", "clock_fault", "fault_radio"))
            chunk = row.get("samples")
            if (type(count) is not int or not offset <= count <= 16 or type(fault) is not bool
                    or type(fault_radio) is not int or fault_radio not in ((0, 1) if fault else (255,))
                    or (expected is not None and expected != (count, fault, fault_radio))
                    or not isinstance(chunk, list) or len(chunk) != min(4, count - offset)
                    or any(not isinstance(s, list) or len(s) != 7
                           or any(type(x) is not int for x in s) for s in chunk)):
                raise ValueError(f"Tag clock history mismatch for radio {radio} at offset {offset}")
            expected = (count, fault, fault_radio)
            samples.extend(chunk)
            if len(samples) == count:
                break
        result[str(radio)] = {"clock_fault": fault, "fault_radio": fault_radio, "samples": samples}
    if (result["0"]["clock_fault"], result["0"]["fault_radio"]) != (
            result["1"]["clock_fault"], result["1"]["fault_radio"]):
        raise ValueError("Tag radios disagree on the clock fault identity")
    fault_radio = result["0"]["fault_radio"]
    for radio in range(2):
        samples = result[str(radio)]["samples"]
        phases = [sample[0] for sample in samples]
        expected_phases = [0] * len(samples)
        if fault_radio != 255:
            if len(samples) < 2:
                raise ValueError(f"Missing clock fault pair for tag radio {radio}")
            expected_phases[-2:] = [1, 2]
            if radio == fault_radio and not samples[-2][4] & (1 << 25):
                raise ValueError("Clock fault sample is missing CLKPLL_LL")
        if phases != expected_phases or any(sample[2] > sample[3] for sample in samples):
            raise ValueError(f"Malformed clock history for tag radio {radio}")
    return {"boot": boot, "session": session, "radios": result,
            "sample_layout": ["phase", "txn", "esp_before_us", "esp_after_us",
                              "sys_status", "rf_status", "sys_time"]}


def verify_pll_calibration(link, boot):
    """Check each radio's actual boot evidence before starting RF."""
    samples = []
    for radio in range(2):
        link.send(f"PLLSTEP {radio} 12")
        row = link.wait(lambda m: (
            m.get("event") == "PLL_INIT_STEP" and m.get("boot") == boot
            and m.get("radio") == radio and m.get("index") == 12), timeout=2)
        if (row.get("step") != "pll_calibration_written" or row.get("sysstat1_command") != 0xE7950448
                or type(row.get("pmsc_ctrl0")) is not int or row["pmsc_ctrl0"] & 3 != 1
                or row.get("dev_id") != 0xDECA0130):
            raise ValueError(f"Tag radio {radio} did not report SYSSTAT-1 calibration in INIT")
        samples.append(row)
    return samples


def restore_default_baud(link, period_us, *, identity=None, session=None):
    period = max(period_us, diagnostic_period_us((identity or {}).get("firmware")))
    if period_us < period:
        send_while_drained(link, f"SET PERIOD_US {period}", lambda m: (
            m.get("event") == "HELLO" and m.get("period_us") == period))
        if identity is not None:
            fresh_hello(link, identity, session, baud=2000000, period_us=period)
    # seal_capture disables record ACKs/NACKs before this transition.
    silent = " SILENT" if identity is not None and identity.get("silent_baud") == 1 else ""
    send_while_drained(link, "BAUD 921600" + silent)
    time.sleep(0.2)
    link.disable_replay()
    with link.write_lock:
        link.serial.baudrate = 921600
    if identity is not None:
        return fresh_hello(link, identity, session, baud=921600, period_us=period)
    link.send("HELLO")
    return link.wait(lambda m: m.get("event") == "HELLO" and m.get("baud") == 921600)


def capture_file_hashes(directory):
    hashes = {}
    for role in ("anchor", "tag"):
        for suffix in ("rfb8", "uart", "jsonl"):
            path = directory / f"{role}.{suffix}"
            if path.is_file():
                digest = hashlib.sha256()
                with path.open("rb") as stream:
                    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                        digest.update(chunk)
                hashes[path.name] = digest.hexdigest()
    return hashes


def verify_shutdown_wire(directory, shutdown):
    """Require each correlated receipt event to occur once in persisted RFB8, in order."""
    for role, state in shutdown.items():
        proofs = [state["stopped"], state["drained"], state["status_proof"]["hello"]]
        restored = state["baud_restore_proof"]["hello"]
        if restored != proofs[-1]:
            proofs.append(restored)
        found = []
        for packet in read_file(directory / f"{role}.rfb8"):
            if packet.kind == 1 and packet.meta in proofs:
                found.append(packet.meta)
        if found != proofs:
            return False
    return True

def cir_payload_integrity(meta: dict, raw: bytes) -> bool:
    """RFB8 CRC authenticates only envelope integrity; verify each CIR slot too."""
    if meta.get('role') == 'anchor':
        return len(raw) == 0
    if meta.get('role') != 'tag' or len(raw) != RAW_BYTES:
        return False
    cms = meta.get('cir')
    if not isinstance(cms, list) or len(cms) != 4:
        return False
    for slot, cm in enumerate(cms):
        if (not isinstance(cm, dict) or cm.get('slot') != slot or
                cm.get('radio') != slot % 2 or cm.get('probe') != slot // 2 + 1):
            return False
        data = raw[slot*CIR_BYTES:(slot+1)*CIR_BYTES]
        if cm.get('present') is True:
            if (cm.get('bytes') != CIR_BYTES or cm.get('crc32') !=
                    zlib.crc32(data) & 0xffffffff):
                return False
            if cm.get('valid') is True and (not any(data) or all(x == 255 for x in data)):
                return False
        elif cm.get('present') is False:
            if cm.get('valid') is not False or any(data):
                return False
        else:
            return False
    return True


class Link:
    def __init__(self, name: str, device: str, directory: Path, initial_baud: int = 921600,
                 *, separate_tag_boot_preamble: bool = False,
                 handoff_limit_bytes: int = HANDOFF_MAX_BYTES,
                 durable_group_commit: bool = False, clock_sampler=None):
        import serial
        self.name, self.device = name, device
        self.serial = serial.Serial(port=None, baudrate=initial_baud, timeout=0.1, write_timeout=2)
        self.serial.dtr = False
        self.serial.rts = False
        self.serial.port = device
        self.serial.open()
        self.decoder = Decoder()
        self.boot_preamble = (TagBootPreamble()
                              if separate_tag_boot_preamble and name == "tag" and initial_baud == 921600
                              else None)
        self.replay = ReplayReceiver() if initial_baud == 2000000 else None
        self.replay_identity = None
        self.write_lock = threading.Lock()
        self.transport_base = {}
        self.condition = threading.Condition()
        self.events: deque[dict] = deque(maxlen=512)
        self.records = self.complete = 0
        self.capture_records: list[dict] = []
        self.capture_active = False
        self.capture_sealed = False
        self.capture_baseline: dict = {}
        self.fault_events = 0
        self.capture_overflow = False
        self.exception: str | None = None
        self.closing = threading.Event()
        self.uart = (directory/f"{name}.uart").open("wb")
        self.raw = (directory/f"{name}.rfb8").open("wb")
        self.meta = (directory/f"{name}.jsonl").open("w", encoding="utf-8")
        self.handoff = CaptureHandoff(self.condition, handoff_limit_bytes)
        self.log_handoff = CaptureHandoff(self.condition, handoff_limit_bytes) if durable_group_commit else None
        self.log_input_done = False
        self.log_overflow_batch = None
        self.diagnostic_error = None
        self.storage_io = {}
        self.durable_group_commit = durable_group_commit
        self.durable_commit_counts = {}
        self.clock_sampler = clock_sampler
        self.durable_ack_timeline = deque(maxlen=64)
        self.reader_done = threading.Event()
        self.writer_error = None
        self.files_finalized = False
        self.overflow_wire = b""
        self.durable_records = {}
        self.ack_schedule = {}
        self.nack_pending = None
        self.nacks_sent = 0
        self.last_wire_at = time.monotonic()
        self.acks_sent = self.ack_retries_sent = 0
        self.accept_acks = False
        self.writer = threading.Thread(target=self._persist, daemon=True)
        self.thread = threading.Thread(target=self._read, daemon=True)
        self.log_writer = None
        if self.log_handoff is not None:
            self.log_writer = threading.Thread(target=self._persist_logs, daemon=True)
            self.log_writer.start()
        self.writer.start()
        self.thread.start()

    def _fail(self, exc, *, writer=False):
        with self.condition:
            if writer:
                self.writer_error = repr(exc)
            if self.exception is None:
                self.exception = repr(exc)
            self.condition.notify_all()

    def _read(self) -> None:
        try:
            while not self.closing.is_set():
                wire = self.serial.read(max(1, min(self.serial.in_waiting, 65536)))
                if not wire and self.replay is None:
                    continue
                error = None
                with self.condition:
                    restored, packets, duplicates, missing = b"", [], [], None
                    identity = self.replay_identity
                    try:
                        restored = self.filter_wire(wire)
                        packets = self.decoder.feed(restored) if restored else []
                        if self.clock_sampler is not None:
                            for packet in packets:
                                self.clock_sampler.observe(packet)
                        if self.boot_preamble is not None and self.boot_preamble.frame_offset is None:
                            restored = self.boot_preamble.framed_bytes(restored, packets, self.decoder)
                        if identity:
                            duplicates = self.replay.take_duplicates()
                            missing = self.replay.request(time.monotonic())
                    except Exception as exc:
                        error = exc
                    if wire or restored or packets or duplicates:
                        try:
                            self.handoff.put(wire, restored, packets, duplicates,
                                             (self.capture_active, self.capture_sealed, identity))
                        except Full as exc:
                            self.capture_overflow = True
                            self.overflow_wire = wire
                            raise RuntimeError(
                                f"{self.name}: durable handoff exceeded {self.handoff.limit} bytes"
                            ) from exc
                    if wire:
                        self.last_wire_at = time.monotonic()
                        self.condition.notify_all()
                    if missing is not None:
                        # A later missing sequence can only supersede a repaired gap.
                        self.nack_pending = identity, missing
                if error is not None:
                    raise error
        except Exception as exc:
            self._fail(exc)
        finally:
            self.reader_done.set()

    def _send_replay(self, command, identity):
        # Baud transitions acquire the same lock and clear permission before
        # disabling fragment parsing. A pending old-baud command then drops.
        with self.write_lock:
            if not self.accept_acks or self.replay_identity != identity:
                return False
            self._write_command(command)
            return True

    def _ack(self, sequence, identity, *, retry=False):
        boot, session = identity
        operation = "ack_retry" if retry else "ack_send"
        if self._timed(operation, self._send_replay, f"REC_ACK {boot} {session} {sequence}", identity):
            with self.condition:
                if retry:
                    self.ack_retries_sent += 1
                else:
                    self.acks_sent += 1
            return True
        return False

    def _record_time(self, operation, started_ns):
        elapsed_us = (time.perf_counter_ns() - started_ns) / 1000
        with self.condition:
            timing = self.storage_io.setdefault(operation, {"count": 0, "total_us": 0, "max_us": 0})
            timing["count"] += 1
            timing["total_us"] += elapsed_us
            timing["max_us"] = max(timing["max_us"], elapsed_us)

    def _timed(self, operation, action, *args):
        started_ns = time.perf_counter_ns()
        try:
            return action(*args)
        finally:
            self._record_time(operation, started_ns)

    def _retry_acks(self):
        now = time.monotonic()
        with self.condition:
            identity = self.replay_identity
            due = [(seq, attempt) for seq, (deadline, attempt) in self.ack_schedule.items()
                   if now >= deadline]
        for seq, attempt in due:
            sent = self._ack(seq, identity, retry=True) if identity else False
            with self.condition:
                if seq in self.ack_schedule:
                    if sent and attempt < 2:
                        self.ack_schedule[seq] = (time.monotonic() + 0.08, attempt + 1)
                    else:
                        self.ack_schedule.pop(seq)
                self.condition.notify_all()

    def _request_replay(self):
        with self.condition:
            pending, self.nack_pending = self.nack_pending, None
            if pending is None or self.replay is None or pending[1] != self.replay.expected:
                return
        identity, missing = pending
        boot, session = identity
        if self._send_replay(f"REC_NACK {boot} {session} {missing}", identity):
            with self.condition:
                self.nacks_sent += 1

    def _persist(self) -> None:
        group = []
        inflight = []
        try:
            while True:
                wait = 0.02
                if group:
                    age_ns = time.perf_counter_ns() - group[0][0].received_ns
                    wait = max(0, min(wait, (DURABLE_GROUP_WAIT_NS - age_ns) / 1e9))
                batch = self.handoff.take(timeout=wait)
                if batch is None and self.reader_done.is_set():
                    # Observe EOF before checking again for the reader's final batch.
                    batch = self.handoff.take()
                    if batch is None:
                        self._commit_records(group)
                        break
                if batch is not None:
                    inflight.append(batch)
                    self._persist_batch(batch, group)
                if group and time.perf_counter_ns() - group[0][0].received_ns >= DURABLE_GROUP_WAIT_NS:
                    if not self._has_ready_record(group[0][0].context):
                        self._commit_records(group)
                charged = {id(b) for b, _, _ in group}
                for b in inflight:
                    if id(b) not in charged:
                        self.handoff.done(b)
                inflight = [b for b in inflight if id(b) in charged]
                self._request_replay()
                self._retry_acks()
        except Exception as exc:
            self._fail(exc, writer=True)
        finally:
            for batch in inflight:
                self.handoff.done(batch)
            with self.condition:
                self.log_input_done = True
                self.condition.notify_all()

    def _has_ready_record(self, context):
        with self.condition:
            return any(p.kind == 2 for b in self.handoff.batches if b.context == context for p in b.packets)

    def _write_logs(self, batch):
        if batch.wire:
            self._timed("uart_write", self.uart.write, batch.wire)
        for packet in batch.packets:
            self._timed("jsonl_write", self.meta.write, json.dumps(packet.meta, ensure_ascii=False) + "\n")

    def _persist_logs(self):
        try:
            while True:
                with self.condition:
                    self.condition.wait_for(lambda: bool(self.log_handoff.batches) or self.log_input_done)
                    batch = self.log_handoff.take()
                if batch is None:
                    return
                try:
                    self._write_logs(batch)
                finally:
                    self.log_handoff.done(batch)
        except Exception as exc:
            with self.condition:
                self.diagnostic_error = repr(exc)
                self._fail(exc)

    def _publish_record(self, meta):
        with self.condition:
            self.records += 1
            self.complete += bool(meta.get("complete"))
            if len(self.capture_records) < 100000:
                self.capture_records.append(meta)
            else:
                self.capture_overflow = True
            self.condition.notify_all()

    def _commit_records(self, group):
        if not group:
            return
        self._timed("rfb8_flush", self.raw.flush)
        fsync_start_ns = time.perf_counter_ns()
        self._timed("rfb8_fsync", os.fsync, self.raw.fileno())
        fsync_end_ns = time.perf_counter_ns()
        with self.condition:
            size = len(group)
            self.durable_commit_counts[size] = self.durable_commit_counts.get(size, 0) + 1
        for batch, sequence, meta in group:
            identity = batch.context[2]
            if not self._ack(sequence, identity):
                raise RuntimeError(f"{self.name}: durable record ACK disabled")
            self._record_time("record_to_ack", batch.received_ns)
            ack_end_ns = time.perf_counter_ns()
            with self.condition:
                if self.durable_group_commit:
                    self.durable_ack_timeline.append({
                        "txn": meta.get("txn"), "sequence": sequence,
                        "handoff_ns": batch.received_ns,
                        "fsync_start_ns": fsync_start_ns, "fsync_end_ns": fsync_end_ns,
                        "ack_write_end_ns": ack_end_ns,
                    })
                self.durable_records[sequence] = identity
                if len(self.durable_records) > 64:
                    del self.durable_records[next(iter(self.durable_records))]
                self.ack_schedule[sequence] = (time.monotonic() + 0.08, 1)
            self._publish_record(meta)
            if self.clock_sampler is not None:
                self.clock_sampler.tag_persisted(meta)
        group.clear()

    def _persist_batch(self, batch, group):
        active, sealed, identity = batch.context
        if group and group[0][0].context != batch.context:
            self._commit_records(group)
        if self.log_handoff is not None:
            try:
                self.log_handoff.forward(batch)
            except Full as exc:
                self.log_overflow_batch = batch
                error = RuntimeError(f"{self.name}: diagnostic handoff exceeded {self.log_handoff.limit} bytes")
                with self.condition:
                    self.capture_overflow = True
                    self.diagnostic_error = repr(error)
                raise error from exc
        elif batch.wire:
            self._timed("uart_write", self.uart.write, batch.wire)
        if batch.restored:
            self._timed("rfb8_write", self.raw.write, batch.restored)
        for packet in batch.packets:
            m = packet.meta
            if self.log_handoff is None:
                self._timed("jsonl_write", self.meta.write, json.dumps(m, ensure_ascii=False) + "\n")
            if packet.kind == 2 and active:
                m = dict(m)
                m['_raw_integrity_verified'] = cir_payload_integrity(m, packet.raw)
                if identity:
                    boot, session = identity
                    if (m.get('boot'), m.get('session'), m.get('role')) != (boot, session, self.name):
                        raise ValueError(f"{self.name}: RFB8 replay record identity mismatch")
                    if not m['_raw_integrity_verified']:
                        raise ValueError(f"{self.name}: RFB8 CIR integrity failure")
                    group.append((batch, packet.sequence, m))
                    # After the normal group size, consume only work that is
                    # already available. Never wait for a fourth or fifth record.
                    ready_in_batch = len(group) >= DURABLE_GROUP_NORMAL_RECORDS and packet is not batch.packets[-1]
                    if (not self.durable_group_commit or len(group) >= DURABLE_GROUP_MAX_RECORDS
                            or (len(group) >= DURABLE_GROUP_NORMAL_RECORDS and not ready_in_batch
                                and not self._has_ready_record(batch.context))):
                        self._commit_records(group)
                else:
                    self._publish_record(m)
            elif packet.kind == 2 and sealed:
                raise RuntimeError(f"{self.name}: new RFB8 record arrived after host drain seal")
            elif packet.kind == 1:
                self._commit_records(group)
                with self.condition:
                    self.events.append(m)
                    if ((active or sealed)
                            and m.get("reason") != "RECORD_DRAIN_PENDING"
                            and m.get('event') in
                            ('ERROR', 'HARDWARE_FAULT_LATCHED', 'SESSION_DEADLINE',
                             'SERIALIZE_OVERFLOW', 'BACKPRESSURE_DROP_POLL', 'BACKPRESSURE_NO_RF')):
                        self.fault_events += 1
                    self.condition.notify_all()
        if batch.duplicates:
            self._commit_records(group)
        for sequence in batch.duplicates:
            if self.durable_records.get(sequence) != identity:
                raise RuntimeError(f"{self.name}: duplicate has no durable RFB8 record")
            if active and not self._ack(sequence, identity, retry=True):
                raise RuntimeError(f"{self.name}: duplicate ACK disabled")

    def filter_wire(self, data: bytes) -> bytes:
        return self.replay.feed(data) if self.replay is not None else data

    def enable_replay(self):
        with self.condition:
            self.replay = ReplayReceiver()

    def disable_replay(self):
        with self.write_lock, self.condition:
            self.accept_acks = False
            self.ack_schedule.clear()
            self.nack_pending = None
            self.replay_identity = None
            self.replay = None

    def wait_persisted(self, timeout=5):
        deadline = time.monotonic() + timeout
        with self.condition:
            while True:
                if self.exception:
                    raise RuntimeError(self.exception)
                if (not self.handoff.unfinished_tasks
                        and (self.log_handoff is None or not self.log_handoff.unfinished_tasks)):
                    return
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"{self.name}: durable handoff drain timeout")
                self.condition.wait(remaining)

    def seal_capture(self):
        """Seal replay after correlated firmware drain proof and host persistence."""
        deadline = time.monotonic() + STOP_ACK_TIMEOUT_S
        with self.condition:
            while not self.exception:
                transport = self.replay.statistics() if self.replay else {}
                quiet = FINAL_UART_QUIET_S - (time.monotonic() - self.last_wire_at)
                if (quiet <= 0 and not self.handoff.unfinished_tasks
                        and not transport.get("pending_fragment_bytes")
                        and not transport.get("partial_fragment_record")):
                    break
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError(f"{self.name}: host transport tail did not drain")
                self.condition.wait(min(left, max(quiet, FINAL_UART_QUIET_S)))
        with self.write_lock, self.condition:
            state = self.stats()
            transport = state['transport']
            if (self.exception or self.capture_overflow or self.handoff.unfinished_tasks
                    or transport.get('pending_records') or transport.get('unresolved_sequences')
                    or transport.get('pending_fragment_bytes') or transport.get('partial_fragment_record')
                    or any(state['capture_decoder'].values())):
                raise RuntimeError(f"{self.name}: host transport is incomplete after DRAINED")
            self.accept_acks = False
            self.ack_schedule.clear()
            self.nack_pending = None
            self.capture_active = False
            self.capture_sealed = True
            return state

    def begin_capture(self, boot=None, session=None) -> None:
        with self.write_lock, self.condition:
            self.capture_records.clear()
            self.durable_ack_timeline.clear()
            self.records = self.complete = 0
            self.fault_events = 0
            self.capture_overflow = False
            self.capture_baseline = self.decoder.statistics()
            self.nacks_sent = 0
            self.capture_active = True
            self.capture_sealed = False
            if self.replay is not None:
                self.replay.begin()
                self.replay_identity = (boot, session)
                self.accept_acks = True
                self.transport_base = dict(self.replay.decoder.counts)

    def _write_command(self, command: str) -> None:
        if "\n" in command or len(command) > 180:
            raise ValueError("Invalid serial command")
        data = (command+"\n").encode("ascii")
        if self.serial.write(data) != len(data):
            raise OSError(f"{self.name}: incomplete serial command write")

    def send(self, command: str) -> None:
        with self.write_lock:
            self._write_command(command)

    def wait(self, predicate, timeout: float = 8, *, check_faults: bool = True) -> dict:
        end = time.monotonic()+timeout
        with self.condition:
            while True:
                if self.exception:
                    raise RuntimeError(self.exception)
                for m in list(self.events):
                    if check_faults and m.get("event") in ("ERROR", "HARDWARE_FAULT_LATCHED"):
                        self.events.remove(m)
                        raise RuntimeError(f"{self.name}: {m}")
                    if predicate(m):
                        self.events.remove(m)
                        return m
                left = end-time.monotonic()
                if left <= 0:
                    raise TimeoutError(f"{self.name}: event timeout")
                self.condition.wait(min(left, 0.2))

    def _finish_files(self, errors) -> None:
        try:
            with self.raw, self.meta, self.uart:
                if self.boot_preamble is not None and self.boot_preamble.pending:
                    self.raw.write(self.boot_preamble.pending)
                self._timed("final_flush", self.raw.flush)
                self._timed("final_fsync", os.fsync, self.raw.fileno())
                if self.log_handoff is not None:
                    while (batch := self.log_handoff.take()) is not None:
                        try:
                            self._write_logs(batch)
                        finally:
                            self.log_handoff.done(batch)
                if self.log_overflow_batch is not None:
                    self._write_logs(self.log_overflow_batch)
                while (batch := self.handoff.take()) is not None:
                    try:
                        self._timed("uart_write", self.uart.write, batch.wire)
                    finally:
                        self.handoff.done(batch)
                self.uart.write(self.overflow_wire)
                for stream in (self.meta, self.uart):
                    self._timed("final_flush", stream.flush)
                    self._timed("final_fsync", os.fsync, stream.fileno())
            with self.condition:
                self.files_finalized = True
                self.condition.notify_all()
        except (OSError, ValueError) as exc:
            errors.append(exc)

    def close(self) -> None:
        self.closing.set()
        self.thread.join(timeout=3)
        # Keep command writes available while the final durable ACKs are sent.
        if not self.thread.is_alive():
            self.writer.join(timeout=5)
        try:
            self.serial.close()
        finally:
            if self.thread.is_alive():
                self.thread.join(timeout=1)
            if self.writer.is_alive():
                self.writer.join(timeout=1)
            if self.thread.is_alive() or self.writer.is_alive():
                raise TimeoutError(f"{self.name}: serial reader or durable writer did not finish")
            if self.log_writer is not None:
                self.log_writer.join(timeout=FINAL_STORAGE_TIMEOUT_S)
                if self.log_writer.is_alive():
                    raise TimeoutError(f"{self.name}: diagnostic writer did not finish")
            errors = []
            finalizer = threading.Thread(target=self._finish_files, args=(errors,), daemon=True)
            finalizer.start()
            finalizer.join(timeout=FINAL_STORAGE_TIMEOUT_S)
            if finalizer.is_alive():
                raise TimeoutError(f"{self.name}: final capture storage timed out")
            if not self.files_finalized:
                raise RuntimeError(f"{self.name}: final capture storage failed: {errors}")
            if self.writer_error:
                raise RuntimeError(self.writer_error)
            if self.diagnostic_error:
                raise RuntimeError(self.diagnostic_error)

    def stats(self) -> dict:
        with self.condition:
            current = self.decoder.statistics()
            base = self.capture_baseline
            delta = {k: (v - base.get(k, 0) if k != 'trailing_bytes' else v)
                     for k, v in current.items()}
            transport = self.replay.statistics() if self.replay else {}
            handoff = {
                "host_pending_batches": self.handoff.unfinished_tasks,
                "host_peak_batches": self.handoff.peak_batches,
                "host_buffer_limit_bytes": self.handoff.limit,
                "host_pending_buffer_bytes": self.handoff.pending_bytes,
                "host_peak_buffer_bytes": self.handoff.peak_bytes,
                "host_rejected_buffer_bytes": self.handoff.rejected_bytes,
            }
            if transport:
                transport.update(durable_acks_sent=self.acks_sent,
                                 durable_ack_retries_sent=self.ack_retries_sent,
                                 replay_nacks_sent=self.nacks_sent,
                                 **handoff)
                transport['fragment'] = {k: v - self.transport_base.get(k, 0)
                                         for k, v in transport['fragment'].items()}
            return {"transport": transport, "port": self.device, "records": self.records, "complete": self.complete,
                    "reader_error": self.exception, "writer_error": self.writer_error, "fault_events": self.fault_events,
                    "capture_overflow": self.capture_overflow,
                    "storage_handoff": handoff,
                    "storage_io": {key: dict(value) for key, value in self.storage_io.items()},
                    **({"durable_ack_timeline": list(self.durable_ack_timeline),
                        "durable_commit_counts": dict(self.durable_commit_counts),
                        "diagnostic_error": self.diagnostic_error,
                        "diagnostic_handoff": {
                            "pending_batches": self.log_handoff.unfinished_tasks,
                            "limit_bytes": self.log_handoff.limit,
                            "peak_bytes": self.log_handoff.peak_bytes,
                            "rejected_bytes": self.log_handoff.rejected_bytes,
                        }}
                       if self.durable_group_commit else {}),
                    "decoder": current, "capture_decoder": delta,
                    "tag_boot_preamble_bytes": (self.boot_preamble.frame_offset or 0)
                    if self.boot_preamble is not None else 0}


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--anchor", required=True)
    p.add_argument("--tag", required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--count", type=int, default=20)
    p.add_argument("--stage", type=int, choices=range(2, 7), default=5)
    p.add_argument("--period-us", type=int, default=300000)
    p.add_argument("--baud", type=int, choices=(921600, 2000000), default=921600)
    p.add_argument("--anchor-initial-baud", type=int, choices=(921600, 2000000), default=921600,
                   help="Anchor UART baud before first STOP/HELLO (persisted profile)")
    p.add_argument("--tag-initial-baud", type=int, choices=(921600, 2000000), default=921600,
                   help="Tag UART baud before first STOP/HELLO (persisted profile)")
    p.add_argument("--calibration-profile", type=Path)
    p.add_argument("--rf-remeasure-limit", type=int, default=0, choices=range(0, 9),
                   help="After STOP, take at most this many separate Stage 6 exchanges for observed Probe misses")
    p.add_argument("--require-tag-clock-evidence", action="store_true",
                   help="Require SYSSTAT-1 boot proof and runtime trace for both tag radios")
    p.add_argument("--durable-tag-ack", action="store_true",
                   help="ACK tag records after bounded batch fsync")
    p.add_argument("--tag-pll-recovery-limit", type=int, choices=range(4), default=0,
                   help="Stage 6 at 2 Mbps: reset a drained tag after CLKPLL_LL and resume in a new session")
    args = p.parse_args()
    if args.require_tag_clock_evidence and args.stage != 6:
        p.error("--require-tag-clock-evidence requires Stage 6")
    if not 1 <= args.count <= 100000 or not 100000 <= args.period_us <= 5000000:
        p.error("count or period out of bounds")
    if args.anchor == args.tag:
        p.error("anchor and tag require different serial ports")
    if args.rf_remeasure_limit and args.stage != 6:
        p.error("RF remeasurement requires Stage 6")
    if args.tag_pll_recovery_limit and ((args.stage, args.baud) != (6, 2000000) or args.rf_remeasure_limit):
        p.error("--tag-pll-recovery-limit requires Stage 6 at 2 Mbps and no RF remeasurement")
    try:
        profile = load_profile(args.calibration_profile) if args.calibration_profile else None
    except (ValueError, OSError) as exc:
        p.error(str(exc))
    runner = capture_with_pll_recovery if args.tag_pll_recovery_limit else capture
    receipt = runner(args, profile)
    print(json.dumps(receipt, indent=2, ensure_ascii=False))
    return 0 if receipt["pass"] else 2


def stage6_grids(directory, session, anchors):
    import numpy as np
    from analyze import packet_arrays
    anchors_by_txn = {row["txn"]: row for row in anchors}
    counts = {"P1": 0, "P2": 0}
    for packet in read_file(directory / "tag.rfb8"):
        if packet.kind != 2 or packet.meta.get("session") != session:
            continue
        anchor = anchors_by_txn.get(packet.meta.get("txn"))
        if not anchor:
            continue
        arrays, _ = packet_arrays(packet.meta, packet.raw, anchor)
        for probe in ("P1", "P2"):
            axis = arrays[f"common_{probe.lower()}_delay_s"]
            power = arrays[f"common_{probe.lower()}_power_norm"]
            if axis.size and np.isfinite(axis).all() and np.any(np.isfinite(power).all(axis=0)):
                counts[probe] += 1
    return counts


def capture(args, profile, *, session=None, reset_on_tag_clkpll=False):
    args.out.mkdir(parents=True, exist_ok=True)
    if any((args.out/f"{x}.rfb8").exists() for x in ("anchor", "tag")):
        raise FileExistsError("Output directory already contains a capture; choose a new directory")
    if session is None:
        session = secrets.randbelow(0xffffffff)+1
    strict = args.stage == 6
    require_clock = getattr(args, "require_tag_clock_evidence", False)
    if require_clock and not strict:
        raise ValueError("Tag clock evidence requires Stage 6")
    links: list[Link] = []
    receipt = {"session": session, "source": "serial_hardware_capture",
               "stage": args.stage, "period_us": args.period_us, "baud": args.baud,
               "requested_count": args.count,
               "accuracy_validated": False, "pass": False,
               "calibration_profile": profile,
               "rf_remeasurement": []}
    try:
        for name in ("tag", "anchor"):
            durable = {"durable_group_commit": True} if name == "tag" and getattr(args, "durable_tag_ack", False) else {}
            link = Link(name, getattr(args, name), args.out,
                        initial_baud=getattr(args, name+"_initial_baud", 921600), **durable)
            links.append(link)
            time.sleep(0.3)
            link.send("STOP")
            link.wait(lambda m: m.get("event") == "STOPPED")
            link.send("HELLO")
            h = link.wait(lambda m: m.get("event") == "HELLO" and m.get("role") == name)
            if not h.get("hw_ok") or h.get("fault_latched"):
                raise RuntimeError(f"{name}: hardware health failed; inspect wiring/power, do not repeatedly reset blindly")
            link.send("SELFTEST")
            st = link.wait(lambda m: m.get("event") == "SELFTEST")
            if not st.get("pass"):
                raise RuntimeError(f"{name}: SELFTEST failed: {st}")
            if name == "tag":
                if require_clock and h.get("clock_trace") != 1:
                    raise ValueError("Tag image does not support required clock evidence")
                if h.get("clock_trace") == 1:
                    receipt["tag_pll_calibration"] = verify_pll_calibration(link, h["boot"])
            if args.stage == 6 and link.serial.baudrate == 921600:
                diagnostic = diagnostic_period_us(h.get("firmware"))
                if h.get("period_us", 0) < diagnostic:
                    send_while_drained(link, f"SET PERIOD_US {diagnostic}", lambda m: (
                        m.get("event") == "HELLO" and m.get("period_us") == diagnostic))
            send_while_drained(link, f"SET STAGE {args.stage}",
                               lambda m: m.get("event") == "HELLO" and m.get("stage") == args.stage)
            if link.serial.baudrate != args.baud:
                if args.stage == 6 and args.baud == 2000000:
                    if h.get("record_replay") != 1:
                        raise RuntimeError(f"{name}: Stage 6 replay firmware required")
                silent = " SILENT" if h.get("silent_baud") == 1 else ""
                send_while_drained(link, f"BAUD {args.baud}{silent}")
                if args.stage == 6 and args.baud == 2000000:
                    link.enable_replay()
                elif args.baud == 921600:
                    link.disable_replay()
                time.sleep(0.2)
                link.serial.baudrate = args.baud
                link.send("HELLO")
                link.wait(lambda m: m.get("event") == "HELLO" and m.get("baud") == args.baud)
            h = send_while_drained(link, f"SET PERIOD_US {args.period_us}", lambda m: (
                m.get("event") == "HELLO" and m.get("period_us") == args.period_us
                and m.get("stage") == args.stage))
            if profile:
                binding = profile["roles"][name]
                if h.get("hardware_profile") != binding["hardware_profile"]:
                    raise ValueError(f"{name}: calibration wiring profile mismatch")
                for setting in binding["radios"]:
                    sigma = "none" if setting["sigma_m"] is None else setting["sigma_m"]
                    h = send_while_drained(link, "ANT {radio} {tx} {rx} {id} {sigma}".format(
                        **setting, sigma=sigma), lambda m: m.get("event") == "HELLO")
                    if not h.get("hw_ok") or h.get("fault_latched"):
                        raise RuntimeError(f"{name}: calibration register readback failed")
            if name == "tag" and "tag_pll_calibration" in receipt and any(
                    row["boot"] != h["boot"] for row in receipt["tag_pll_calibration"]):
                raise ValueError("Tag rebooted after SYSSTAT-1 verification")
            receipt[name+"_identity"] = h
        tag, anchor = links
        if strict and any(receipt[link.name+"_identity"].get("drain_protocol") != 1 for link in links):
            raise RuntimeError("Stage 6 requires both boards to advertise the shutdown drain protocol")
        if receipt["tag_identity"]["config_id"] != receipt["anchor_identity"]["config_id"]:
            raise RuntimeError("Paired config IDs do not match")
        for link in links:
            if args.stage == 6 and args.baud == 2000000:
                link.begin_capture(receipt[link.name+"_identity"]["boot"], session)
            else:
                link.begin_capture()
        for link in (tag, anchor):
            send_while_drained(link, f"START {session} {args.count}", lambda m: (
                m.get("event") == "HELLO" and m.get("active")
                and (not strict or (m.get("session"), m.get("boot")) ==
                     (session, receipt[link.name + "_identity"]["boot"]))))
        deadline = time.monotonic()+args.count*args.period_us/1e6+20
        while True:
            for link in links:
                with link.condition:
                    event = next((m for m in link.events if m.get("event") == "HARDWARE_FAULT_LATCHED"), None)
                if event is not None:
                    receipt["hardware_fault"] = {"role": link.name, "event": event}
                    raise RuntimeError(f"{link.name}: hardware integrity fault")
            if any(x.exception for x in links):
                raise RuntimeError("Serial reader failed")
            if all(link.records >= args.count for link in links):
                break
            if time.monotonic() > deadline + (10 if anchor.records >= args.count else 0):
                raise TimeoutError("Run deadline; partial capture preserved")
            time.sleep(0.1)
        time.sleep(0.3)
    except Exception as e:
        receipt["error"] = str(e)
    finally:
        request = secrets.randbits(32) or 1
        shutdown = {link.name: {"command_sent": False, "acknowledged": False} for link in links}
        snapshots = {}
        expected_session = None if 'error' in receipt else session
        for link in links:
            state = shutdown[link.name]
            try:
                link.send(f"STOP {request}")
                state['command_sent'] = True
            except Exception as exc:
                state['send_error'] = repr(exc)
        for link in links:
            state = shutdown[link.name]
            identity = receipt.get(link.name+"_identity")
            if state['command_sent']:
                try:
                    ack = link.wait(
                        lambda m: (m.get('event') == 'STOPPED' and m.get('role') == link.name
                                   and m.get('stop_request') == request
                                   and (expected_session is None or m.get('session') == expected_session)
                                   and (not strict or identity is not None and m.get('boot') == identity.get('boot'))),
                        STOP_ACK_TIMEOUT_S, check_faults=False)
                    state.update(acknowledged=True, session=ack.get('session'), stopped=ack)
                except Exception as exc:
                    state['ack_error'] = repr(exc)
            if (strict and link.name == "tag" and state["acknowledged"] and identity
                    and identity.get("clock_trace") == 1 and state["session"] == session):
                try:
                    receipt["tag_clock_history"] = read_clock_history(link, state["stopped"])
                except (KeyError, OSError, RuntimeError, TypeError, ValueError) as exc:
                    receipt["tag_clock_history_error"] = repr(exc)
            if strict and state['acknowledged'] and identity:
                drain_session = state['session']
                drain_request = secrets.randbits(32) or 1
                state['drain_request'] = drain_request
                try:
                    link.send(f"DRAIN {drain_session} {identity['boot']} {drain_request}")
                    state['drained'] = link.wait(lambda m: (
                        m.get('event') == 'DRAINED' and m.get('role') == link.name
                        and m.get('session') == drain_session and m.get('boot') == identity['boot']
                        and m.get('request') == drain_request), STOP_ACK_TIMEOUT_S + 2,
                        check_faults=False)
                    drain = state['drained']
                    if (drain.get('ok') is not True or drain.get('rf_stopped') is not True
                            or drain.get('reason') != 'OK' or any(
                                type(drain.get(k)) is not int or drain[k] != 0
                                for k in ('pending', 'awaiting_ack', 'failures'))):
                        raise RuntimeError(f"{link.name}: firmware did not prove a clean drain: {drain}")
                    snapshots[link.name] = link.seal_capture()
                    state['host_sealed'] = True
                except Exception as exc:
                    state['drain_or_restore_error'] = repr(exc)
        if reset_on_tag_clkpll:
            try:
                fault = recoverable_tag_clock_fault(receipt, shutdown)
                if fault is not None:
                    recovery = receipt["tag_pll_recovery"] = {"fault": fault, "pass": False}
                    recovery.update(reset_drained_tag(tag, receipt["tag_identity"], session,
                                                       receipt["hardware_fault"]["event"]))
                    recovery["pass"] = True
            except Exception as exc:
                receipt.setdefault("tag_pll_recovery", {"pass": False})["error"] = repr(exc)
        for link in links:
            state = shutdown[link.name]
            identity = receipt.get(link.name+"_identity")
            if state.get("host_sealed"):
                drain_session = state["session"]
                try:
                    baud = link.serial.baudrate
                    state['status_proof'] = fresh_hello(link, identity, drain_session, baud=baud)
                    state['status'] = state['status_proof']['hello']
                    if baud == 2000000:
                        state['baud_restore_proof'] = restore_default_baud(
                            link, state['status']['period_us'], identity=identity, session=drain_session)
                        state['baud_restored'] = True
                    else:
                        state['baud_restore_proof'] = state['status_proof']
                        state['baud_restored'] = baud == 921600
                except Exception as exc:
                    state['drain_or_restore_error'] = repr(exc)
            elif not strict and args.baud == 2000000 and link.serial.baudrate == 2000000 and state['acknowledged']:
                try:
                    restore_default_baud(link, args.period_us)
                    state['baud_restored'] = True
                except Exception as exc:
                    state['baud_restore_error'] = repr(exc)
            try:
                link.close()
                state['closed'] = True
            except Exception as exc:
                state['close_error'] = repr(exc)
                print(f"{link.name}: capture close failed: {exc}", file=sys.stderr, flush=True)
            if not link.thread.is_alive() and not link.writer.is_alive():
                final = link.stats()
                capture_snapshot = snapshots.get(link.name)
                if capture_snapshot is not None:
                    final["transport"] = capture_snapshot["transport"]
                    final["capture_decoder"] = capture_snapshot["capture_decoder"]
                receipt[link.name+"_capture"] = final
        receipt['shutdown'] = {'contract': 'drain_v1' if strict else 'legacy_stop',
                               'request': request, 'roles': shutdown}
        files_finalized = all(state.get('closed') for state in shutdown.values())
        if strict:
            receipt['shutdown']['persisted_control_proof'] = False
            if len(shutdown) == 2 and all(state.get('closed') and 'baud_restore_proof' in state
                                          for state in shutdown.values()):
                try:
                    receipt['shutdown']['persisted_control_proof'] = verify_shutdown_wire(args.out, shutdown)
                except OSError as exc:
                    receipt['shutdown']['persisted_control_error'] = repr(exc)
            shutdown_ok = strict_shutdown_ok(receipt)
        else:
            shutdown_ok = len(links) == 2 and all(
                state['acknowledged'] and state.get('closed') and 'baud_restore_error' not in state
                for state in shutdown.values())
        receipt['shutdown']['pass'] = shutdown_ok
        if all(r+"_capture" in receipt and r+"_identity" in receipt for r in ("tag", "anchor")):
            try:
                audited = verify_capture(
                    session=session, count=args.count, stage=args.stage, period_us=args.period_us,
                    identities={r: receipt[r+"_identity"] for r in ("tag", "anchor")},
                    records={link.name: link.capture_records for link in links},
                    stats={link.name: receipt[link.name+"_capture"] for link in links})
                receipt['audit'] = {'pass': audited.passed,
                                    'problems': audited.problems, 'details': audited.details}
                receipt['pass'] = ('error' not in receipt and audited.passed and shutdown_ok and
                                   not any(link.capture_overflow for link in links))
                if profile:
                    for link in links:
                        check_record_calibration(profile, link.name, link.capture_records)
            except Exception as e:
                receipt['audit'] = {'pass': False, 'problems': ['AUDIT_EXCEPTION'],
                                    'exception': repr(e)}
                receipt['pass'] = False
            if any(link.capture_overflow for link in links):
                receipt['audit']['problems'].append('CAPTURE_AUDIT_MEMORY_LIMIT')
                receipt['pass'] = False
        if args.stage == 6:
            by_role = {link.name: link.capture_records for link in links}
            receipt["stage6"] = stage6_accounting(receipt, by_role)
            try:
                if not files_finalized:
                    raise ValueError("Capture files did not finish closing")
                axes = stage6_grids(args.out, session, by_role.get("anchor", []))
                receipt["stage6"]["common_axis_and_power"] = axes
            except (ImportError, OSError, ValueError, KeyError, TypeError) as exc:
                receipt["stage6"]["grid_error"] = repr(exc)
                axes = {}
            receipt["pass"] = (receipt["pass"] and receipt["stage6"]["strict_gate"] and
                               axes == {"P1": args.count, "P2": args.count})
        if require_clock:
            history = receipt.get("tag_clock_history", {})
            clock_ok = (len(receipt.get("tag_pll_calibration", ())) == 2
                        and all(history.get("radios", {}).get(str(radio), {}).get("samples")
                                for radio in (0, 1)))
            receipt["tag_clock_evidence_pass"] = clock_ok
            receipt["pass"] = receipt["pass"] and clock_ok
        try:
            if files_finalized:
                receipt["file_sha256"] = capture_file_hashes(args.out)
            else:
                receipt["file_hash_error"] = "Capture files did not finish closing"
        except OSError as exc:
            receipt["file_hash_error"] = repr(exc)
            receipt["pass"] = False
        (args.out/"capture_receipt.json").write_text(json.dumps(receipt, indent=2, ensure_ascii=False), encoding="utf-8")
    if args.rf_remeasure_limit and receipt.get("stage6", {}).get("followup_safe"):
        for parent_txn in receipt["stage6"]["probe_miss_txns"][:args.rf_remeasure_limit]:
            retry = copy(args)
            retry.count = 1
            retry.rf_remeasure_limit = 0
            retry.out = args.out / "rf_remeasure" / str(parent_txn)
            result = capture(retry, profile)
            receipt["rf_remeasurement"].append({
                "original_txn": parent_txn, "session": result["session"],
                "verified": result["pass"], "receipt": str(retry.out / "capture_receipt.json"),
            })
            recovered = {row["original_txn"] for row in receipt["rf_remeasurement"] if row["verified"]}
            receipt["stage6"]["confirmed_after_separate_rf_remeasurement"] = {
                probe: row["both_endpoint_evidence_confirmed"] + len(recovered.intersection(row["probe_miss_txns"]))
                for probe, row in receipt["stage6"]["rf"].items()
            }
            (args.out/"capture_receipt.json").write_text(json.dumps(receipt, indent=2, ensure_ascii=False), encoding="utf-8")
            if not result.get("stage6", {}).get("followup_safe"):
                break
    return receipt

if __name__ == "__main__":
    sys.exit(main())
