import hmac
import secrets
import threading
import time

from flask import jsonify, request, session


class LoginRateLimiter:
    def __init__(self, max_attempts=5, window_seconds=300, lock_seconds=600, clock=time.monotonic):
        self.max_attempts = max_attempts
        self.window_seconds = window_seconds
        self.lock_seconds = lock_seconds
        self.clock = clock
        self._records = {}
        self._lock = threading.Lock()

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

    def record_success(self, uid, remote_addr):
        with self._lock:
            self._records.pop((uid, remote_addr), None)

    def reset(self):
        with self._lock:
            self._records.clear()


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
    if not request.path.startswith(('/api/portal/', '/api/v2/')):
        return None
    expected = session.get('v2_csrf')
    supplied = request.headers.get('X-CSRF-Token', '')
    if not expected or not supplied or not hmac.compare_digest(expected, supplied):
        return csrf_error()
    return None


def security_headers(response):
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['X-Frame-Options'] = 'DENY'
    response.headers['Referrer-Policy'] = 'same-origin'
    response.headers['Permissions-Policy'] = 'camera=(), microphone=(), geolocation=()'
    if request.path in {'/portal-candidate', '/login-candidate'} or request.path.startswith('/v2/'):
        response.headers['Content-Security-Policy'] = (
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
            "font-src 'self' https://fonts.gstatic.com; img-src 'self' data:; connect-src 'self'; "
            "frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
        )
        response.headers['Cache-Control'] = 'no-store'
    return response
