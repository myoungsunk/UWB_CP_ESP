#!/usr/bin/env bash
set -euo pipefail
out="$1"
mkdir -- "$out"
source "${2:-$HOME/tb3_stage1/current/package/scripts/environment.sh}"
cmd_vel_info=$(ros2 topic info /cmd_vel)
{
  date -Iseconds
  cat /proc/sys/kernel/random/boot_id
  ros2 topic info -v /odom
  ros2 topic info -v /imu
  printf '%s\n' "$cmd_vel_info"
} > "$out/ros_endpoints.txt"
grep -qx 'Publisher count: 0' <<< "$cmd_vel_info"
timeout --signal=INT --kill-after=8s 125s ros2 bag record -o "$out/rosbag" -s sqlite3 /odom /imu > "$out/rosbag.log" 2>&1 &
bag=$!
trap 'kill -INT "$bag" 2>/dev/null || true' EXIT
set +e
timeout --signal=INT --kill-after=8s 120s python3 -B "$(dirname -- "$0")/ops_ros_capture.py" --out "$out/ros_csv" --odom-topic /odom --imu-topic /imu --duration 0 > "$out/ros_csv.log" 2>&1
csv_rc=$?
wait "$bag"
bag_rc=$?
trap - EXIT
set -e
printf 'csv_exit=%s\nbag_timeout_status=%s\n' "$csv_rc" "$bag_rc" > "$out/ros_exit.txt"
test "$csv_rc" -eq 124 && test "$bag_rc" -eq 124 && test -f "$out/rosbag/metadata.yaml"
