#!/usr/bin/env python3
"""Multi-Model Forecast Logger - fetches and logs forecasts from multiple weather models

Storage structure:
  forecasts/latest/model.json     - Current forecast for web UI (overwritten each update)
  forecasts/archive/YYYY/MM/DD_model.jsonl - Historical forecasts for analysis

This allows the web UI to load small, fixed-size files while preserving
historical data for long-term model accuracy comparison.
"""

import requests
from requests.adapters import HTTPAdapter
import json
import math
import os
import sys
import tempfile
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo

# Configuration
FORECASTS_DIR = "forecasts"
LATEST_DIR = os.path.join(FORECASTS_DIR, "latest")
ARCHIVE_DIR = os.path.join(FORECASTS_DIR, "archive")
CANBERRA_LAT = -35.29
CANBERRA_LON = 149.10
CANBERRA_TZ = ZoneInfo('Australia/Sydney')
FORECAST_DAYS = 6  # Fetch up to 5 days ahead

# Open-Meteo API for GFS, ICON, GEM, JMA
OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
OPEN_METEO_MODELS = {
    'ecmwf': 'ecmwf_ifs025',
    'gfs': 'gfs_seamless',
    'icon': 'icon_seamless',
    'gem': 'gem_seamless',
    'jma': 'jma_seamless',
}

# Open-Meteo's GeoDNS sends Australia to a single server, which has had
# day-long outages; if it fails, try their other regional servers directly
OPEN_METEO_HOST = "api.open-meteo.com"
OPEN_METEO_FALLBACK_IPS = ["167.114.211.86", "157.90.83.168"]


class _PinnedHostAdapter(HTTPAdapter):
    """Connect to a fixed IP while keeping SNI and cert checks for the real host."""
    def __init__(self, host, **kwargs):
        self._host = host
        super().__init__(**kwargs)

    def init_poolmanager(self, *args, **kwargs):
        kwargs['server_hostname'] = self._host
        kwargs['assert_hostname'] = self._host
        super().init_poolmanager(*args, **kwargs)


def _check_open_meteo(resp):
    # a 200 maintenance page or truncated body should also trigger fallback
    resp.raise_for_status()
    if 'hourly' not in resp.json():
        raise ValueError('Open-Meteo response has no hourly data')
    return resp


def open_meteo_get(params):
    """GET the Open-Meteo forecast API, falling back to other servers."""
    try:
        return _check_open_meteo(requests.get(OPEN_METEO_URL, params=params, timeout=(10, 30)))
    except (requests.RequestException, ValueError) as e:
        err = e
    for ip in OPEN_METEO_FALLBACK_IPS:
        try:
            with requests.Session() as s:
                s.mount(f"https://{ip}/", _PinnedHostAdapter(OPEN_METEO_HOST))
                resp = s.get(OPEN_METEO_URL.replace(OPEN_METEO_HOST, ip), params=params,
                             headers={'Host': OPEN_METEO_HOST}, timeout=(10, 30))
                _check_open_meteo(resp)
            print(f"  Open-Meteo: used fallback server {ip} ({err.__class__.__name__})")
            return resp
        except (requests.RequestException, ValueError) as e:
            err = e
    raise err


# BOM daily forecast for Canberra from the Bureau's anonymous FTP service. The
# api.weather.bom.gov.au JSON API (hourly and daily) has refused all requests
# since 9 Dec 2026, so there is no BOM hourly forecast any more.
BOM_FTP_URL = "ftp://ftp.bom.gov.au/anon/gen/fwo/IDN10035.xml"
BOM_TEXT_AAC = "NSW_ME006"      # Canberra: the full forecast text, with wind
BOM_PRECIS_AAC = "NSW_PT027"    # Canberra: min/max, precis, rain chance, icon
# the file is reissued several times a day and covers 7 days
BOM_MAX_AGE_S = 2 * 86400
BOM_MIN_DAYS = 5
# how far in the future an issue time may be (clock differences)
CLOCK_SKEW_S = 600
# forecast_icon_code -> the API's icon_descriptor names, as the web UI uses
BOM_ICONS = {1: 'sunny', 2: 'clear', 3: 'partly_cloudy', 4: 'cloudy', 6: 'haze',
             8: 'light_rain', 9: 'wind', 10: 'fog', 11: 'shower', 12: 'rain',
             13: 'dust', 14: 'frost', 15: 'snow', 16: 'storm', 17: 'light_shower',
             18: 'heavy_shower', 19: 'cyclone'}


