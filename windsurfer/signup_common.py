"""Shared code for the windsurfing lesson sign-up service and admin tool."""

import configparser
import csv
import io
import glob
import hashlib
import json
import os
import re
import sqlite3
from datetime import datetime, timezone
from email.message import EmailMessage
from zoneinfo import ZoneInfo

CANBERRA_TZ = ZoneInfo('Australia/Sydney')
CODE_DIR = os.path.dirname(os.path.abspath(__file__))
WAIVER_DIR = os.path.join(CODE_DIR, 'waivers')
DEFAULT_CONFIG = '/etc/windsurfing-signup.conf'
SITE_URL = 'https://lbgweather.au/windsurfing/'

SCHEMA = """
CREATE TABLE IF NOT EXISTS waivers (
    version TEXT PRIMARY KEY,
    text TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    created_utc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS signups (
    id INTEGER PRIMARY KEY,
    receipt TEXT UNIQUE NOT NULL,
    submission_uuid TEXT UNIQUE NOT NULL,
    created_utc TEXT NOT NULL,
    name TEXT NOT NULL,
    email TEXT NOT NULL,
    phone TEXT NOT NULL,
    age INTEGER NOT NULL,
    weight_kg REAL NOT NULL,
    height_cm REAL NOT NULL,
    sailing_notes TEXT NOT NULL,
    windsurf_notes TEXT NOT NULL,
    emergency_name TEXT NOT NULL,
    emergency_relationship TEXT NOT NULL,
    emergency_phone TEXT NOT NULL,
    is_minor INTEGER NOT NULL,
    guardian_name TEXT NOT NULL,
    guardian_relationship TEXT NOT NULL,
    guardian_phone TEXT NOT NULL,
    guardian_email TEXT NOT NULL,
    guardian_ack INTEGER NOT NULL,
    guardian_present_ack INTEGER NOT NULL,
    swim_ack INTEGER NOT NULL,
    waiver_ack INTEGER NOT NULL,
    esign_ack INTEGER NOT NULL,
    waiver_version TEXT NOT NULL REFERENCES waivers(version),
    waiver_sha256 TEXT NOT NULL,
    signer_name TEXT NOT NULL,
    signer_role TEXT NOT NULL,
    peer_ip TEXT NOT NULL,
    client_ip TEXT NOT NULL,
    user_agent TEXT NOT NULL,
    record_sha256 TEXT NOT NULL,
    duplicate_of INTEGER,
    confirm_sent_utc TEXT,
    notify_sent_utc TEXT,
    mail_attempts INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS signups_email ON signups(email);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    signup_id INTEGER NOT NULL REFERENCES signups(id),
    created_utc TEXT NOT NULL,
    action TEXT NOT NULL,
    note TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS lessons (
    id INTEGER PRIMARY KEY,
    lesson_date TEXT NOT NULL,
    notes TEXT NOT NULL,
    created_utc TEXT NOT NULL,
    updated_utc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS lesson_students (
    lesson_id INTEGER NOT NULL REFERENCES lessons(id),
    signup_id INTEGER NOT NULL REFERENCES signups(id),
    notes TEXT NOT NULL,
    PRIMARY KEY (lesson_id, signup_id)
);
CREATE INDEX IF NOT EXISTS lesson_students_signup ON lesson_students(signup_id);
-- the one-time token of the form that created each lesson, so a resubmitted
-- form doesn't record the lesson twice; kept (no foreign key) after the
-- lesson is deleted (lesson_id then 0), so a late resubmission doesn't bring
-- it back
CREATE TABLE IF NOT EXISTS lesson_form_tokens (
    token TEXT PRIMARY KEY,
    lesson_id INTEGER NOT NULL
);
"""
SCHEMA_VERSION = 3

# Columns added after the original schema: (schema version, column, type).
# To add a field: bump SCHEMA_VERSION, append here with the new version, and if
# it's participant data add it to EXTRA_FIELDS; never edit existing entries.
ADDED_COLUMNS = [
    (2, 'request_sha256', 'TEXT'),
    (3, 'other_notes', "TEXT NOT NULL DEFAULT ''"),
]

# Optional participant fields added later: (column, label). Shown in emails and
# the admin page, and hashed only when non-empty so older records still verify.
EXTRA_FIELDS = [
    ('other_notes', 'Other notes'),
]

