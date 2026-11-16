from pathlib import Path
import json
from tempfile import TemporaryDirectory
import sys
import unittest
import zlib

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "host"))
from verify_sync import (
    MOD40, SyncAuditError, all_marker_bounds, fit_tag_radios, sample_bracket,
    validate_active_gaps, validate_marker_rows, validate_read_clock,
)
from g12_rf_bounds import delta40, intersect, time_delta
from g12_virtual_motion import TURN_END, TURN_START, trajectory
from pi_sync import MARK_FIELDS, MarkerWireTap, SYNC_MAGIC, SYNC_TOKEN, SyncSampler, normalize_marker
from rfb8 import HEADER as RFB_HEADER, MAGIC as RFB_MAGIC, Packet
from threading import Lock
from uart_fragments import CHUNK, HEADER as FRAG_HEADER, MAGIC as FRAG_MAGIC


def marker(phase, radio, number, tick, midpoint, half_width):
    send = midpoint - half_width
    receive = midpoint + half_width
    session = 17
    event = {
        "event": "SYNC_MARK", "role": "tag", "marker": number, "radio": radio,
        "boot": 100, "session": session, "sys_time": tick, "esp_before_us": 100,
        "esp_after_us": 102, "active": phase == "during", "txn": number,
    }
    return {
        **event, "event": event, "phase": phase, "status": "ok", "rf_session": session,
        "trigger_txn": number - 1 if phase == "during" else None,
        "request_ascii": f"SYNC_MARK {number} {'AB'[radio]}",
        "send_mono_ns": send, "recv_mono_ns": receive,
        "send_clock": {"mono_before_ns": send - 3, "mono_after_ns": send - 1, "realtime_ns": send + 100},
        "recv_clock": {"mono_before_ns": receive + 1, "mono_after_ns": receive + 3, "realtime_ns": receive + 100},
    }


def markers(half_width):
    rows = []
    for phase in ("before", "during", "after"):
        for _ in range(6):
            for radio in (0, 1):
                number = len(rows) + 1
                tick = (MOD40 - 50_000 + 6_389_760 * number) % MOD40
                rows.append(marker(phase, radio, number, tick, 30_000_000_000 + 100_000 * number, half_width))
    return rows


