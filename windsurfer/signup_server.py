#!/usr/bin/env python3
"""Windsurfing lesson sign-up API, run behind Apache on a Unix socket.

GET  /api/waiver  current waiver version, text and hash
GET  /api/health  "ok"
POST /api/signup  JSON sign-up with typed signature

With --admin-socket, a read-only admin view is served on a second socket
(Apache puts it behind a password): GET /admin/, /admin/ID, /admin/signups.csv

Emails are only queued in the database; signup_admin.py sends them.
"""

import argparse
import collections
import grp
import hashlib
import html
import ipaddress
import json
import math
import os
import re
import secrets
import socket
import socketserver
import sqlite3
import sys
import threading
import time
import unicodedata
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import signup_common as sc

MAX_BODY = 64 * 1024
MAX_HANDLERS = 8
SOCKET_TIMEOUT = 10
BODY_DEADLINE = 15        # seconds to receive the whole request body
RATE_PER_IP = 10          # sign-ups per IP per hour
RATE_WINDOW = 3600
RATE_TABLE_MAX = 10000
DUPLICATE_DAYS = 30


class ValidationError(Exception):
    def __init__(self, field, message):
        super().__init__(message)
        self.field = field
        self.message = message


def clean_text(v, field, label, min_len=1, max_len=100, required=True):
    if v is None:
        v = ''
    if not isinstance(v, str):
        raise ValidationError(field, f'{label} is invalid')
    v = unicodedata.normalize('NFC', v).strip()
    v = re.sub(r'[ \t]+', ' ', v)
    if any(unicodedata.category(c) in ('Cc', 'Cf', 'Cs', 'Co') and c != '\n' for c in v):
        raise ValidationError(field, f'{label} contains invalid characters')
    if max_len <= 100 and '\n' in v:
        raise ValidationError(field, f'{label} must be a single line')
    if not v:
        if required:
            raise ValidationError(field, f'{label} is required')
        return ''
    if len(v) < min_len:
        raise ValidationError(field, f'{label} is too short')
    if len(v) > max_len:
        raise ValidationError(field, f'{label} is too long (max {max_len} characters)')
    return v


def clean_email(v, field, label):
    v = clean_text(v, field, label, max_len=254)
    if not sc.EMAIL_RE.match(v):
        raise ValidationError(field, f'{label} does not look like a valid email address')
    return v


def clean_phone(v, field, label, required=True):
    v = clean_text(v, field, label, max_len=30, required=required)
    if not v:
        return ''
    if not re.fullmatch(r'\+?[0-9 ()-]+', v):
        raise ValidationError(field, f'{label} may only contain digits, spaces, +, ( ) and -')
    digits = re.sub(r'\D', '', v)
    if not 8 <= len(digits) <= 15:
        raise ValidationError(field, f'{label} should have 8 to 15 digits')
    return v


def clean_number(v, field, label, lo, hi, integer=False):
    if isinstance(v, str):
        v = v.strip()
        try:
            v = float(v) if v else None
        except ValueError:
            v = None
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        raise ValidationError(field, f'{label} is required')
    if integer and v != int(v):
        raise ValidationError(field, f'{label} must be a whole number')
    if not lo <= v <= hi:
        raise ValidationError(field, f'{label} must be between {lo} and {hi}')
    return int(v) if integer else round(float(v), 1)


def clean_choice(v, field, label, choices):
    if v not in choices:
        raise ValidationError(field, f'Please choose your {label}')
    return v


def require_true(data, field, message):
    if data.get(field) is not True:
        raise ValidationError(field, message)
    return 1


def same_name(a, b):
    norm = lambda s: ' '.join(unicodedata.normalize('NFKC', s).casefold().split())
    return norm(a) == norm(b)


