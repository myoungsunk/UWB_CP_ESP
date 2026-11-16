#!/usr/bin/env python3
"""Replay verified G12 RF events against virtual odom/IMU at real ROS stamps."""
import argparse
import csv
import json
import math
from bisect import bisect_right
from pathlib import Path

from verify_sync import SyncAuditError, file_sha256, load_rf_jsonl, read_json

SPEED = 0.2
TURN_RATE = math.pi / 4
TURN_START = 5.0
TURN_END = 7.0
LIMIT_NS = 2_000_000


def trajectory(t):
    """Drive 1 m, turn in place 90 degrees, then drive along +y."""
    x = SPEED * min(max(0.0, t), TURN_START)
    y = SPEED * max(0.0, t - TURN_END)
    yaw = TURN_RATE * max(0.0, min(t, TURN_END) - TURN_START)
    return x, y, yaw


def read_stamps(path):
    with path.open(newline="", encoding="utf-8") as stream:
        stamps = [int(row["ros_ns"]) for row in csv.DictReader(stream)]
    if len(stamps) < 2 or any(b <= a for a, b in zip(stamps, stamps[1:])):
        raise SyncAuditError(f"invalid ROS header sample ordering in {path}")
    return stamps


def bracket(stamps, lo, hi):
    if not stamps[0] <= lo <= hi < stamps[-1]:
        raise SyncAuditError("virtual trajectory does not bracket RF")
    left, right = bisect_right(stamps, lo) - 1, bisect_right(stamps, hi)
    return left, right


def interpolate(stamps, poses, stamp):
    left, right = bracket(stamps, stamp, stamp)
    frac = (stamp - stamps[left]) / (stamps[right] - stamps[left])
    return tuple(a + frac * (b - a) for a, b in zip(poses[left], poses[right], strict=True))


