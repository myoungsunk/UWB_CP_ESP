#!/usr/bin/env python3
"""Audit Pi USB clock markers, ROS wall-clock proof, and paired Mode 8 POLLs.

This verifier never treats USB receipt time as a physical RF synchronization
event. Tag A/B are fitted independently. Anchor POLL TX/RX pairs must have
the same complete RF frame; their time transfer remains conditional on the
unknown propagation delay unless an independent bound is available.
"""
from __future__ import annotations

import argparse
from bisect import bisect_left
import csv
from collections import Counter
import hashlib
import json
import math
from pathlib import Path
import statistics
import sys
import zlib

ROOT = Path(__file__).resolve().parents[2]
TAG_TOOLS = ROOT / "firmware" / "tag_p2_repeat" / "tools"
sys.path.insert(0, str(TAG_TOOLS))
from capture_audit import verify_capture  # noqa: E402
from rfb8 import Decoder, read_file  # noqa: E402
from run_pair import cir_payload_integrity  # noqa: E402
from pi_sync import MARK_FIELDS, SYNC_MAGIC, SYNC_TOKEN  # noqa: E402

MOD40 = 1 << 40
HALF40 = 1 << 39
TICK_HZ = 63_897_600_000.0
TICK_NS = 1e9 / TICK_HZ
MAX_RMS_NS = 2_000_000.0
# Conservative lower relative rate for the ESP crystal timer vs Linux monotonic.
# A 1000 ppm allowance is applied to measured residence, never to wire delay.
ESP_NS_PER_US_LOWER = 999.0
from g12_rf_bounds import (bound_anchor_transmissions, delta40, intersect,
                            time_delta, MOD40 as DW_TICK_CYCLE)

PHASES = ("before", "during", "after")
EXPECTED_PUBLISHERS = {"/odom": "/diff_drive_controller", "/imu": "/turtlebot3_node"}