assert ADDED_COLUMNS[-1][0] == SCHEMA_VERSION, 'bump SCHEMA_VERSION with ADDED_COLUMNS'
# older rows get the column default, which must be empty to keep their hash
for _k, _ in EXTRA_FIELDS:
    _ddl = next(d for _v, c, d in ADDED_COLUMNS if c == _k)
    assert 'DEFAULT' not in _ddl.upper() or "DEFAULT ''" in _ddl, f'{_k} needs an empty default'

# fields covered by record_sha256; frozen, new fields go in EXTRA_FIELDS
RECORD_FIELDS = [
    'receipt', 'submission_uuid', 'created_utc', 'name', 'email', 'phone',
    'age', 'weight_kg', 'height_cm', 'sailing_notes',
    'windsurf_notes', 'emergency_name',
    'emergency_relationship', 'emergency_phone', 'is_minor',
    'guardian_name', 'guardian_relationship', 'guardian_phone',
    'guardian_email', 'guardian_ack', 'guardian_present_ack', 'swim_ack',
    'waiver_ack', 'esign_ack', 'waiver_version', 'waiver_sha256',
    'signer_name', 'signer_role', 'peer_ip', 'client_ip', 'user_agent',
]



def utcnow():
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def local_time(utc_str):
    t = datetime.strptime(utc_str, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc)
    return t.astimezone(CANBERRA_TZ).strftime('%a %-d %b %Y %-I:%M %p %Z')


def load_config(path=None):
    cp = configparser.ConfigParser()
    cp.read(path or os.environ.get('SIGNUP_CONFIG', DEFAULT_CONFIG))
    c = cp['signup'] if cp.has_section('signup') else {}
    return {
        'db': c.get('db', '/var/lib/windsurfing-signup/signups.db'),
        'notify_to': c.get('notify_to', ''),
        'mail_from': c.get('mail_from', 'windsurfing@wstracker.org'),
        'origins': c.get('origins', 'https://lbgweather.au https://www.lbgweather.au').split(),
        'backup_dir': c.get('backup_dir', '/var/lib/windsurfing-signup/backup'),
        'daily_cap': int(c.get('daily_cap', '200')),
    }


def connect(db_path):
    # check_same_thread=False: the server shares one connection under a lock
    db = sqlite3.connect(db_path, timeout=5, isolation_level=None, check_same_thread=False)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA journal_mode=WAL')
    db.execute('PRAGMA busy_timeout=5000')
    db.execute('PRAGMA foreign_keys=ON')
    return db


def init_db(db):
    """Create the schema and load waiver versions; signed waiver text is immutable."""
    if db.execute('PRAGMA user_version').fetchone()[0] > SCHEMA_VERSION:
        raise RuntimeError('database schema is newer than this code')
    db.executescript(SCHEMA)
    # the server and the maintenance timer may both get here after an upgrade
    db.execute('BEGIN IMMEDIATE')
    try:
        ver = db.execute('PRAGMA user_version').fetchone()[0]
        if ver > SCHEMA_VERSION:
            raise RuntimeError(f'database schema {ver} is newer than this code')
        info = db.execute('PRAGMA table_info(signups)').fetchall()
        cols = {r['name'] for r in info}
        for _v, col, ddl in ADDED_COLUMNS:
            if col not in cols:
                db.execute(f'ALTER TABLE signups ADD COLUMN {col} {ddl}')
        # a required column this code doesn't fill (e.g. one since removed
        # from the schema) would make every insert fail
        known = set(RECORD_FIELDS) | {'id', 'record_sha256'}
        stray = [r['name'] for r in info if r['notnull'] and r['dflt_value'] is None
                 and r['name'] not in known]
        if stray:
            raise RuntimeError(f'signups has unknown required columns {stray}; '
                               'migrate the database by hand')
        # lesson_tokens (briefly deployed) had a foreign key, so deleting a
        # lesson had to drop its token
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='lesson_tokens'").fetchone():
            db.execute('INSERT OR IGNORE INTO lesson_form_tokens SELECT token, lesson_id '
                       'FROM lesson_tokens')
            db.execute('DROP TABLE lesson_tokens')
        db.execute(f'PRAGMA user_version={SCHEMA_VERSION}')
        db.execute('COMMIT')
    except BaseException:
        db.execute('ROLLBACK')
        raise
    for path in sorted(glob.glob(os.path.join(WAIVER_DIR, 'v*.txt'))):
        version = os.path.basename(path)[:-4]
        with open(path, encoding='utf-8') as f:
            text = f.read()
        sha = hashlib.sha256(text.encode('utf-8')).hexdigest()
        row = db.execute('SELECT sha256 FROM waivers WHERE version=?', (version,)).fetchone()
        if row is None:
            db.execute('INSERT INTO waivers VALUES (?,?,?,?)', (version, text, sha, utcnow()))
        elif row['sha256'] != sha:
            raise RuntimeError(f'waiver {version} differs from the stored copy; '
                               'add a new version instead of editing a signed one')


