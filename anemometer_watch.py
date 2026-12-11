#!/usr/bin/env python3
"""Alarm when the anemometer is stuck at zero while the wind is blowing.

The feed watchdog only checks that observations keep arriving. On 28 Nov 2026
the cups stopped reading in a 46 kt gust and the station logged exactly 0.0 kt
for 22 hours while the vane kept swinging: a fresh, healthy-looking feed of
wrong data.

Stuck means, over the last --window seconds of wind_logs/:
  - enough samples to judge (a stale feed is feed_watch's job, not ours)
  - every speed and gust reading exactly 0
  - the vane moved through at least --min-dir-spread degrees (in a real calm
    the vane sits still)
  - the model forecasts (forecasts/archive day summaries, written by
    forecast_logger.py) averaged at least --min-forecast kt

One mail when it starts, a daily reminder while it lasts, one on recovery.
"""

import argparse
import csv
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone

import feed_watch as fw

WINDOW_S = 7200
MIN_SAMPLES = 100
# the samples must span this fraction of the window
MIN_SPAN_FRACTION = 5 / 6
MIN_DIR_SPREAD = 45
# the models run a knot or two below the BOM forecast this was first tuned on
MIN_FORECAST_KT = 7
# Open-Meteo is fetched hourly; a forecast older than this is an outage
MAX_FORECAST_AGE_S = 36 * 3600
CLOCK_SKEW_S = 600


def read_rows(log_dir, now, window, suffix=''):
    """CSV rows from the last window seconds, oldest first, as dicts."""
    start = datetime.fromtimestamp(now - window, fw.TZ).replace(tzinfo=None)
    end = datetime.fromtimestamp(now, fw.TZ).replace(tzinfo=None)
    rows = []
    day = start.date()
    while day <= end.date():
        path = os.path.join(log_dir, day.strftime('%Y/%m/%d') + suffix + '.csv')
        try:
            with open(path, newline='') as f:
                for r in csv.DictReader(f):
                    try:
                        ts = datetime.strptime(r['timestamp'], '%Y-%m-%d %H:%M:%S')
                    except (KeyError, TypeError, ValueError):
                        continue
                    if start <= ts <= end:
                        rows.append(r)
        except OSError:
            pass
        day += timedelta(days=1)
    return rows


def read_forecast(forecast_dir, now, window):
    """Forecast wind (kt) of every model point valid in the last window
    seconds, from the archive day summaries, skipping models whose forecast
    was made more than MAX_FORECAST_AGE_S before now."""
    start = datetime.fromtimestamp(now - window, timezone.utc)
    end = datetime.fromtimestamp(now, timezone.utc)
    vals = []
    day = datetime.fromtimestamp(now - window, fw.TZ).date()
    while day <= datetime.fromtimestamp(now, fw.TZ).date():
        path = os.path.join(forecast_dir, day.strftime('%Y/%m/%d') + '.json')
        day += timedelta(days=1)
        try:
            with open(path) as f:
                summary = json.load(f)
            models = summary.get('models') or {}
            issued = summary.get('issued') or {}
        except (OSError, ValueError, AttributeError):
            continue
        for name, points in models.items():
            # a model whose fetch has been failing leaves its old forecast in
            # the summary; an old windy forecast must not raise an alarm
            try:
                made = datetime.strptime(issued[name], '%Y-%m-%dT%H:%M:%SZ').replace(
                    tzinfo=timezone.utc)
            except (KeyError, TypeError, ValueError):
                continue
            # (a forecast "made" in the future is a bad timestamp)
            if not -CLOCK_SKEW_S <= (end - made).total_seconds() <= MAX_FORECAST_AGE_S:
                continue
            for p in points if isinstance(points, list) else []:
                try:
                    t = datetime.strptime(p['valid_time'], '%Y-%m-%dT%H:%M:%SZ').replace(
                        tzinfo=timezone.utc)
                except (KeyError, TypeError, ValueError):
                    continue
                v = num(p.get('wind_kt'))
                if start <= t <= end and v is not None:
                    vals.append(v)
    return vals


def num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def dir_spread(dirs):
    """Smallest arc (degrees) containing all the directions."""
    d = sorted({x % 360 for x in dirs})
    if len(d) < 2:
        return 0
    gaps = [b - a for a, b in zip(d, d[1:])] + [d[0] + 360 - d[-1]]
    return 360 - max(gaps)


def span_s(rows):
    """Seconds between the first and last row."""
    try:
        ts = [datetime.strptime(r['timestamp'], '%Y-%m-%d %H:%M:%S') for r in (rows[0], rows[-1])]
    except (IndexError, KeyError, ValueError):
        return 0
    return (ts[1] - ts[0]).total_seconds()


