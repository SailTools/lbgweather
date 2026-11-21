#!/usr/bin/env python3
"""Admin tool for windsurfing sign-ups.

  list [--all]               recent sign-ups (default: last 90 days)
  show ID                    full signed record and waiver, for printing
  csv                        all sign-ups as CSV on stdout
  status ID ACTION [NOTE]    record an event (e.g. contacted, attended, cancelled)
  delete ID                  permanently delete a sign-up (test entries, deletion
                             requests); backups keep it until they expire (30 days)
  verify                     check records haven't changed since signing
  mail                       send queued confirmation/notification emails
  backup                     SQLite online backup, keeps the newest 30
  maintenance                mail + daily backup (run by the systemd timer)
"""

import csv
import fcntl
import glob
import os
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone

import signup_common as sc

MAX_MAIL_ATTEMPTS = 20
BACKUP_KEEP = 30
SENDMAIL = '/usr/sbin/sendmail'


def open_db(cfg):
    db = sc.connect(cfg['db'])
    sc.init_db(db)
    return db


def waiver_text(db, version):
    return db.execute('SELECT text FROM waivers WHERE version=?', (version,)).fetchone()['text']


def cmd_list(db, args):
    where = '' if '--all' in args else \
        "WHERE created_utc > strftime('%Y-%m-%dT%H:%M:%SZ','now','-90 days')"
    rows = db.execute(f'SELECT * FROM signups {where} ORDER BY id').fetchall()
    last = {r['signup_id']: r['action'] for r in db.execute(
        'SELECT signup_id, action FROM events ORDER BY id')}
    print(f"{'ID':>4}  {'Submitted':<16} {'Name':<24} {'Age':>3} {'Kg':>4} {'Cm':>4} "
          f"{'Windsurf':<8} {'Status':<10} Email")
    for r in rows:
        flags = (' M' if r['is_minor'] else '') + (f" dup#{r['duplicate_of']}" if r['duplicate_of'] else '')
        sent = '' if r['confirm_sent_utc'] else ' unsent'
        print(f"{r['id']:>4}  {sc.local_time(r['created_utc'])[4:20]:<16} {r['name'][:24]:<24} "
              f"{r['age']:>3} {r['weight_kg']:>4g} {r['height_cm']:>4g} {r['windsurf_level']:<8} "
              f"{last.get(r['id'], 'new'):<10} {r['email']}{flags}{sent}")


def cmd_show(db, args):
    r = db.execute('SELECT * FROM signups WHERE id=?', (int(args[0]),)).fetchone()
    if not r:
        sys.exit('no such sign-up')
    print(sc.signed_record_text(r, waiver_text(db, r['waiver_version'])))
    ok = sc.record_hash(r) == r['record_sha256']
    # an unkeyed hash catches accidental or careless edits, not a deliberate forger
    print(f"Consistency check: {'OK' if ok else 'FAILED - record changed after signing'}")
    print(f"User agent: {r['user_agent']}")
    if r['duplicate_of']:
        print(f"Possible duplicate of #{r['duplicate_of']}")
    print(f"Confirmation email: {r['confirm_sent_utc'] or 'not sent'}; "
          f"notification: {r['notify_sent_utc'] or 'not sent'}")
    for e in db.execute('SELECT * FROM events WHERE signup_id=? ORDER BY id', (r['id'],)):
        print(f"Event {sc.local_time(e['created_utc'])}: {e['action']} {e['note']}")


def csv_safe(v):
    # stop spreadsheets treating participant text as a formula
    if isinstance(v, str) and v[:1] in ('=', '+', '-', '@', '\t', '\r'):
        return "'" + v
    return v


def cmd_csv(db, args):
    rows = db.execute('SELECT * FROM signups ORDER BY id').fetchall()
    cols = [c for c in rows[0].keys()] if rows else []
    w = csv.writer(sys.stdout)
    w.writerow(cols)
    for r in rows:
        w.writerow([csv_safe(r[c]) for c in cols])


def cmd_status(db, args):
    sid, action, note = int(args[0]), args[1], ' '.join(args[2:])
    if not db.execute('SELECT 1 FROM signups WHERE id=?', (sid,)).fetchone():
        sys.exit('no such sign-up')
    db.execute('INSERT INTO events (signup_id, created_utc, action, note) VALUES (?,?,?,?)',
               (sid, sc.utcnow(), action, note))
    print(f'#{sid}: {action}')


def cmd_delete(db, args):
    sid = int(args[0])
    r = db.execute('SELECT id, name, email FROM signups WHERE id=?', (sid,)).fetchone()
    if not r:
        sys.exit('no such sign-up')
    db.execute('BEGIN')
    db.execute('DELETE FROM events WHERE signup_id=?', (sid,))
    db.execute('UPDATE signups SET duplicate_of=NULL WHERE duplicate_of=?', (sid,))
    db.execute('DELETE FROM signups WHERE id=?', (sid,))
    db.execute('COMMIT')
    print(f"deleted #{sid} {r['name']} <{r['email']}>")