def current_waiver(db):
    rows = db.execute('SELECT version, text, sha256 FROM waivers').fetchall()
    if not rows:
        raise RuntimeError('no waiver loaded')
    return max(rows, key=lambda r: int(r['version'][1:]))


def record_hash(rec):
    d = {k: rec[k] for k in RECORD_FIELDS}
    d.update((k, rec[k]) for k, _ in EXTRA_FIELDS if rec[k] not in (None, ''))
    # sqlite reads booleans back as 0/1
    d = {k: int(v) if isinstance(v, bool) else v for k, v in d.items()}
    canon = json.dumps(d, sort_keys=True,
                       ensure_ascii=False, separators=(',', ':'))
    return hashlib.sha256(canon.encode('utf-8')).hexdigest()


def signed_record_text(rec, waiver_text, full=True):
    """Plain-text copy of a signed record. full=False (for email) leaves out phone
    numbers and body measurements, in case the address was mistyped."""
    yn = lambda v: 'Yes' if v else 'No'
    lines = [
        f"Receipt: {rec['receipt']}",
        f"Submitted: {local_time(rec['created_utc'])}",
        '',
        'PARTICIPANT',
        f"  Name:       {rec['name']}",
        f"  Email:      {rec['email']}",
        f"  Phone:      {rec['phone'] if full else '(not shown)'}",
        f"  Age:        {rec['age']}",
        f"  Weight:     {rec['weight_kg']:g} kg" if full else None,
        f"  Height:     {rec['height_cm']:g} cm" if full else None,
        f"  Sailing:    {rec['sailing_notes']}",
        f"  Windsurfing: {rec['windsurf_notes']}",
    ] + [f"  {label}: {rec[k]}" for k, label in EXTRA_FIELDS if rec[k] not in (None, '')] + [
        '',
        'EMERGENCY CONTACT',
        (f"  {rec['emergency_name']}"
         + (f" ({rec['emergency_relationship']})" if rec['emergency_relationship'] else '')
         + (f", {rec['emergency_phone']}" if full else '')) if rec['emergency_name'] else
        '  (none given)',
    ]
    if rec['is_minor']:
        lines += [
            '',
            'PARENT / LEGAL GUARDIAN',
            f"  Name:         {rec['guardian_name']} ({rec['guardian_relationship']})",
            f"  Phone:        {rec['guardian_phone'] if full else '(not shown)'}",
            f"  Email:        {rec['guardian_email']}",
            f"  I am the participant's parent or legal guardian: {yn(rec['guardian_ack'])}",
            f"  I will be present at every lesson: {yn(rec['guardian_present_ack'])}",
        ]
    who = 'The participant is' if rec['is_minor'] else 'I am'
    lines += [
        '',
        'DECLARATIONS',
        f"  {who} a competent swimmer and can swim 50 m unaided: {yn(rec['swim_ack'])}",
        f"  I have read and agree to the waiver below: {yn(rec['waiver_ack'])}",
        f"  I agree that typing my name is my electronic signature: {yn(rec['esign_ack'])}",
        '',
        '=' * 70,
        f"WAIVER (version {rec['waiver_version']}, sha256 {rec['waiver_sha256'][:16]}...)",
        '=' * 70,
        waiver_text.strip(),
        '',
        '=' * 70,
        f"Signed electronically by {rec['signer_name']} "
        f"({'parent/guardian' if rec['signer_role'] == 'guardian' else 'participant'})",
        f"on {local_time(rec['created_utc'])} from IP {rec['client_ip']}",
        f"Record hash: {rec['record_sha256']}",
    ]
    return '\n'.join(x for x in lines if x is not None) + '\n'


