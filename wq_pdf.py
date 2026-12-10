#!/usr/bin/env python3
"""Extract per-site results from the NCA lake water quality results PDFs.

The PDFs are a lab table with one column per site (headed by a site code such
as LBG533) and one row per measurement. pdftotext -tsv gives word positions, so
values are matched to sites by x position rather than by text layout.

    python3 wq_pdf.py report.pdf ...   prints the extracted results as JSON
"""

import json
import re
import subprocess
import sys
from datetime import datetime

# row label keyword (lower case) -> (result key, value type)
METRICS = [
    ('enterococci', 'enterococci', 'num'),
    ('temperature', 'water_temp', 'num'),
    ('turbidity', 'turbidity', 'num'),
    ('blue-green', 'bga_cells', 'num'),
    ('biovolume', 'biovolume', 'num'),
    ('alert', 'alert', 'word'),
]
NUM_RE = re.compile(r'^([<>]?)(\d+(?:\.\d+)?)$')
ALERT_WORDS = {'nil', 'low', 'medium', 'high', 'extreme', 'none'}
# bump when parsing changes, so cached results are re-extracted
PARSER_VERSION = 6
# most days a site sample date may be from the report's middle date
MAX_DATE_SPREAD = 7
# starts of the other row labels, so a row with no values (e.g. turbidity
# "In Progress") doesn't borrow the numbers of the row next to it
OTHER_LABELS = ('site', 'sample', 'date', 'weather', 'wind', 'water', 'odour',
                'apparent', 'scums', 'macrophytes', 'floating', 'filamentous',
                'birds', 'froth', 'oily', 'sign', 'total', 'high', 'microcystis',
                'other', 'oscil', 'nostocales', 'low')


def words(path):
    """[(page, left, top, width, text)] for every word in the PDF."""
    out = subprocess.run(['pdftotext', '-tsv', path, '-'], capture_output=True,
                         text=True, check=True).stdout
    res = []
    for line in out.splitlines()[1:]:
        f = line.split('\t')
        if len(f) < 12 or f[0] != '5':
            continue
        res.append((int(f[1]), float(f[6]), float(f[7]), float(f[8]), f[11]))
    return res


def parse_value(text, kind):
    if kind == 'word':
        t = text.lower()
        return t.capitalize() if t in ALERT_WORDS else None
    # "^" and "*" mark resamples and footnotes
    m = NUM_RE.match(text.replace(',', '').strip('^*#'))
    if not m:
        return None
    # "<10" style lab limits are kept as the limit value
    v = float(m.group(2))
    return int(v) if v.is_integer() and '.' not in m.group(2) else v


def to_iso(text):
    """'9/12/24' or '30/11/2026' (with optional ^) -> 'YYYY-MM-DD', else None."""
    m = re.match(r'^(\d{1,2})/(\d{1,2})/(\d{2}|\d{4})\^?$', text)
    if not m:
        return None
    y = int(m.group(3))
    try:
        return datetime(y + 2000 if y < 100 else y, int(m.group(2)),
                        int(m.group(1))).strftime('%Y-%m-%d')
    except ValueError:
        return None


def label_lines(pw, left_edge):
    """[(y, text)] of the row-label column, top to bottom."""
    lines = []
    for w in sorted((w for w in pw if w[1] < left_edge), key=lambda w: (w[2], w[1])):
        if lines and abs(w[2] - lines[-1][0]) < 2:
            lines[-1][1].append(w[4])
        else:
            lines.append((w[2], [w[4]]))
    return [(y, ' '.join(t).lower()) for y, t in lines]


def find_label(lines, keyword):
    """y of the first label line containing keyword; a label split over two
    lines ("Total blue-" / "green algae") is matched only if no single line is."""
    for y, text in lines:
        if keyword in text:
            return y
    for (y, a), (_, b) in zip(lines, lines[1:]):
        if keyword in re.sub(r'-\s+', '-', a + ' ' + b):
            return y
    return None


