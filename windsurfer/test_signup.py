#!/usr/bin/env python3
"""Tests for the sign-up service: python3 test_signup.py"""

import copy
import http.client
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import signup_common as sc  # noqa: E402
import signup_server as ss  # noqa: E402
import signup_admin as sa  # noqa: E402

ORIGIN = 'https://lbgweather.au'


class SignupTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.cfg = sc.load_config('/nonexistent')
        cls.cfg.update(db=os.path.join(cls.tmp.name, 's.db'),
                       backup_dir=os.path.join(cls.tmp.name, 'backup'),
                       notify_to='organiser@example.com')
        cls.srv = ss.Server(('127.0.0.1', 0), cls.cfg)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.waiver = cls.get('/api/waiver')[1]

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        if hasattr(cls, 'adm'):
            cls.adm.shutdown()
        cls.tmp.cleanup()

    def setUp(self):
        self.srv.limiter = ss.RateLimiter()

    @classmethod
    def get(cls, path):
        c = http.client.HTTPConnection('127.0.0.1', cls.port, timeout=5)
        c.request('GET', path)
        r = c.getresponse()
        return r.status, json.loads(r.read())

    def post(self, data, headers=None, raw=None):
        c = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        body = raw if raw is not None else json.dumps(data).encode()
        h = {'Content-Type': 'application/json', 'Origin': ORIGIN,
             'X-Forwarded-For': '203.0.113.7'}
        h.update(headers or {})
        c.request('POST', '/api/signup', body=body, headers=h)
        r = c.getresponse()
        txt = r.read()
        try:
            return r.status, json.loads(txt)
        except ValueError:
            return r.status, {}

    def adult(self, **kw):
        d = dict(
            submission_uuid=str(uuid.uuid4()),
            waiver_version=self.waiver['version'], waiver_sha256=self.waiver['sha256'],
            name='Alex Example', email='alex@example.com', phone='0412 345 678',
            age=30, weight_kg=75, height_cm=180,
            sailing_notes='Lasers at uni',
            windsurf_notes='Never tried',
            emergency_name='Sam Example', emergency_relationship='Partner',
            emergency_phone='0498 765 432',
            swim_ack=True, waiver_ack=True, esign_ack=True,
            signer_name='alex  example', website='')
        d.update(kw)
        return d

    def minor(self, **kw):
        d = self.adult(name='Kid Example', age=12, signer_name='Pat Example',
                       guardian_name='Pat Example', guardian_relationship='Parent',
                       guardian_phone='0400 000 000', guardian_email='pat@example.com',
                       guardian_ack=True, guardian_present_ack=True)
        d.update(kw)
        return d

    def row(self, sid):
        db = sc.connect(self.cfg['db'])
        return db.execute('SELECT * FROM signups WHERE id=?', (sid,)).fetchone()

    def test_waiver_endpoint(self):
        self.assertEqual(self.waiver['version'], 'v2')
        self.assertIn('may pass on my name', self.waiver['text'])
        self.assertIn('Clauses 7 and 8', self.waiver['text'])

    def test_other_notes(self):
        st, res = self.post(self.adult(other_notes='With my friend Jo Bloggs'))
        self.assertEqual(st, 200, res)
        r = self.row(res['id'])
        self.assertEqual(r['other_notes'], 'With my friend Jo Bloggs')
        self.assertEqual(sc.record_hash(r), r['record_sha256'])
        self.assertIn('Jo Bloggs', sc.build_notification(r, self.cfg).get_content())
        st, res = self.post(self.adult(email='b@example.com'))
        r = self.row(res['id'])
        self.assertEqual(r['other_notes'], '')
        self.assertEqual(sc.record_hash(r), r['record_sha256'])

    def admin_get(self, path):
        if not hasattr(type(self), 'adm'):
            type(self).adm = ss.Server(('127.0.0.1', 0), self.cfg, ss.AdminHandler)
            threading.Thread(target=self.adm.serve_forever, daemon=True).start()
        c = http.client.HTTPConnection('127.0.0.1', self.adm.server_address[1], timeout=5)
        c.request('GET', path)
        r = c.getresponse()
        return r.status, r.getheader('Content-Type'), r.read().decode()

    def test_admin_view(self):
        st, res = self.post(self.adult(name='Bob <script>x</script> Smith',
                                       signer_name='Bob <script>x</script> Smith',
                                       email='bob@example.com', other_notes='with Jo'))
        self.assertEqual(st, 200, res)
        st, ct, body = self.admin_get('/admin/')
        self.assertEqual(st, 200)
        self.assertIn('Bob &lt;script&gt;x&lt;/script&gt; Smith', body)
        self.assertNotIn('<script>', body)
        self.assertIn('with Jo', body)
        self.assertIn('0412 345 678', body)
        st, ct, body = self.admin_get(f"/admin/{res['id']}")
        self.assertEqual(st, 200)
        self.assertIn('Consistency check: <b>OK', body)
        self.assertIn('WAIVER', body)
        st, ct, body = self.admin_get('/admin/signups.csv')
        self.assertEqual((st, ct.split(';')[0]), (200, 'text/csv'))
        self.assertIn('bob@example.com', body)
        for bad in ('/admin/999999', '/admin/x', '/api/waiver', '/admin'):
            self.assertEqual(self.admin_get(bad)[0], 404, bad)

    def admin_post(self, path, fields, origin=ORIGIN):
        self.admin_get('/admin/')  # start the admin server
        body = urllib.parse.urlencode(fields, doseq=True)
        c = http.client.HTTPConnection('127.0.0.1', self.adm.server_address[1], timeout=5)
        c.request('POST', path, body, {'Content-Type': 'application/x-www-form-urlencoded',
                                       **({'Origin': origin} if origin else {})})
        r = c.getresponse()
        return r.status, r.getheader('Location'), r.read().decode()

    def form_field(self, path, name):
        m = re.search(f'name="{name}" value="([^"]*)"', self.admin_get(path)[2])
        return m.group(1)

    def test_lessons(self):
        _, a = self.post(self.adult(email='les1@example.com', name='Ann Lesson',
                                    signer_name='Ann Lesson'))
        _, b = self.post(self.adult(email='les2@example.com', name='Ben Lesson',
                                    signer_name='Ben Lesson'))
        a, b = a['id'], b['id']
        st, _, body = self.admin_get(f'/admin/sessions/new?student={a}')
        self.assertEqual(st, 200)
        self.assertIn(f'value="{a}" id="s{a}" checked', body)
        # ticked, and noted-but-not-ticked, students are both included
        token = self.form_field('/admin/sessions/new', 'token')
        new = {'date': '2026-12-12', 'notes': 'Light NW\n<b>uphauling</b>', 's': [str(a)],
               f'note_{a}': 'Good stance', f'note_{b}': 'Needs to look up', 'token': token}
        st, loc, _ = self.admin_post('/admin/sessions/new', new)
        self.assertEqual(st, 303)
        lid = int(loc)
        # a resubmitted form goes to the same lesson rather than making another
        self.assertEqual(self.admin_post('/admin/sessions/new', new)[:2], (303, loc))
        self.assertEqual(self.admin_get('/admin/sessions/')[2].count('Light NW'), 1)
        self.assertEqual(self.admin_post('/admin/sessions/new', {**new, 'token': ''})[0], 400)
        st, _, body = self.admin_get(f'/admin/sessions/{lid}')
        self.assertIn('&lt;b&gt;uphauling', body)
        self.assertIn('Good stance', body)
        self.assertIn('Needs to look up', body)
        st, _, body = self.admin_get(f'/admin/{a}')
        self.assertIn('Good stance', body)
        self.assertNotIn('Needs to look up', body)
        self.assertIn('Consistency check: <b>OK', body)
        st, _, body = self.admin_get('/admin/sessions/?q=look+up')
        self.assertIn(f'href="{lid}"', body)
        st, _, body = self.admin_get('/admin/sessions/?q=50%25')
        self.assertIn('No lessons found', body)
        # edit: drop Ben
        rev = self.form_field(f'/admin/sessions/{lid}/edit', 'rev')
        st, loc, _ = self.admin_post(f'/admin/sessions/{lid}/edit', {
            'date': '2026-12-13', 'notes': 'Edited', 's': [str(a)], f'note_{a}': 'Better',
            'rev': rev})
        self.assertEqual((st, loc), (303, f'../{lid}'))
        # a form loaded before that edit is refused, keeping what was typed;
        # saving it again then overwrites knowingly
        stale = {'date': '2026-12-13', 'notes': 'Stale tab', 's': [str(a)], 'rev': rev}
        st, _, body = self.admin_post(f'/admin/sessions/{lid}/edit', stale)
        self.assertEqual(st, 409)
        self.assertIn('>Stale tab</textarea>', body)
        self.assertIn('Better', self.admin_get(f'/admin/sessions/{lid}')[2])
        fresh = re.search('name="rev" value="([^"]*)"', body).group(1)
        self.assertEqual(self.admin_post(f'/admin/sessions/{lid}/edit',
                                         {**stale, 'rev': fresh})[0], 303)
        self.assertIn('Stale tab', self.admin_get(f'/admin/sessions/{lid}')[2])
        st, loc, _ = self.admin_post(f'/admin/sessions/{lid}/edit', {
            'date': '2026-12-13', 'notes': 'Edited', 's': [str(a)], f'note_{a}': 'Better',
            'rev': self.form_field(f'/admin/sessions/{lid}/edit', 'rev')})
        self.assertEqual(st, 303)
        st, _, body = self.admin_get(f'/admin/{b}')
        self.assertIn('No lessons recorded', body)
        st, _, body = self.admin_get(f'/admin/{a}')
        self.assertIn('Sun 13 Dec 2026', body)
        # bad input is shown again with an error
        st, _, body = self.admin_post('/admin/sessions/new', {'date': '2026-02-30', 'notes': 'kept',
                                                              'token': token})
        self.assertEqual(st, 400)
        self.assertIn('valid date', body)
        self.assertIn('>kept</textarea>', body)
        st, _, body = self.admin_post('/admin/sessions/new', {'date': '2026-12-01', 'notes': '',
                                                              'token': 'b' * 32})
        self.assertEqual(st, 400)
        st, _, body = self.admin_post('/admin/sessions/new', {'date': '2026-12-01', 's': ['999999'],
                                                              'token': 'c' * 32})
        self.assertEqual(st, 400)
        # cross-site posts are refused
        for origin in (None, 'https://evil.example'):
            st, _, _ = self.admin_post(f'/admin/sessions/{lid}/delete', {}, origin)
            self.assertEqual(st, 403)
        # deleting a student removes their lesson notes
        st, _, body = self.admin_get(f'/admin/{a}/delete')
        self.assertIn('notes from 1 lesson', body)
        self.assertEqual(self.admin_post(f'/admin/{a}/delete', {'confirm': str(b)})[0], 404)
        self.assertIsNotNone(self.row(a))
        st, loc, _ = self.admin_post(f'/admin/{a}/delete', {'confirm': str(a)})
        self.assertEqual((st, loc), (303, '../'))
        self.assertIsNone(self.row(a))
        st, _, body = self.admin_get(f'/admin/sessions/{lid}')
        self.assertIn('No students recorded', body)
        st, loc, _ = self.admin_post(f'/admin/sessions/{lid}/delete', {})
        self.assertEqual((st, loc), (303, '../'))
        self.assertEqual(self.admin_get(f'/admin/sessions/{lid}')[0], 404)
        self.assertEqual(self.admin_post(f'/admin/sessions/{lid}/edit', {'date': '2026-12-01',
                                                                         'notes': 'x'})[0], 404)
        # a late resubmission of the deleted lesson's form doesn't bring it
        # back, nor open a new lesson that reused its id
        token2 = self.form_field('/admin/sessions/new', 'token')
        st, loc, _ = self.admin_post('/admin/sessions/new', {'date': '2026-12-14', 'notes': 'Next',
                                                            'token': token2})
        self.assertEqual(st, 303)
        self.assertEqual(self.admin_post('/admin/sessions/new', new)[:2], (303, './'))
        self.assertNotIn('Light NW', self.admin_get('/admin/sessions/')[2])
        self.assertEqual(self.admin_post('/admin/sessions/new', {'date': '2026-12-14', 'notes': 'Next',
                                                                 'token': token2})[:2], (303, loc))

    def test_old_lesson_tokens_migrated(self):
        with tempfile.TemporaryDirectory() as d:
            db = sc.connect(os.path.join(d, 'm.db'))
            sc.init_db(db)
            db.execute('DROP TABLE lesson_form_tokens')
            db.execute("INSERT INTO lessons VALUES (1, '2026-12-12', 'n', 'x', 'x')")
            db.execute('CREATE TABLE lesson_tokens (token TEXT PRIMARY KEY, '
                       'lesson_id INTEGER NOT NULL REFERENCES lessons(id))')
            db.execute("INSERT INTO lesson_tokens VALUES ('t1', 1)")
            sc.init_db(db)
            self.assertEqual(list(map(tuple, db.execute('SELECT * FROM lesson_form_tokens'))),
                             [('t1', 1)])
            self.assertIsNone(db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='lesson_tokens'").fetchone())
            db.execute('DELETE FROM lessons WHERE id=1')
            db.close()

    def test_receipt_collision_retried(self):
        _, first = self.post(self.adult(email='rc1@example.com'))
        orig = ss.secrets.token_hex
        seq = iter([bytes.fromhex(first['receipt']).hex(), 'abcdef01'])
        ss.secrets.token_hex = lambda n=None: next(seq, None) or orig(n)
        try:
            st, res = self.post(self.adult(email='rc2@example.com'))
        finally:
            ss.secrets.token_hex = orig
        self.assertEqual((st, res['receipt']), (200, 'ABCDEF01'))

    def test_db_error_gives_500(self):
        orig = ss.Handler.store
        ss.Handler.store = lambda *a: (_ for _ in ()).throw(sqlite3.OperationalError('locked'))
        try:
            st, res = self.post(self.adult(email='dberr@example.com'))
        finally:
            ss.Handler.store = orig
        self.assertEqual(st, 500)
        self.assertFalse(res['ok'])
        # and the connection is usable afterwards (no transaction left open)
        self.assertEqual(self.post(self.adult(email='dberr2@example.com'))[0], 200)

    def test_lookup_error_gives_500(self):
        real = self.srv.db

        class BadLookup:
            def __getattr__(s, k):
                return getattr(real, k)

            def execute(s, sql, *a):
                if 'submission_uuid=' in sql:
                    raise sqlite3.OperationalError('disk I/O error')
                return real.execute(sql, *a)
        self.srv.db = BadLookup()
        try:
            st, res = self.post(self.adult(email='lk@example.com'))
        finally:
            self.srv.db = real
        self.assertEqual((st, res['ok']), (500, False))
        self.assertEqual(self.post(self.adult(email='lk2@example.com'))[0], 200)

    def test_failed_rollback_exits(self):
        # a connection left inside a transaction would fail every later request
        real = self.srv.db

        class NoRollback:
            def __getattr__(s, k):
                return getattr(real, k)

            def execute(s, sql, *a):
                if sql == 'ROLLBACK':
                    raise sqlite3.OperationalError('disk I/O error')
                return real.execute(sql, *a)
        orig_store, orig_exit = ss.Handler.store, ss.os._exit
        exits = []
        ss.Handler.store = lambda *a: (_ for _ in ()).throw(sqlite3.OperationalError('locked'))
        ss.os._exit = exits.append
        self.srv.db = NoRollback()
        try:
            st, _ = self.post(self.adult(email='rb@example.com'))
        finally:
            self.srv.db = real
            ss.Handler.store, ss.os._exit = orig_store, orig_exit
            if real.in_transaction:
                real.execute('ROLLBACK')
        self.assertEqual((st, exits), (500, [1]))

    def test_public_has_no_admin(self):
        c = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        c.request('GET', '/admin/')
        self.assertEqual(c.getresponse().status, 404)

    def test_extra_field_hash_back_compat(self):
        # a record from before an extra field existed hashes the same as one
        # where the field is present but empty
        st, res = self.post(self.adult(email='c@example.com'))
        r = dict(self.row(res['id']))
        self.assertEqual(sc.record_hash(r), r['record_sha256'])
        r['other_notes'] = 'edited'
        self.assertNotEqual(sc.record_hash(r), r['record_sha256'])

    def test_migrate_old_db(self):
        path = os.path.join(self.tmp.name, 'old.db')
        db = sc.connect(path)
        base = sc.SCHEMA
        db.executescript(base)
        db.execute('PRAGMA user_version=1')
        sc.init_db(db)
        cols = {r['name'] for r in db.execute('PRAGMA table_info(signups)')}
        for _v, col, _ in sc.ADDED_COLUMNS:
            self.assertIn(col, cols)
        self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], sc.SCHEMA_VERSION)
        sc.init_db(db)  # idempotent

    def test_legacy_required_column_refused(self):
        # the first schema had a required windsurf_level, since removed
        path = os.path.join(self.tmp.name, 'legacy.db')
        db = sc.connect(path)
        db.executescript(sc.SCHEMA.replace('windsurf_notes TEXT NOT NULL,',
                                           'windsurf_notes TEXT NOT NULL,\n    windsurf_level TEXT NOT NULL,'))
        db.execute('PRAGMA user_version=1')
        with self.assertRaisesRegex(RuntimeError, 'windsurf_level'):
            sc.init_db(db)
        self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], 1)
        self.assertFalse(db.in_transaction)

    def test_adult_ok(self):
        st, res = self.post(self.adult())
        self.assertEqual(st, 200, res)
        r = self.row(res['id'])
        self.assertEqual(r['signer_role'], 'participant')
        self.assertEqual(r['client_ip'], '203.0.113.7')
        self.assertEqual(r['peer_ip'], '127.0.0.1')
        self.assertEqual(sc.record_hash(r), r['record_sha256'])

    def test_minor_ok(self):
        st, res = self.post(self.minor())
        self.assertEqual(st, 200, res)
        r = self.row(res['id'])
        self.assertEqual((r['is_minor'], r['signer_role']), (1, 'guardian'))

    def test_minor_requires_guardian(self):
        for field, val in [('guardian_name', ''), ('guardian_ack', False),
                           ('guardian_present_ack', False), ('guardian_email', 'x'),
                           ('guardian_relationship', 'Uncle'),
                           ('guardian_name', 'Kid Example')]:
            st, res = self.post(self.minor(**{field: val}))
            self.assertEqual((st, res.get('field')), (400, field), (field, res))

    def test_minor_signer_must_be_guardian(self):
        st, res = self.post(self.minor(signer_name='Kid Example'))
        self.assertEqual((st, res['field']), (400, 'signer_name'))

    def test_adult_signer_must_match(self):
        st, res = self.post(self.adult(signer_name='Someone Else'))
        self.assertEqual((st, res['field']), (400, 'signer_name'))

    def test_required_acks(self):
        for f in ('swim_ack', 'waiver_ack', 'esign_ack'):
            for v in (False, 'true', 1, None):
                st, res = self.post(self.adult(**{f: v}))
                self.assertEqual((st, res.get('field')), (400, f))

    def test_field_validation(self):
        cases = [('name', ''), ('name', 'x' * 101), ('email', 'nope'),
                 ('email', 'a@b.com\nBcc: x@y.z'), ('phone', '123'), ('phone', 'abc12345678'),
                 ('age', 4), ('age', 12.5), ('age', 'ten'), ('age', True),
                 ('weight_kg', 500), ('height_cm', None), ('sailing_notes', ''),
                 ('windsurf_notes', 'x' * 1001), ('windsurf_notes', ''), ('emergency_phone', '12'),
                 ('name', 'Alex‮Example'), ('name', 'Alex\nExample')]
        for f, v in cases:
            st, res = self.post(self.adult(**{f: v}))
            self.assertEqual((st, res.get('field')), (400, f), (f, v, res))

    def test_emergency_contact_optional(self):
        st, res = self.post(self.adult(email='e1@example.com', emergency_name='',
                                       emergency_relationship='', emergency_phone=''))
        self.assertEqual(st, 200, res)
        r = self.row(res['id'])
        self.assertEqual(sc.record_hash(r), r['record_sha256'])
        self.assertIn('(none given)', sc.signed_record_text(r, self.waiver['text']))
        st, res = self.post(self.adult(email='e2@example.com', emergency_relationship=''))
        self.assertEqual(st, 200, res)
        for kw, field in [(dict(emergency_phone=''), 'emergency_phone'),
                          (dict(emergency_name=''), 'emergency_name'),
                          (dict(emergency_name='', emergency_phone=''), 'emergency_name')]:
            st, res = self.post(self.adult(email='e3@example.com', **kw))
            self.assertEqual((st, res.get('field')), (400, field), kw)

    def test_old_waiver_rejected(self):
        st, res = self.post(self.adult(waiver_sha256='0' * 64))
        self.assertEqual((st, res['field']), (400, 'waiver'))

    def test_double_submit_returns_same_receipt(self):
        d = self.adult(email='dup@example.com')
        st1, r1 = self.post(d)
        st2, r2 = self.post(d)
        self.assertEqual((st1, st2), (200, 200))
        self.assertEqual(r1['receipt'], r2['receipt'])

    def test_duplicate_flagged(self):
        _, r1 = self.post(self.adult(email='again@example.com'))
        _, r2 = self.post(self.adult(email='Again@Example.com'))
        self.assertEqual(self.row(r2['id'])['duplicate_of'], r1['id'])

    def test_honeypot(self):
        db = sc.connect(self.cfg['db'])
        n = db.execute('SELECT COUNT(*) FROM signups').fetchone()[0]
        st, res = self.post(self.adult(website='http://spam'))
        self.assertEqual(st, 200)
        self.assertEqual(db.execute('SELECT COUNT(*) FROM signups').fetchone()[0], n)

    def test_origin_required(self):
        for o in ('https://evil.example', None):
            h = {'Origin': o} if o else {'Origin': ''}
            st, _ = self.post(self.adult(), headers=h)
            self.assertEqual(st, 403)

    def test_content_type_and_size(self):
        st, _ = self.post(self.adult(), headers={'Content-Type': 'text/plain'})
        self.assertEqual(st, 415)
        st, _ = self.post(None, raw=b'{' + b' ' * (ss.MAX_BODY + 1) + b'}')
        self.assertEqual(st, 413)
        st, _ = self.post(None, raw=b'[1,2]')
        self.assertEqual(st, 400)
        st, _ = self.post(None, raw=b'{bad json')
        self.assertEqual(st, 400)

    def raw_request(self, data):
        s = socket.create_connection(('127.0.0.1', self.port), timeout=5)
        s.sendall(data)
        resp = s.recv(4096)
        s.close()
        return resp.split(b' ', 2)[1]

    def test_chunked_and_duplicate_length(self):
        head = (b'POST /api/signup HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n'
                b'Origin: https://lbgweather.au\r\n')
        self.assertEqual(self.raw_request(head + b'Transfer-Encoding: chunked\r\n\r\n2\r\n{}\r\n0\r\n\r\n'), b'411')
        self.assertEqual(self.raw_request(head + b'Content-Length: 2\r\nContent-Length: 2\r\n\r\n{}'), b'411')
        self.assertEqual(self.raw_request(head + b'Content-Length: -1\r\n\r\n'), b'411')

    def test_xff_last_entry_and_malformed(self):
        _, res = self.post(self.adult(email='x1@example.com'),
                           headers={'X-Forwarded-For': '1.2.3.4, 198.51.100.9'})
        self.assertEqual(self.row(res['id'])['client_ip'], '198.51.100.9')
        _, res = self.post(self.adult(email='x2@example.com'),
                           headers={'X-Forwarded-For': 'not-an-ip'})
        self.assertEqual(self.row(res['id'])['client_ip'], '127.0.0.1')

    def test_rate_limit(self):
        h = {'X-Forwarded-For': '192.0.2.50'}
        for i in range(ss.RATE_PER_IP):
            st, res = self.post(self.adult(email=f'r{i}@example.com'), headers=h)
            self.assertEqual(st, 200, res)
        st, _ = self.post(self.adult(email='r-last@example.com'), headers=h)
        self.assertEqual(st, 429)
        st, _ = self.post(self.adult(email='other@example.com'),
                          headers={'X-Forwarded-For': '192.0.2.51'})
        self.assertEqual(st, 200)

    def test_unknown_paths(self):
        self.assertEqual(self.get('/api/nope')[0], 404)
        self.assertEqual(self.get('/api/health'), (200, {'ok': True}))

    def test_emails(self):
        _, res = self.post(self.minor(guardian_email='guardian@example.com'))
        r = self.row(res['id'])
        conf = sc.build_confirmation(r, self.waiver['text'], self.cfg)
        self.assertEqual(conf['To'], 'guardian@example.com')
        body = conf.get_content()
        self.assertIn('Clauses 7 and 8', body)
        self.assertIn('present at every lesson', body)
        self.assertIn(r['record_sha256'], body)
        note = sc.build_notification(r, self.cfg)
        self.assertEqual(note['To'], 'organiser@example.com')
        nb = note.get_content()
        for private in (r['phone'], str(r['weight_kg']), r['emergency_phone']):
            self.assertNotIn(private, nb)

    def test_admin_mail_and_backup(self):
        _, res = self.post(self.adult(email='mail@example.com'))
        sent = []
        orig = sa.sendmail
        sa.sendmail = lambda msg, cfg: sent.append(msg['To'])
        try:
            db = sa.open_db(self.cfg)
            self.assertEqual(sa.cmd_mail(db, [], self.cfg), 0)
            self.assertIn('mail@example.com', sent)
            self.assertIn('organiser@example.com', sent)
            n = len(sent)
            sa.cmd_mail(db, [], self.cfg)
            self.assertEqual(len(sent), n)  # nothing re-sent
            self.assertEqual(sa.cmd_backup(db, [], self.cfg), 0)
            self.assertEqual(sa.cmd_verify(db, []), 0)
        finally:
            sa.sendmail = orig

    def test_mail_failure_retried(self):
        _, res = self.post(self.adult(email='retry@example.com'))
        db = sa.open_db(self.cfg)
        orig = sa.sendmail

        def boom(msg, cfg):
            raise RuntimeError('down')
        sa.sendmail = boom
        try:
            self.assertEqual(sa.cmd_mail(db, [], self.cfg), 1)
        finally:
            sa.sendmail = orig
        self.assertIsNone(self.row(res['id'])['confirm_sent_utc'])

    def test_delete(self):
        _, r1 = self.post(self.adult(email='del@example.com'))
        _, r2 = self.post(self.adult(email='del@example.com'))
        db = sa.open_db(self.cfg)
        sa.cmd_status(db, [str(r1['id']), 'contacted'])
        sa.cmd_delete(db, [str(r1['id'])])
        self.assertIsNone(self.row(r1['id']))
        self.assertIsNone(self.row(r2['id'])['duplicate_of'])

    def test_csv_neutralises_formulas(self):
        self.assertEqual(sa.csv_safe('=HYPERLINK("x")'), '\'=HYPERLINK("x")')
        self.assertEqual(sa.csv_safe('Alex'), 'Alex')

    def test_tamper_detected(self):
        _, res = self.post(self.adult(email='tamper@example.com'))
        db = sc.connect(self.cfg['db'])
        db.execute('UPDATE signups SET age=99 WHERE id=?', (res['id'],))
        self.assertNotEqual(sc.record_hash(self.row(res['id'])), self.row(res['id'])['record_sha256'])
        db.execute('UPDATE signups SET age=30 WHERE id=?', (res['id'],))

    def test_edited_waiver_refused(self):
        db = sc.connect(self.cfg['db'])
        orig = db.execute("SELECT sha256 FROM waivers WHERE version='v1'").fetchone()[0]
        db.execute("UPDATE waivers SET sha256='x' WHERE version='v1'")
        try:
            with self.assertRaises(RuntimeError):
                sc.init_db(db)
        finally:
            db.execute("UPDATE waivers SET sha256=? WHERE version='v1'", (orig,))

    # --- review fixes ---

    def test_non_finite_numbers(self):
        d = self.adult()
        for v in ('1e309', 'Infinity', '-Infinity', 'NaN'):
            raw = json.dumps(d).replace('"age": 30', f'"age": {v}').encode()
            st, res = self.post(None, raw=raw)
            self.assertEqual((st, res.get('field')), (400, 'age'), v)
        st, res = self.post(self.adult(age='1e309'))
        self.assertEqual((st, res.get('field')), (400, 'age'))

    def test_huge_content_length(self):
        head = (b'POST /api/signup HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n'
                b'Origin: https://lbgweather.au\r\n')
        self.assertEqual(self.raw_request(head + b'Content-Length: ' + b'9' * 5000 + b'\r\n\r\n'), b'411')

    def test_retry_with_changed_details_conflicts(self):
        d = self.adult(email='edit@example.com')
        st, r1 = self.post(d)
        self.assertEqual(st, 200)
        d2 = dict(d, phone='0411 111 111')
        st, res = self.post(d2)
        self.assertEqual(st, 409, res)

    def test_retry_survives_waiver_update(self):
        d = self.adult(email='wv@example.com')
        _, r1 = self.post(d)
        orig = self.srv.waiver
        self.srv.waiver = dict(orig, version='v2', sha256='f' * 64)
        try:
            st, r2 = self.post(d)
        finally:
            self.srv.waiver = orig
        self.assertEqual((st, r2.get('receipt')), (200, r1['receipt']))

    def test_slow_body_times_out(self):
        orig = ss.BODY_DEADLINE
        ss.BODY_DEADLINE = 1
        try:
            s = socket.create_connection(('127.0.0.1', self.port), timeout=5)
            s.sendall(b'POST /api/signup HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n'
                      b'Origin: https://lbgweather.au\r\nContent-Length: 100\r\n\r\n{')
            import time
            for _ in range(4):  # trickle bytes faster than the per-read timeout
                time.sleep(0.4)
                try:
                    s.sendall(b' ')
                except OSError:
                    break
            resp = s.recv(4096)
            s.close()
            self.assertIn(resp.split(b' ', 2)[1], (b'408',))
        finally:
            ss.BODY_DEADLINE = orig

    def test_thread_start_failure_releases_slot(self):
        import socketserver
        import time
        # let handler threads from earlier tests finish first
        for _ in range(100):
            if self.srv.slots._value == ss.MAX_HANDLERS:
                break
            time.sleep(0.02)
        before = self.srv.slots._value
        orig = socketserver.ThreadingMixIn.process_request

        def boom(*a):
            raise RuntimeError('cannot start thread')
        socketserver.ThreadingMixIn.process_request = boom
        a, b = socket.socketpair()
        try:
            with self.assertRaises(RuntimeError):
                self.srv.process_request(a, ('127.0.0.1', 1))
        finally:
            socketserver.ThreadingMixIn.process_request = orig
            b.close()
        self.assertEqual(self.srv.slots._value, before)

    def test_backup_failure_leaves_no_file(self):
        import glob

        class BadDB:
            def backup(self, dst):
                raise sqlite3_error('disk full')
        from sqlite3 import OperationalError as sqlite3_error
        cfg = dict(self.cfg, backup_dir=os.path.join(self.tmp.name, 'badbackup'))
        with self.assertRaises(sqlite3_error):
            sa.cmd_backup(BadDB(), [], cfg)
        self.assertEqual(glob.glob(os.path.join(cfg['backup_dir'], '*')), [])
        self.assertEqual(glob.glob(os.path.join(cfg['backup_dir'], '.tmp-*')), [])

    def test_mail_lock_prevents_double_send(self):
        import fcntl
        self.post(self.adult(email='lock@example.com'))
        db = sa.open_db(self.cfg)
        sent = []
        orig = sa.sendmail
        sa.sendmail = lambda msg, cfg: sent.append(msg['To'])
        lock = open(os.path.join(os.path.dirname(self.cfg['db']), 'mail.lock'), 'w')
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            self.assertEqual(sa.cmd_mail(db, [], self.cfg), 0)
            self.assertEqual(sent, [])
        finally:
            lock.close()
            sa.sendmail = orig

    def test_confirmation_omits_phone_and_measurements(self):
        _, res = self.post(self.adult(email='trim@example.com', weight_kg=81.5, height_cm=177))
        r = self.row(res['id'])
        body = sc.build_confirmation(r, self.waiver['text'], self.cfg).get_content()
        for private in (r['phone'], '81.5', '177', r['emergency_phone']):
            self.assertNotIn(private, body)
        self.assertIn(r['emergency_name'], body)
        full = sc.signed_record_text(r, self.waiver['text'])
        self.assertIn(r['phone'], full)

    def test_unix_socket_server_trusts_xff(self):
        path = os.path.join(self.tmp.name, 's.sock')
        srv = ss.UnixServer(path, self.cfg)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o660)
            body = json.dumps(self.adult(email='unix@example.com')).encode()
            s = socket.socket(socket.AF_UNIX)
            s.connect(path)
            s.sendall(b'POST /api/signup HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n'
                      b'Origin: https://lbgweather.au\r\nX-Forwarded-For: 1.2.3.4, 198.51.100.77\r\n'
                      + f'Content-Length: {len(body)}\r\n\r\n'.encode() + body)
            resp = b''
            while True:
                chunk = s.recv(4096)
                if not chunk:
                    break
                resp += chunk
            s.close()
            res = json.loads(resp.split(b'\r\n\r\n', 1)[1])
            r = self.row(res['id'])
            self.assertEqual((r['peer_ip'], r['client_ip']), ('unix', '198.51.100.77'))
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == '__main__':
    unittest.main()
