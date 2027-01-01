#!/usr/bin/env python3
"""Build water_quality_reports/history.html: weekly NCA results for the
Yarralumla sites against rainfall and air temperature.

Reads the archived results PDFs (see water_quality.py), takes the daily
rainfall and maximum temperature from the Open-Meteo archive, and writes a
self-contained page plus history_data.csv / .json for further analysis.

Weather windows run back from each site's own sample date: a site is often
resampled a day or two after the rest, and the report gives the resample.

Rebuilds only when a PDF or this code is newer than the page or the page is a
day old, so it is cheap to run hourly. --force rebuilds regardless. If a PDF
yields no results or the weather can't be fetched it exits non-zero without
touching the published files, so the hourly cron reports it and retries.
"""

import argparse
import csv
import io
import json
import os
import statistics
import sys
import time
from datetime import date, datetime, timedelta, timezone

import requests

import wq_pdf

REPORT_DIR = 'water_quality_reports'
SITES = [('LBG514', 'Yarralumla Beach'), ('LBG533', 'Yarralumla Bay')]
LAT, LON = -35.30, 149.10
ARCHIVE_URL = 'https://archive-api.open-meteo.com/v1/archive'
REBUILD_AGE_S = 86400
METRICS = ['enterococci', 'bga_cells', 'biovolume', 'water_temp', 'turbidity', 'alert']


def load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def write_atomic(path, text):
    with open(path + '.tmp', 'w') as f:
        f.write(text)
    os.replace(path + '.tmp', path)


def pdf_paths(report_dir):
    """The archived PDFs, whatever the case of their extension."""
    try:
        names = os.listdir(report_dir)
    except OSError:
        return []
    return sorted(os.path.join(report_dir, n) for n in names
                  if n.lower().endswith('.pdf'))


def parse_reports(report_dir, cache_path):
    """({sample_date: {site_code: {metric: value}}}, [problem PDFs]).

    Per-PDF results are cached, keyed by file and parser version."""
    cache = load_json(cache_path, {})
    out, fresh, problems = {}, {}, []
    for path in pdf_paths(report_dir):
        name = os.path.basename(path)
        st = os.stat(path)
        key = '%s:%d:%d:v%d' % (name, st.st_size, int(st.st_mtime), wq_pdf.PARSER_VERSION)
        r = cache.get(key)
        if r is None:
            try:
                r = wq_pdf.parse(path)
            except Exception as e:
                print('cannot parse %s: %s' % (name, e), file=sys.stderr)
                problems.append(name)
                continue
        if not r.get('sample_date') or not any(
                m in site for site in r.get('sites', {}).values() for m in METRICS):
            print('no results found in %s' % name, file=sys.stderr)
            problems.append(name)
            continue
        # only good results are cached, so a failure is retried every run
        fresh[key] = r
        # a later upload for the same date (e.g. "..._0.pdf") wins
        out[r['sample_date']] = r['sites']
    write_atomic(cache_path, json.dumps(fresh, indent=1, sort_keys=True))
    return out, problems


def write_water_temp(results, path):
    """Write the median water temperature over all sites in the latest report
    with any, for the front page."""
    for sd in sorted(results, reverse=True):
        temps = [s['water_temp'] for s in results[sd].values()
                 if s.get('water_temp') is not None]
        if temps:
            write_atomic(path, json.dumps({
                'sample_date': sd, 'sites': len(temps),
                'median': round(statistics.median(temps), 1)}))
            return


def fetch_weather(start, end, cache_path):
    """({date: {'rain': mm, 'tmax': C}}, fetched ok), falling back to the cache."""
    cache = load_json(cache_path, {})
    try:
        resp = requests.get(ARCHIVE_URL, timeout=60, params={
            'latitude': LAT, 'longitude': LON,
            'start_date': start.isoformat(), 'end_date': end.isoformat(),
            'daily': 'precipitation_sum,temperature_2m_max',
            'timezone': 'Australia/Sydney'})
        resp.raise_for_status()
        d = resp.json()['daily']
        cols = [d['time'], d['precipitation_sum'], d['temperature_2m_max']]
        check_daily(cols, start, end)
        for day, rain, tmax in zip(*cols):
            if rain is not None or tmax is not None:
                cache[day] = {'rain': rain, 'tmax': tmax}
        write_atomic(cache_path, json.dumps(cache, indent=0, sort_keys=True))
    except Exception as e:
        print('weather fetch failed: %s' % e, file=sys.stderr)
        return cache, False
    return cache, True