class SyncAuditError(ValueError):
    pass


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def read_jsonl(path: Path):
    rows = []
    with path.open(encoding="utf-8") as stream:
        for line_no, line in enumerate(stream, 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError as exc:
                raise SyncAuditError(f"{path.name}:{line_no}: invalid JSON: {exc}") from exc
            if not isinstance(row, dict):
                raise SyncAuditError(f"{path.name}:{line_no}: row is not an object")
            rows.append(row)
    return rows


def uint(value, bits):
    return type(value) is int and 0 <= value < (1 << bits)


def file_sha256(path: Path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _stamp(row, name):
    stamp = row.get(name)
    if not isinstance(stamp, dict):
        raise SyncAuditError(f"missing {name} monotonic/realtime cross-stamp")
    lo, real, hi = (stamp.get(k) for k in ("mono_before_ns", "realtime_ns", "mono_after_ns"))
    if not all(uint(v, 64) for v in (lo, real, hi)) or not lo <= hi:
        raise SyncAuditError(f"invalid {name} cross-stamp")
    return stamp


def validate_marker_rows(rows, expected_boot, expected_session):
    counts = {phase: Counter() for phase in PHASES}
    accepted = []
    phase_order = {phase: i for i, phase in enumerate(PHASES)}
    last_phase = -1
    seen = set()
    for index, row in enumerate(rows):
        phase, status = row.get("phase"), row.get("status")
        if phase not in PHASES:
            continue
        counts[phase][status or "missing"] += 1
        if phase_order[phase] < last_phase:
            raise SyncAuditError("marker phases are not ordered before/during/after")
        last_phase = phase_order[phase]
        if status != "ok":
            continue
        event = row.get("event")
        if not isinstance(event, dict) or event.get("event") != "SYNC_MARK":
            raise SyncAuditError(f"accepted marker row {index} lacks SYNC_MARK event")
        for key, bits in (("marker", 32), ("radio", 8), ("boot", 32), ("session", 32),
                          ("rf_session", 32), ("sys_time", 40), ("esp_before_us", 64),
                          ("esp_after_us", 64), ("send_mono_ns", 64), ("recv_mono_ns", 64)):
            if not uint(row.get(key), bits):
                raise SyncAuditError(f"accepted marker row {index}: invalid {key}")
        if row["radio"] not in (0, 1) or row["marker"] == 0 or row["boot"] != expected_boot:
            raise SyncAuditError(f"accepted marker row {index}: wrong radio/marker/boot")
        if row["rf_session"] != expected_session:
            raise SyncAuditError(f"accepted marker row {index}: paired RF session mismatch")
        if row["recv_mono_ns"] <= row["send_mono_ns"]:
            raise SyncAuditError(f"accepted marker row {index}: nonpositive USB interval")
        if row["recv_mono_ns"] - row["send_mono_ns"] >= 500_000_000:
            raise SyncAuditError(f"accepted marker row {index}: exceeds marker timeout")
        if row["esp_after_us"] < row["esp_before_us"]:
            raise SyncAuditError(f"accepted marker row {index}: invalid ESP sampling bracket")
        _stamp(row, "send_clock")
        _stamp(row, "recv_clock")
        request_identity = f"{row['marker']} {'AB'[row['radio']]}"
        requests = {f"SYNC_MARK {request_identity}"}
        if row.get("timing_protocol") == "usb_residence_v1":
            requests.add(f"SYNC_MARK2 {request_identity}")
        if event.get("role") != "tag" or row.get("request_ascii") not in requests:
            raise SyncAuditError(f"accepted marker row {index}: request identity mismatch")
        for key in ("marker", "radio", "boot", "session", "sys_time", "esp_before_us", "esp_after_us"):
            if event.get(key) != row[key]:
                raise SyncAuditError(f"accepted marker row {index}: event {key} differs from envelope")
        if row.get("timing_protocol") is not None:
            if row["timing_protocol"] != "usb_residence_v1" or type(row.get("first_wire_validated")) is not bool:
                raise SyncAuditError(f"accepted marker row {index}: invalid timing protocol")
            for key in ("esp_rx_us", "esp_tx_us"):
                if not uint(row.get(key), 64) or event.get(key) != row[key]:
                    raise SyncAuditError(f"accepted marker row {index}: invalid {key}")
            if not uint(row.get("validated_mono_ns"), 64) or not (
                row["esp_rx_us"] <= row["esp_before_us"] <= row["esp_after_us"] <= row["esp_tx_us"]
                and row["recv_mono_ns"] <= row["validated_mono_ns"]
            ):
                raise SyncAuditError(f"accepted marker row {index}: invalid causal ordering")
        expected_active = phase == "during"
        if event.get("active") is not expected_active:
            raise SyncAuditError(f"accepted marker row {index}: active flag disagrees with phase")
        if phase == "during":
            trigger = row.get("trigger_txn")
            if (not uint(trigger, 32) or not uint(event.get("txn"), 32)
                    or event["txn"] <= trigger):
                raise SyncAuditError(f"accepted marker row {index}: missing active transaction trigger")
        elif row.get("trigger_txn") is not None:
            raise SyncAuditError(f"accepted marker row {index}: trigger txn outside active phase")
        if phase in ("during", "after") and row["session"] != expected_session:
            raise SyncAuditError(f"accepted marker row {index}: board session mismatch")
        key = row["marker"]
        if key in seen:
            raise SyncAuditError(f"duplicate marker key {key}")
        seen.add(key)
        row = dict(row)
        row["_row_index"] = index
        accepted.append(row)
    if not accepted:
        raise SyncAuditError("no accepted SYNC_MARK rows")
    if {r["phase"] for r in accepted} != set(PHASES):
        raise SyncAuditError("accepted marker samples do not cover before/during/after")
    return accepted, {phase: dict(counts[phase]) for phase in PHASES}


def sample_bracket(row):
    lo, hi = row["send_mono_ns"], row["recv_mono_ns"]
    if row.get("timing_protocol") == "usb_residence_v1":
        # UART newline acceptance is after ingress. Writer timestamp is before
        # first-byte dispatch. The Pi reads after the last validated marker byte.
        # Preserve integer endpoints and widen for the ESP timer's whole µs.
        lo += int(ESP_NS_PER_US_LOWER * max(0, row["esp_before_us"] - row["esp_rx_us"] - 1))
        hi -= int(ESP_NS_PER_US_LOWER * max(0, row["esp_tx_us"] - row["esp_after_us"] - 1))
        if lo > hi:
            raise SyncAuditError("ESP residence exceeds the measured USB interval")
    return lo, hi


def verify_marker_wire(rows, rfb_path, uart_path):
    compact = {row["sequence"]: row for row in rows if row.get("timing_protocol")}
    if not compact:
        return
    if len(compact) != sum(bool(row.get("timing_protocol")) for row in rows):
        raise SyncAuditError("duplicate compact marker sequence")
    pending = compact.copy()
    for packet in read_file(rfb_path):
        if packet.sequence not in pending or packet.kind != 1 or packet.meta.get("event") != "SYNC_MARK":
            continue
        row = pending.pop(packet.sequence)
        expected = {"event": "SYNC_MARK", "role": "tag",
                    **{short: row["event"][key] for short, key in MARK_FIELDS.items()}}
        if packet.meta != expected:
            raise SyncAuditError(f"compact marker {row['marker']} differs from raw RFB8")
    if pending:
        raise SyncAuditError("compact markers missing from raw RFB8")
    if any(row.get("timing_token_validated") for row in compact.values()):
        import mmap

        with uart_path.open("rb") as uart, mmap.mmap(uart.fileno(), 0, access=mmap.ACCESS_READ) as wire:
            for seq, row in compact.items():
                if not row.get("timing_token_validated"):
                    continue
                token = SYNC_TOKEN.pack(SYNC_MAGIC, seq, row["marker"], row["esp_tx_us"], 0)[:-4]
                token += zlib.crc32(token).to_bytes(4, "little")
                if wire.find(token) < 0:
                    raise SyncAuditError(f"earliest token for marker {row['marker']} missing from raw UART")


def unwrap_clock_rows(rows):
    """Unwrap DW40 using monotonic host intervals only to resolve wraps."""
    ordered = sorted(rows, key=lambda r: (r["send_mono_ns"], r["recv_mono_ns"]))
    unwrapped = []
    prev_raw = prev_host = None
    acc = 0
    for row in ordered:
        raw = row["sys_time"]
        lo, hi = sample_bracket(row)
        host = (lo + hi) / 2.0
        if prev_raw is None:
            acc = raw
        else:
            dt_ns = host - prev_host
            if dt_ns <= 0:
                raise SyncAuditError("nonchronological marker host times")
            raw_delta = (raw - prev_raw) & (MOD40 - 1)
            expected_ticks = dt_ns / TICK_NS
            wraps = round((expected_ticks - raw_delta) / MOD40)
            delta = raw_delta + wraps * MOD40
            if not 0 < delta < HALF40:
                raise SyncAuditError("DW40 order/wrap ambiguous; marker spacing exceeds supported bound")
            if abs(delta * TICK_NS - dt_ns) > max(2_000_000_000.0, dt_ns * 0.01):
                raise SyncAuditError("DW40 progression conflicts with Pi monotonic time")
            acc += delta
        row["_x_ticks"] = float(acc)
        row["_host_mid_ns"] = host
        row["_usb_half_width_ns"] = (hi - lo) / 2.0
        row["_esp_sample_width_ns"] = (row["esp_after_us"] - row["esp_before_us"]) * 1000.0
        prev_raw, prev_host = raw, host
        unwrapped.append(row)
    return unwrapped


def linear_fit(rows):
    if len(rows) < 3:
        raise SyncAuditError("at least three training markers required per radio")
    xs = [r["_x_ticks"] for r in rows]
    ys = [r["_host_mid_ns"] for r in rows]
    mx, my = statistics.fmean(xs), statistics.fmean(ys)
    xx = sum((x - mx) ** 2 for x in xs)
    if xx <= 0:
        raise SyncAuditError("no tag clock leverage in training markers")
    slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / xx
    intercept_at_mean = my
    residuals = [intercept_at_mean + slope * (r["_x_ticks"] - mx) - r["_host_mid_ns"] for r in rows]
    rms = math.sqrt(sum(v * v for v in residuals) / len(residuals))
    ppm = (slope / TICK_NS - 1.0) * 1e6
    return {"mean_x": mx, "mean_ns": my, "slope_ns_per_tick": slope,
            "ppm_vs_nominal": ppm, "training_rms_ns": rms, "samples": len(rows)}


def predict_ns(ticks, model):
    return model["mean_ns"] + model["slope_ns_per_tick"] * (ticks - model["mean_x"])


def fit_tag_radios(rows):
    by_radio = {radio: [] for radio in (0, 1)}
    for row in rows:
        by_radio[row["radio"]].append(row)
    result, models, timeline = {}, {}, {}
    for radio, samples in by_radio.items():
        samples = unwrap_clock_rows(samples)
        phases = {phase: [r for r in samples if r["phase"] == phase] for phase in PHASES}
        holdout_ids, training = set(), []
        for phase in PHASES:
            phase_rows = phases[phase]
            if len(phase_rows) < 5:
                raise SyncAuditError(f"radio {'AB'[radio]} {phase}: need >=5 accepted samples, got {len(phase_rows)}")
            # Predeclared deterministic chronological holdout, separately within each phase.
            held = [r for i, r in enumerate(phase_rows) if i % 5 == 4]
            train = [r for i, r in enumerate(phase_rows) if i % 5 != 4]
            if not held or len(train) < 3:
                raise SyncAuditError(f"radio {'AB'[radio]} {phase}: insufficient independent train/holdout samples")
            holdout_ids.update(r["_row_index"] for r in held)
            training.extend(train)
        model = linear_fit(training)
        models[radio] = model
        phase_metrics = {}
        all_errors = []
        all_bounds = []
        for phase in PHASES:
            held = [r for r in phases[phase] if r["_row_index"] in holdout_ids]
            residuals = []
            bounded = []
            for row in held:
                residual = predict_ns(row["_x_ticks"], model) - row["_host_mid_ns"]
                uncertainty = row["_usb_half_width_ns"]
                if row.get("timing_protocol") is None:
                    uncertainty += row["_esp_sample_width_ns"]
                residuals.append(residual)
                bounded.append(abs(residual) + uncertainty)
            rms = math.sqrt(sum(v*v for v in residuals) / len(residuals))
            phase_bound = max(bounded)
            phase_metrics[phase] = {
                "training_samples": sum(r["phase"] == phase for r in training),
                "heldout_samples": len(held),
                "heldout_rms_ms": rms / 1e6,
                "heldout_max_abs_midpoint_error_ms": max(abs(v) for v in residuals) / 1e6,
                "heldout_bounded_worst_case_ms": phase_bound / 1e6,
                "max_usb_round_trip_ms": max(r["recv_mono_ns"] - r["send_mono_ns"] for r in held) / 1e6,
                "max_dw40_read_bracket_us": max(r["_esp_sample_width_ns"] for r in held) / 1000.0,
                "max_asymmetric_sample_interval_ms": max(2*r["_usb_half_width_ns"] for r in held) / 1e6,
                "max_asymmetric_sample_interval_all_valid_ms": max(
                    2*r["_usb_half_width_ns"] for r in phases[phase]) / 1e6,
            }
            all_errors.extend(residuals)
            all_bounds.extend(bounded)
        item = dict(model)
        item["training_rms_ms"] = item.pop("training_rms_ns") / 1e6
        item["heldout_rms_ms"] = math.sqrt(sum(v*v for v in all_errors) / len(all_errors)) / 1e6
        item["heldout_bounded_worst_case_ms"] = max(all_bounds) / 1e6
        item["all_valid_bounded_worst_case_ms"] = max(
            abs(predict_ns(row["_x_ticks"], model) - row["_host_mid_ns"])
            + row["_usb_half_width_ns"]
            + (row["_esp_sample_width_ns"] if row.get("timing_protocol") is None else 0)
            for row in samples
        ) / 1e6
        item["heldout_by_phase"] = phase_metrics
        item["pass_2ms_rms_each_phase"] = all(m["heldout_rms_ms"] <= 2.0 for m in phase_metrics.values())
        item["pass_2ms_bounded_worst_case_each_phase"] = all(
            m["heldout_bounded_worst_case_ms"] <= 2.0 for m in phase_metrics.values())
        result["AB"[radio]] = item
        timeline[radio] = samples
    return result, models, timeline


def all_marker_bounds(tag_models, timeline, wall_width_ns):
    """Constrain every observation with independent neighbors and local rate bounds."""
    result, bounds_at_ticks = {}, {}
    for radio, samples in timeline.items():
        axis = [int(row["_x_ticks"]) for row in samples]
        constraints = [sample_bracket(row) for row in samples]
        model = tag_models[radio]

        def bound_at(x, axis=axis, constraints=constraints):
            # All brackets remain constraints, including broad samples. A
            # sample with wide USB delay gets a tighter bound only if other
            # observed points constrain elapsed time in the same DW clock.
            windows = []
            for source, (lo, hi) in zip(axis, constraints, strict=True):
                elapsed = x - source
                if abs(elapsed) >= DW_TICK_CYCLE // 2:
                    continue
                left, right = time_delta(elapsed)
                windows.append((lo + left, hi + right))
            return intersect(windows, f"tag time {x}")

        out = []
        for x, own, row in zip(axis, constraints, samples, strict=True):
            lo, hi = bound_at(x)
            center = predict_ns(x, model)
            out.append({"marker": row["marker"], "phase": row["phase"],
                        "trigger_txn": row["trigger_txn"], "pi_bounds_ns": [math.floor(lo), math.ceil(hi)],
                        "local_interval_width_ms": (own[1] - own[0]) / 1e6,
                        "bounded_error_ms": (max(abs(center-lo), abs(hi-center)) + wall_width_ns) / 1e6})
        result["AB"[radio]] = {"markers": out,
                              "max_ros_bound_ms": max(v["bounded_error_ms"] for v in out)}
        bounds_at_ticks[radio] = (axis, bound_at)
    return result, bounds_at_ticks


def validate_read_clock(rows, read_log, uart_path):
    """Prove each claimed token read time against the byte offset read ledger."""
    import mmap

    ends, read_times = [], []
    with read_log.open(newline="", encoding="ascii") as stream:
        for row in csv.DictReader(stream):
            offset, length, ready, read = (int(row[k]) for k in
                ("offset", "length", "ready_mono_ns", "read_mono_ns"))
            if offset != (ends[-1] if ends else 0) or length <= 0 or not 0 < ready <= read or (
                    read_times and ready < read_times[-1]):
                raise SyncAuditError("invalid USB read byte coverage or monotonic order")
            ends.append(offset + length)
            read_times.append(read)
    if not ends or ends[-1] != uart_path.stat().st_size:
        raise SyncAuditError("read ledger length differs from raw UART")
    with uart_path.open("rb") as uart, mmap.mmap(uart.fileno(), 0, access=mmap.ACCESS_READ) as wire:
        cursor = 0
        for row in rows:
            if row.get("timing_token_validated") is not True:
                raise SyncAuditError(f"marker {row['marker']}: missing validated timing token")
            token = SYNC_TOKEN.pack(SYNC_MAGIC, row["sequence"], row["marker"], row["esp_tx_us"], 0)[:-4]
            token += zlib.crc32(token).to_bytes(4, "little")
            start = wire.find(token, cursor)
            if start < 0:
                raise SyncAuditError(f"marker {row['marker']}: token absent from chronological raw UART")
            cursor = start + len(token)
            index = bisect_left(ends, cursor)
            if read_times[index] != row["recv_mono_ns"]:
                raise SyncAuditError(f"marker {row['marker']}: timing token read clock mismatch")


def verify_all_markers(rows, accepted, counts, capture_dir, count, strict_input):
    """Check accounting for every issued marker, including failed requests."""
    if not strict_input:
        return False, ["raw USB read-clock evidence absent"]
    problems = []
    for phase, status in counts.items():
        path = capture_dir / f"sync_{phase}.json"
        if not path.exists():
            raise SyncAuditError(f"missing {phase} phase receipt")
        doc = read_json(path)
        phase_rows = [r for r in rows if r.get("phase") == phase]
        actual = Counter(str(r.get("status")) for r in phase_rows)
        if any(r.get("radio") not in (0, 1) for r in phase_rows):
            raise SyncAuditError(f"{phase} marker radio invalid")
        if (doc.get("phase") != phase or doc.get("starts") != len(phase_rows)
                or doc.get("outcomes") != dict(actual)
                or any((doc.get("boot"), doc.get("rf_session")) != (r.get("boot"), r.get("rf_session"))
                       for r in phase_rows)):
            raise SyncAuditError(f"{phase} marker issuance ledger mismatch")
        if status.get("ok", 0) != len(phase_rows):
            problems.append(f"{phase}: failed issued marker(s): {dict(actual)}")
    known = {}
    for row in rows:
        marker = row.get("marker")
        if not uint(marker, 32) or marker == 0 or marker in known:
            raise SyncAuditError("invalid or duplicate issued marker")
        known[marker] = row
    seen = set()
    for packet in read_file(capture_dir / "tag.rfb8"):
        event = packet.meta
        if packet.kind != 1 or event.get("event") not in {"SYNC_MARK", "SYNC_MARK_REJECT"}:
            continue
        marker = event.get("m", event.get("marker"))
        row = known.get(marker)
        if (row is None or marker in seen or row.get("sequence") != packet.sequence
                or row.get("event", {}).get("event") != event.get("event")):
            raise SyncAuditError("canonical marker accounting mismatch")
        seen.add(marker)
    if seen != {m for m, row in known.items() if "event" in row}:
        raise SyncAuditError("issued marker ledger claims a response absent from RFB8")
    for prior, current in zip(accepted, accepted[1:]):
        if not prior["send_mono_ns"] < prior["recv_mono_ns"] <= prior["validated_mono_ns"] <= current["send_mono_ns"]:
            raise SyncAuditError("marker send/read/validation order is inconsistent")
    for radio in (0, 1):
        triggers = [row["trigger_txn"] for row in accepted if row["phase"] == "during" and row["radio"] == radio]
        if not triggers or min(triggers) > 5 or max(triggers) < count - 12:
            problems.append(f"radio {'AB'[radio]}: early or late RF marker coverage missing")
    return not problems, problems


def ros_clock_metrics(ros_doc, ros_rf_doc, rf_session):
    if ros_doc.get("clock_domain") != "ROS_TIME_SYSTEM_WALL":
        raise SyncAuditError("ROS clock domain not proven as system wall time")
    if ros_doc.get("driver_use_sim_time") is not False or ros_doc.get("recorder_use_sim_time") is not False:
        raise SyncAuditError("ROS driver/recorder use_sim_time is not false")
    if ros_doc.get("publisher_nodes") != {topic: [publisher] for topic, publisher in EXPECTED_PUBLISHERS.items()}:
        raise SyncAuditError("ROS topic publisher nodes differ from the expected active drivers")
    for driver, text in ros_doc.get("driver_parameter_output", {}).items():
        if text != "Boolean value is: False":
            raise SyncAuditError(f"ROS sim-time parameter not confirmed false for {driver}")
    if set(ros_doc.get("driver_parameter_output", {})) != set(EXPECTED_PUBLISHERS.values()):
        raise SyncAuditError("missing ROS driver use_sim_time readback")
    if ros_rf_doc.get("stationary_ros_capture_overlaps_rf_host_observations") is not True:
        raise SyncAuditError("ROS bag/RF host-time overlap audit failed")
    if ros_rf_doc.get("observed_rf_session") != rf_session:
        raise SyncAuditError("ROS overlap receipt belongs to a different RF session")
    checks = ros_doc.get("topic_header_clock_checks")
    if not isinstance(checks, dict):
        raise SyncAuditError("missing ROS topic header clock checks")
    topics = {}
    all_clock_offsets, all_clock_bounds, all_header_lags = [], [], []
    for topic, publisher in EXPECTED_PUBLISHERS.items():
        samples = checks.get(topic)
        if not isinstance(samples, list) or len(samples) < 5:
            raise SyncAuditError(f"{topic}: fewer than five ROS clock/header samples")
        offsets, bounds, lags, stamps = [], [], [], []
        for row in samples:
            stamp, ros_now = row.get("stamp_ns"), row.get("ros_clock_ns")
            before, after = row.get("before"), row.get("after")
            if not uint(stamp, 64) or not uint(ros_now, 64) or not isinstance(before, dict) or not isinstance(after, dict):
                raise SyncAuditError(f"{topic}: malformed ROS clock sample")
            for obj in (before, after):
                _stamp({"sample": obj}, "sample")
            wall_lo, wall_hi = before["realtime_ns"], after["realtime_ns"]
            if not wall_lo <= ros_now <= wall_hi or stamp > wall_hi or stamp <= 0:
                raise SyncAuditError(f"{topic}: ROS time/header escaped callback clock bracket")
            bracket = max(0, wall_hi - wall_lo)
            offset = ros_now - (wall_lo + wall_hi) / 2.0
            offsets.append(offset)
            bounds.append(abs(offset) + bracket / 2.0)
            lags.append(ros_now - stamp)
            stamps.append(stamp)
            for obj in (before, after):
                mid_mono = (obj["mono_before_ns"] + obj["mono_after_ns"]) / 2.0
                all_clock_offsets.append(obj["realtime_ns"] - mid_mono)
                all_clock_bounds.append((obj["mono_after_ns"] - obj["mono_before_ns"]) / 2.0)
        if any(b <= a for a, b in zip(stamps, stamps[1:])) or any(lag < 0 for lag in lags):
            raise SyncAuditError(f"{topic}: nonmonotone headers or negative callback lag")
        topics[topic] = {
            "samples": len(samples), "header_to_ros_callback_lag_min_ms": min(lags) / 1e6,
            "header_to_ros_callback_lag_max_ms": max(lags) / 1e6,
            "ros_clock_to_pi_realtime_bracket_bound_max_ms": max(bounds) / 1e6,
            "ros_clock_offset_midpoint_span_ms": (max(offsets) - min(offsets)) / 1e6,
        }
    mono_to_real_span_ns = max(all_clock_offsets) - min(all_clock_offsets)
    clock_bracket_ns = max(all_clock_bounds)
    ros_mapping_bound_ns = mono_to_real_span_ns + clock_bracket_ns
    return {
        "clock_domain": "ROS_TIME_SYSTEM_WALL", "topics": topics,
        "pi_monotonic_to_realtime_offset_span_ms": mono_to_real_span_ns / 1e6,
        "max_pi_clock_read_half_bracket_ms": clock_bracket_ns / 1e6,
        "observed_mono_to_realtime_mapping_bound_ms": ros_mapping_bound_ns / 1e6,
        "header_lag_is_reported_separately_not_added_to_clock_coordinate_error": True,
        "note": "ROS clock evidence validates clock coordinate; header-to-callback lag is message age, not RF propagation.",
    }


def load_rf_jsonl(capture_dir, receipt):
    rf_rows = {}
    decoder_stats = {}
    for role in ("anchor", "tag"):
        rows = read_jsonl(capture_dir / f"{role}.jsonl")
        measurement_rows = [row for row in rows if row.get("schema") == "dual8.record.v1" and row.get("role") == role]
        rfb_path = capture_dir / f"{role}.rfb8"
        decoder = Decoder()
        records = []
        for packet in read_file(rfb_path, decoder):
            if packet.kind != 2:
                continue
            if packet.meta.get("session") != receipt["session"] or not cir_payload_integrity(packet.meta, packet.raw):
                raise SyncAuditError(f"{role}: invalid RFB8 measurement session or CIR")
            records.append(packet.meta)
        decoder_stats[role] = decoder.statistics()
        if any(decoder_stats[role].get(k, 0) for k in ("crc_errors", "schema_errors", "sequence_gap_events", "trailing_bytes")):
            raise SyncAuditError(f"{role}: RFB8 decoder integrity error {decoder_stats[role]}")
        by_txn_json = {row["txn"]: row for row in measurement_rows if row.get("session") == receipt["session"]}
        by_txn_rfb = {row["txn"]: row for row in records}
        if len(by_txn_json) != len(measurement_rows) or len(by_txn_rfb) != len(records):
            raise SyncAuditError(f"{role}: duplicate measurement transaction in RF input")
        if set(by_txn_json) != set(by_txn_rfb):
            raise SyncAuditError(f"{role}: JSONL and RFB8 transaction sets differ")
        for txn, jrow in by_txn_json.items():
            if jrow != by_txn_rfb[txn]:
                raise SyncAuditError(f"{role} txn {txn}: JSONL/RFB8 metadata mismatch")
        rf_rows[role] = by_txn_json
    identities = {role: receipt[f"{role}_identity"] for role in ("tag", "anchor")}
    audit = verify_capture(
        session=receipt["session"], count=receipt["requested_count"],
        stage=receipt["stage"], period_us=receipt["period_us"],
        identities=identities,
        records={role: [dict(row, _raw_integrity_verified=True) for row in rows.values()]
                 for role, rows in rf_rows.items()},
        stats={role: receipt[f"{role}_capture"] for role in ("tag", "anchor")},
    )
    if not audit.passed:
        raise SyncAuditError(f"RFB8 paired capture audit failed: {audit.problems}")
    return rf_rows, decoder_stats, audit


def match_anchor_poll_frames(records, receipt):
    anchors, tags = records["anchor"], records["tag"]
    session = receipt["session"]
    count = receipt["requested_count"]
    pairs = []
    missing = []
    for txn in range(count):
        a, t = anchors.get(txn), tags.get(txn)
        if a is None or t is None:
            missing.append(txn)
            continue
        identity = (a.get("session") == t.get("session") == session
                    and a.get("txn") == t.get("txn") == txn
                    and a.get("boot") == t.get("peer_boot") == receipt["anchor_identity"]["boot"]
                    and a.get("peer_boot") == t.get("boot") == receipt["tag_identity"]["boot"]
                    and a.get("config") == t.get("config") == receipt["tag_identity"]["config_id"])
        frames = a.get("frames")
        tx = a.get("tx")
        if not identity or not isinstance(frames, list) or not frames or not isinstance(tx, list):
            missing.append(txn)
            continue
        try:
            anchor_air = bytes.fromhex(frames[0])
        except (TypeError, ValueError):
            missing.append(txn)
            continue
        initial_tick = a.get("initial_poll_tx")
        chosen_tick = tx[0].get("actual") if tx else None
        if (len(anchor_air) != 96 or not uint(initial_tick, 40) or not uint(chosen_tick, 40)
                or tx[0].get("planned") != chosen_tick
                or tx[0].get("ok") is not True or tx[0].get("type") != 1
                or int.from_bytes(anchor_air[32:37], "little") != chosen_tick):
            missing.append(txn)
            continue
        polls = t.get("poll_rx")
        if not isinstance(polls, list):
            missing.append(txn)
            continue
        per_radio = {}
        for radio in (0, 1):
            candidates = [r for r in polls if r.get("radio") == radio and r.get("type") == 1]
            hit = next((r for r in candidates if r.get("ok") is True and r.get("lde") is True
                        and isinstance(r.get("air"), str)
                        and bytes.fromhex(r["air"]) == anchor_air), None)
            if hit is None or not uint(hit.get("hw"), 40):
                break
            per_radio[radio] = hit
        if len(per_radio) != 2:
            missing.append(txn)
            continue
        pairs.append({"txn": txn, "anchor_tx40": chosen_tick, "retry": bool(t.get("p1_retry")),
                      "anchor_poll_frame_sha256": hashlib.sha256(anchor_air).hexdigest(),
                      "tag_rx40": {"A": per_radio[0]["hw"], "B": per_radio[1]["hw"]},
                      "full_frame_match": True})
    if missing:
        raise SyncAuditError(f"exact anchor POLL frame missing/mismatched for {len(missing)} txn(s): {missing[:12]}")
    if len(pairs) != count:
        raise SyncAuditError(f"exact anchor POLL match count {len(pairs)}/{count}")
    return pairs


def validate_active_gaps(markers, tag_records):
    for row in markers:
        if row["phase"] != "during":
            continue
        next_txn = row["event"]["txn"]
        last = tag_records.get(next_txn - 1)
        following = tag_records.get(next_txn)
        if (last is None or following is None
                or not last["end_us"] <= row["esp_before_us"] <= row["esp_after_us"] < following["begin_us"]):
            raise SyncAuditError(f"marker {row['marker']} escaped its observed RF gap")


def fit_anchor_rf_bridge(pairs, tag_models, rf_host_interval):
    """Cross-fit anchor TX to tag RX host time; propagation remains in the offset."""
    result = {}
    for radio, name in ((0, "A"), (1, "B")):
        observations = []
        model = tag_models[radio]
        for pair in pairs:
            tag_tick = pair["tag_rx40"][name]
            observations.append((pair["txn"], pair["anchor_tx40"], tag_tick))
        anchor_x = [observations[0][1]]
        tag_unwrapped = [observations[0][2]]
        for prev, cur in zip(observations, observations[1:]):
            da = (cur[1] - prev[1]) & (MOD40 - 1)
            dt = (cur[2] - prev[2]) & (MOD40 - 1)
            if not 0 < da < HALF40 or not 0 < dt < HALF40:
                raise SyncAuditError(f"anchor/tag radio {name}: RF clock wrap or order ambiguous")
            anchor_x.append(anchor_x[-1] + da)
            tag_unwrapped.append(tag_unwrapped[-1] + dt)
        first_host = rf_host_interval[0]
        first_time = predict_ns(tag_unwrapped[0], model)
        cycle_ns = model["slope_ns_per_tick"] * MOD40
        if not 0.99 * MOD40 * TICK_NS < cycle_ns < 1.01 * MOD40 * TICK_NS:
            raise SyncAuditError(f"tag {name}: unsupported clock fit slope")
        nearest = round((first_host - first_time) / cycle_ns)
        target_tick = tag_unwrapped[0] + nearest * MOD40
        # This coarse check only selects a wrap. RF receipt occurs after the
        # transaction and must agree within one second at both endpoints.
        shift = target_tick - tag_unwrapped[0]
        if any(not -1_000_000 <= arrival - predict_ns(tick + shift, model) <= 1_000_000_000
               for arrival, tick in zip(rf_host_interval, (tag_unwrapped[0], tag_unwrapped[-1]))):
            raise SyncAuditError(f"tag {name}: RF/marker clock epoch cannot be bound")
        observations_fit = []
        for index, (txn, _a40, _t40) in enumerate(observations):
            tag_tick = tag_unwrapped[index] + shift
            host_rx = predict_ns(tag_tick, model)
            observations_fit.append({"txn": txn, "anchor_x": float(anchor_x[index]), "host_rx_ns": host_rx})
        train = [r for r in observations_fit if r["txn"] % 5 != 4]
        held = [r for r in observations_fit if r["txn"] % 5 == 4]
        if len(train) < 3 or not held:
            raise SyncAuditError(f"anchor RF bridge radio {name}: insufficient train/holdout transactions")
        mx = statistics.fmean(r["anchor_x"] for r in train)
        my = statistics.fmean(r["host_rx_ns"] for r in train)
        xx = sum((r["anchor_x"] - mx) ** 2 for r in train)
        if xx <= 0:
            raise SyncAuditError(f"anchor RF bridge radio {name}: no clock leverage")
        slope = sum((r["anchor_x"] - mx) * (r["host_rx_ns"] - my) for r in train) / xx
        errors = [my + slope * (r["anchor_x"] - mx) - r["host_rx_ns"] for r in held]
        rms = math.sqrt(sum(v*v for v in errors) / len(errors))
        result[name] = {
            "matched_frames": len(pairs), "training_transactions": len(train),
            "heldout_transactions": len(held), "heldout_rms_ms": rms / 1e6,
            "heldout_max_abs_residual_ms": max(abs(v) for v in errors) / 1e6,
            "interpretation": "anchor TX mapped to tag RX Pi time; constant RF propagation and RX event delay remain in offset",
            "absolute_tx_offset_certified": False,
        }
    return result


def build_verdict(args):
    capture_dir = args.capture_dir
    receipt_path = capture_dir / "capture_receipt.json"
    receipt = read_json(receipt_path)
    if receipt.get("pass") is not True or receipt.get("stage") != 6:
        raise SyncAuditError("RF capture receipt is not a passing Stage 6 capture")
    session, count = receipt.get("session"), receipt.get("requested_count")
    if not uint(session, 32) or session == 0 or not uint(count, 32) or count < 10:
        raise SyncAuditError("invalid RF session/count")
    if receipt.get("period_us") != 200000 or receipt.get("baud") != 2000000:
        raise SyncAuditError("RF capture is not Stage 6 200ms/2Mbps")
    # Verify captured file custody before decoding or matching.
    file_hashes = receipt.get("file_sha256")
    if not isinstance(file_hashes, dict):
        raise SyncAuditError("capture receipt has no file SHA-256 map")
    input_hashes = {}
    for name in ("anchor.rfb8", "tag.rfb8", "anchor.jsonl", "tag.jsonl"):
        path = capture_dir / name
        expected = file_hashes.get(name)
        if not path.is_file() or not isinstance(expected, str) or file_sha256(path) != expected:
            raise SyncAuditError(f"capture hash mismatch or missing: {name}")
        input_hashes[name] = expected
    sync_rows = read_jsonl(args.sync_markers)
    accepted, marker_counts = validate_marker_rows(sync_rows, receipt["tag_identity"]["boot"], session)
    if any(row.get("timing_protocol") for row in accepted):
        uart_path = capture_dir / "tag.uart"
        if file_sha256(uart_path) != file_hashes.get("tag.uart"):
            raise SyncAuditError("tag UART hash mismatch")
        input_hashes["tag.uart"] = file_hashes["tag.uart"]
        verify_marker_wire(accepted, capture_dir / "tag.rfb8", uart_path)
    tag_report, tag_models, timeline = fit_tag_radios(accepted)
    ros_doc, overlap = read_json(args.ros_clock_check), read_json(args.ros_rf_check)
    pi_boot = ros_doc.get("pi_boot_id")
    if (not pi_boot or overlap.get("pi_boot_id") != pi_boot
            or any(row.get("pi_boot_id") != pi_boot for row in accepted)):
        raise SyncAuditError("USB and ROS observations do not share a proven Pi boot")
    rf_interval = overlap.get("rf_host_observation_monotonic_ns")
    if (not isinstance(rf_interval, list) or len(rf_interval) != 2
            or not all(uint(t, 64) for t in rf_interval) or rf_interval[1] <= rf_interval[0]
            or overlap.get("observed_tag_boot") != receipt["tag_identity"]["boot"]
            or overlap.get("observed_rf_records") != count):
        raise SyncAuditError("ROS overlap does not describe this RF capture")
    records, decoder_stats, audit = load_rf_jsonl(capture_dir, receipt)
    validate_active_gaps(accepted, records["tag"])
    pairs = match_anchor_poll_frames(records, receipt)
    anchor_bridge = fit_anchor_rf_bridge(pairs, tag_models, rf_interval)
    ros = ros_clock_metrics(ros_doc, overlap, session)
    tag_ok = all(v["pass_2ms_rms_each_phase"] and v["pass_2ms_bounded_worst_case_each_phase"] for v in tag_report.values())
    ros_map_bound = ros["observed_mono_to_realtime_mapping_bound_ms"]
    usb_bound = max(v["heldout_bounded_worst_case_ms"] for v in tag_report.values())
    stamps = [row[key] for row in accepted for key in ("send_clock", "recv_clock")]
    stamps += [row[key] for rows in ros_doc["topic_header_clock_checks"].values()
               for row in rows for key in ("before", "after")]
    offset_low = min(s["realtime_ns"] - s["mono_after_ns"] for s in stamps)
    offset_high = max(s["realtime_ns"] - s["mono_before_ns"] for s in stamps)
    observed_wall_bound = max(ros_map_bound, (offset_high - offset_low) / 1e6)
    combined_observed_bound = usb_bound + observed_wall_bound
    read_clock_log = getattr(args, "usb_read_clock", None)
    physical = "HOLD_RAW_READ_CLOCK_UNAVAILABLE"
    anchor_intervals = None
    all_marker_intervals = None
    strict_problems = []
    if read_clock_log:
        input_hashes["usb_reads.csv"] = file_sha256(read_clock_log)
        input_hashes.update({f"sync_{phase}.json": file_sha256(capture_dir / f"sync_{phase}.json")
                             for phase in PHASES})
        validate_read_clock(accepted, read_clock_log, capture_dir / "tag.uart")
        accounting_ok, strict_problems = verify_all_markers(
            sync_rows, accepted, marker_counts, capture_dir, count, True)
        all_marker_intervals, windows = all_marker_bounds(
            tag_models, timeline, offset_high - offset_low)

        def tag_bounds(radio, raw, txn):
            axis, bound_at = windows[radio]
            model = tag_models[radio]
            expected_mono = rf_interval[0] + txn * receipt["period_us"] * 1000
            coarse_tick = model["mean_x"] + (expected_mono - model["mean_ns"]) / model["slope_ns_per_tick"]
            x = raw + round((coarse_tick - raw) / DW_TICK_CYCLE) * DW_TICK_CYCLE
            if min(abs(x - known) for known in axis) >= DW_TICK_CYCLE // 2:
                raise SyncAuditError("ambiguous RF epoch")
            if not -1e6 <= expected_mono - predict_ns(x, model) <= 1e9:
                raise SyncAuditError("RF event outside expected tag clock epoch")
            return bound_at(x)

        anchor_intervals = bound_anchor_transmissions(
            pairs, records["anchor"], records["tag"], tag_bounds, (offset_low, offset_high))
        if anchor_intervals["max_ros_half_width_ms"] > 2:
            strict_problems.append("anchor TX uncertainty exceeds 2 ms")
        if any(item["max_ros_bound_ms"] > 2 for item in all_marker_intervals.values()) or (
                not tag_ok or combined_observed_bound > 2):
            strict_problems.append("tag marker uncertainty or held-out RMS exceeds 2 ms")
        all_tx = [event for row in anchor_intervals["transactions"] for event in row["events"].values()]
        span = [min(event["ros_bounds_ns"][0] for event in all_tx),
                max(event["ros_bounds_ns"][1] for event in all_tx)]
        anchor_intervals["all_events_ros_span_ns"] = span
        headers = overlap.get("ros_topics", {})
        for topic in EXPECTED_PUBLISHERS:
            window = headers.get(topic, {}).get("header_realtime", {})
            if not window.get("first_ns", 1 << 63) <= span[0] <= span[1] <= window.get("last_ns", 0):
                strict_problems.append(f"{topic}: ROS header interval does not cover actual RF TX")
        if not accounting_ok or strict_problems:
            physical = "HOLD_STRICT_TIMING_GATE"
        else:
            physical = "DW_TX_TO_ROS_BOUNDED"
    return {
        "status": "PHYSICAL_PASS" if physical == "DW_TX_TO_ROS_BOUNDED" else "PHYSICAL_HOLD",
        "strict_timing_problems": strict_problems,
        "all_marker_bound": all_marker_intervals,
        "anchor_tx_bound": anchor_intervals,
        "question": "G12 tag SYS_TIME to Pi/ROS clock and anchor POLL TX/RX bridge",
        "rf_session": session, "requested_transactions": count,
        "contract": {"max_heldout_rms_ms_each_tag_radio_phase": 2.0,
                     "max_bounded_usb_plus_ros_uncertainty_ms": 2.0,
                     "esp_timer_lower_relative_rate": ESP_NS_PER_US_LOWER / 1000.0,
                     "heldout_policy": "chronological index modulo 5, held out separately within before/during/after for each tag radio",
                     "coarse_wrap_policy": "Pi monotonic send/receive bracket resolves DW40 wrap; no extrapolation claim"},
        "marker_status_counts": marker_counts,
        "tag_radio_models": tag_report,
        "ros_clock": ros,
        "usb_ros_uncertainty": {
            "tag_usb_heldout_bounded_worst_case_ms_max": usb_bound,
            "ros_monotonic_to_system_wall_observed_bound_ms": ros_map_bound,
            "usb_and_ros_combined_wall_offset_envelope_ms": observed_wall_bound,
            "sum_bound_ms": combined_observed_bound,
            "sum_bound_all_valid_samples_ms": max(v["all_valid_bounded_worst_case_ms"]
                                                  for v in tag_report.values()) + observed_wall_bound,
            "under_2ms": combined_observed_bound <= 2.0,
        },
        "rf_pair_audit": {
            "capture_audit_pass": audit.passed,
            "capture_audit_problems": audit.problems,
            "capture_transactions": count,
            "exact_full_anchor_poll_frame_matches": len(pairs),
            "tag_A_rx_observations": len(pairs), "tag_B_rx_observations": len(pairs),
            "decoder_stats": decoder_stats,
            "anchor_clock_bridge": anchor_bridge,
            "propagation_upper_bound_ns": None,
            "absolute_anchor_tx_to_ros_alignment": physical,
        },
        "claims": {
            "tag_A_B_sys_time_to_pi_clock": "HELDOUT_VALIDATED" if tag_ok and combined_observed_bound <= 2.0 else "HOLD_OVER_2MS_OR_INCOMPLETE",
            "ros_clock_domain": "SYSTEM_WALL_VERIFIED_BY_INPUT_PROOF",
            "anchor_tx_absolute_time": physical,
            "same_event_rf_match": "FULL_FRAME_IDENTITY_CONFIRMED" if len(pairs) == count else "HOLD",
            "absolute_range_accuracy": "NOT_ESTABLISHED",
        },
        "input_sha256": {**input_hashes,
                         "capture_receipt.json": file_sha256(receipt_path),
                         "sync_markers.jsonl": file_sha256(args.sync_markers),
                         "ros_clock_check.json": file_sha256(args.ros_clock_check),
                         "ros_rf_time_check.json": file_sha256(args.ros_rf_check)},
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sync-markers", type=Path, required=True, help="Pi pi_sync.py sync_markers.jsonl")
    parser.add_argument("--capture-dir", type=Path, required=True, help="passing Stage 6 RF capture directory")
    parser.add_argument("--ros-clock-check", type=Path, required=True, help="pi_sync.py ros_clock_check.json")
    parser.add_argument("--ros-rf-check", type=Path, required=True, help="read-only ROS bag/RF overlap audit JSON")
    parser.add_argument("--usb-read-clock", type=Path, help="Pi byte offset and syscall timestamp ledger")
    parser.add_argument("--out", type=Path, required=True, help="new verdict JSON path; never overwritten")
    args = parser.parse_args(argv)
    try:
        if args.out.exists():
            raise SyncAuditError("output exists; refusing overwrite")
        verdict = build_verdict(args)
        args.out.parent.mkdir(parents=True, exist_ok=True)
        with args.out.open("x", encoding="utf-8") as stream:
            json.dump(verdict, stream, indent=2, ensure_ascii=False)
            stream.write("\n")
        print(json.dumps(verdict, indent=2, ensure_ascii=False))
        return 0 if verdict["status"] == "PHYSICAL_PASS" else 2
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.error(f"SYNC_HOLD: {exc}")


if __name__ == "__main__":
    raise SystemExit(main())
