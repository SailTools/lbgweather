#!/usr/bin/env python3
"""Tests for anemometer_watch: stuck-at-zero detection and its alert state."""

import contextlib
import io
import os
import tempfile
import unittest
from datetime import datetime, timedelta

import anemometer_watch as aw
import feed_watch as fw

T0 = datetime(2026, 11, 28, 12, 0)


def write_logs(root, start, minutes, speed, dirs, forecast):
    """Write per-minute wind and BOM rows starting at start."""
    files = {}
    for i in range(minutes):
        ts = start + timedelta(minutes=i)
        base = os.path.join(root, ts.strftime('%Y/%m/%d'))
        os.makedirs(os.path.dirname(base), exist_ok=True)
        stamp = ts.strftime('%Y-%m-%d %H:%M:%S')
        d = dirs[i % len(dirs)]
        for suffix, header, row in (
                ('', 'timestamp,wind_kt,wind_avg_kt,wind_dir,wind_gust_kt,temp_c,humidity',
                 '%s,%s,%s,%d,%s,20,50' % (stamp, speed, speed, d, speed)),
                ('_bom', 'timestamp,bom_wind_kt,bom_gust_kt,bom_wind_dir',
                 '%s,%s,%s,270' % (stamp, forecast, forecast + 6))):
            path = base + suffix + '.csv'
            if path not in files:
                files[path] = open(path, 'a')
                if files[path].tell() == 0:
                    files[path].write(header + '\n')
            files[path].write(row + '\n')
    for f in files.values():
        f.close()


def epoch(dt):
    return dt.replace(tzinfo=fw.TZ).timestamp()


class Evaluate(unittest.TestCase):
    def test_dir_spread_wraps(self):
        self.assertEqual(aw.dir_spread([350, 10]), 20)
        self.assertEqual(aw.dir_spread([90]), 0)
        self.assertEqual(aw.dir_spread([0, 90, 180, 270]), 270)

    def check(self, speed, dirs, forecast, minutes=150):
        with tempfile.TemporaryDirectory() as d:
            write_logs(d, T0, minutes, speed, dirs, forecast)
            now = epoch(T0 + timedelta(minutes=minutes - 1))
            return aw.evaluate(aw.read_rows(d, now, aw.WINDOW_S),
                               aw.read_rows(d, now, aw.WINDOW_S, '_bom'))[0]

    def test_stuck(self):
        self.assertTrue(self.check(0, [250, 300, 280], 12))

    def test_calm_vane_still(self):
        self.assertFalse(self.check(0, [140], 12))

    def test_calm_forecast_light(self):
        # 21 Nov: vane drifted 131 degrees in a real calm, forecast 4 kt
        self.assertFalse(self.check(0, [200, 330], 4))

    def test_reading(self):
        self.assertFalse(self.check(0.9, [250, 300], 12))

    def test_too_few_samples(self):
        self.assertFalse(self.check(0, [250, 300], 12, minutes=30))

    def test_ignores_future_rows(self):
        with tempfile.TemporaryDirectory() as d:
            write_logs(d, T0, 150, 0, [250, 300], 12)
            write_logs(d, T0 + timedelta(minutes=150), 30, 10, [250], 12)
            now = epoch(T0 + timedelta(minutes=149))
            self.assertTrue(aw.evaluate(aw.read_rows(d, now, aw.WINDOW_S),
                                        aw.read_rows(d, now, aw.WINDOW_S, '_bom'))[0])

    def test_spans_midnight(self):
        with tempfile.TemporaryDirectory() as d:
            start = datetime(2026, 11, 28, 23, 0)
            write_logs(d, start, 150, 0, [250, 300], 12)
            rows = aw.read_rows(d, epoch(start + timedelta(minutes=149)), aw.WINDOW_S)
            self.assertEqual(len(rows), 121)


class Alerts(unittest.TestCase):
    def run_at(self, d, dt):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            aw.main(['--log-dir', d, '--state', os.path.join(d, 'st.json'),
                     '--now', str(epoch(dt)), '--no-mail', '--quiet'])
        return out.getvalue()

    def test_one_alarm_one_recovery(self):
        with tempfile.TemporaryDirectory() as d:
            write_logs(d, T0, 600, 0, [250, 300], 12)
            write_logs(d, T0 + timedelta(minutes=600), 60, 0, [250, 300], 5)
            write_logs(d, T0 + timedelta(minutes=660), 60, 15, [250, 300], 12)
            mails = []
            for m in range(0, 720, 2):
                out = self.run_at(d, T0 + timedelta(minutes=m))
                if out:
                    mails.append((m, out))
            self.assertEqual(len(mails), 2, mails)
            self.assertIn('stuck at zero', mails[0][1])
            self.assertTrue(98 <= mails[0][0] <= 120, mails[0][0])
            # the light-forecast hour must not count as recovery
            self.assertIn('reading again', mails[1][1])
            self.assertGreaterEqual(mails[1][0], 660)


    def test_failed_alarm_retry_after_condition_clears(self):
        # a queued alarm whose condition no longer holds must still be sendable
        with tempfile.TemporaryDirectory() as d:
            write_logs(d, T0, 150, 0, [250, 300], 12)
            st = os.path.join(d, 'st.json')
            fw.save_json_atomic(st, {'in_episode': True, 'pending_mail': 'stuck',
                                     'pending_problem': 'stuck text',
                                     'last_attempt_epoch': 0})
            write_logs(d, T0 + timedelta(minutes=150), 150, 0, [250, 300], 3)
            out = self.run_at(d, T0 + timedelta(minutes=299))
            self.assertIn('stuck at zero', out)

    def test_burst_after_gap_not_enough(self):
        with tempfile.TemporaryDirectory() as d:
            write_logs(d, T0 + timedelta(minutes=60), 120, 0, [250, 300], 12)
            rows = aw.read_rows(d, epoch(T0 + timedelta(minutes=179)), aw.WINDOW_S)
            self.assertTrue(aw.evaluate(rows, aw.read_rows(d, epoch(T0 + timedelta(minutes=179)),
                                                           aw.WINDOW_S, '_bom'))[0])
            # the same samples squeezed into 50 minutes are not two hours of evidence
            rows = rows[-50:] * 3
            self.assertFalse(aw.evaluate(rows, [{'bom_wind_kt': '12'}])[0])


    def test_short_window(self):
        # the span requirement scales with --window
        with tempfile.TemporaryDirectory() as d:
            write_logs(d, T0, 70, 0, [250, 300], 12)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                aw.main(['--log-dir', d, '--state', os.path.join(d, 'st.json'),
                         '--now', str(epoch(T0 + timedelta(minutes=69))), '--no-mail',
                         '--window', '3600', '--min-samples', '50'])
            self.assertIn('STUCK', out.getvalue())


if __name__ == '__main__':
    unittest.main()