# the archive lags real time by a few days, so only older days must be filled
ARCHIVE_LAG_DAYS = 7


def check_daily(cols, start, end):
    """Raise ValueError unless cols is one numeric (or null) value per day
    from start to end, with nothing missing before the archive lag."""
    days, rain, tmax = cols
    n = (end - start).days + 1
    if any(len(c) != n for c in cols):
        raise ValueError('expected %d days, got %s' % (n, [len(c) for c in cols]))
    for i, day in enumerate(days):
        want = start + timedelta(days=i)
        if day != want.isoformat():
            raise ValueError('unexpected date %r, wanted %s' % (day, want))
        for v in (rain[i], tmax[i]):
            if v is None:
                if want <= end - timedelta(days=ARCHIVE_LAG_DAYS):
                    raise ValueError('no data for %s' % day)
            elif isinstance(v, bool) or not isinstance(v, (int, float)):
                raise ValueError('bad value %r for %s' % (v, day))


def window(weather, d, days):
    """Rain total and max temperature over the days before sample date d."""
    vals = [weather.get((d - timedelta(days=i)).isoformat()) or {}
            for i in range(1, days + 1)]
    # only a complete window counts: a partial one understates both
    rain = [v.get('rain') for v in vals]
    tmax = [v.get('tmax') for v in vals]
    return (round(sum(rain), 1) if None not in rain else None,
            max(tmax) if None not in tmax else None)


def weather_cols(weather, d, prefix=''):
    rain7, tmax7 = window(weather, d, 7)
    rain3, _ = window(weather, d, 3)
    return {prefix + 'rain7': rain7, prefix + 'rain3': rain3, prefix + 'tmax7': tmax7}


def build_rows(results, weather):
    """One row per report: report-date weather (for the chart bars), then per
    site its own sample date, weather before that date and results."""
    rows = []
    for sd in sorted(results):
        row = {'date': sd}
        row.update(weather_cols(weather, date.fromisoformat(sd)))
        for code, _ in SITES:
            s = results[sd].get(code)
            if not s:
                continue
            site_date = s.get('sample_date') or sd
            row[code + '_date'] = site_date
            row.update(weather_cols(weather, date.fromisoformat(site_date), code + '_'))
            for m in METRICS:
                row['%s_%s' % (code, m)] = s.get(m)
        rows.append(row)
    return rows


CSV_COLS = ['date', 'rain7', 'rain3', 'tmax7'] + [
    '%s_%s' % (c, m) for c, _ in SITES
    for m in ['date', 'rain7', 'rain3', 'tmax7'] + METRICS]


def to_csv(rows):
    cols = CSV_COLS
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=cols)
    w.writeheader()
    for r in rows:
        w.writerow({k: ('' if r.get(k) is None else r[k]) for k in cols})
    return buf.getvalue()


def needs_rebuild(report_dir, out):
    try:
        built = os.path.getmtime(out)
    except OSError:
        return True
    if time.time() - built > REBUILD_AGE_S:
        return True
    inputs = pdf_paths(report_dir) + [
        os.path.abspath(__file__), wq_pdf.__file__]
    return any(os.path.getmtime(p) > built for p in inputs)


