"""Run stationary Sync Mark capture with a local anchor and Pi USB tag."""
from __future__ import annotations

import argparse
import json
from pathlib import Path, PurePosixPath
from queue import Empty, Full, Queue
import secrets
import shlex
import subprocess
import sys
import threading
import time

import serial

TOOLS = Path(__file__).resolve().parents[2] / "firmware" / "tag_p2_repeat" / "tools"
sys.path.insert(0, str(TOOLS))
from calibration_profile import load_profile
from capture_audit import P1_FRESH_FIRMWARES
from run_pair import Link as DurableLink
import run_pair_sync as runner
from pi_sync import SYNC_TIMED_CAPABILITY

FIRMWARE = dict(zip(("anchor", "tag"), P1_FRESH_FIRMWARES))
Serial = serial.Serial


class PiSerial:
    def __init__(self, args, log, capture, *, port, baudrate, timeout, write_timeout):
        if baudrate != 921600:
            raise ValueError("Pi bridge requires an initial 921600 baud")
        self.args, self.path, self.capture = args, log, capture
        self.port, self._baudrate, self.timeout = port, baudrate, timeout
        self.process = self.log = None
        self.buffer = Queue(maxsize=4096)

    @property
    def baudrate(self):
        return self._baudrate

    @baudrate.setter
    def baudrate(self, value):
        if value not in (921600, 2000000):
            raise ValueError("Unsupported baud")
        self.write(f"\0BAUD {value}\n".encode("ascii"))
        self._baudrate = value

    @property
    def in_waiting(self):
        return 65536

    def open(self):
        self.log = self.path.open("xb")
        try:
            self.process = subprocess.Popen(
                self.args.ssh + [shlex.join(["python3", "-uB", str(self.args.pi_root / "pi_sync_bridge.py"),
                                             self.port, self.capture])],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.log,
            )
            self.reader = threading.Thread(target=self._receive, daemon=True)
            self.reader.start()
            if self.buffer.get(timeout=15) != b"PI_SERIAL_READY\n":
                raise OSError(f"Pi tag bridge failed to start, see {self.path}")
        except BaseException:
            self.close(check=False)
            raise

    def _receive(self):
        output = self.process.stdout
        try:
            self.buffer.put(output.readline(), timeout=2)
            while chunk := output.read1(65536):
                self.buffer.put(chunk, timeout=3)
        finally:
            try:
                self.buffer.put(None, timeout=1)
            except Full:
                pass

    def read(self, size):
        try:
            data = self.buffer.get(timeout=self.timeout)
        except Empty:
            return b""
        if data is None:
            raise OSError("Pi bridge closed")
        return data

    def write(self, data):
        written = self.process.stdin.write(data)
        self.process.stdin.flush()
        return written

    def close(self, check=True):
        rc = None
        if self.process is not None:
            try:
                self.process.stdin.close()
            except BrokenPipeError:
                pass
            try:
                self.process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                self.process.terminate()
                self.process.wait(timeout=4)
            if hasattr(self, "reader"):
                self.reader.join(timeout=2)
            self.process.stdout.close()
            rc = self.process.returncode
        if self.log is not None:
            self.log.close()
        if check and rc != 0:
            raise OSError(f"Pi bridge failed with exit {rc}, see {self.path}")


class BatchedSerial(Serial):
    def read(self, size=1):
        first = super().read(size)
        if not first or self.baudrate != 2000000:
            return first
        time.sleep(0.004)
        remaining = min(self.in_waiting, 65536 - len(first))
        return first + super().read(remaining) if remaining else first


class SyncPreflight:
    def preflight(self, role, directory):
        try:
            time.sleep(1)
            deadline = time.monotonic() + 8
            while True:
                nonce = secrets.randbits(32) or 1
                self.send(f"HELLO {nonce}")
                try:
                    self.hello = self.wait(lambda e: e.get("event") == "HELLO"
                                           and e.get("hello_request") == nonce, 0.8, check_faults=False)
                    break
                except TimeoutError:
                    if time.monotonic() >= deadline:
                        raise
            if (self.hello["role"], self.hello["firmware"], self.hello["hw_ok"],
                self.hello["active"], self.hello["fault_latched"]) != (role, FIRMWARE[role], True, False, False):
                raise RuntimeError("Unexpected board role, firmware or health")
            if role == "tag" and self.hello.get("sync_mark_protocol") != SYNC_TIMED_CAPABILITY:
                raise RuntimeError("Tag does not advertise SYNC_MARK2")
            if role == "anchor":
                self.send("OPS STATUS")
                ops = self.wait(lambda e: e.get("event") == "OPS_STATUS", 3, check_faults=False)
                if (ops["phase"], ops["wifi"]) != ("IDLE", False):
                    raise RuntimeError("Anchor must be offline and idle")
            (directory / f"{role}_preflight.json").write_text(
                json.dumps(self.hello, indent=2) + "\n", encoding="utf-8")
        except BaseException:
            self.close()
            raise


class AnchorLink(SyncPreflight, DurableLink):
    def __init__(self, role, device, directory, initial_baud=921600):
        try:
            serial.Serial = BatchedSerial
            super().__init__(role, device, directory, initial_baud, durable_group_commit=True)
        finally:
            serial.Serial = Serial
        self.preflight(role, directory)