def parse(path):
    """Return {'sample_date': 'YYYY-MM-DD' or None, 'sites': {code: {key: value}}}.

    Each site also gets 'sample_date' from its own Sample Date/Time cell; the
    report date is the earliest of those, then the filename's date. (The
    filename can be wrong: "..._12122024.pdf" was sampled on 9/12/2024.)

    Tables can continue onto the next page without repeating the row labels
    (more sites to the right) or the site codes (more rows below), so the last
    seen columns and row labels carry over between pages.
    """
    ws = words(path)
    sites = {}
    cols = half = left_edge = None
    label_rows = {}             # result key -> (label y, other label ys, code row y)
    first_page = {}             # site code -> page its column first appears on
    for page in sorted({w[0] for w in ws}):
        pw = [w for w in ws if w[0] == page]
        codes = [w for w in pw if re.match(r'^LBG\d{3}$', w[4])]
        distinct = {w[4] for w in codes}
        # a lone site code (e.g. beside an unreadable "LBG###") needs the
        # column spacing from an earlier page
        if not distinct or (len(distinct) == 1 and half is None):
            codes = []
        if codes:
            cols = {w[4]: w[1] + w[3] / 2 for w in codes}
            xs = sorted(cols.values())
            if len(xs) > 1:
                half = min(b - a for a, b in zip(xs, xs[1:])) / 2
            left_edge = xs[0] - half
            code_ys = {w[2] for w in codes}
            code_y = min(code_ys)
            for w in codes:
                first_page.setdefault(w[4], page)
            # per-site sample dates sit just below a row of site codes
            for w in pw:
                d = to_iso(w[4])
                if d and any(0 < w[2] - cy < 40 for cy in code_ys):
                    cx = w[1] + w[3] / 2
                    code = min(cols, key=lambda c: abs(cols[c] - cx))
                    if abs(cols[code] - cx) <= half:
                        sites.setdefault(code, {}).setdefault('sample_date', d)
        if cols is None:
            continue
        lines = label_lines(pw, left_edge)
        for keyword, key, kind in METRICS:
            ly = find_label(lines, keyword)
            if ly is not None:
                others = [w[2] for w in pw if w[1] < left_edge and abs(w[2] - ly) > 3
                          and (w[4].lower().startswith(OTHER_LABELS)
                               or any(k in w[4].lower() for k, _, _ in METRICS))]
                # the first labelled table defines where each row is
                if codes and key not in label_rows:
                    label_rows[key] = (ly, others, code_y)
            elif key in label_rows and codes and not any(
                    w[1] < left_edge for w in pw if w[4].lower().startswith(OTHER_LABELS)):
                # continuation to the right: same rows, no label column,
                # shifted by however far this page's site codes moved
                ly, others, cy = label_rows[key]
                shift = code_y - cy
                ly, others = ly + shift, [o + shift for o in others]
            else:
                continue
            # value rows: words right of the label column, grouped by line
            rows = {}
            for w in pw:
                if w[1] + w[3] / 2 < left_edge or abs(w[2] - ly) > 25:
                    continue
                v = parse_value(w[4], kind)
                if v is not None:
                    rows.setdefault(round(w[2]), []).append((w, v))
            rows = {r: v for r, v in rows.items()
                    if all(abs(r - ly) < abs(r - oy) for oy in others)}
            if not rows:
                continue
            # the line with the most values, nearest the label on a tie
            y = max(rows, key=lambda r: (len(rows[r]), -abs(r - ly)))
            for w, v in rows[y]:
                cx = w[1] + w[3] / 2
                code = min(cols, key=lambda c: abs(cols[c] - cx))
                # a site column repeated in a later table (a page that
                # continues a different table) must not fill these rows
                if abs(cols[code] - cx) <= half and (not codes or first_page.get(code) == page):
                    sites.setdefault(code, {}).setdefault(key, v)
    dates = sorted(s['sample_date'] for s in sites.values() if 'sample_date' in s)
    if dates:
        # a mistyped site date (24 Feb 2025 printed one as 24/04/25) is
        # dropped, so the site falls back to the report date
        mid = datetime.strptime(dates[len(dates) // 2], '%Y-%m-%d')
        for s in sites.values():
            if 'sample_date' in s and abs(
                    (datetime.strptime(s['sample_date'], '%Y-%m-%d') - mid).days) > MAX_DATE_SPREAD:
                print('%s: ignoring site date %s' % (path, s.pop('sample_date')),
                      file=sys.stderr)
        dates = sorted(s['sample_date'] for s in sites.values() if 'sample_date' in s)
    sample_date = dates[0] if dates else None
    if sample_date is None:
        m = re.search(r'(\d{2})(\d{2})(\d{4})(?:_\d+)?\.pdf$', path, re.IGNORECASE)
        if m:
            sample_date = '%s-%s-%s' % (m.group(3), m.group(2), m.group(1))
    return {'sample_date': sample_date, 'sites': sites}


if __name__ == '__main__':
    print(json.dumps({p: parse(p) for p in sys.argv[1:]}, indent=1))
