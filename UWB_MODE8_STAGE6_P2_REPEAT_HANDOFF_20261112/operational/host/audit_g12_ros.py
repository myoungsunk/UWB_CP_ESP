from collections import Counter
from pathlib import Path
import argparse
import csv
import json
import math
import sqlite3

from nav_msgs.msg import Odometry
from rclpy.serialization import deserialize_message
from sensor_msgs.msg import Imu

parser = argparse.ArgumentParser(description="Validate ROS bag and Pi host RF observation overlap")
parser.add_argument("--ros-dir", type=Path, required=True)
parser.add_argument("--rf-observations", type=Path, required=True)
parser.add_argument("--out", type=Path, required=True)
args = parser.parse_args()
root = args.ros_dir.resolve()
rf = [json.loads(line) for line in args.rf_observations.read_text(encoding="utf-8").splitlines()]
if not rf or [row["txn"] for row in rf] != list(range(len(rf))):
    raise ValueError("Missing, unordered, or duplicated RF host observation")
if len({(r["boot"], r["session"]) for r in rf}) != 1:
    raise ValueError("Mixed RF sessions in the Pi observation")
pi_boot_id = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
if any(r.get("pi_boot_id") != pi_boot_id for r in rf):
    raise ValueError("RF host observations lack the current Pi boot identity")
for key in ("pi_realtime_ns", "pi_mono_ns"):
    if any(a[key] >= b[key] for a,b in zip(rf,rf[1:])):
        raise ValueError("Nonmonotonic RF host observations")

wall_begin, wall_end = [row["pi_realtime_ns"] for row in (rf[0], rf[-1])]
mono_begin, mono_end = [row["pi_mono_ns"] for row in (rf[0], rf[-1])]
topics = {"/odom": ("nav_msgs/msg/Odometry", Odometry), "/imu": ("sensor_msgs/msg/Imu", Imu)}

def interval(values, start, end):
    if not values:
        return None
    return {
        "first_ns": values[0], "last_ns": values[-1],
        "overlap_ns": max(0, min(end, max(values)) - max(start, min(values))),
        "covers_rf_host_interval": min(values) <= start < end <= max(values),
        "messages_within_rf_host_interval": sum(start <= value <= end for value in values),
    }

def component_summary(messages, getter, baseline=None):
    values = [tuple(getter(message)) for message in messages]
    if not values:
        return None
    return {
        "max_norm": max(math.sqrt(sum(v*v for v in sample)) for sample in values),
        "nonfinite_samples": sum(not all(math.isfinite(x) for x in row) for row in values),
        "max_displacement_from_first": (
            max(math.dist(sample, baseline) for sample in values) if baseline is not None else None
        ),
    }

def xyz(vec):
    return (vec.x, vec.y, vec.z)

results = {}
db_path = root/"rosbag/rosbag_0.db3"
with sqlite3.connect(db_path.as_uri()+"?mode=ro", uri=True) as db:
    integrity = db.execute("PRAGMA integrity_check").fetchone()[0]
    topic_rows = db.execute("SELECT id, name, type, serialization_format FROM topics").fetchall()
    if integrity != "ok" or {t[1] for t in topic_rows} != set(topics):
        raise ValueError("ROS bag integrity check or topic contract failed")
    for tid,name,typ,fmt in topic_rows:
        expected, cls = topics[name]
        if typ != expected or fmt != "cdr":
            raise ValueError(f"Incompatible ROS bag data for {name}")
        bag_ns, header_ns, samples, frames = [], [], [], Counter()
        for received, raw in db.execute("SELECT timestamp, data FROM messages WHERE topic_id=? ORDER BY id",(tid,)):
            message = deserialize_message(raw,cls)
            header = message.header.stamp
            if not 0 <= header.nanosec < 1000000000 or header.sec < 0:
                raise ValueError(f"Invalid ROS header stamp in {name}")
            stamp = header.sec*1000000000 + header.nanosec
            header_ns.append(stamp)
            bag_ns.append(received)
            frames[message.header.frame_id] += 1
            if wall_begin <= received <= wall_end:
                samples.append(message)
        with (root/"ros_csv"/(name[1:]+".csv")).open(newline="") as inp:
            csv_rows = list(csv.DictReader(inp))
        arrival = [int(r["arrival_mono_ns"]) for r in csv_rows]
        header_csv = [int(r["ros_ns"]) for r in csv_rows]
        out = {
            "count": len(header_ns),
            "invalid_zero_header": sum(x <= 0 for x in header_ns),
            "non_increasing_header": sum(y <= x for x,y in zip(header_ns,header_ns[1:])),
            "non_increasing_bag_receive": sum(y <= x for x,y in zip(bag_ns,bag_ns[1:])),
            "max_header_gap_ns": max((y-x for x,y in zip(header_ns,header_ns[1:])),default=None),
            "record_realtime": interval(bag_ns,wall_begin,wall_end),
            "header_realtime": interval(header_ns,wall_begin,wall_end),
            "csv_callback_monotonic": interval(arrival,mono_begin,mono_end),
            "csv_count": len(arrival),
            "csv_non_increasing_header": sum(y <= x for x,y in zip(header_csv,header_csv[1:])),
            "frame_ids": dict(frames),
        }
        if name == "/odom" and samples:
            baseline = xyz(samples[0].pose.pose.position)
            out["motion_observation"] = {
                "position": component_summary(samples, lambda msg: xyz(msg.pose.pose.position), baseline),
                "linear_velocity": component_summary(samples, lambda msg: xyz(msg.twist.twist.linear)),
                "angular_velocity": component_summary(samples, lambda msg: xyz(msg.twist.twist.angular)),
            }
        if name == "/imu":
            out["motion_observation"] = {
                "angular_velocity": component_summary(samples,lambda msg:xyz(msg.angular_velocity)),
                "linear_acceleration": component_summary(samples,lambda msg:xyz(msg.linear_acceleration)),
            }
        results[name] = out
passes = all(
    v["count"] and v["csv_count"] and
    not (v["invalid_zero_header"] or v["non_increasing_header"] or v["csv_non_increasing_header"]) and
    all(v[k]["covers_rf_host_interval"] and v[k]["messages_within_rf_host_interval"]
        for k in ("record_realtime", "header_realtime", "csv_callback_monotonic"))
    for v in results.values()
)
result = {
    "stationary_ros_capture_overlaps_rf_host_observations": bool(passes),
    "observed_rf_session":rf[0]["session"], "observed_tag_boot":rf[0]["boot"],
    "observed_rf_records":len(rf), "rf_host_observation_realtime_ns":[wall_begin,wall_end],
    "pi_boot_id": pi_boot_id,
    "rf_host_observation_monotonic_ns":[mono_begin,mono_end],
    "rf_host_observation_span_s":(mono_end-mono_begin)/1e9, "sqlite_integrity":integrity,
    "time_definition":"First and last valid tag RFB8 packet-batch handoff to the Pi writer, prior to disk persistence. This is a collection overlap check.",
    "ros_topics":results,
    "real_sync_event_pairs_by_domain":{"anchor":0,"tagA":0,"tagB":0},
    "dw_clock_to_ros_alignment":"HOLD_NO_COMMON_PHYSICAL_EVENT",
}
with args.out.open("x",encoding="utf-8") as f:
    json.dump(result,f,indent=2)
    f.write("\n")
print(json.dumps(result,ensure_ascii=False))
raise SystemExit(0 if passes else 2)
