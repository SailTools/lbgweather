#!/usr/bin/env python3
"""wind_logger: prefer the 1-minute direct feed when fresh, else the cloud."""

import csv
import json
import os
import shutil
import sys
import tempfile
import time
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import wind_logger  # noqa: E402

FAILURES = []
HEADER = ','.join(wind_logger.CSV_FIELDS)


def check(cond, what):
    print('  %s %s' % ('ok  ' if cond else 'FAIL', what))
    if not cond:
        FAILURES.append(what)


def write_direct(base, epoch, rows_text):
    d = datetime.fromtimestamp(epoch)
    day = os.path.join(base, d.strftime('%Y'), d.strftime('%m'))
    os.makedirs(day, exist_ok=True)
    with open(os.path.join(day, d.strftime('%d') + '.csv'), 'w') as f:
        f.write(rows_text)


def row(epoch, wind='10.4'):
    ts = datetime.fromtimestamp(epoch).strftime('%Y-%m-%d %H:%M:%S')
    return '%s,%s,11.3,279,16.5,27.8,66\n' % (ts, wind)


def test_read_direct(base):
    print('\n== read_direct ==')
    wind_logger.DIRECT_BASE_DIR = base
    now = time.time()
    write_direct(base, now, HEADER + '\n' + row(now - 300, '1.0') + row(now - 40))
    got = wind_logger.read_direct(now)
    check(got is not None and got['wind_kt'] == '10.4',
          'fresh last row is used: %s' % (got,))
    check(got and got['obs_epoch'] == int(now - 40), 'obs_epoch is the row time')

    write_direct(base, now, HEADER + '\n' + row(now - 600))
    check(wind_logger.read_direct(now) is None, 'a stale row is ignored')

    write_direct(base, now, HEADER + '\n')
    check(wind_logger.read_direct(now) is None, 'an empty file is ignored')

    write_direct(base, now, HEADER + '\ngarbage,,,\n')
    check(wind_logger.read_direct(now) is None, 'a malformed row is ignored')

    write_direct(base, now, HEADER + '\n' + row(now + 600))
    check(wind_logger.read_direct(now) is None, 'a row from the future is ignored')

    shutil.rmtree(base)
    os.makedirs(base)
    check(wind_logger.read_direct(now) is None, 'no file at all is ignored')

    # just after midnight the newest row is in yesterday's file
    midnight = datetime.now().replace(hour=0, minute=0, second=30,
                                      microsecond=0).timestamp()
    write_direct(base, midnight - 60, HEADER + '\n' + row(midnight - 60))
    check(wind_logger.read_direct(midnight) is not None,
          "yesterday's file is read just after midnight")


def test_main_direct(tmp):
    print('\n== main with a fresh direct feed ==')
    os.chdir(tmp)
    wind_logger.LOG_BASE_DIR = os.path.join(tmp, 'wind_logs')
    wind_logger.DIRECT_BASE_DIR = os.path.join(tmp, 'direct')
    wind_logger.STATUS_FILE = os.path.join(tmp, 'status.json')
    wind_logger.LOCK_DIR = os.path.join(tmp, 'locks')
    wind_logger.FAIL_FILE = os.path.join(tmp, 'fail.json')
    wind_logger.DIRECT_STATUS_FILE = os.path.join(tmp, 'direct_status.json')
    os.makedirs(wind_logger.LOCK_DIR)
    now = time.time()
    write_direct(wind_logger.DIRECT_BASE_DIR, now, HEADER + '\n' + row(now - 20))

    def no_cloud():
        raise AssertionError('cloud fetched despite a fresh direct feed')
    wind_logger.fetch_weather = no_cloud
    rc = wind_logger.main()
    check(rc == 0, 'main succeeds without touching the cloud')
    logs = []
    for root, _, files in os.walk(wind_logger.LOG_BASE_DIR):
        logs += [os.path.join(root, f) for f in files if f.endswith('.csv')]
    rows = list(csv.DictReader(open(logs[0]))) if logs else []
    check(len(rows) == 1 and rows[0]['wind_kt'] == '10.4'
          and rows[0]['wind_dir'] == '279', 'the direct values reach the CSV')
    st = json.load(open(wind_logger.STATUS_FILE))
    check(st['source'] == 'direct' and st['last_obs_epoch'] == int(now - 20),
          'status.json reports source=direct and the observation time')
    check(st['obs_age_s'] < 60, 'and a small age')
    ds = json.load(open(wind_logger.DIRECT_STATUS_FILE))
    check(ds['last_obs_epoch'] == int(now - 20), 'direct_status.json written')


def test_direct_status_when_stale(tmp):
    print('\n== direct_status keeps ageing when the feed stops ==')
    wind_logger.DIRECT_BASE_DIR = os.path.join(tmp, 'direct2')
    wind_logger.DIRECT_STATUS_FILE = os.path.join(tmp, 'direct_status2.json')
    now = time.time()
    write_direct(wind_logger.DIRECT_BASE_DIR, now, HEADER + '\n' + row(now - 900))
    wind_logger.write_direct_status(now)
    ds = json.load(open(wind_logger.DIRECT_STATUS_FILE))
    check(ds['last_obs_epoch'] == int(now - 900) and ds['obs_age_s'] == 900,
          'a stale feed is reported with its real age')
    check(wind_logger.read_direct(now) is None, 'and is not used for the CSV')
    shutil.rmtree(wind_logger.DIRECT_BASE_DIR)
    wind_logger.write_direct_status(now + 60)
    ds = json.load(open(wind_logger.DIRECT_STATUS_FILE))
    check(ds['last_obs_epoch'] == int(now - 900) and ds['obs_age_s'] == 960,
          'with no rows at all the last known time is kept, age grows')


def main():
    tmp = tempfile.mkdtemp(prefix='wind-logger-test-',
                           dir=os.path.join(HERE, '__pycache__'))
    cwd = os.getcwd()
    try:
        base = os.path.join(tmp, 'direct-only')
        os.makedirs(base)
        test_read_direct(base)
        test_main_direct(tmp)
        test_direct_status_when_stale(tmp)
    finally:
        os.chdir(cwd)
        shutil.rmtree(tmp, ignore_errors=True)
    print('\n%d failures' % len(FAILURES))
    return 1 if FAILURES else 0


if __name__ == '__main__':
    sys.exit(main())