def cmd_verify(db, args):
    bad = 0
    for r in db.execute('SELECT * FROM signups ORDER BY id'):
        if sc.record_hash(r) != r['record_sha256']:
            print(f"#{r['id']}: consistency check FAILED")
            bad += 1
    print('all records consistent' if not bad else f'{bad} record(s) changed after signing')
    return 1 if bad else 0


def sendmail(msg, cfg):
    p = subprocess.run([SENDMAIL, '-t', '-oi', '-f', cfg['mail_from']],
                       input=msg.as_bytes(), capture_output=True, timeout=60)
    if p.returncode != 0:
        raise RuntimeError(f'sendmail rc={p.returncode}: {p.stderr.decode(errors="replace")[:200]}')


def cmd_mail(db, args, cfg):
    # one sender at a time (timer vs a manual run), so nothing is sent twice
    lock = open(os.path.join(os.path.dirname(cfg['db']), 'mail.lock'), 'w')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.close()
        print('mail: another sender is running')
        return 0
    with lock:
        return send_queued(db, cfg)


def send_queued(db, cfg):
    failed = 0
    rows = db.execute('SELECT * FROM signups WHERE (confirm_sent_utc IS NULL OR '
                      'notify_sent_utc IS NULL) AND mail_attempts < ? ORDER BY id',
                      (MAX_MAIL_ATTEMPTS,)).fetchall()
    for r in rows:
        db.execute('UPDATE signups SET mail_attempts = mail_attempts + 1 WHERE id=?', (r['id'],))
        try:
            if not r['confirm_sent_utc']:
                sendmail(sc.build_confirmation(r, waiver_text(db, r['waiver_version']), cfg), cfg)
                db.execute('UPDATE signups SET confirm_sent_utc=? WHERE id=?',
                           (sc.utcnow(), r['id']))
            if not r['notify_sent_utc']:
                if cfg['notify_to']:
                    sendmail(sc.build_notification(r, cfg), cfg)
                db.execute('UPDATE signups SET notify_sent_utc=? WHERE id=?',
                           (sc.utcnow(), r['id']))
            print(f"#{r['id']}: mail sent")
        except Exception as e:
            print(f"#{r['id']}: mail failed: {e}")
            failed += 1
    stuck = db.execute('SELECT COUNT(*) FROM signups WHERE (confirm_sent_utc IS NULL OR '
                       'notify_sent_utc IS NULL) AND mail_attempts >= ?',
                       (MAX_MAIL_ATTEMPTS,)).fetchone()[0]
    if stuck:
        print(f'{stuck} sign-up(s) gave up on email after {MAX_MAIL_ATTEMPTS} attempts')
    return 1 if failed or stuck else 0


def cmd_backup(db, args, cfg):
    os.makedirs(cfg['backup_dir'], mode=0o700, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')
    path = os.path.join(cfg['backup_dir'], f'signups-{stamp}.db')
    tmp = os.path.join(cfg['backup_dir'], f'.tmp-{stamp}-{os.getpid()}.db')
    old_umask = os.umask(0o077)
    try:
        # write under a temporary name so a failed backup can't pass for today's
        dst = sqlite3.connect(tmp)
        try:
            db.backup(dst)
            ok = dst.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
        finally:
            dst.close()
        if not ok:
            raise RuntimeError('backup failed integrity check')
        os.replace(tmp, path)
    finally:
        os.umask(old_umask)
        if os.path.exists(tmp):
            os.unlink(tmp)
    for p in sorted(glob.glob(os.path.join(cfg['backup_dir'], 'signups-*.db')))[:-BACKUP_KEEP]:
        os.unlink(p)
    print(f'backup: {path}')
    return 0


def cmd_maintenance(db, args, cfg):
    rc = cmd_mail(db, args, cfg)
    today = datetime.now(timezone.utc).strftime('%Y%m%d')
    if not glob.glob(os.path.join(cfg['backup_dir'], f'signups-{today}-*.db')):
        rc |= cmd_backup(db, args, cfg)
    return rc


def main():
    if len(sys.argv) < 2 or sys.argv[1] in ('-h', '--help'):
        print(__doc__)
        return 0
    cfg = sc.load_config()
    db = open_db(cfg)
    cmd, args = sys.argv[1], sys.argv[2:]
    simple = {'list': cmd_list, 'show': cmd_show, 'csv': cmd_csv,
              'status': cmd_status, 'delete': cmd_delete, 'verify': cmd_verify}
    with_cfg = {'mail': cmd_mail, 'backup': cmd_backup, 'maintenance': cmd_maintenance}
    try:
        if cmd in simple:
            return simple[cmd](db, args) or 0
        if cmd in with_cfg:
            return with_cfg[cmd](db, args, cfg)
    except (IndexError, ValueError):
        print(__doc__)
        return 2
    sys.exit(f'unknown command {cmd}')


if __name__ == '__main__':
    sys.exit(main())