def kmh_to_knots(kmh):
    """Convert km/h to knots"""
    if kmh is None:
        return None
    return round(kmh * 0.539957, 1)


def fetch_open_meteo_forecasts():
    """Fetch forecasts from Open-Meteo for all configured models"""
    models_param = ','.join(OPEN_METEO_MODELS.values())

    params = {
        'latitude': CANBERRA_LAT,
        'longitude': CANBERRA_LON,
        'hourly': 'wind_speed_10m,wind_gusts_10m,wind_direction_10m',
        'models': models_param,
        'timezone': 'Australia/Sydney',
        'forecast_days': FORECAST_DAYS,
    }

    resp = open_meteo_get(params)
    data = resp.json()

    hourly = data.get('hourly', {})
    times = hourly.get('time', [])

    # Use current time rounded to nearest 6 hours as issue time
    # (models typically update every 6 hours: 00, 06, 12, 18 UTC)
    now = datetime.now(timezone.utc)
    issue_hour = (now.hour // 6) * 6
    issue_time = now.replace(hour=issue_hour, minute=0, second=0, microsecond=0)
    issue_time_str = issue_time.strftime('%Y-%m-%dT%H:%M:%SZ')

    results = {}

    for model_name, model_key in OPEN_METEO_MODELS.items():
        wind_key = f'wind_speed_10m_{model_key}'
        gust_key = f'wind_gusts_10m_{model_key}'
        dir_key = f'wind_direction_10m_{model_key}'

        winds = hourly.get(wind_key, [])
        gusts = hourly.get(gust_key, [])
        dirs = hourly.get(dir_key, [])

        if not winds:
            continue

        forecasts = []
        for i, t in enumerate(times):
            wind_kt = kmh_to_knots(winds[i]) if i < len(winds) and winds[i] is not None else None
            gust_kt = kmh_to_knots(gusts[i]) if i < len(gusts) and gusts[i] is not None else None
            wind_dir = dirs[i] if i < len(dirs) else None

            if wind_kt is not None:
                # Convert Canberra local time to UTC
                local_dt = datetime.strptime(t, '%Y-%m-%dT%H:%M').replace(tzinfo=CANBERRA_TZ)
                utc_dt = local_dt.astimezone(timezone.utc)
                valid_time_utc = utc_dt.strftime('%Y-%m-%dT%H:%M:%SZ')
                forecasts.append({
                    'valid_time': valid_time_utc,
                    'wind_kt': wind_kt,
                    'gust_kt': gust_kt,
                    'wind_dir': wind_dir,
                })

        if forecasts:
            results[model_name] = {
                'issue_time': issue_time_str,
                'forecasts': forecasts,
            }

    return results


def parse_bom_daily(xml_text):
    """BOM's IDN10035 XML -> {'issue_time', 'data': [day...]} in the shape the
    old API gave, so the web UI and calendar read it unchanged."""
    root = ET.fromstring(xml_text)
    days = {}
    for area in root.iter('area'):
        aac = area.get('aac')
        if aac not in (BOM_TEXT_AAC, BOM_PRECIS_AAC):
            continue
        for fp in area.iter('forecast-period'):
            local = fp.get('start-time-local') or ''
            try:
                start = datetime.fromisoformat(local)
            except ValueError:
                continue
            d = days.setdefault(start.date(), {})
            if aac == BOM_PRECIS_AAC:
                d['period'], d['start'] = fp.get('index'), start
            for el in fp:
                kind, text = el.get('type'), (el.text or '').strip()
                if aac == BOM_TEXT_AAC and kind == 'forecast':
                    d['extended_text'] = text
                elif aac == BOM_PRECIS_AAC:
                    if kind == 'precis':
                        d['short_text'] = text
                    elif kind == 'probability_of_precipitation':
                        try:
                            d['rain_chance'] = int(text.rstrip('%'))
                        except ValueError:
                            pass
                    elif kind in ('air_temperature_minimum', 'air_temperature_maximum'):
                        try:
                            d['temp_min' if kind.endswith('minimum') else 'temp_max'] = int(text)
                        except ValueError:
                            pass
                    elif kind == 'forecast_icon_code':
                        try:
                            d['icon_descriptor'] = BOM_ICONS.get(int(text))
                        except ValueError:
                            pass
    data = []
    for day in sorted(days):
        d = days[day]
        if not d.get('extended_text') and not d.get('short_text'):
            continue
        midnight = datetime(day.year, day.month, day.day, tzinfo=CANBERRA_TZ)
        data.append({
            'date': midnight.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
            'temp_min': d.get('temp_min'),
            'temp_max': d.get('temp_max'),
            'extended_text': d.get('extended_text'),
            'short_text': d.get('short_text'),
            'icon_descriptor': d.get('icon_descriptor'),
            'rain': {'chance': d.get('rain_chance')},
        })
    issue = root.findtext('amoc/issue-time-utc')
    try:
        issued = datetime.strptime(issue or '', '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc)
    except ValueError:
        raise ValueError('bad issue time %r' % issue)
    # a restructured file must not replace the last good one with blanks:
    # count days with both the text and a max
    complete = sum(1 for day in sorted(days)
                   if days[day].get('extended_text')
                   and (days[day].get('temp_max') is not None
                        or rest_of_today(days[day], issued)))
    if complete < BOM_MIN_DAYS:
        raise ValueError('forecast text and temperatures for only %d days' % complete)
    first = [d for d in days.values() if d.get('period') == '0']
    if not first:
        raise ValueError('no period 0 (today)')
    if first[0].get('temp_max') is None and not rest_of_today(first[0], issued):
        raise ValueError('no max for today in a morning issue')
    age = (datetime.now(timezone.utc) - issued).total_seconds()
    if age > BOM_MAX_AGE_S or age < -CLOCK_SKEW_S:
        raise ValueError('issued %s, %.1f days ago' % (issue, age / 86400))
    return {'issue_time': issue, 'source': BOM_FTP_URL, 'data': data}


def rest_of_today(d, issued):
    """Is this BOM's period 0 of an afternoon or evening issue, the rest of
    today, which has no max? (The morning issue's period 0 starts at 4am and
    does have one.)"""
    start = d.get('start')
    return (d.get('period') == '0' and start is not None and start.tzinfo is not None
            and (start.hour >= 12 or issued.astimezone(CANBERRA_TZ).hour >= 12)
            and start.date() == issued.astimezone(CANBERRA_TZ).date())


def keep_today_temps(daily, old):
    """BOM's late-afternoon and evening issues drop the rest of today's min
    and max; keep today's (only) from the previous issue. A malformed old file
    is ignored."""
    today = datetime.now(CANBERRA_TZ).date()
    key = datetime(today.year, today.month, today.day, tzinfo=CANBERRA_TZ).astimezone(
        timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    old_days = old.get('data') if isinstance(old, dict) else None
    p = next((d for d in old_days if isinstance(d, dict) and d.get('date') == key),
             None) if isinstance(old_days, list) else None
    for d in daily['data']:
        if p and d['date'] == key:
            for k in ('temp_min', 'temp_max'):
                if d[k] is None and isinstance(p.get(k), int):
                    d[k] = p[k]
    return daily


def fetch_bom_daily():
    with urllib.request.urlopen(BOM_FTP_URL, timeout=30) as resp:
        return parse_bom_daily(resp.read())


def get_latest_issue_time(model_name):
    """Get the issue_time of the current latest forecast for a model"""
    filepath = os.path.join(LATEST_DIR, f'{model_name}.json')
    if not os.path.exists(filepath):
        return None

    try:
        with open(filepath, 'r') as f:
            data = json.load(f)
            return data.get('issue_time')
    except (json.JSONDecodeError, IOError):
        return None


def get_archive_path(model_name, date=None):
    """Get archive file path for a date: archive/YYYY/MM/DD_model.jsonl"""
    if date is None:
        date = datetime.now(CANBERRA_TZ)
    archive_dir = os.path.join(ARCHIVE_DIR, date.strftime('%Y'), date.strftime('%m'))
    os.makedirs(archive_dir, exist_ok=True)
    return os.path.join(archive_dir, f"{date.strftime('%d')}_{model_name}.jsonl")


def is_already_archived(archive_path, issue_time):
    """Check if this issue_time is already in the archive file"""
    if not os.path.exists(archive_path):
        return False

    with open(archive_path, 'r') as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    data = json.loads(line)
                    if data.get('issue_time') == issue_time:
                        return True
                except json.JSONDecodeError:
                    continue
    return False


def group_forecasts_by_date(forecasts):
    """Group forecast points by their valid date in Canberra timezone"""
    by_date = {}
    for f in forecasts:
        valid_time = f['valid_time']
        # Parse the valid_time and convert to Canberra date
        if valid_time.endswith('Z'):
            dt = datetime.fromisoformat(valid_time.replace('Z', '+00:00'))
        else:
            dt = datetime.fromisoformat(valid_time)
        canberra_dt = dt.astimezone(CANBERRA_TZ)
        date_key = canberra_dt.date()
        if date_key not in by_date:
            by_date[date_key] = []
        by_date[date_key].append(f)
    return by_date


def log_forecast(model_name, forecast_data):
    """Save forecast to latest/ and archive to archive/YYYY/MM/DD_model.jsonl for each day"""
    os.makedirs(LATEST_DIR, exist_ok=True)

    issue_time = forecast_data['issue_time']

    # Check if this is a new forecast run
    last_issue = get_latest_issue_time(model_name)
    if last_issue == issue_time:
        return False  # Already have this forecast

    # Save to latest/ (overwrite)
    latest_path = os.path.join(LATEST_DIR, f'{model_name}.json')
    with open(latest_path, 'w') as f:
        json.dump(forecast_data, f)

    # Group forecasts by date and archive to each day's file
    forecasts_by_date = group_forecasts_by_date(forecast_data['forecasts'])
    for date, day_forecasts in forecasts_by_date.items():
        day_data = {
            'issue_time': issue_time,
            'forecasts': day_forecasts,
        }
        archive_path = get_archive_path(model_name, datetime.combine(date, datetime.min.time()))
        if not is_already_archived(archive_path, issue_time):
            with open(archive_path, 'a') as f:
                f.write(json.dumps(day_data) + '\n')

    return True


WEEKLY_DAYS = 8
WEEKLY_VARS = {
    'wind': 'wind_speed_10m',
    'gust': 'wind_gusts_10m',
    'dir': 'wind_direction_10m',
    'temp': 'temperature_2m',
    'precip': 'precipitation',
    'code': 'weather_code',
    'day': 'is_day',
}


def fetch_weekly():
    """Hourly multi-variable forecast for the web UI's weekly table.
    Times are Canberra wall-clock strings; wind in knots."""
    params = {
        'latitude': CANBERRA_LAT,
        'longitude': CANBERRA_LON,
        'hourly': ','.join(WEEKLY_VARS.values()),
        'models': ','.join(OPEN_METEO_MODELS.values()),
        'timezone': 'Australia/Sydney',
        'forecast_days': WEEKLY_DAYS,
        'wind_speed_unit': 'kn',
    }
    resp = open_meteo_get(params)
    hourly = resp.json().get('hourly', {})
    times = hourly.get('time', [])
    models = {}
    for model_name, model_key in OPEN_METEO_MODELS.items():
        m = {}
        for short, var in WEEKLY_VARS.items():
            vals = hourly.get(f'{var}_{model_key}') or []
            if short in ('dir', 'code', 'day'):
                vals = [None if v is None else int(v) for v in vals]
            else:
                vals = [None if v is None else round(v, 1) for v in vals]
            m[short] = vals
        if any(v is not None for v in m['wind']):
            models[model_name] = m
    if not times or not models:
        return None
    return {'updated': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
            'time': times, 'models': models}


def write_json_atomic(path, obj):
    """Write via a unique temp file so concurrent writers can't corrupt it."""
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), suffix='.tmp')
    try:
        with os.fdopen(fd, 'w') as f:
            json.dump(obj, f, separators=(',', ':'))
        os.chmod(tmp, 0o664)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def read_archive_lines(model_name, date):
    path = get_archive_path(model_name, datetime.combine(date, datetime.min.time()))
    if not os.path.exists(path):
        return []
    lines = []
    with open(path) as f:
        for line in f:
            try:
                lines.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return lines


def bom_issue_date(line):
    """Canberra date a BOM archive line was issued, or None."""
    try:
        return datetime.strptime(line['issue_time'], '%Y-%m-%dT%H:%M:%SZ').replace(
            tzinfo=timezone.utc).astimezone(CANBERRA_TZ).date()
    except (KeyError, TypeError, ValueError):
        return None


def write_day_summary(date, fresh=None):
    """Write archive/YYYY/MM/DD.json holding one forecast per model for the day,
    so the web UI needs one request instead of one per model plus live APIs.

    Open-Meteo models use the fresh fetch if given, else the last archived line.
    BOM uses the archived line with most points: its rolling window means later
    issues lose the earlier hours of the day."""
    models, issued = {}, {}
    for model_name in list(OPEN_METEO_MODELS) + ['bom']:
        if model_name != 'bom' and fresh and model_name in fresh:
            points = group_forecasts_by_date(fresh[model_name]['forecasts']).get(date)
            if points:
                models[model_name] = points
                issued[model_name] = fresh[model_name]['issue_time']
                continue
        lines = read_archive_lines(model_name, date)
        if model_name == 'bom' and not any(
                (bom_issue_date(l) or date.min) >= date - timedelta(days=1) for l in lines):
            # no issue from the day or the day before: what is left is from
            # before BOM stopped serving forecasts (9 Dec 2026), not current
            continue
        if not lines:
            continue
        if model_name == 'bom':
            best = max(lines, key=lambda l: len(l.get('forecasts') or []))
        else:
            best = lines[-1]
        if best.get('forecasts'):
            models[model_name] = best['forecasts']
            issued[model_name] = best.get('issue_time')
    if not models:
        return
    path = os.path.join(ARCHIVE_DIR, date.strftime('%Y'), date.strftime('%m'),
                        date.strftime('%d') + '.json')
    # issued: when each model's forecast was made, so readers can tell an
    # archived fallback from a fresh fetch
    write_json_atomic(path, {'updated': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
                             'issued': issued, 'models': models})


def backfill_summaries():
    """Write day summaries for every date in the archive."""
    dates = set()
    for root, _, files in os.walk(ARCHIVE_DIR):
        parts = os.path.relpath(root, ARCHIVE_DIR).split(os.sep)
        if len(parts) != 2:
            continue
        for fn in files:
            if fn.endswith('.jsonl'):
                try:
                    dates.add(datetime.strptime(f"{parts[0]}-{parts[1]}-{fn[:2]}", '%Y-%m-%d').date())
                except ValueError:
                    pass
    for date in sorted(dates):
        write_day_summary(date)
    print(f"Wrote {len(dates)} day summaries")


# Subscribable calendar (webcal://lbgweather.au/forecast.ics): one all-day
# event per day, summarising the sailing hours of the weekly forecast
ICS_FILE = "forecast.ics"
ICS_STATE = os.path.join(LATEST_DIR, "ics_days.json")
ICS_MODEL = 'ecmwf'
ICS_KEEP_DAYS = 14  # past days kept in the calendar
ICS_START_HOUR = 5  # matches DAY_START_HOUR/DAY_END_HOUR in index.html
ICS_END_HOUR = 21
COMPASS = ['N', 'NE', 'E', 'SE', 'S', 'SW', 'W', 'NW']


def compass(deg):
    return COMPASS[int((deg % 360) / 45 + 0.5) % 8]


def wmo_emoji(code, is_day=True):
    if code is None:
        return ''
    if code <= 1:
        return ('☀️' if code == 0 else '🌤️') if is_day else '🌙'
    if code == 2:
        return '⛅' if is_day else '☁️'
    if code == 3:
        return '☁️'
    if code in (45, 48):
        return '🌫️'
    if 51 <= code <= 57 or 80 <= code <= 82:
        return '🌦️'
    if 61 <= code <= 67:
        return '🌧️'
    if 71 <= code <= 77 or code in (85, 86):
        return '🌨️'
    if code >= 95:
        return '⛈️'
    return ''


def hour_label(h):
    return f"{h % 12 or 12}{'am' if h < 12 else 'pm'}"


def ics_day_events(weekly, bom_daily):
    """Build {date: {summary, description}} for each forecast day."""
    m = weekly.get('models', {}).get(ICS_MODEL)
    if not m:
        return {}
    bom_text = {}
    for d in (bom_daily or {}).get('data', []):
        try:
            date = datetime.fromisoformat(d['date'].replace('Z', '+00:00')).astimezone(CANBERRA_TZ)
            bom_text[date.date().isoformat()] = d.get('extended_text') or d.get('short_text') or ''
        except (KeyError, ValueError):
            pass

    days = {}
    for i, t in enumerate(weekly['time']):
        hour = int(t[11:13])
        if ICS_START_HOUR <= hour <= ICS_END_HOUR:
            days.setdefault(t[:10], []).append(i)

    def val(var, i):
        arr = m.get(var) or []
        return arr[i] if i < len(arr) else None

    events = {}
    for date, idx in days.items():
        wind = [(val('wind', i), val('dir', i)) for i in idx]
        wind = [(w, d) for w, d in wind if w is not None and d is not None]
        if not wind:
            continue  # model range ends before this day
        speeds = [w for w, _ in wind]
        gusts = [g for g in (val('gust', i) for i in idx) if g is not None]
        temps = [x for x in (val('temp', i) for i in idx) if x is not None]
        rain = sum(x for x in (val('precip', i) for i in idx) if x is not None)
        codes = [c for c in (val('code', i) for i in idx) if c is not None]
        # speed-weighted mean direction, so calm hours don't dominate
        u = sum(w * math.sin(math.radians(d)) for w, d in wind)
        v = sum(w * math.cos(math.radians(d)) for w, d in wind)
        mean_dir = compass(math.degrees(math.atan2(u, v)))

        # peak wind: the calm early mornings make a min-max range uninformative
        summary = f"{mean_dir} {round(max(speeds))} kt"
        if gusts:
            summary += f", gusts {round(max(gusts))}"
        if temps:
            summary += f" · {round(max(temps))}°"
        if codes:
            summary += f" {wmo_emoji(max(codes))}"
        if rain >= 0.5:
            summary += f" {rain:.0f}mm" if rain >= 1.5 else f" {rain:.1f}mm"

        lines = []
        if bom_text.get(date):
            lines += [f"BOM: {bom_text[date]}", ""]
        lines.append(f"{ICS_MODEL.upper()} (wind kt, gust):")
        for i in idx:
            h = int(weekly['time'][i][11:13])
            if h % 3 != 2:  # 5, 8, 11, 14, 17, 20
                continue
            w, d, g = val('wind', i), val('dir', i), val('gust', i)
            if w is None:
                continue
            row = f"{hour_label(h):>4} {compass(d) if d is not None else '?':>2} {round(w)}"
            if g is not None:
                row += f" g{round(g)}"
            tp = val('temp', i)
            if tp is not None:
                row += f"  {round(tp)}°"
            row += f" {wmo_emoji(val('code', i), val('day', i) != 0)}"
            pr = val('precip', i)
            if pr:
                row += f" {pr:.1f}mm"
            lines.append(row)
        lines += ["", "https://lbgweather.au/#weekly"]
        events[date] = {'summary': summary, 'description': '\n'.join(lines)}
    return events


def ics_escape(text):
    return (text.replace('\\', '\\\\').replace(';', '\\;')
            .replace(',', '\\,').replace('\n', '\\n'))


def ics_fold(line):
    """Fold to 75 octets per RFC 5545, without splitting UTF-8 characters."""
    out, cur = [], b''
    for ch in line:
        b = ch.encode('utf-8')
        if len(cur) + len(b) > (75 if not out else 74):
            out.append(cur)
            cur = b''
        cur += b
    out.append(cur)
    return '\r\n '.join(x.decode('utf-8') for x in out)


def write_ics(path=ICS_FILE):
    with open(os.path.join(LATEST_DIR, 'weekly.json')) as f:
        weekly = json.load(f)
    try:
        with open(os.path.join(LATEST_DIR, 'bom_daily.json')) as f:
            bom_daily = json.load(f)
    except (IOError, ValueError):
        bom_daily = None
    try:
        with open(ICS_STATE) as f:
            state = json.load(f)
    except (IOError, ValueError):
        state = {}

    # keep the last forecast for past days; forecast days are replaced
    today = datetime.now(CANBERRA_TZ).date()
    updated = weekly.get('updated', '')
    for date, ev in ics_day_events(weekly, bom_daily).items():
        if date >= today.isoformat():
            ev['updated'] = updated
            state[date] = ev
    cutoff = (today - timedelta(days=ICS_KEEP_DAYS)).isoformat()
    state = {d: e for d, e in state.items() if d >= cutoff}
    write_json_atomic(ICS_STATE, state)

    now = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    lines = [
        'BEGIN:VCALENDAR',
        'VERSION:2.0',
        'PRODID:-//lbgweather.au//Wind Forecast//EN',
        'CALSCALE:GREGORIAN',
        'METHOD:PUBLISH',
        'X-WR-CALNAME:LBG Wind Forecast',
        'X-WR-CALDESC:Lake Burley Griffin wind and weather forecast from lbgweather.au',
        'X-WR-TIMEZONE:Australia/Sydney',
        'REFRESH-INTERVAL;VALUE=DURATION:PT1H',
        'X-PUBLISHED-TTL:PT1H',
    ]
    for date in sorted(state):
        ev = state[date]
        d = datetime.strptime(date, '%Y-%m-%d').date()
        desc = ev['description']
        if ev.get('updated'):
            upd = datetime.fromisoformat(ev['updated'].replace('Z', '+00:00')).astimezone(CANBERRA_TZ)
            desc += f"\nForecast issued {upd.strftime('%a %-d %b %-I:%M%p').replace('AM', 'am').replace('PM', 'pm')}"
        lines += [
            'BEGIN:VEVENT',
            f'UID:{d.strftime("%Y%m%d")}-wind@lbgweather.au',
            f'DTSTAMP:{now}',
            f'DTSTART;VALUE=DATE:{d.strftime("%Y%m%d")}',
            f'DTEND;VALUE=DATE:{(d + timedelta(days=1)).strftime("%Y%m%d")}',
            f'SUMMARY:{ics_escape(ev["summary"])}',
            f'DESCRIPTION:{ics_escape(desc)}',
            'URL:https://lbgweather.au/#weekly',
            'TRANSP:TRANSPARENT',
            'END:VEVENT',
        ]
    lines.append('END:VCALENDAR')
    body = '\r\n'.join(ics_fold(x) for x in lines) + '\r\n'

    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(path)), suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='') as f:
            f.write(body)
        os.chmod(tmp, 0o664)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise
    return len(state)


