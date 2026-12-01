#!/usr/bin/env python3
import json
import os
import sys

V2_DIR = os.path.dirname(os.path.abspath(__file__))
BACKEND_DIR = os.path.dirname(V2_DIR)
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

os.environ['TRAINER_DISABLE_BACKGROUND'] = '1'

import app as base
from flask import jsonify, request, send_from_directory, session
from werkzeug.middleware.proxy_fix import ProxyFix

from security import SQLiteLoginRateLimiter, csrf_token, security_headers, validate_csrf

STATIC_DIR = os.path.join(V2_DIR, 'static')
limiter = SQLiteLoginRateLimiter(base.get_db,
    max_attempts=int(os.environ.get('V2_LOGIN_MAX_ATTEMPTS', '5')),
    window_seconds=int(os.environ.get('V2_LOGIN_WINDOW_SECONDS', '300')),
    lock_seconds=int(os.environ.get('V2_LOGIN_LOCK_SECONDS', '600')),
)

base.app.config.update(
    SESSION_COOKIE_NAME='trainer_v2_session',
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE='Lax',
    SESSION_COOKIE_SECURE=os.environ.get('V2_SECURE_COOKIE', '1') == '1',
    MAX_CONTENT_LENGTH=1024 * 1024,
)
base.app.wsgi_app = ProxyFix(base.app.wsgi_app, x_proto=1, x_host=1)
base.PUBLIC_PATHS.update({
    '/portal-candidate', '/login-candidate', '/api/v2/csrf', '/api/v2/health',
    '/v2/style.css', '/v2/app.js', '/v2/live.js', '/v2/assets/logo.jpg',
    '/v2/assets/wutong.png', '/v2/assets/ludeng.png',
})


def _json_error(message, code=400):
    return jsonify({'ok': False, 'msg': message}), code


def _login_key():
    data = request.get_json(force=True, silent=True) or {}
    uid = ''.join(ch for ch in str(data.get('uid', '')) if ch.isdigit())[:20]
    return uid, request.remote_addr or 'unknown'


@base.app.before_request
def v2_security_guard():
    if request.path.startswith('/api/v2/') and request.path not in {'/api/v2/csrf', '/api/v2/health'}:
        if not session.get('portal_trainer_id'):
            return _json_error('未登录或登录已过期', 401)
    csrf_failure = validate_csrf()
    if csrf_failure:
        return csrf_failure
    if session.get('v2_force_password_change') and request.path.startswith(('/api/portal/', '/api/v2/')):
        allowed = {'/api/portal/me', '/api/portal/change-password', '/api/portal/logout',
                   '/api/v2/csrf', '/api/v2/health'}
        if request.path not in allowed:
            return _json_error('首次登录需先修改初始密码', 403)
    if request.path == '/api/portal/login' and request.method == 'POST':
        uid, remote_addr = _login_key()
        retry_after = limiter.retry_after(uid, remote_addr)
        if retry_after:
            response = base.app.make_response(_json_error(f'登录尝试过多，请在 {retry_after} 秒后重试', 429))
            response.headers['Retry-After'] = str(retry_after)
            return response
    return None


def _password_policy(response):
    if request.path == '/api/portal/login' and response.status_code == 200:
        uid, _ = _login_key()
        conn = base.get_db()
        trainer = conn.execute('SELECT password_hash FROM trainers WHERE uid=?', (uid,)).fetchone()
        conn.close()
        needs_change = bool(trainer and not trainer['password_hash'])
        session['v2_force_password_change'] = needs_change
        payload = response.get_json() or {}
        payload['needs_password_change'] = needs_change
        response.set_data(json.dumps(payload, ensure_ascii=False))
        response.content_length = len(response.get_data())
    if request.path == '/api/portal/change-password' and response.status_code == 200:
        session.pop('v2_force_password_change', None)
    if request.path == '/api/portal/me' and response.status_code == 200:
        payload = response.get_json() or {}
        payload['needs_password_change'] = bool(session.get('v2_force_password_change'))
        response.set_data(json.dumps(payload, ensure_ascii=False))
        response.content_length = len(response.get_data())
    return response


@base.app.after_request
def v2_response_security(response):
    if request.path == '/api/portal/login' and request.method == 'POST':
        uid, remote_addr = _login_key()
        if response.status_code == 200:
            limiter.record_success(uid, remote_addr)
        elif response.status_code == 401:
            locked = limiter.record_failure(uid, remote_addr)
            if locked:
                base.log_operation('system', uid, 'login_rate_limited', None, uid, None,
                                   f'连续登录失败触发临时锁定（{limiter.lock_seconds}秒）')
    return security_headers(_password_policy(response))


@base.app.get('/portal-candidate')
@base.app.get('/login-candidate')
def v2_index():
    return send_from_directory(STATIC_DIR, 'index.html')


