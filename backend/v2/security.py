import hmac
import os
import secrets
import threading
import time

from flask import jsonify, request, session


class LoginRateLimiter:
    def __init__(self, max_attempts=5, window_seconds=300, lock_seconds=600, clock=time.monotonic, max_records=10000):
        self.max_attempts = max_attempts
        self.window_seconds = window_seconds
        self.lock_seconds = lock_seconds
        self.clock = clock
        self.max_records = max_records
        self._records = {}
        self._lock = threading.Lock()

    def _prune(self, now):
        expired = [key for key, record in self._records.items()
                   if record['locked_until'] <= now and now - record['first_failed_at'] >= self.window_seconds]
        for key in expired:
            self._records.pop(key, None)
        excess = len(self._records) - self.max_records
        if excess > 0:
            oldest = sorted(self._records, key=lambda key: self._records[key]['first_failed_at'])
            for key in oldest[:excess]:
                self._records.pop(key, None)

    def _retry_after(self, key):
        now = self.clock()
        with self._lock:
            record = self._records.get(key)
            if not record:
                return 0
            if record['locked_until'] > now:
                return max(1, int(record['locked_until'] - now + 0.999))
            if now - record['first_failed_at'] >= self.window_seconds:
                self._records.pop(key, None)
            return 0

    def retry_after(self, uid, remote_addr):
        return self._retry_after((uid, remote_addr))

    def record_failure(self, uid, remote_addr):
        key = (uid, remote_addr)
        now = self.clock()
        with self._lock:
            record = self._records.get(key)
            if not record or now - record['first_failed_at'] >= self.window_seconds:
                record = {'first_failed_at': now, 'count': 0, 'locked_until': 0}
            record['count'] += 1
            if record['count'] >= self.max_attempts:
                record['locked_until'] = now + self.lock_seconds
            self._records[key] = record
            self._prune(now)
            return record['count'] == self.max_attempts

    def record_success(self, uid, remote_addr):
        with self._lock:
            self._records.pop((uid, remote_addr), None)

    def reset(self):
        with self._lock:
            self._records.clear()


class SQLiteLoginRateLimiter:
    """基于现有 SQLite WAL 数据库共享限流状态，支持多进程和多实例。"""
    def __init__(self, db_provider, max_attempts=5, window_seconds=300,
                 lock_seconds=600, clock=time.time, max_records=10000):
        self.db_provider = db_provider
        self.max_attempts = max_attempts
        self.window_seconds = window_seconds
        self.lock_seconds = lock_seconds
        self.clock = clock
        self.max_records = max_records
        conn = self.db_provider()
        conn.execute('''CREATE TABLE IF NOT EXISTS v2_login_attempts (
            uid TEXT NOT NULL, remote_addr TEXT NOT NULL, first_failed_at REAL NOT NULL,
            count INTEGER NOT NULL, locked_until REAL NOT NULL, updated_at REAL NOT NULL,
            PRIMARY KEY (uid, remote_addr))''')
        conn.commit()
        conn.close()

    def retry_after(self, uid, remote_addr):
        now = self.clock()
        conn = self.db_provider()
        row = conn.execute(
            'SELECT * FROM v2_login_attempts WHERE uid=? AND remote_addr=?', (uid, remote_addr)).fetchone()
        if not row:
            conn.close()
            return 0
        if row['locked_until'] > now:
            conn.close()
            return max(1, int(row['locked_until'] - now + 0.999))
        if now - row['first_failed_at'] >= self.window_seconds:
            conn.execute('DELETE FROM v2_login_attempts WHERE uid=? AND remote_addr=?', (uid, remote_addr))
            conn.commit()
        conn.close()
        return 0

    def _prune(self, conn, now):
        conn.execute('''DELETE FROM v2_login_attempts WHERE locked_until<=?
                        AND ?-first_failed_at>=?''', (now, now, self.window_seconds))
        excess = conn.execute('SELECT COUNT(*) FROM v2_login_attempts').fetchone()[0] - self.max_records
        if excess > 0:
            old = conn.execute('''SELECT uid, remote_addr FROM v2_login_attempts
                                  ORDER BY first_failed_at LIMIT ?''', (excess,)).fetchall()
            conn.executemany('DELETE FROM v2_login_attempts WHERE uid=? AND remote_addr=?',
                             [(row['uid'], row['remote_addr']) for row in old])

    def record_failure(self, uid, remote_addr):
        now = self.clock()
        conn = self.db_provider()
        try:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT * FROM v2_login_attempts WHERE uid=? AND remote_addr=?',
                               (uid, remote_addr)).fetchone()
            if not row or now - row['first_failed_at'] >= self.window_seconds:
                first_failed_at, count = now, 0
            else:
                first_failed_at, count = row['first_failed_at'], row['count']
            count += 1
            locked_until = now + self.lock_seconds if count >= self.max_attempts else 0
            conn.execute('''INSERT INTO v2_login_attempts
                (uid,remote_addr,first_failed_at,count,locked_until,updated_at)
                VALUES (?,?,?,?,?,?)
                ON CONFLICT(uid,remote_addr) DO UPDATE SET first_failed_at=excluded.first_failed_at,
                    count=excluded.count,locked_until=excluded.locked_until,updated_at=excluded.updated_at''',
                (uid, remote_addr, first_failed_at, count, locked_until, now))
            self._prune(conn, now)
            conn.commit()
            return count == self.max_attempts
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def record_success(self, uid, remote_addr):
        conn = self.db_provider()
        conn.execute('DELETE FROM v2_login_attempts WHERE uid=? AND remote_addr=?', (uid, remote_addr))
        conn.commit()
        conn.close()

    def reset(self):
        conn = self.db_provider()
        conn.execute('DELETE FROM v2_login_attempts')
        conn.commit()
        conn.close()


