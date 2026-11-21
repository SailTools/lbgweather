#!/usr/bin/env python3
"""Windsurfing lesson sign-up API, run behind Apache on loopback.

GET  /api/waiver  current waiver version, text and hash
GET  /api/health  "ok"
POST /api/signup  JSON sign-up with typed signature

Emails are only queued in the database; signup_admin.py sends them.
"""

import argparse
import collections
import grp
import hashlib
import ipaddress
import json
import math
import os
import re
import secrets
import socket
import socketserver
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


def clean_phone(v, field, label):
    v = clean_text(v, field, label, max_len=30)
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
    r['windsurf_level'] = clean_choice(data.get('windsurf_level'), 'windsurf_level',
                                       'windsurfing experience', sc.WINDSURF_LEVELS)
    r['windsurf_notes'] = clean_text(data.get('windsurf_notes'), 'windsurf_notes',
                                     'Windsurfing experience details', max_len=1000, required=False)
    r['emergency_name'] = clean_text(data.get('emergency_name'), 'emergency_name',
                                     'Emergency contact name', min_len=2)
    r['emergency_relationship'] = clean_text(data.get('emergency_relationship'),
                                             'emergency_relationship',
                                             'Emergency contact relationship', max_len=50)
    r['emergency_phone'] = clean_phone(data.get('emergency_phone'), 'emergency_phone',
                                       'Emergency contact phone')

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
    def __init__(self, addr, cfg):
        ThreadingHTTPServer.__init__(self, addr, Handler)
        self.setup_state(cfg)


class UnixServer(SignupServerMixin, socketserver.ThreadingUnixStreamServer):
    """Production server: a Unix socket that only Apache's group can connect to."""
    trust_xff = True

    def __init__(self, path, cfg, group=None):
        if os.path.exists(path):
            os.unlink(path)
        old = os.umask(0o117)
        try:
            socketserver.ThreadingUnixStreamServer.__init__(self, path, Handler)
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


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--host', default='127.0.0.1')
    ap.add_argument('--port', type=int, default=8791)
    ap.add_argument('--socket', help='listen on this Unix socket instead of TCP')
    ap.add_argument('--socket-group', help='group allowed to connect to the socket')
    ap.add_argument('--config')
    args = ap.parse_args()
    cfg = sc.load_config(args.config)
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