def main():
    if '--backfill' in sys.argv:
        backfill_summaries()
        return

    print(f"Fetching forecasts at {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")

    om_forecasts = None
    failed = []
    # Fetch Open-Meteo forecasts (GFS, ICON, GEM, JMA)
    try:
        om_forecasts = fetch_open_meteo_forecasts()
        missing = [m for m in OPEN_METEO_MODELS if m not in om_forecasts]
        if missing:
            print(f"  Open-Meteo: no data for {', '.join(missing)}")
            failed.append('Open-Meteo')
        for model_name, data in om_forecasts.items():
            if log_forecast(model_name, data):
                print(f"  {model_name.upper()}: logged {len(data['forecasts'])} forecast points "
                      f"(issue: {data['issue_time']})")
            else:
                print(f"  {model_name.upper()}: already logged (issue: {data['issue_time']})")
    except Exception as e:
        print(f"  Open-Meteo error: {e}")
        failed.append('Open-Meteo')

    # BOM daily forecast, served as-is so the web UI needs no third-party fetch
    try:
        path = os.path.join(LATEST_DIR, 'bom_daily.json')
        try:
            with open(path) as f:
                old = json.load(f)
        except (OSError, ValueError):
            old = None
        daily = keep_today_temps(fetch_bom_daily(), old)
        os.makedirs(LATEST_DIR, exist_ok=True)
        write_json_atomic(path, daily)
        print(f"  BOM daily: {len(daily['data'])} days (issue: {daily['issue_time']})")
    except Exception as e:
        print(f"  BOM daily error: {e}")
        failed.append('BOM daily')

    try:
        weekly = fetch_weekly()
        if weekly:
            os.makedirs(LATEST_DIR, exist_ok=True)
            write_json_atomic(os.path.join(LATEST_DIR, 'weekly.json'), weekly)
            print(f"  Weekly: {len(weekly['time'])} hours, {len(weekly['models'])} models")
        else:
            print("  Weekly: no data available")
            failed.append('Weekly')
    except Exception as e:
        print(f"  Weekly error: {e}")
        failed.append('Weekly')

    try:
        n = write_ics()
        print(f"  Calendar: {n} days")
    except Exception as e:
        print(f"  Calendar error: {e}")
        failed.append('Calendar')

    today = datetime.now(CANBERRA_TZ).date()
    for i in range(FORECAST_DAYS):
        try:
            write_day_summary(today + timedelta(days=i), om_forecasts)
        except Exception as e:
            print(f"  summary error for {today + timedelta(days=i)}: {e}")

    # non-zero exit lets cron alert on repeated failures
    if failed:
        print(f"  FAILED: {', '.join(failed)}")
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