PAGE = r'''<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Yarralumla Water Quality History</title>
<script src="/js/chart.js"></script>
<script src="/js/chartjs-adapter-date-fns.js"></script>
<style>
body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; margin: 0; background: #f4f6f8; color: #2c3e50; }
main { max-width: 1100px; margin: 0 auto; padding: 16px; }
h1 { font-size: 22px; margin: 8px 0 4px; }
.sub { color: #7f8c8d; font-size: 14px; margin-bottom: 12px; }
.card { background: #fff; border-radius: 8px; box-shadow: 0 1px 3px rgba(0,0,0,.08); padding: 14px 16px; margin-bottom: 16px; }
.card h2 { font-size: 16px; margin: 0 0 4px; }
.card p.note { font-size: 13px; color: #7f8c8d; margin: 0 0 8px; }
.chart { position: relative; height: 320px; }
.chart.short { height: 200px; }
.range button { font-size: 14px; padding: 4px 12px; border: 1px solid #3498db; background: #fff; color: #3498db; border-radius: 4px; cursor: pointer; }
.range button.on { background: #3498db; color: #fff; }
table { border-collapse: collapse; font-size: 13px; width: 100%; }
th, td { padding: 4px 6px; border-bottom: 1px solid #eee; text-align: right; white-space: nowrap; }
th:first-child, td:first-child { text-align: left; }
thead th { background: #f5f5f5; position: sticky; top: 0; }
.scroll { overflow-x: auto; max-height: 480px; }
.pos { color: #c0392b; } .neg { color: #2471a3; }
a { color: #3498db; }
</style>
</head>
<body>
<main>
<h1>Yarralumla Water Quality History</h1>
<div class="sub">NCA weekly beach monitoring results for Yarralumla Beach (LBG514) and Yarralumla Bay (LBG533),
with rainfall and maximum air temperature over the 7 days before each sample.
Updated __UPDATED__.</div>
<div class="card range">Show: <span id="ranges"></span></div>

<div class="card"><h2>Enterococci (bacteria) and rainfall</h2>
<p class="note">MPN/100mL, log scale. Bars: rainfall in the 7 days before the report's sample date. Hover a point for the weather before that site's own sample (a site is sometimes resampled a day or two later).</p>
<div class="chart"><canvas id="cEntero"></canvas></div></div>

<div class="card"><h2>Blue-green algae and air temperature</h2>
<p class="note">Total cyanobacteria cells/mL, log scale. Line: highest air temperature in the 7 days before the report's sample date. Hover a point for the weather before that site's own sample (a site is sometimes resampled a day or two later).</p>
<div class="chart"><canvas id="cAlgae"></canvas></div></div>

<div class="card"><h2>Proposed recreational alert level</h2>
<p class="note">The lab's proposed blue-green algae alert level for each site (reported from October 2025).</p>
<div class="chart short"><canvas id="cAlert"></canvas></div></div>

<div class="card"><h2>Water temperature</h2>
<p class="note">Measured at sampling, with the 7-day maximum air temperature for comparison.</p>
<div class="chart"><canvas id="cTemp"></canvas></div></div>

<div class="card"><h2>Turbidity and rainfall</h2>
<p class="note">NTU. Bars: rainfall in the 7 days before the report's sample date. Hover a point for the weather before that site's own sample (a site is sometimes resampled a day or two later).</p>
<div class="chart"><canvas id="cTurb"></canvas></div></div>

<div class="card"><h2>Correlations</h2>
<p class="note">Spearman rank correlation for the selected period (+1: rise together, &minus;1: one rises as the other falls, near 0: no relationship).
Small samples give noisy values; n is the number of weeks with both values.
Weather is for the days before each site's own sample date.</p>
<div class="scroll"><table id="corr"></table></div></div>

<div class="card"><h2>Data</h2>
<p class="note">Download: <a href="history_data.csv">history_data.csv</a> &middot; <a href="history_data.json">history_data.json</a> &middot;
<a href="./">source PDFs</a>. Lab values reported as limits (e.g. &lt;10) are shown as the limit.
Weather: <a href="https://open-meteo.com/">Open-Meteo</a> historical data for the lake (modelled, not a rain gauge).</p>
<div class="scroll"><table id="data"></table></div></div>
</main>
<script>
const ROWS = __DATA__;
const SITES = __SITES__;
const COLOURS = ['#e67e22', '#2980b9'];
const RAIN = 'rgba(52, 152, 219, 0.25)', AIR = '#c0392b';
const charts = {};

function sel(range) {
    return range === 'all' ? ROWS : ROWS.filter(r => r.date.startsWith(range));
}
function num(v) {
    return typeof v === 'number' ? v : null;
}
function pts(rows, key) {
    // nulls, not omitted points, so missing weeks break the line
    return rows.map(r => ({x: r.date, y: num(r[key])}));
}
function siteWeather(r, code) {
    // weather before this site's own sample date
    const f = v => v === null || v === undefined ? '?' : v;
    if (!r[code + '_date']) return '';
    return 'rain ' + f(r[code + '_rain3']) + ' mm (3 days), ' + f(r[code + '_rain7']) +
        ' mm (7 days), max air ' + f(r[code + '_tmax7']) + '°C';
}
function siteDate(r, code) {
    // a resampled site has its own, later, date
    return r[code + '_date'] || r.date;
}
function siteLines(rows, metric) {
    return SITES.map(([code, name], i) => ({
        type: 'line', label: name,
        data: rows.map(r => ({x: siteDate(r, code), y: num(r[code + '_' + metric]),
                              before: siteWeather(r, code)})),
        borderColor: COLOURS[i], backgroundColor: COLOURS[i], tension: 0.2,
        pointRadius: 3, spanGaps: false, yAxisID: 'y', order: 1}));
}
function rainBars(rows) {
    return {type: 'bar', label: 'Rain, 7 days before report date (mm)', data: pts(rows, 'rain7'),
            backgroundColor: RAIN, yAxisID: 'y2', order: 2, barPercentage: 1, categoryPercentage: 1};
}
function airLine(rows, axis) {
    return {type: 'line', label: 'Max air temp, 7 days before report date (°C)', data: pts(rows, 'tmax7'),
            borderColor: AIR, backgroundColor: AIR, borderDash: [5, 4], pointRadius: 2,
            yAxisID: axis, order: 0};
}
const LEVELS = ['Nil', 'Low', 'Medium', 'High', 'Extreme'];
const LEVEL_COLOURS = ['#95a5a6', '#27ae60', '#f39c12', '#c0392b', '#7d3c98'];
function levelOf(v) {
    const i = typeof v === 'string' ? LEVELS.indexOf(v === 'None' ? 'Nil' : v) : -1;
    return i < 0 ? null : i;
}
function alertChart(rows) {
    // offset the two sites slightly so equal levels don't hide each other
    const ds = SITES.map(([code, name], i) => ({
        type: 'line', label: name, stepped: 'middle', spanGaps: false,
        data: rows.map(r => {
            const l = levelOf(r[code + '_alert']);
            return {x: siteDate(r, code), y: l === null ? null : l + (i ? -0.08 : 0.08), level: l};
        }),
        borderColor: COLOURS[i], borderWidth: 2, pointRadius: 5,
        pointBackgroundColor: ctx => ctx.raw && ctx.raw.level !== null ? LEVEL_COLOURS[ctx.raw.level] : COLOURS[i],
        pointBorderColor: COLOURS[i]}));
    const o = opts('', 'linear');
    o.scales.y = {min: -0.4, max: 4.4, ticks: {stepSize: 1, callback: v => LEVELS[v] || ''}};
    o.plugins.tooltip.callbacks.label = ctx => ctx.dataset.label + ': ' +
        (ctx.raw.level === null ? 'not reported' : LEVELS[ctx.raw.level]);
    return [ds, o];
}
function opts(yTitle, yType, y2Title) {
    const o = {
        responsive: true, maintainAspectRatio: false, interaction: {mode: 'x', intersect: false},
        scales: {
            x: {type: 'time', time: {unit: 'month', tooltipFormat: 'EEE d MMM yyyy'}},
            y: {type: yType, title: {display: true, text: yTitle}},
        },
        plugins: {legend: {position: 'bottom'},
                  tooltip: {callbacks: {afterLabel: ctx => ctx.raw && ctx.raw.before ?
                      '  before sampling: ' + ctx.raw.before : ''}}},
    };
    if (y2Title) o.scales.y2 = {position: 'right', title: {display: true, text: y2Title},
                                grid: {drawOnChartArea: false}, beginAtZero: true};
    return o;
}
function draw(id, datasets, options) {
    if (charts[id]) charts[id].destroy();
    charts[id] = new Chart(document.getElementById(id), {type: 'line', data: {datasets}, options});
}

function ranks(a) {
    const idx = a.map((v, i) => [v, i]).sort((p, q) => p[0] - q[0]);
    const r = new Array(a.length);
    for (let i = 0; i < idx.length;) {
        let j = i;
        while (j + 1 < idx.length && idx[j + 1][0] === idx[i][0]) j++;
        for (let k = i; k <= j; k++) r[idx[k][1]] = (i + j) / 2 + 1;
        i = j + 1;
    }
    return r;
}
function spearman(rows, a, b) {
    const p = rows.filter(r => typeof r[a] === 'number' && typeof r[b] === 'number');
    if (p.length < 5) return [null, p.length];
    const x = ranks(p.map(r => r[a])), y = ranks(p.map(r => r[b]));
    const mx = x.reduce((s, v) => s + v, 0) / x.length, my = y.reduce((s, v) => s + v, 0) / y.length;
    let sxy = 0, sxx = 0, syy = 0;
    for (let i = 0; i < x.length; i++) {
        sxy += (x[i] - mx) * (y[i] - my); sxx += (x[i] - mx) ** 2; syy += (y[i] - my) ** 2;
    }
    return [sxx && syy ? sxy / Math.sqrt(sxx * syy) : null, p.length];
}
function esc(s) {
    return String(s).replace(/[&<>"]/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}[c]));
}

function corrTable(rows) {
    // weather before each site's own sample date
    const drivers = [['rain3', 'Rain, 3 days before'], ['rain7', 'Rain, 7 days before'],
                     ['tmax7', 'Max air temp, 7 days'], ['water_temp', 'Water temperature']];
    const results = [['enterococci', 'Enterococci'], ['bga_cells', 'Blue-green algae'],
                     ['turbidity', 'Turbidity'], ['water_temp', 'Water temperature']];
    let h = '<thead><tr><th></th>' + SITES.map(([, n]) =>
        results.map(([, rn]) => '<th>' + esc(n) + '<br>' + esc(rn) + '</th>').join('')).join('') + '</tr></thead><tbody>';
    for (const [dk, dn] of drivers) {
        h += '<tr><td>' + esc(dn) + '</td>';
        for (const [code] of SITES) {
            for (const [rk] of results) {
                const a = code + '_' + dk;
                const b = code + '_' + rk;
                if (a === b) { h += '<td></td>'; continue; }
                const [rho, n] = spearman(rows, a, b);
                h += rho === null ? '<td>n=' + n + '</td>' :
                    '<td class="' + (rho > 0.3 ? 'pos' : rho < -0.3 ? 'neg' : '') + '">' +
                    rho.toFixed(2) + ' <small>(n=' + n + ')</small></td>';
            }
        }
        h += '</tr>';
    }
    document.getElementById('corr').innerHTML = h + '</tbody>';
}

function dataTable(rows) {
    const fmt = v => v === null || v === undefined ? '' : esc(v);
    const cols = [['date', 'resampled'], ['enterococci', 'Entero'], ['bga_cells', 'Algae'],
                  ['water_temp', 'Water °C'], ['turbidity', 'NTU'], ['alert', 'Alert']];
    let h = '<thead><tr><th>Sample date</th><th>Rain 3d</th><th>Rain 7d</th><th>Max air 7d</th>' +
        // a resampled site shows its own date and the weather before it
        SITES.map(([, n]) => cols.map(([, cn]) => '<th>' + esc(n.replace('Yarralumla ', '')) + ' ' + cn + '</th>').join('')).join('') +
        '</tr></thead><tbody>';
    for (const r of rows.slice().reverse()) {
        h += '<tr><td>' + esc(r.date) + '</td><td>' + fmt(r.rain3) + '</td><td>' + fmt(r.rain7) + '</td><td>' + fmt(r.tmax7) + '</td>' +
            SITES.map(([code]) => cols.map(([k]) => '<td>' +
                (k === 'date' ? (r[code + '_date'] && r[code + '_date'] !== r.date ?
                                 esc(r[code + '_date']) + '<br><small>' + esc(siteWeather(r, code)) + '</small>' : '')
                              : fmt(r[code + '_' + k])) + '</td>').join('')).join('') + '</tr>';
    }
    document.getElementById('data').innerHTML = h + '</tbody>';
}

function show(range) {
    const rows = sel(range);
    document.querySelectorAll('#ranges button').forEach(b => b.classList.toggle('on', b.dataset.r === range));
    draw('cEntero', [...siteLines(rows, 'enterococci'), rainBars(rows)], opts('MPN/100mL', 'logarithmic', 'Rain (mm)'));
    draw('cAlgae', [...siteLines(rows, 'bga_cells'), airLine(rows, 'y2')], opts('cells/mL', 'logarithmic', 'Air °C'));
    draw('cAlert', ...alertChart(rows));
    const t = opts('°C', 'linear');
    draw('cTemp', [...siteLines(rows, 'water_temp'), airLine(rows, 'y')], t);
    draw('cTurb', [...siteLines(rows, 'turbidity'), rainBars(rows)], opts('NTU', 'linear', 'Rain (mm)'));
    corrTable(rows);
    dataTable(rows);
    history.replaceState(null, '', '#' + range);
}

const years = [...new Set(ROWS.map(r => r.date.slice(0, 4)))].sort().reverse();
const ranges = [...years, 'all'];
document.getElementById('ranges').innerHTML = ranges.map(r =>
    '<button data-r="' + r + '">' + (r === 'all' ? 'All years' : r) + '</button>').join(' ');
document.querySelectorAll('#ranges button').forEach(b => b.addEventListener('click', () => show(b.dataset.r)));
const want = location.hash.slice(1);
show(ranges.includes(want) ? want : (years.includes('__DEFAULT_YEAR__') ? '__DEFAULT_YEAR__' : ranges[0]));
</script>
</body>
</html>
'''