def validate(data, waiver):
    """Return a cleaned record dict or raise ValidationError."""
    r = {}
    try:
        r['submission_uuid'] = str(uuid.UUID(str(data.get('submission_uuid', ''))))
    except ValueError:
        raise ValidationError('submission_uuid', 'Invalid form submission, please reload the page')
    if data.get('waiver_version') != waiver['version'] or \
            data.get('waiver_sha256') != waiver['sha256']:
        raise ValidationError('waiver', 'The waiver has been updated. Please reload the page, '
                              'read the new waiver and sign again.')
    r['waiver_version'] = waiver['version']
    r['waiver_sha256'] = waiver['sha256']

    r['name'] = clean_text(data.get('name'), 'name', 'Full name', min_len=2)
    r['email'] = clean_email(data.get('email'), 'email', 'Email')
    r['phone'] = clean_phone(data.get('phone'), 'phone', 'Phone')
    r['age'] = clean_number(data.get('age'), 'age', 'Age', 5, 99, integer=True)
    r['weight_kg'] = clean_number(data.get('weight_kg'), 'weight_kg', 'Weight', 15, 250)
    r['height_cm'] = clean_number(data.get('height_cm'), 'height_cm', 'Height', 90, 230)
    r['sailing_notes'] = clean_text(data.get('sailing_notes'), 'sailing_notes',
                                    'Previous sailing experience', max_len=1000)
    r['windsurf_notes'] = clean_text(data.get('windsurf_notes'), 'windsurf_notes',
                                     'Previous windsurfing experience', max_len=1000)
    r['other_notes'] = clean_text(data.get('other_notes'), 'other_notes',
                                  'Other notes', max_len=1000, required=False)
    # emergency contact is optional, but a name is no use without a number
    r['emergency_name'] = clean_text(data.get('emergency_name'), 'emergency_name',
                                     'Emergency contact name', min_len=2, required=False)
    r['emergency_relationship'] = clean_text(data.get('emergency_relationship'),
                                             'emergency_relationship',
                                             'Emergency contact relationship', max_len=50,
                                             required=False)
    r['emergency_phone'] = clean_phone(data.get('emergency_phone'), 'emergency_phone',
                                       'Emergency contact phone', required=False)
    if r['emergency_name'] and not r['emergency_phone']:
        raise ValidationError('emergency_phone', 'Please give a phone number for your '
                              'emergency contact, or leave the name blank')
    if (r['emergency_phone'] or r['emergency_relationship']) and not r['emergency_name']:
        raise ValidationError('emergency_name', 'Please give your emergency contact\'s name')

    r['is_minor'] = 1 if r['age'] < 18 else 0
    if r['is_minor']:
        r['guardian_name'] = clean_text(data.get('guardian_name'), 'guardian_name',
                                        'Parent/guardian name', min_len=2)
        if same_name(r['guardian_name'], r['name']):
            raise ValidationError('guardian_name', 'The parent/guardian must be a different '
                                  'person from the participant')
        r['guardian_relationship'] = clean_choice(data.get('guardian_relationship'),
                                                  'guardian_relationship', 'relationship',
                                                  ('Parent', 'Legal guardian'))
        r['guardian_phone'] = clean_phone(data.get('guardian_phone'), 'guardian_phone',
                                          'Parent/guardian phone')
        r['guardian_email'] = clean_email(data.get('guardian_email'), 'guardian_email',
                                          'Parent/guardian email')
        r['guardian_ack'] = require_true(data, 'guardian_ack',
                                         'You must confirm you are the parent or legal guardian')
        r['guardian_present_ack'] = require_true(
            data, 'guardian_present_ack',
            'A parent or legal guardian must agree to be present at every lesson')
    else:
        r.update(guardian_name='', guardian_relationship='', guardian_phone='',
                 guardian_email='', guardian_ack=0, guardian_present_ack=0)

    r['swim_ack'] = require_true(data, 'swim_ack',
                                 'Participants must be competent swimmers able to swim 50 m unaided')
    r['waiver_ack'] = require_true(data, 'waiver_ack', 'You must agree to the waiver')
    r['esign_ack'] = require_true(data, 'esign_ack',
                                  'You must agree that your typed name is your signature')
    r['signer_name'] = clean_text(data.get('signer_name'), 'signer_name', 'Signature', min_len=2)
    expected = r['guardian_name'] if r['is_minor'] else r['name']
    if not same_name(r['signer_name'], expected):
        who = "the parent/guardian's" if r['is_minor'] else 'your'
        raise ValidationError('signer_name', f'Please type {who} full name exactly as entered above')
    r['signer_role'] = 'guardian' if r['is_minor'] else 'participant'
    return r


