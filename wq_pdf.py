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
ALERT_WORDS = {'nil', 'low', 'medium', 'high', 'none'}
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


def parse(path):
    """Return {'sample_date': 'YYYY-MM-DD' or None, 'sites': {code: {key: value}}}."""
    ws = words(path)
    # the filename always carries it; the table sometimes says "10 & 11/11/2025^"
    sample_date = None
    m = re.search(r'(\d{2})(\d{2})(\d{4})(?:_\d+)?\.pdf$', path, re.IGNORECASE)
    if m:
        sample_date = '%s-%s-%s' % (m.group(3), m.group(2), m.group(1))
    else:
        for (_, _, _, _, t) in ws:
            m = re.match(r'^(\d{1,2})/(\d{1,2})/(\d{4})$', t)
            if m:
                sample_date = datetime(int(m.group(3)), int(m.group(2)),
                                       int(m.group(1))).strftime('%Y-%m-%d')
                break
    sites = {}
    for page in sorted({w[0] for w in ws}):
        pw = [w for w in ws if w[0] == page]
        cols = {w[4]: w[1] + w[3] / 2 for w in pw if re.match(r'^LBG\d{3}$', w[4])}
        if len(cols) < 2:
            continue
        xs = sorted(cols.values())
        half = min(b - a for a, b in zip(xs, xs[1:])) / 2
        left_edge = xs[0] - half
        for keyword, key, kind in METRICS:
            labels = [w for w in pw if keyword in w[4].lower() and w[1] < left_edge]
            if not labels:
                continue
            ly = labels[0][2]
            others = [w[2] for w in pw if w[1] < left_edge and abs(w[2] - ly) > 3
                      and (w[4].lower().startswith(OTHER_LABELS)
                           or any(k in w[4].lower() for k, _, _ in METRICS))]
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
                if abs(cols[code] - cx) <= half:
                    sites.setdefault(code, {}).setdefault(key, v)
    return {'sample_date': sample_date, 'sites': sites}


if __name__ == '__main__':
    print(json.dumps({p: parse(p) for p in sys.argv[1:]}, indent=1))
