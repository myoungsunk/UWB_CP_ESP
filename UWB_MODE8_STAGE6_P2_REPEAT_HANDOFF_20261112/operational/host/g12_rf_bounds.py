"""Causal DW1000 TX bounds based on exact bidirectional RF records."""
from math import ceil, floor
from capture_audit import response_matches

TICK_NS = 1e9 / 63_897_600_000
MOD40 = 1 << 40
MASK40 = MOD40 - 1
HALF40 = MOD40 // 2
RATE_PPM = 1000
RATE_MIN = TICK_NS * (1 - RATE_PPM / 1e6)
RATE_MAX = TICK_NS * (1 + RATE_PPM / 1e6)
# Digital PHR events have a 512-tick raw quantization (~8 ns). Allow 1 us
# per one-way inequality for timestamp aperture. This is an operational
# margin for digital event transfer, not an antenna delay calibration.
RF_DIGITAL_APERTURE_NS = 1_000


def delta40(new, old):
    return ((new - old + HALF40) & MASK40) - HALF40


def tick(value):
    if type(value) is not int or not 0 <= value < MOD40:
        raise ValueError("invalid DW1000 tick")
    return value


def time_delta(ticks):
    return (min(ticks * RATE_MIN, ticks * RATE_MAX),
            max(ticks * RATE_MIN, ticks * RATE_MAX))


def intersect(intervals, identity):
    lo = max(v[0] for v in intervals)
    hi = min(v[1] for v in intervals)
    if lo > hi:
        raise ValueError(f"inconsistent clock bounds for {identity}")
    return lo, hi


def calibrated_stamp(tx, frame_type, calibration, radio=0):
    actual = tick(tx.get("actual"))
    delay = calibration.get("tx")
    if (type(delay) is not int or not 0 <= delay <= 65535
            or calibration.get("radio") != radio or tx.get("radio") != radio
            or tx.get("type") != frame_type or tx.get("ok") is not True
            or tx.get("attempted") is not True or actual != tx.get("planned")
            or not tx.get("status", 0) & 0x80 or not tx.get("end_us", 0) >= tx.get("begin_us", 1)):
        raise ValueError("unconfirmed RF transmit timestamp")
    raw = (actual - delay) & MASK40
    if raw & 511:
        raise ValueError("TX_RAWST inconsistent with programmed TX_ANTD")
    return actual, raw


def raw_rx(rx):
    value = tick(rx.get("raw"))
    if value & 511 or abs(delta40(tick(rx.get("hw")), value)) > 65535:
        raise ValueError("RX_RAWST inconsistent with quantization or RX correction")
    return value