def build_confirmation(rec, waiver_text, cfg):
    to = rec['guardian_email'] if rec['is_minor'] else rec['email']
    msg = EmailMessage()
    msg['Subject'] = 'Windsurfing lessons: sign-up received'
    msg['From'] = f"LBG Windsurfing <{cfg['mail_from']}>"
    msg['To'] = to  # replies go to mail_from, an alias for the organiser
    greeting = rec['guardian_name'] if rec['is_minor'] else rec['name']
    body = (
        f"Hi {greeting},\n\n"
        f"Thanks for signing up for windsurfing lessons on Lake Burley Griffin"
        f"{' for ' + rec['name'] if rec['is_minor'] else ''}. "
        "We'll be in touch about lesson times.\n\n"
        + ("Remember: a parent or legal guardian must be present at every lesson.\n\n"
           if rec['is_minor'] else '')
        + f"Lesson information, what to bring and videos: {SITE_URL}\n\n"
        "Below is a copy of the sign-up form and waiver you signed. Please keep it "
        "for your records. If any details are wrong, reply to this email.\n\n"
        + signed_record_text(rec, waiver_text, full=False)
    )
    msg.set_content(body)
    return msg


def build_notification(rec, cfg):
    msg = EmailMessage()
    msg['Subject'] = f"Windsurfing sign-up #{rec['id']}: {rec['name']}" + \
        (' (minor)' if rec['is_minor'] else '')
    msg['From'] = f"LBG Windsurfing <{cfg['mail_from']}>"
    msg['To'] = cfg['notify_to']
    body = (
        f"New sign-up #{rec['id']} (receipt {rec['receipt']})\n\n"
        f"Name:        {rec['name']}\n"
        f"Age:         {rec['age']}{' - MINOR, guardian ' + rec['guardian_name'] if rec['is_minor'] else ''}\n"
        f"Sailing:     {rec['sailing_notes'][:200]}\n"
        f"Windsurfing: {rec['windsurf_notes'][:200]}\n"
        + ''.join(f"{label}: {str(rec[k])[:300]}\n" for k, label in EXTRA_FIELDS
                  if rec[k] not in (None, ''))
        + (f"Possible duplicate of #{rec['duplicate_of']}\n" if rec['duplicate_of'] else '')
        + "\nFull details: ssh root@lbgweather wsignup-admin show "
        f"{rec['id']}\n"
    )
    msg.set_content(body)
    return msg


EMAIL_RE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
                      r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$")


def csv_safe(v):
    # stop spreadsheets treating participant text as a formula
    if isinstance(v, str) and v[:1] in ('=', '+', '-', '@', '\t', '\r'):
        return "'" + v
    return v


def signups_csv(db):
    rows = db.execute('SELECT * FROM signups ORDER BY id').fetchall()
    out = io.StringIO()
    w = csv.writer(out)
    if rows:
        cols = list(rows[0].keys())
        w.writerow(cols)
        for r in rows:
            w.writerow([csv_safe(r[c]) for c in cols])
    return out.getvalue()


def delete_signup(db, sid):
    """Delete a sign-up with its events and lesson notes; returns the deleted
    row (id, name, email) or None."""
    db.execute('BEGIN IMMEDIATE')
    try:
        r = db.execute('SELECT id, name, email FROM signups WHERE id=?', (sid,)).fetchone()
        if r:
            db.execute('DELETE FROM events WHERE signup_id=?', (sid,))
            db.execute('DELETE FROM lesson_students WHERE signup_id=?', (sid,))
            db.execute('UPDATE signups SET duplicate_of=NULL WHERE duplicate_of=?', (sid,))
            db.execute('DELETE FROM signups WHERE id=?', (sid,))
        db.execute('COMMIT')
    except BaseException:
        db.execute('ROLLBACK')
        raise
    return r


def latest_status(db):
    return {r['signup_id']: r['action'] for r in db.execute(
        'SELECT signup_id, action FROM events ORDER BY id')}