def csrf_token():
    token = session.get('v2_csrf')
    if not token:
        token = secrets.token_urlsafe(32)
        session['v2_csrf'] = token
    return token


def csrf_error():
    return jsonify({'ok': False, 'msg': '安全令牌已失效，请刷新页面后重试'}), 403


def validate_csrf():
    if request.method not in {'POST', 'PUT', 'PATCH', 'DELETE'}:
        return None
    is_v2_api = request.path.startswith('/api/v2/')
    is_v2_portal_write = (
        request.path.startswith('/api/portal/')
        and session.get('v2_portal')
        and request.path not in {'/api/portal/login', '/api/portal/captcha'}
    )
    if not (is_v2_api or is_v2_portal_write):
        return None
    expected = session.get('v2_csrf')
    supplied = request.headers.get('X-CSRF-Token', '')
    if not expected or not supplied or not hmac.compare_digest(expected, supplied):
        return csrf_error()
    return None


def security_headers(response):
    embedded = request.path == '/portal' and request.args.get('embedded') == '1'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['X-Frame-Options'] = 'DENY'
    response.headers['Referrer-Policy'] = 'same-origin'
    response.headers['Permissions-Policy'] = 'camera=(), microphone=(), geolocation=()'
    if request.is_secure:
        response.headers['Strict-Transport-Security'] = 'max-age=86400'
    if (request.path in {'/portal-candidate', '/login-candidate'}
            or (request.path == '/portal' and session.get('v2_portal'))
            or request.path.startswith('/v2/')):
        frame_ancestors = "'none'"
        if embedded:
            frame_ancestors = os.environ.get(
                'V2_EMBED_ORIGINS',
                'http://192.168.100.117:5001 http://127.0.0.1:5001 http://localhost:5001'
            )
            response.headers.pop('X-Frame-Options', None)
        response.headers['Content-Security-Policy'] = (
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
            "font-src 'self' https://fonts.gstatic.com; img-src 'self' data:; connect-src 'self'; "
            f"frame-ancestors {frame_ancestors}; base-uri 'self'; form-action 'self'"
        )
        response.headers['Cache-Control'] = 'no-store'
    return response