class SplitLink(SyncPreflight, runner.Link):
    def __init__(self, args, role, device, directory, initial_baud=921600):
        self.args, self.directory = args, directory
        try:
            serial.Serial = lambda **kw: PiSerial(args, directory / "pi_bridge.log", directory.name, **kw)
            super().__init__(role, device, directory, initial_baud)
        finally:
            serial.Serial = Serial
        self.preflight(role, directory)

    def control(self, line):
        with self.write_lock:
            wire = ("\0" + line + "\n").encode("ascii")
            if self.serial.write(wire) != len(wire):
                raise OSError("Short write to Pi clock bridge")

    def phase(self, name, boot, board_session, rf_session=None, wait=False, count=None):
        numbers = [boot, board_session]
        if rf_session is not None:
            numbers.append(rf_session)
        if count is not None:
            numbers.append(count)
        self.control(f"SYNC {name.upper()} " + " ".join(map(str, numbers)))
        if not wait:
            return None
        return self.phase_receipt(name, boot, board_session, rf_session, 6)

    def phase_receipt(self, name, boot, board_session, rf_session, minimum):
        path = self.args.pi_root / self.directory.name / f"sync_{name}.json"
        command = 'for i in $(seq 1 170); do if [ -f "$1" ]; then cat -- "$1"; exit; fi; sleep .04; done; exit 2'
        raw = subprocess.check_output(self.args.ssh + [shlex.join(["sh", "-c", command, "mode8", str(path)])],
                                      timeout=12)
        doc = json.loads(raw)
        if (doc["boot"], doc["session"], doc["rf_session"], doc["phase"]) != (
            boot, board_session, rf_session, name,
        ):
            raise RuntimeError("Pi clock receipt identity mismatch")
        if any(doc["ok_by_radio"][str(radio)] < minimum for radio in range(2)):
            raise RuntimeError(f"{name} clock phase incomplete: {doc['outcomes']}")
        (self.directory / f"sync_{name}.json").write_text(
            json.dumps(doc, indent=2) + "\n", encoding="utf-8")
        return doc

    def begin_capture(self, boot=None, session=None):
        if self.name == "tag":
            self.phase("before", boot, self.hello["session"], session, wait=True)
        super().begin_capture(boot, session)
        if self.name == "tag":
            self.control(f"BEGIN {boot} {session}")

    def sync_started(self, start):
        self.phase("during", start["boot"], start["session"], start["session"], count=self.args.count)

    def sync_stopped(self, final):
        after = self.phase("after", final["boot"], final["session"], final["session"], wait=True)
        during = self.phase_receipt("during", final["boot"], final["session"], final["session"], 5)
        return {"after": after, "during": during}

    def _send_replay(self, command, identity):
        if self.name == "tag":
            return self.accept_acks and self.replay_identity == identity
        return super()._send_replay(command, identity)

    def seal_capture(self):
        result = super().seal_capture()
        if self.name == "tag":
            self.control("SEAL")
        return result


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("phase", choices=("idle", "rf"))
    ap.add_argument("--anchor", default="COM4")
    ap.add_argument("--tag", required=True)
    ap.add_argument("--ssh-config", required=True)
    ap.add_argument("--pi-host", required=True)
    ap.add_argument("--pi-root", required=True, type=PurePosixPath)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--calibration-profile", type=Path)
    ap.add_argument("--count", type=int, default=72)
    args = ap.parse_args()
    if not args.pi_root.is_absolute() or args.out.name.partition("_")[0] != args.phase:
        ap.error("absolute --pi-root and phase-prefixed --out required")
    args.ssh = ["ssh", "-T", "-F", args.ssh_config, "-o", "BatchMode=yes", "-o",
                "ConnectTimeout=8", args.pi_host]
    if args.phase == "idle":
        args.out.mkdir()
        link = SplitLink(args, "tag", args.tag, args.out)
        try:
            link.phase("idle", link.hello["boot"], link.hello["session"], wait=True)
        finally:
            link.close()
        return 0
    if not args.calibration_profile or not 64 <= args.count <= 1000:
        ap.error("--calibration-profile and 64..1000 transactions required")
    args.stage, args.period_us, args.baud = 6, 200000, 2000000
    args.tag_initial_baud = args.anchor_initial_baud = 921600
    args.require_tag_clock_evidence, args.rf_remeasure_limit = True, 0
    args.require_anchor_ack_latency = True

    def make_link(role, device, directory, initial_baud=921600):
        if role == "anchor":
            return AnchorLink(role, device, directory, initial_baud)
        return SplitLink(args, role, device, directory, initial_baud)

    runner.Link = make_link
    original_send = runner.send_while_drained

    def send_with_calibration_fence(link, command, accept=None):
        if not command.startswith("ANT "):
            return original_send(link, command, accept)
        nonce = secrets.randbits(32) or 1
        link.send(f"HELLO {nonce}")
        link.wait(lambda e: e.get("event") == "HELLO" and e.get("hello_request") == nonce,
                  4, check_faults=False)
        with link.condition:
            for event in list(link.events):
                if event.get("event") == "HELLO":
                    link.events.remove(event)
        return original_send(link, command, lambda e: accept(e) and e.get("hello_request") == 0)

    runner.send_while_drained = send_with_calibration_fence
    r = runner.capture(args, load_profile(args.calibration_profile))
    print(json.dumps({"rf_pass": r["pass"], "session": r["session"], "clock_alignment_pass": None,
                      "markers_collected": "clock_marker_after" in r,
                      "marker_error": r.get("clock_marker_after_error"), "error": r.get("error")}))
    links_closed = all(state.get("closed") for state in r["shutdown"]["roles"].values())
    return 0 if r["pass"] and "clock_marker_after" in r and links_closed else 2


if __name__ == "__main__":
    sys.exit(main())