class RateLimiter:
    def __init__(self):
        self.lock = threading.Lock()
        self.hits = collections.OrderedDict()

    def allow(self, key):
        now = time.monotonic()
        with self.lock:
            q = self.hits.pop(key, None) or collections.deque()
            while q and now - q[0] > RATE_WINDOW:
                q.popleft()
            ok = len(q) < RATE_PER_IP
            if ok:
                q.append(now)
            self.hits[key] = q
            while len(self.hits) > RATE_TABLE_MAX:
                self.hits.popitem(last=False)
            return ok


class SignupServerMixin:
    """Bounded concurrency and shared state, for the TCP and Unix socket servers."""
    daemon_threads = True
    request_queue_size = 16
    trust_xff = False  # TCP: only from 127.0.0.1; Unix socket: always (only Apache can connect)

    def setup_state(self, cfg):
        self.cfg = cfg
        self.slots = threading.BoundedSemaphore(MAX_HANDLERS)
        self.limiter = RateLimiter()
        self.db_lock = threading.Lock()
        self.db = sc.connect(cfg['db'])
        sc.init_db(self.db)
        self.waiver = sc.current_waiver(self.db)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            try:
                request.sendall(b'HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\n'
                                b'Connection: close\r\n\r\n')
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            # the request thread never started, so it won't release the slot
            self.slots.release()
            self.shutdown_request(request)
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


class Server(SignupServerMixin, ThreadingHTTPServer):
    """TCP server, used for development and tests."""
    def __init__(self, addr, cfg, handler=None):
        ThreadingHTTPServer.__init__(self, addr, handler or Handler)
        self.setup_state(cfg)


class UnixServer(SignupServerMixin, socketserver.ThreadingUnixStreamServer):
    """Production server: a Unix socket that only Apache's group can connect to."""
    trust_xff = True

    def __init__(self, path, cfg, group=None, handler=None):
        if os.path.exists(path):
            os.unlink(path)
        old = os.umask(0o117)
        try:
            socketserver.ThreadingUnixStreamServer.__init__(self, path, handler or Handler)
        finally:
            os.umask(old)
        if group:
            os.chown(path, -1, grp.getgrnam(group).gr_gid)
        os.chmod(path, 0o660)
        self.setup_state(cfg)