def evaluate(rows, forecast, min_samples=MIN_SAMPLES,
             min_dir_spread=MIN_DIR_SPREAD, min_forecast=MIN_FORECAST_KT,
             min_span=WINDOW_S * MIN_SPAN_FRACTION):
    """Return (stuck, problem text, facts dict). forecast is a list of
    forecast wind speeds (kt) for the window."""
    speeds = [num(r.get('wind_kt')) for r in rows]
    gusts = [num(r.get('wind_gust_kt')) for r in rows]
    dirs = [x for x in (num(r.get('wind_dir')) for r in rows) if x is not None]
    fc = [x for x in forecast if x is not None]
    facts = {
        'samples': len(rows),
        'max_speed_kt': max((x for x in speeds + gusts if x is not None), default=None),
        'dir_spread': round(dir_spread(dirs)),
        'forecast_kt': round(sum(fc) / len(fc), 1) if fc else None,
    }
    # enough samples, and spread over the window (not one burst after a restart)
    stuck = (len(rows) >= min_samples and span_s(rows) >= min_span
             and all(x == 0 for x in speeds + gusts)
             and facts['dir_spread'] >= min_dir_spread
             and facts['forecast_kt'] is not None
             and facts['forecast_kt'] >= min_forecast)
    problem = None
    if stuck:
        problem = ('wind speed has read exactly 0 kt for %d samples while the '
                   'vane moved through %d&deg; and the models forecast %.0f kt - the '
                   'anemometer cups or their cable have probably failed'
                   % (facts['samples'], facts['dir_spread'], facts['forecast_kt']))
    return stuck, problem, facts


def body_html(problem, facts, window, recovered):
    if recovered:
        head = '<h2 style="color:#27ae60;">Anemometer reading again</h2>'
        text = 'Wind speed readings have resumed (up to %s kt in the last %s).' % (
            facts['max_speed_kt'], fw.fmt_age(window))
    else:
        head = '<h2 style="color:#c0392b;">Anemometer stuck at zero</h2>'
        text = problem + ' (last %s).' % fw.fmt_age(window)
    return ('<div style="font-family:sans-serif;max-width:640px;">%s<p>%s</p>'
            '<p style="font-size:12px;color:#999;"><a href="https://lbgweather.au">'
            'lbgweather.au</a></p></div>' % (head, text))


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--log-dir', default='wind_logs')
    p.add_argument('--forecast-dir', default='forecasts/archive')
    p.add_argument('--state', default='anemometer_state.json')
    p.add_argument('--email-list', default=None)
    p.add_argument('--window', type=int, default=WINDOW_S)
    p.add_argument('--min-samples', type=int, default=MIN_SAMPLES)
    p.add_argument('--min-dir-spread', type=int, default=MIN_DIR_SPREAD)
    p.add_argument('--min-forecast', type=float, default=MIN_FORECAST_KT)
    p.add_argument('--now', type=float, default=None, help='for testing')
    p.add_argument('--no-mail', action='store_true')
    p.add_argument('--quiet', action='store_true')
    args = p.parse_args(argv)

    now = args.now if args.now is not None else time.time()
    rows = read_rows(args.log_dir, now, args.window)
    forecast = read_forecast(args.forecast_dir, now, args.window)
    stuck, problem, facts = evaluate(rows, forecast, args.min_samples,
                                     args.min_dir_spread, args.min_forecast,
                                     args.window * MIN_SPAN_FRACTION)
    if not args.quiet:
        print('anemometer_watch: %s %s' % ('STUCK' if stuck else 'ok', facts))

    state = fw.load_json(args.state, {}) or {}
    in_episode = bool(state.get('in_episode'))
    # recovered only once real readings come back, not merely when the
    # forecast drops or the feed goes stale
    reading = facts['max_speed_kt'] is not None and facts['max_speed_kt'] > 0

    pending = state.get('pending_mail')
    if stuck and (not in_episode or
                  (pending is None and now - state.get('last_mail_epoch', 0) > fw.REMINDER_S)):
        pending = 'stuck'
        # kept with the queued mail: a retry must not depend on the
        # condition still holding
        state['pending_problem'] = problem
    elif in_episode and reading:
        pending = 'resolved' if pending == 'stuck' else 'recovered'

    if pending and (pending != state.get('pending_mail')
                    or now - state.get('last_attempt_epoch', 0) >= fw.RETRY_S):
        state['last_attempt_epoch'] = now
        subject = {
            'stuck': 'lbgweather: anemometer stuck at zero',
            'recovered': 'lbgweather: anemometer reading again',
            'resolved': 'lbgweather: anemometer was stuck at zero, now reading again',
        }[pending]
        html = body_html(problem or state.get('pending_problem') or
                         'wind speed was stuck at exactly 0 kt',
                         facts, args.window, pending != 'stuck')
        if args.no_mail:
            print('anemometer_watch: would mail: %s' % subject)
            sent = True
        else:
            sent = fw.send_email(subject, html, email_list=args.email_list)
        if sent:
            state['last_mail_epoch'] = now
            pending = None

    if stuck:
        state['in_episode'] = True
    elif reading:
        state['in_episode'] = False
    state['pending_mail'] = pending
    state['last_check_epoch'] = int(now)
    state['facts'] = facts
    fw.save_json_atomic(args.state, state, mode=0o600)
    return 0


if __name__ == '__main__':
    sys.exit(main())