def render(rows, default_year):
    def js(v):
        # safe inside <script>
        return json.dumps(v).replace('</', '<\\/')
    return (PAGE.replace('__DATA__', js(rows))
            .replace('__SITES__', js(SITES))
            .replace('__DEFAULT_YEAR__', default_year)
            .replace('__UPDATED__', time.strftime('%d %b %Y %H:%M')))


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--report-dir', default=REPORT_DIR)
    p.add_argument('--year', default=str(date.today().year),
                   help='period shown by default (default: this year)')
    p.add_argument('--force', action='store_true')
    args = p.parse_args(argv)
    d = args.report_dir
    out = os.path.join(d, 'history.html')
    # always parse (cached, so cheap) so unreadable reports keep failing
    results, problems = parse_reports(d, os.path.join(d, 'pdf_results.json'))
    # doesn't need the weather, so it isn't held up by a failed fetch
    write_water_temp(results, os.path.join(d, 'water_temp.json'))
    # on any failure keep the last good page (rather than one missing a week
    # or with stale weather) and leave it due for a rebuild, so the next run
    # retries and cron keeps reporting the failure until it is fixed
    if problems or not results:
        print('not rebuilding: %d unreadable report(s)' % len(problems), file=sys.stderr)
        return 1
    if not args.force and not needs_rebuild(d, out):
        return 0
    first = date.fromisoformat(min(results)) - timedelta(days=8)
    # the archive's last allowed day is today in UTC, a day behind Sydney
    # before 11am
    end = datetime.now(timezone.utc).date()
    weather, ok = fetch_weather(first, end, os.path.join(d, 'weather_daily.json'))
    if not ok:
        return 1
    rows = build_rows(results, weather)
    write_atomic(os.path.join(d, 'history_data.csv'), to_csv(rows))
    write_atomic(os.path.join(d, 'history_data.json'), json.dumps(rows, indent=1))
    write_atomic(out, render(rows, args.year))
    print('Wrote %s (%d samples)' % (out, len(rows)))
    return 0


if __name__ == '__main__':
    sys.exit(main())
