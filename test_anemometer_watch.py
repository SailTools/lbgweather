#!/usr/bin/env python3
"""Tests for anemometer_watch: stuck-at-zero detection and its alert state."""

import contextlib
import glob
import io
import json
import os
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

import anemometer_watch as aw
import feed_watch as fw

T0 = datetime(2026, 11, 28, 12, 0)


def write_logs(root, start, minutes, speed, dirs, forecast):
    """Write per-minute wind rows starting at start, and hourly model
    forecasts into root/forecasts (merged with any already there)."""
    files = {}
    for i in range(minutes):
        ts = start + timedelta(minutes=i)
        path = os.path.join(root, ts.strftime('%Y/%m/%d') + '.csv')
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if path not in files:
            files[path] = open(path, 'a')
            if files[path].tell() == 0:
                files[path].write('timestamp,wind_kt,wind_avg_kt,wind_dir,wind_gust_kt,temp_c,humidity\n')
        files[path].write('%s,%s,%s,%d,%s,20,50\n' % (
            ts.strftime('%Y-%m-%d %H:%M:%S'), speed, speed, dirs[i % len(dirs)], speed))
    for f in files.values():
        f.close()
    hour = start.replace(minute=0, second=0)
    while hour <= start + timedelta(minutes=minutes - 1):
        if hour >= start:
            write_forecast(root, hour, forecast)
        hour += timedelta(hours=1)


def write_forecast(root, local_hour, kt):
    """Two models' forecast for one local hour, in a day summary."""
    path = os.path.join(root, 'forecasts', local_hour.strftime('%Y/%m/%d') + '.json')
    os.makedirs(os.path.dirname(path), exist_ok=True)
    try:
        with open(path) as f:
            d = json.load(f)
    except OSError:
        d = {'models': {'ecmwf': [], 'gfs': []}}
    # issued an hour before the first hour written
    issued = (local_hour - timedelta(hours=1)).replace(tzinfo=fw.TZ).astimezone(
        timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    d.setdefault('issued', {'ecmwf': issued, 'gfs': issued})
    vt = local_hour.replace(tzinfo=fw.TZ).astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    d['models']['ecmwf'].append({'valid_time': vt, 'wind_kt': kt + 1})
    d['models']['gfs'].append({'valid_time': vt, 'wind_kt': kt - 1})
    with open(path, 'w') as f:
        json.dump(d, f)


def model_forecast(d, now, window=aw.WINDOW_S):
    return aw.read_forecast(os.path.join(d, 'forecasts'), now, window)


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
            return aw.evaluate(aw.read_rows(d, now, aw.WINDOW_S), model_forecast(d, now))[0]

    def test_stuck(self):
        self.assertTrue(self.check(0, [250, 300, 280], 12))

    def test_calm_vane_still(self):
        self.assertFalse(self.check(0, [140], 12))

    def test_calm_forecast_light(self):
        # 21 Nov: vane drifted 131 degrees in a real calm, forecast 4 kt
        self.assertFalse(self.check(0, [200, 330], 4))

    def test_stale_forecast(self):
        # a model whose forecast was made two days ago is ignored
        with tempfile.TemporaryDirectory() as d:
            write_logs(d, T0, 150, 0, [250, 300], 12)
            for path in glob.glob(os.path.join(d, 'forecasts', '*', '*', '*.json')):
                with open(path) as f:
                    s = json.load(f)
                s['issued'] = {'ecmwf': '2026-11-26T00:00:00Z'}
                with open(path, 'w') as f:
                    json.dump(s, f)
            now = epoch(T0 + timedelta(minutes=149))
            self.assertEqual(model_forecast(d, now), [])
            # nor one stamped well in the future
            for path in glob.glob(os.path.join(d, 'forecasts', '*', '*', '*.json')):
                with open(path) as f:
                    s = json.load(f)
                s['issued'] = {'ecmwf': '2026-12-30T00:00:00Z'}
                with open(path, 'w') as f:
                    json.dump(s, f)
            self.assertEqual(model_forecast(d, now), [])
            self.assertFalse(aw.evaluate(aw.read_rows(d, now, aw.WINDOW_S), model_forecast(d, now))[0])

    def test_no_forecast(self):
        with tempfile.TemporaryDirectory() as d:
            write_logs(d, T0, 150, 0, [250, 300], 12)
            shutil.rmtree(os.path.join(d, 'forecasts'))
            now = epoch(T0 + timedelta(minutes=149))
            self.assertFalse(aw.evaluate(aw.read_rows(d, now, aw.WINDOW_S), model_forecast(d, now))[0])

    def test_reading(self):
        self.assertFalse(self.check(0.9, [250, 300], 12))

    def test_too_few_samples(self):
        self.assertFalse(self.check(0, [250, 300], 12, minutes=30))

    def test_ignores_future_rows(self):
        with tempfile.TemporaryDirectory() as d:
            write_logs(d, T0, 150, 0, [250, 300], 12)
            write_logs(d, T0 + timedelta(minutes=150), 30, 10, [250], 12)
            now = epoch(T0 + timedelta(minutes=149))
            self.assertTrue(aw.evaluate(aw.read_rows(d, now, aw.WINDOW_S), model_forecast(d, now))[0])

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
                     '--forecast-dir', os.path.join(d, 'forecasts'),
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
            now = epoch(T0 + timedelta(minutes=179))
            rows = aw.read_rows(d, now, aw.WINDOW_S)
            self.assertTrue(aw.evaluate(rows, model_forecast(d, now))[0])
            # the same samples squeezed into 50 minutes are not two hours of evidence
            rows = rows[-50:] * 3
            self.assertFalse(aw.evaluate(rows, [12])[0])


    def test_short_window(self):
        # the span requirement scales with --window
        with tempfile.TemporaryDirectory() as d:
            write_logs(d, T0, 70, 0, [250, 300], 12)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                aw.main(['--log-dir', d, '--state', os.path.join(d, 'st.json'),
                         '--forecast-dir', os.path.join(d, 'forecasts'),
                         '--now', str(epoch(T0 + timedelta(minutes=69))), '--no-mail',
                         '--window', '3600', '--min-samples', '50'])
            self.assertIn('STUCK', out.getvalue())


if __name__ == '__main__':
    unittest.main()