class Handler(BaseHTTPRequestHandler):
    timeout = SOCKET_TIMEOUT
    server_version = 'signup'
    sys_version = ''
    protocol_version = 'HTTP/1.1'

    def log_message(self, fmt, *args):
        pass  # never log request details; see log_result

    def log_result(self, status, note=''):
        print(f'{self.command} {self.path.split("?")[0][:40]} {status} {note}'.rstrip(),
              flush=True)

    def send_json(self, status, obj):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Connection', 'close')
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True
        self.log_result(status, obj.get('receipt', '') if status == 200 else obj.get('field', ''))

    def error(self, status, message, field=None):
        obj = {'ok': False, 'error': message}
        if field:
            obj['field'] = field
        self.send_json(status, obj)

    def client_ip(self):
        if isinstance(self.client_address, tuple) and self.client_address:
            peer = self.client_address[0]
        else:
            peer = 'unix'
        if self.server.trust_xff or peer == '127.0.0.1':
            # Apache appends the real client as the last X-Forwarded-For entry
            xff = self.headers.get_all('X-Forwarded-For') or []
            parts = [p.strip() for h in xff for p in h.split(',')]
            if parts:
                try:
                    return peer, str(ipaddress.ip_address(parts[-1]))
                except ValueError:
                    pass
        return peer, peer

    def read_body(self, length):
        """Read the body within BODY_DEADLINE overall, not just per read."""
        deadline = time.monotonic() + BODY_DEADLINE
        chunks, got = [], 0
        while got < length:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            self.connection.settimeout(min(remaining, SOCKET_TIMEOUT))
            try:
                chunk = self.rfile.read1(min(length - got, 16384))
            except socket.timeout:
                return None
            if not chunk:
                return None
            chunks.append(chunk)
            got += len(chunk)
        return b''.join(chunks)

    def do_GET(self):
        path = self.path.split('?')[0]
        if path == '/api/health':
            return self.send_json(200, {'ok': True})
        if path == '/api/waiver':
            w = self.server.waiver
            return self.send_json(200, {'version': w['version'], 'sha256': w['sha256'],
                                        'text': w['text']})
        self.error(404, 'Not found')

    def do_POST(self):
        if self.path.split('?')[0] != '/api/signup':
            return self.error(404, 'Not found')
        if self.headers.get('Transfer-Encoding'):
            return self.error(411, 'Content-Length required')
        lengths = self.headers.get_all('Content-Length') or []
        if len(lengths) != 1 or not lengths[0].isdigit() or len(lengths[0]) > 9:
            return self.error(411, 'Content-Length required')
        length = int(lengths[0])
        if length > MAX_BODY:
            return self.error(413, 'Request too large')
        ctype = (self.headers.get('Content-Type') or '').split(';')[0].strip().lower()
        if ctype != 'application/json':
            return self.error(415, 'JSON required')
        if self.headers.get('Origin') not in self.server.cfg['origins']:
            return self.error(403, 'Forbidden')
        try:
            body = self.read_body(length)
            if body is None:
                return self.error(408, 'Request timed out')
            data = json.loads(body.decode('utf-8'))
        except (OSError, UnicodeDecodeError, ValueError):
            return self.error(400, 'Invalid request')
        if not isinstance(data, dict):
            return self.error(400, 'Invalid request')

        peer, ip = self.client_ip()
        # honeypot: pretend success, store nothing
        if data.get('website'):
            return self.send_json(200, {'ok': True, 'receipt': secrets.token_hex(4).upper()})

        # a retry after a lost response returns the original receipt, but only if
        # it is the same submission (checked before validation, so a waiver update
        # in between doesn't turn a stored sign-up into an error)
        request_sha = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
        db = self.server.db
        with self.server.db_lock:
            existing = db.execute('SELECT id, receipt, request_sha256 FROM signups '
                                  'WHERE submission_uuid=?',
                                  (str(data.get('submission_uuid', ''))[:64],)).fetchone()
        if existing:
            if existing['request_sha256'] != request_sha:
                return self.error(409, 'This form was already submitted with different details. '
                                  'Please reload the page to submit again.')
            return self.send_json(200, {'ok': True, 'receipt': existing['receipt'],
                                        'id': existing['id']})

        waiver = self.server.waiver
        try:
            rec = validate(data, waiver)
        except ValidationError as e:
            return self.error(400, e.message, e.field)

        with self.server.db_lock:
            if db.execute('SELECT 1 FROM signups WHERE submission_uuid=?',
                          (rec['submission_uuid'],)).fetchone():
                return self.error(409, 'This form was already submitted. '
                                  'Please reload the page to submit again.')
            if not self.server.limiter.allow(ip):
                return self.error(429, 'Too many sign-ups from your network. '
                                  'Please try again later.')
            recent = db.execute("SELECT COUNT(*) FROM signups WHERE created_utc > "
                                "strftime('%Y-%m-%dT%H:%M:%SZ','now','-1 day')").fetchone()[0]
            if recent >= self.server.cfg['daily_cap']:
                return self.error(503, 'Sign-ups are temporarily unavailable. '
                                  'Please try again later.')
            rec.update(
                receipt=secrets.token_hex(4).upper(),
                created_utc=sc.utcnow(),
                peer_ip=peer, client_ip=ip,
                user_agent=(self.headers.get('User-Agent') or '')[:300],
            )
            rec['record_sha256'] = sc.record_hash(rec)
            dup = db.execute(
                "SELECT id FROM signups WHERE lower(email)=lower(?) AND created_utc > "
                "strftime('%Y-%m-%dT%H:%M:%SZ','now',?) ORDER BY id LIMIT 1",
                (rec['email'], f'-{DUPLICATE_DAYS} days')).fetchone()
            rec['duplicate_of'] = dup['id'] if dup else None
            rec['request_sha256'] = request_sha
            cols = list(rec)
            cur = db.execute(f"INSERT INTO signups ({','.join(cols)}) VALUES "
                             f"({','.join('?' * len(cols))})", [rec[c] for c in cols])
            sid = cur.lastrowid
        return self.send_json(200, {'ok': True, 'receipt': rec['receipt'], 'id': sid})