def bound_anchor_transmissions(pairs, anchors, tags, tag_bounds, wall_offsets):
    """Return Pi and ROS brackets for all observed, confirmed anchor TXs."""
    wall_lo, wall_hi = wall_offsets
    if wall_hi < wall_lo:
        raise ValueError("invalid wall clock offsets")
    output = []
    for pair in pairs:
        txn = pair["txn"]
        a, t = anchors[txn], tags[txn]
        poll, poll_raw = calibrated_stamp(a["tx"][0], 1, a["calibration"][0])
        if poll != pair["anchor_tx40"] or not pair["full_frame_match"]:
            raise ValueError(f"txn {txn}: mismatched anchor POLL")
        brackets = {}
        by_radio = []
        for radio in (0, 1):
            sent, received, trigger = (t["tx"][radio], a["response_rx"][radio],
                                       t["poll_rx"][radio])
            _, response_tag_raw = calibrated_stamp(sent, 2 + radio, t["calibration"][radio], radio)
            response_anchor_raw = raw_rx(received)
            poll_tag_raw = raw_rx(trigger)
            anchor_wait = delta40(response_anchor_raw, poll_raw)
            tag_wait = delta40(response_tag_raw, poll_tag_raw)
            if (not 0 < anchor_wait < 20_000_000_000 or not 0 < tag_wait < 20_000_000_000
                    or trigger.get("radio") != radio or trigger["type"] != 1
                    or not trigger.get("ok") or not trigger.get("lde")
                    or trigger["hw"] != pair["tag_rx40"]["AB"[radio]]
                    or trigger["air"] != a["frames"][0]
                    or received.get("type") != 2 + radio or received.get("radio") != 0
                    or not response_matches(received, sent, trigger, t, radio, poll, received["hw"])):
                raise ValueError(f"txn {txn}: unconfirmed bidirectional RF identity radio {radio}")
            lo = tag_bounds(radio, response_tag_raw, txn)[0] - time_delta(anchor_wait)[1] - RF_DIGITAL_APERTURE_NS
            hi = tag_bounds(radio, poll_tag_raw, txn)[1] + RF_DIGITAL_APERTURE_NS
            brackets["AB"[radio]] = {"poll_rx_raw40": poll_tag_raw, "response_tx_raw40": response_tag_raw,
                                      "response_rx_raw40": response_anchor_raw, "poll_raw_pi_ns": [lo, hi]}
            by_radio.append((lo, hi))
        base_lo, base_hi = intersect(by_radio, f"txn {txn} bidirectional POLL")
        selected = [("poll", a["tx"][0], 1), ("p1", a["tx"][1], 4), ("p2", a["tx"][2], 5)]
        for name, frame_type in (("p1_repeat_poll_tx", 1), ("p1_repeat_tx", 4),
                                 ("poll2_tx", 8), ("p2_primary_tx", 5)):
            if a[name]["ok"]:
                selected.append((name, a[name], frame_type))
        events = {}
        for name, tx, frame_type in selected:
            actual, raw = calibrated_stamp(tx, frame_type, a["calibration"][0])
            lo_delta, hi_delta = time_delta(delta40(actual, poll_raw))
            # Keep epoch-scale wall arithmetic integer; float spacing would
            # otherwise widen or truncate by hundreds of ns on conversion.
            lo, hi = floor(base_lo + lo_delta), ceil(base_hi + hi_delta)
            events[name] = {"tx40": actual, "raw_tx40": raw, "pi_bounds_ns": [lo, hi],
                            "ros_bounds_ns": [lo + wall_lo, hi + wall_hi],
                            "ros_mid_ns": (lo + hi + wall_lo + wall_hi) // 2,
                            "half_width_ms": (hi - lo + wall_hi - wall_lo) / 2e6}
        if a.get("p1_retry") is True:
            # The earlier POLL TX stamp survives both endpoints' validation
            # and the retry frame's CRC, even though the TX slot was replaced.
            actual = tick(a.get("initial_poll_tx"))
            if (t.get("initial_poll_tx") != actual
                    or int.from_bytes(bytes.fromhex(a["frames"][0])[47:52], "little") != actual
                    or not -20_000_000_000 < delta40(actual, poll) < 0):
                raise ValueError(f"txn {txn}: lost initial POLL timestamp provenance")
            lo_delta, hi_delta = time_delta(delta40(actual, poll_raw))
            lo, hi = floor(base_lo + lo_delta), ceil(base_hi + hi_delta)
            events["initial_poll"] = {"tx40": actual, "source": "verified retry frame carried TX",
                "pi_bounds_ns": [lo, hi], "ros_bounds_ns": [lo + wall_lo, hi + wall_hi],
                "ros_mid_ns": (lo + hi + wall_lo + wall_hi) // 2,
                "half_width_ms": (hi - lo + wall_hi - wall_lo) / 2e6}
        output.append({"txn": txn, "poll_frame_sha256": pair["anchor_poll_frame_sha256"],
                       "radio_evidence": brackets, "events": events})
    return {
        "clock_rate_envelope_ppm": RATE_PPM,
        "digital_timestamp_aperture_ns_per_direction": RF_DIGITAL_APERTURE_NS,
        "max_ros_half_width_ms": max(e["half_width_ms"] for r in output for e in r["events"].values()),
        "transactions": output,
    }