@base.app.get('/v2/<path:filename>')
def v2_static(filename):
    return send_from_directory(STATIC_DIR, filename)


@base.app.get('/api/v2/health')
def v2_health():
    return jsonify({'ok': True, 'version': '2.0-candidate'})


@base.app.get('/api/v2/csrf')
def v2_csrf():
    return jsonify({'ok': True, 'token': csrf_token()})


def _ecology_rows(uid):
    error = ''
    try:
        base.sync_uid(uid, weeks=4)
    except Exception as exc:
        print(f'[V2-Ecology] 同步失败: {type(exc).__name__}', flush=True)
        error = '生态分同步失败，当前展示最近归档数据'
    conn = base.get_db()
    rows = conn.execute(
        'SELECT * FROM ecology_weekly WHERE uid=? ORDER BY week_start DESC LIMIT 4', (uid,)).fetchall()
    conn.close()
    return [base._ecology_public_row(row, detail=True) for row in rows], error


@base.app.get('/api/v2/ecology/<uid>')
def v2_ecology(uid):
    if not uid.isdigit():
        return _json_error('UID 格式不正确')
    history, error = _ecology_rows(uid)
    return jsonify({'ok': True, 'history': history, 'error': error})


@base.app.get('/api/v2/trainee/<uid>/detail')
def v2_trainee_detail(uid):
    response = base.app.make_response(base.portal_trainee_data(uid=uid))
    if response.status_code != 200:
        return response
    history, ecology_error = _ecology_rows(uid)
    return jsonify({
        'ok': True,
        'result': response.get_json().get('result'),
        'ecology': {'history': history, 'error': ecology_error},
    })


@base.app.get('/api/v2/reward-cycle/<uid>')
def v2_reward_cycle(uid):
    conn = base.get_db()
    rows = conn.execute(
        '''SELECT b.*, tr.uid AS side_uid, tr.nickname AS side_nickname FROM bindings b
           JOIN trainees t ON t.id=b.trainee_id JOIN trainers tr ON tr.id=b.trainer_id
           WHERE t.uid=? AND b.bind_type='trainer' ORDER BY b.bound_at''', (uid,)).fetchall()
    if not rows:
        conn.close()
        return jsonify({'ok': True, 'has_history': False})
    start, end, status, consumed = base.binding_reward_context(conn, rows[0])
    conn.close()
    return jsonify({
        'ok': True, 'has_history': True,
        'window_start': start.strftime('%Y-%m-%d'), 'window_end': end.strftime('%Y-%m-%d'),
        'window_status': status, 'weeks_left': base.reward_weeks_left(status, consumed),
        'total_weeks_consumed': consumed,
        'history': [{'side_uid': row['side_uid'], 'side_nickname': row['side_nickname'],
                     'bound_at': row['bound_at'], 'unbound_at': row['unbound_at']}
                    for row in rows],
    })


@base.app.get('/api/v2/rewards')
def v2_rewards():
    trainer, message = base._portal_trainer()
    if not trainer:
        return _json_error(message, 401)
    conn = base.get_db()
    rows = conn.execute(
        '''SELECT b.trainee_id, t.uid, t.nickname, t.hall_name FROM bindings b
           JOIN trainees t ON t.id=b.trainee_id
           WHERE b.trainer_id=? AND b.bind_type='trainer' AND b.unbound_at IS NULL
           ORDER BY b.bound_at''', (trainer['id'],)).fetchall()
    items, history = [], []
    for row in rows:
        panel = base.build_rewards_panel(conn, row['trainee_id'])
        if not panel:
            continue
        history.extend({**item, 'uid': row['uid'], 'trainee_nickname': row['nickname']}
                       for item in panel['trainer_history'])
        for current in panel['panels']:
            for reward in current['rewards']:
                items.append({
                    'id': reward['grant_id'], 'uid': row['uid'], 'nickname': row['nickname'],
                    'hall_name': row['hall_name'], 'binding_id': current['binding']['id'],
                    'label': reward['label'], 'amount': reward['amount'], 'status': reward['status'],
                    'date': reward['granted_at'] or '',
                })
    conn.close()
    items.sort(key=lambda item: (item['status'] != 'pending', item['date'] or ''), reverse=True)
    return jsonify({'ok': True, 'items': items, 'history': history, 'window_weeks': base.REWARD_WINDOW_WEEKS})


app = base.app

if os.environ.get('V2_BACKUP_ENABLED') == '1':
    from backup import start_backup_thread
    start_backup_thread()

if __name__ == '__main__':
    host = os.environ.get('V2_HOST', '127.0.0.1')
    port = int(os.environ.get('V2_PORT', '5002'))
    if os.environ.get('V2_USE_WAITRESS') == '1':
        from waitress import serve
        serve(app, host=host, port=port, threads=int(os.environ.get('V2_THREADS', '8')))
    else:
        app.run(host=host, port=port, debug=False)