def export_virtual_trajectory(path, topic, stamps, poses, origin):
    with path.open("x", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        if topic == "odom":
            writer.writerow(("ros_ns", "virtual_x_m", "virtual_y_m", "virtual_yaw_rad"))
            writer.writerows((stamp, *pose) for stamp, pose in zip(stamps, poses, strict=True))
        else:
            writer.writerow(("ros_ns", "virtual_yaw_rad", "virtual_gyro_z_rad_s"))
            for stamp, pose in zip(stamps, poses, strict=True):
                t = (stamp - origin) / 1e9
                writer.writerow((stamp, pose[0], TURN_RATE if TURN_START <= t < TURN_END else 0))


def replay(capture, verdict_path, ros, out):
    verdict = read_json(verdict_path)
    receipt_file = capture / "capture_receipt.json"
    receipt = read_json(receipt_file)
    session, count = verdict["rf_session"], verdict["requested_transactions"]
    if (verdict["status"] != "PHYSICAL_PASS" or verdict["strict_timing_problems"]
            or (session, count) != (receipt["session"], receipt["requested_count"])
            or count != 72 or receipt["stage6"]["common_axis_and_power"] != {"P1": count, "P2": count}):
        raise SyncAuditError("stationary G12 gate did not pass")
    source_hashes = verdict["input_sha256"]
    for name in ("capture_receipt.json", "anchor.rfb8", "tag.rfb8", "anchor.jsonl", "tag.jsonl"):
        if file_sha256(capture / name) != source_hashes[name]:
            raise SyncAuditError(f"stationary source changed: {name}")
    records, _, _ = load_rf_jsonl(capture, receipt)
    txns = verdict["anchor_tx_bound"]["transactions"]
    if [row["txn"] for row in txns] != list(range(count)):
        raise SyncAuditError("missing or duplicate anchor TX transaction")
    origin = txns[0]["events"]["poll"]["ros_mid_ns"]
    paths = {name: ros / f"{name}.csv" for name in ("odom", "imu")}
    stamps = {name: read_stamps(path) for name, path in paths.items()}
    poses = {}
    for name, stamps_for_topic in stamps.items():
        truth = [trajectory((stamp - origin) / 1e9) for stamp in stamps_for_topic]
        poses[name] = truth if name == "odom" else [(p[2],) for p in truth]
    output_rows, phase_counts, retries = [], {}, []
    for row in txns:
        txn = row["txn"]
        anchor, tag = records["anchor"][txn], records["tag"][txn]
        events = row["events"]
        for label, name, raw_frame in (
            ("POLL", "poll", anchor["frames"][0]),
            ("P1", "p1_repeat_tx" if tag.get("p1_repeat_used") is True else "p1", tag["frames"][1]),
            ("P2", "p2", tag["frames"][2]),
        ):
            air = bytes.fromhex(raw_frame)
            event = events[name]
            tx40 = int.from_bytes(air[32:37] if label == "POLL" else air[47:52], "little")
            if len(air) != 96 or tx40 != event["tx40"] or air[5] != {"POLL": 1, "P1": 4, "P2": 5}[label]:
                raise SyncAuditError(f"txn {txn} {label}: selected RF frame timestamp differs")
            if label != "POLL":
                slot = 0 if label == "P1" else 2
                observations = tag["probe_rx"][slot:slot + 2]
                if len(observations) != 2 or any(
                    rx.get("air") != raw_frame or rx.get("ok") is not True for rx in observations
                ):
                    raise SyncAuditError(f"txn {txn} {label}: selected tag RX frame differs")
            if label == "P2" and tag.get("p2_retry"):
                if event["tx40"] == events["p2_primary_tx"]["tx40"]:
                    raise SyncAuditError("P2 retry reused the primary timestamp")
                retries.append(txn)
            lo, hi = event["ros_bounds_ns"]
            mid = event["ros_mid_ns"]
            if not lo <= mid <= hi or max(mid - lo, hi - mid) > LIMIT_NS:
                raise SyncAuditError("RF event escaped the 2 ms budget")
            for topic in stamps:
                bracket(stamps[topic], lo, hi)
            odom = interpolate(stamps["odom"], poses["odom"], mid)
            imu_yaw, = interpolate(stamps["imu"], poses["imu"], mid)
            t = (mid - origin) / 1e9
            x, y, yaw = trajectory(t)
            phase = "straight_1" if t < TURN_START else "turn" if t < TURN_END else "straight_2"
            phase_counts[phase] = phase_counts.get(phase, 0) + 1
            pos_interp_error = math.hypot(odom[0] - x, odom[1] - y)
            yaw_interp_error = max(abs(odom[2] - yaw), abs(imu_yaw - yaw))
            # Piecewise trajectory is stationary during the turn and speed-
            # bounded globally. This includes any uncertainty crossing a kink.
            radius_s = max(mid - lo, hi - mid) / 1e9
            output_rows.append((txn, label, name, mid, lo, hi, phase, *odom, imu_yaw,
                                pos_interp_error, yaw_interp_error,
                                pos_interp_error + SPEED * radius_s,
                                yaw_interp_error + TURN_RATE * radius_s))
    if len(output_rows) != 3 * count or set(phase_counts) != {"straight_1", "turn", "straight_2"}:
        raise SyncAuditError("virtual run did not cover all events and phases")
    # Deliberate 10 ms shift must escape each verified RF event's 2 ms alignment.
    shifted_rejections = sum(not lo <= mid + 10_000_000 <= hi
                             for _, _, _, mid, lo, hi, *_ in output_rows)
    if shifted_rejections != len(output_rows):
        raise SyncAuditError("10 ms replay mutation went undetected")
    out.mkdir()
    for topic in stamps:
        export_virtual_trajectory(out / f"virtual_{topic}.csv", topic, stamps[topic], poses[topic], origin)
    with (out / "virtual_rf_join.csv").open("x", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(("txn", "frame", "anchor_slot", "ros_mid_ns", "ros_lo_ns", "ros_hi_ns", "phase",
                         "x_m", "y_m", "odom_yaw_rad", "imu_yaw_rad", "pos_interp_error_m",
                         "yaw_interp_error_rad", "pos_max_error_m", "yaw_max_error_rad"))
        writer.writerows(output_rows)
    summary = {
        "status": "PASS_VIRTUAL_REPLAY",
        "rf_session": session, "transactions": count, "events_joined": len(output_rows),
        "virtual_profile": {"speed_m_s": SPEED, "turn_rate_deg_s": math.degrees(TURN_RATE),
                            "turn_window_s": [TURN_START, TURN_END]},
        "events_by_phase": phase_counts, "p2_retry_txns_with_actual_timestamp": retries,
        "max_time_bound_ms": max(max(mid - lo, hi - mid)
                                 for _, _, _, mid, lo, hi, *_ in output_rows) / 1e6,
        "position_error_bound_mm": 1e3 * max(r[-2] for r in output_rows),
        "yaw_error_bound_deg": math.degrees(max(r[-1] for r in output_rows)),
        "deliberately_shifted_10ms_events_rejected": shifted_rejections,
        "physical_motion_actuated": False,
        "inputs_sha256": {"timing_verdict": file_sha256(verdict_path),
                          "capture_receipt": file_sha256(receipt_file),
                          **{name: file_sha256(path) for name, path in paths.items()}},
    }
    with (out / "receipt.json").open("x", encoding="utf-8") as stream:
        json.dump(summary, stream, indent=2)
        stream.write("\n")
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--capture", type=Path, required=True)
    parser.add_argument("--verdict", type=Path, required=True)
    parser.add_argument("--ros-csv", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(replay(args.capture, args.verdict, args.ros_csv, args.out)))


if __name__ == "__main__":
    main()