class UsbSyncVerification(unittest.TestCase):
    def test_versioned_request_requires_timed_evidence_and_matching_identity(self):
        rows = markers(200_000)
        sample = rows[1]
        validate_marker_rows(rows, 100, 17)

        sample["request_ascii"] = "SYNC_MARK2 2 B"
        with self.assertRaisesRegex(SyncAuditError, "request identity mismatch"):
            validate_marker_rows(rows, 100, 17)

        sample.update(timing_protocol="usb_residence_v1", first_wire_validated=False,
                      esp_rx_us=99, esp_tx_us=103, validated_mono_ns=sample["recv_mono_ns"])
        sample["event"].update(esp_rx_us=99, esp_tx_us=103)
        validate_marker_rows(rows, 100, 17)

        sample["request_ascii"] = "SYNC_MARK2 2 A"
        with self.assertRaisesRegex(SyncAuditError, "request identity mismatch"):
            validate_marker_rows(rows, 100, 17)

    def test_timing_token_needs_crc_and_exact_canonical_sequence_and_dispatch(self):
        event = {"event": "SYNC_MARK", "role": "tag", **dict.fromkeys(MARK_FIELDS, 1)}
        event["a"] = True
        for sequence, dispatch, valid in ((5, 1, True), (6, 1, False), (5, 2, False)):
            with self.subTest(sequence=sequence, dispatch=dispatch):
                sampler = SyncSampler.__new__(SyncSampler)
                sampler.lock = Lock()
                sampler.pending = {"phase": "during", "trigger_txn": 0, "send_mono_ns": 1000,
                                   "marker": 1, "radio": 1, "boot": 1, "session": 1}
                sampler.job = {"outcomes": []}
                sampler.completed = []
                tap = MarkerWireTap(sampler)
                token = SYNC_TOKEN.pack(SYNC_MAGIC, sequence, 1, dispatch, 0)
                token = token[:-4] + zlib.crc32(token[:-4]).to_bytes(4, "little")
                tap.feed(token[:-1] + bytes([token[-1] ^ 1]), 2_000_000, 1010)
                self.assertNotIn("first_token", sampler.pending)
                tap.feed(token[:30], 2_000_000, 1020)
                tap.feed(token[30:] + token, 2_000_000, 1030)
                self.assertEqual(sampler.pending["first_token"], (sequence, dispatch, 1030))
                sampler.observe(Packet(1, 5, event, b""))
                row = sampler.completed[0]
                self.assertEqual(row["timing_token_validated"], valid)
                self.assertEqual(row["recv_mono_ns"] == 1030, valid)

    def test_measured_residence_removes_only_causal_lower_bounds(self):
        row = dict(send_mono_ns=1_000_000_000, recv_mono_ns=1_182_500_000,
                   timing_protocol="usb_residence_v1", esp_rx_us=0, esp_before_us=100_000,
                   esp_after_us=100_050, esp_tx_us=180_000)
        lo, hi = sample_bracket(row)
        self.assertEqual(lo, 1_099_899_001)
        self.assertEqual(hi, 1_102_630_949)
        self.assertLess((hi-lo)/2, 2_000_000)
        with self.assertRaisesRegex(SyncAuditError, "residence exceeds"):
            sample_bracket(dict(row, recv_mono_ns=1_003_000_000))

    def test_split_start_fragment_early_stamp_requires_both_crcs(self):
        class Recorder:
            def __init__(self):
                self.seen = []

            def observe_wire(self, *row):
                self.seen.append(row)

        event = {"event": "SYNC_MARK", "role": "tag", **dict.fromkeys(MARK_FIELDS, 1)}
        event["a"] = True
        payload = json.dumps(event, separators=(",", ":")).encode("ascii")
        seq = 42
        record = RFB_HEADER.pack(RFB_MAGIC, 1, 1, RFB_HEADER.size, seq, len(payload), 0, zlib.crc32(payload)) + payload
        data = record.ljust(CHUNK, b"\0")
        header = FRAG_HEADER.pack(FRAG_MAGIC, seq, 0, 1, len(record), 0)
        good = header[:12] + zlib.crc32(data, zlib.crc32(header[:12])).to_bytes(4, "little") + data
        recorder = Recorder()
        tap = MarkerWireTap(recorder)
        tap.feed(good[:-1] + bytes([good[-1] ^ 1]), 2_000_000, 100)
        bad_record = bytes([data[0] ^ 1]) + data[1:]
        bad = header[:12] + zlib.crc32(bad_record, zlib.crc32(header[:12])).to_bytes(4, "little") + bad_record
        tap.feed(bad, 2_000_000, 101)
        tap.feed(good[:180], 2_000_000, 200)
        self.assertEqual(recorder.seen, [])
        tap.feed(good[180:], 2_000_000, 210)
        self.assertEqual(recorder.seen, [(seq, event, 210)])
        self.assertEqual(normalize_marker(event)["esp_tx_us"], 1)
        tap.feed(record, 921_600, 300)
        self.assertEqual(recorder.seen[-1], (seq, event, 300))

    def test_small_rms_with_wide_usb_bracket_stays_outside_bound(self):
        accepted, _ = validate_marker_rows(markers(3_000_000), 100, 17)
        report, _, _ = fit_tag_radios(accepted)
        for radio in "AB":
            self.assertTrue(report[radio]["pass_2ms_rms_each_phase"])
            self.assertFalse(report[radio]["pass_2ms_bounded_worst_case_each_phase"])

    def test_wide_b_marker_replay_uses_neighbor_bounds_without_dropping_sample(self):
        # The original B outlier had an 8.573481 ms causal USB bracket.
        rows = []
        for phase in ("before", "during", "after"):
            for k in range(12):
                n = len(rows) + 1
                rows.append(marker(phase, k % 2, n, 1_277_952_000 * n,
                                   30_000_000_000 + 20_000_000 * n, 80_000))
        wide = rows[15]
        midpoint = (wide["send_mono_ns"] + wide["recv_mono_ns"]) // 2
        wide["send_mono_ns"] = midpoint - 4_286_740
        wide["recv_mono_ns"] = midpoint + 4_286_741
        accepted, _ = validate_marker_rows(rows, 100, 17)
        old_report, models, timeline = fit_tag_radios(accepted)
        result, _ = all_marker_bounds(models, timeline, 20_000)
        self.assertGreater(old_report["B"]["all_valid_bounded_worst_case_ms"], 4)
        items = result["B"]["markers"]
        self.assertEqual(len(items), 18)
        window = next(r for r in items if r["marker"] == wide["marker"])
        self.assertAlmostEqual(window["local_interval_width_ms"], 8.573481)
        self.assertLess(window["bounded_error_ms"], 2)

    def test_token_timestamp_requires_the_raw_reader_ledger(self):
        sequence, marker_id, tx = 5, 10, 11
        token = SYNC_TOKEN.pack(SYNC_MAGIC, sequence, marker_id, tx, 0)[:-4]
        token += zlib.crc32(token).to_bytes(4, "little")
        row = dict(marker=marker_id, sequence=sequence, esp_tx_us=tx,
                   recv_mono_ns=102, timing_token_validated=True)
        with TemporaryDirectory() as temp:
            root = Path(temp)
            wire, ledger = root/"tag.uart", root/"usb_reads.csv"
            wire.write_bytes(token)
            ledger.write_text("offset,length,ready_mono_ns,read_mono_ns\n"
                              "0,30,98,99\n30,2,100,102\n", encoding="ascii")
            validate_read_clock([row], ledger, wire)
            with self.assertRaisesRegex(SyncAuditError, "read clock mismatch"):
                validate_read_clock([dict(row, recv_mono_ns=99)], ledger, wire)
            with self.assertRaisesRegex(SyncAuditError, "missing validated timing token"):
                validate_read_clock([dict(row, timing_token_validated=False)], ledger, wire)

    def test_signed_rate_and_inconsistent_interval_fails_closed(self):
        self.assertEqual(delta40(50, MOD40 - 50), 100)
        self.assertEqual(delta40(MOD40 - 50, 50), -100)
        left, right = time_delta(100)
        self.assertEqual(time_delta(-100), (-right, -left))
        with self.assertRaisesRegex(ValueError, "inconsistent clock bounds"):
            intersect([(0, 10), (11, 20)], "simulated wrong RF leg")

    def test_virtual_trajectory_is_continuous_across_in_place_turn(self):
        self.assertEqual(trajectory(TURN_START), (1.0, 0.0, 0.0))
        self.assertAlmostEqual(trajectory(TURN_END)[2], 1.5707963267948966)
        self.assertEqual(trajectory(8.0)[:2], (1.0, 0.2))

    def test_stale_marker_cannot_influence_active_fit(self):
        rows = markers(80_000)
        rows[13]["event"]["txn"] = rows[13]["trigger_txn"]
        with self.assertRaisesRegex(SyncAuditError, "active transaction trigger"):
            validate_marker_rows(rows, 100, 17)

    def test_marker_in_later_gap_requires_reported_gap_to_match_raw_rf(self):
        row = markers(80_000)[13]
        row["event"]["txn"] += 2
        validate_active_gaps([row], {15: {"end_us": 99}, 16: {"begin_us": 103}})
        with self.assertRaisesRegex(SyncAuditError, "escaped"):
            validate_active_gaps([row], {15: {"end_us": 99}, 16: {"begin_us": 102}})

    def test_no_during_samples_is_hold(self):
        rows = [row for row in markers(80_000) if row["phase"] != "during"]
        with self.assertRaisesRegex(SyncAuditError, "before/during/after"):
            validate_marker_rows(rows, 100, 17)


if __name__ == "__main__":
    unittest.main()
