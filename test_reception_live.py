import json
import unittest
from unittest.mock import Mock, patch

import read_legacy_dual as m
import reception_live as live


def l1s_frame(prn, message_type):
    payload = bytes([5, prn - 182, 1, 0, 9, 0, 2, 0]) + bytes([0, 0, message_type << 2, 0]) + bytes(32)
    body = b"\x02\x13\x2C\x00" + payload
    return b"\xB5\x62" + body + bytes(m.ubx_checksum(body))


class FakeSender:
    def __init__(self, clock, offset_ms=0, travel=0.02):
        self.clock, self.offset, self.travel = clock, offset_ms, travel
        self.ok, self.last_status, self.last_body, self.sent = True, 200, b"", []

    def send(self, payload):
        self.sent.append(json.loads(json.dumps(payload)))
        self.clock[0] += self.travel
        self.last_body = json.dumps({"t": self.clock[0] * 1000 + self.offset}).encode()
        self.clock[0] += self.travel
        return self.ok


class ReceptionLiveTests(unittest.TestCase):
    def setUp(self):
        self.clock = [1_800_000_000.0]
        self.sender = FakeSender(self.clock, offset_ms=1500)
        self.slept = []
        self.r = live.LiveReporter(self.sender, wall=lambda: self.clock[0], sleep=self.slept.append)

    def test_every_l1s_frame_is_recognised(self):
        self.assertEqual(live.frame_info(l1s_frame(184, 51)), (184, 51))
        self.assertEqual(live.frame_info(l1s_frame(199, 63)), (199, 63))
        self.assertIsNone(live.frame_info(b"\xB5\x62\x01\x07\x00\x00\x08\x19"))

    def test_sends_os_time_and_estimates_clock_offset(self):
        self.r.note(1_800_000_000_000, (184, 43), "sent", "震源")
        self.r.step()
        self.assertEqual(self.sender.sent[0]["frames"], [[1_800_000_000_000, 184, 43, "sent", "震源"]])
        self.assertIsNone(self.sender.sent[0]["clock"])
        self.r.note(1_800_000_001_000, (184, 51))
        self.r.step()
        self.assertAlmostEqual(self.sender.sent[1]["clock"]["offset_ms"], 1500, delta=1)
        self.assertAlmostEqual(self.sender.sent[1]["clock"]["rtt_ms"], 40, delta=1)

    def test_outage_keeps_order_and_is_bounded(self):
        self.sender.ok, self.sender.last_status = False, None
        for i in range(live.MAX_PENDING + 5):
            self.r.note(i, (184, 51))
        self.r.step()
        self.assertEqual(len(self.r.pending), live.MAX_PENDING)
        self.assertEqual(self.r.dropped, 5)
        self.assertEqual(self.r.pending[0][0], 5)
        self.sender.ok = True
        self.r.step()
        self.assertEqual(self.sender.sent[-1]["frames"][0][0], 5)
        self.assertEqual(len(self.sender.sent[-1]["frames"]), live.MAX_FRAMES_PER_BEAT)

    def test_old_server_is_left_alone(self):
        self.sender.ok, self.sender.last_status = False, 404
        self.r.note(1, (184, 51))
        self.r.step()
        self.assertEqual(self.slept[-1], live.UNSUPPORTED_WAIT_SEC)
        self.assertEqual(len(self.r.pending), 0)

    def test_receiver_loop_records_after_alert_is_queued(self):
        order = []
        reporter = Mock()
        reporter.note.side_effect = lambda *a: order.append(("note",) + a[1:])
        with patch.object(m, "live_reporter", reporter), patch.object(m, "ubx2qzqsm", return_value="s"), \
                patch.object(m, "decode_full", return_value=({"type": "T", "disaster_category": "震源", "raw": "live-test"}, 2)), \
                patch.object(m, "enqueue_send", side_effect=lambda *a, **k: order.append("alert")):
            m.handle_ubx_frame(l1s_frame(184, 43), 0)
            m.handle_ubx_frame(l1s_frame(185, 43), 0)
        self.assertEqual(order, ["alert", ("note", (184, 43), "sent", "震源"), ("note", (185, 43), "dup", "震源")])

    def test_other_frames_are_recorded_and_reporting_can_be_off(self):
        reporter = Mock()
        with patch.object(m, "live_reporter", reporter):
            m.handle_ubx_frame(l1s_frame(186, 51), 0)
        self.assertEqual(reporter.note.call_args.args[1:], ((186, 51),))
        with patch.object(m, "live_reporter", None):
            m.handle_ubx_frame(l1s_frame(186, 51), 0)


if __name__ == "__main__":
    unittest.main()