ADMIN_CSS = """
body{font-family:system-ui,sans-serif;margin:1em;color:#222}
table{border-collapse:collapse;font-size:14px}
th,td{border:1px solid #ccc;padding:4px 6px;text-align:left;vertical-align:top}
th{background:#eef3f8;position:sticky;top:0}
tr:nth-child(even){background:#fafafa}
td.n{text-align:right;white-space:nowrap}
td.t{max-width:22em;white-space:pre-wrap}
pre{white-space:pre-wrap;max-width:60em}
.minor{color:#b00;font-weight:bold}
"""


class AdminHandler(Handler):
    """Read-only admin view. Only reachable via the admin socket, which Apache
    puts behind a password; the public socket never routes here."""

    def send_page(self, status, body, ctype='text/html; charset=utf-8', extra=()):
        data = body.encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Robots-Tag', 'noindex')
        self.send_header('Connection', 'close')
        for k, v in extra:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)
        self.close_connection = True
        self.log_result(status)

    def page(self, title, content):
        return (f'<!DOCTYPE html><html><head><meta charset="utf-8">'
                f'<meta name="viewport" content="width=device-width,initial-scale=1">'
                f'<title>{html.escape(title)}</title><style>{ADMIN_CSS}</style></head>'
                f'<body>{content}</body></html>')

    def do_GET(self):
        path = self.path.split('?')[0]
        try:
            with self.server.db_lock:
                if path == '/admin/':
                    return self.send_page(200, self.list_page())
                if path == '/admin/signups.csv':
                    stamp = time.strftime('%Y%m%d')
                    return self.send_page(200, sc.signups_csv(self.server.db),
                                          'text/csv; charset=utf-8',
                                          [('Content-Disposition',
                                            f'attachment; filename="signups-{stamp}.csv"')])
                m = re.fullmatch(r'/admin/(\d{1,9})', path)
                if m:
                    body = self.detail_page(int(m.group(1)))
                    if body:
                        return self.send_page(200, body)
        except sqlite3.Error:
            return self.send_page(500, self.page('Error', '<p>Database error</p>'))
        self.send_page(404, self.page('Not found', '<p>Not found. <a href="/windsurfing/admin/">Sign-ups</a></p>'))

    def do_POST(self):
        self.send_page(405, self.page('Not allowed', '<p>Read only</p>'))

    def list_page(self):
        db = self.server.db
        rows = db.execute('SELECT * FROM signups ORDER BY id DESC').fetchall()
        status = sc.latest_status(db)
        e = lambda v: html.escape(str(v))
        extra = sc.EXTRA_FIELDS
        head = ['#', 'Submitted', 'Name', 'Age', 'Kg', 'Cm', 'Phone', 'Email',
                'Sailing', 'Windsurfing'] + [label for _, label in extra] + \
               ['Emergency contact', 'Guardian', 'Status', 'Emails']
        out = [f'<h1>Windsurfing sign-ups ({len(rows)})</h1>',
               '<p><a href="signups.csv">Download CSV</a></p><table><tr>',
               ''.join(f'<th>{e(h)}</th>' for h in head), '</tr>']
        for r in rows:
            guardian = (f'<span class="minor">MINOR</span> {e(r["guardian_name"])} '
                        f'({e(r["guardian_relationship"])})<br>{e(r["guardian_phone"])}<br>'
                        f'{e(r["guardian_email"])}') if r['is_minor'] else ''
            mail = ('sent' if r['confirm_sent_utc'] and r['notify_sent_utc']
                    else f'pending ({r["mail_attempts"]} tries)')
            dup = f'<br>dup of #{r["duplicate_of"]}' if r['duplicate_of'] else ''
            cells = [
                f'<td class="n"><a href="{r["id"]}">{r["id"]}</a></td>',
                f'<td class="n">{e(sc.local_time(r["created_utc"])[4:20])}</td>',
                f'<td>{e(r["name"])}{dup}</td>',
                f'<td class="n">{r["age"]}</td>',
                f'<td class="n">{r["weight_kg"]:g}</td>',
                f'<td class="n">{r["height_cm"]:g}</td>',
                f'<td class="n">{e(r["phone"])}</td>',
                f'<td>{e(r["email"])}</td>',
                f'<td class="t">{e(r["sailing_notes"])}</td>',
                f'<td class="t">{e(r["windsurf_notes"])}</td>',
            ] + [f'<td class="t">{e(r[k] if r[k] is not None else "")}</td>' for k, _ in extra] + [
                (f'<td>{e(r["emergency_name"])}'
                 + (f' ({e(r["emergency_relationship"])})' if r['emergency_relationship'] else '')
                 + f'<br>{e(r["emergency_phone"])}</td>' if r['emergency_name'] else '<td></td>'),
                f'<td>{guardian}</td>',
                f'<td>{e(status.get(r["id"], "new"))}</td>',
                f'<td>{e(mail)}</td>',
            ]
            out.append('<tr>' + ''.join(cells) + '</tr>')
        out.append('</table>')
        return self.page('Windsurfing sign-ups', ''.join(out))

    def detail_page(self, sid):
        db = self.server.db
        r = db.execute('SELECT * FROM signups WHERE id=?', (sid,)).fetchone()
        if not r:
            return None
        text = db.execute('SELECT text FROM waivers WHERE version=?',
                          (r['waiver_version'],)).fetchone()['text']
        ok = sc.record_hash(r) == r['record_sha256']
        events = ''.join(f'<li>{html.escape(sc.local_time(ev["created_utc"]))}: '
                         f'{html.escape(ev["action"])} {html.escape(ev["note"])}</li>'
                         for ev in db.execute('SELECT * FROM events WHERE signup_id=? '
                                              'ORDER BY id', (sid,)))
        return self.page(f'Sign-up #{sid}', ''.join([
            '<p><a href="./">&larr; All sign-ups</a></p>',
            f'<h1>Sign-up #{sid}: {html.escape(r["name"])}</h1>',
            f'<p>Consistency check: <b>{"OK" if ok else "FAILED - record changed after signing"}</b>'
            f'<br>User agent: {html.escape(r["user_agent"])}</p>',
            f'<ul>{events}</ul>' if events else '',
            f'<pre>{html.escape(sc.signed_record_text(r, text))}</pre>',
        ]))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--host', default='127.0.0.1')
    ap.add_argument('--port', type=int, default=8791)
    ap.add_argument('--socket', help='listen on this Unix socket instead of TCP')
    ap.add_argument('--socket-group', help='group allowed to connect to the socket')
    ap.add_argument('--admin-socket', help='also serve the read-only admin view here')
    ap.add_argument('--config')
    args = ap.parse_args()
    cfg = sc.load_config(args.config)
    if args.admin_socket:
        adm = UnixServer(args.admin_socket, cfg, args.socket_group, AdminHandler)
        threading.Thread(target=adm.serve_forever, daemon=True).start()
        print(f'admin view on {args.admin_socket}', flush=True)
    if args.socket:
        srv = UnixServer(args.socket, cfg, args.socket_group)
        where = args.socket
    else:
        srv = Server((args.host, args.port), cfg)
        where = f'{args.host}:{args.port}'
    print(f'listening on {where}, waiver {srv.waiver["version"]}', flush=True)
    srv.serve_forever()


if __name__ == '__main__':
    sys.exit(main())
