#!/usr/bin/env python3
import os
import sqlite3
import sys
import time

import requests
from werkzeug.security import generate_password_hash

BASE = os.environ.get('V2_TEST_URL', 'http://127.0.0.1:5002')
DB = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', 'data', 'stats.db'))
UIDS = ('990001', '990002')
passed = failed = 0


def check(name, condition, detail=''):
    global passed, failed
    if condition:
        passed += 1
        print(f'  [PASS] {name}')
    else:
        failed += 1
        print(f'  [FAIL] {name} {detail}')


def cleanup():
    conn = sqlite3.connect(DB)
    conn.execute('DELETE FROM bindings WHERE trainer_id IN (SELECT id FROM trainers WHERE uid IN (?,?))', UIDS)
    conn.execute('DELETE FROM reward_grants WHERE trainer_id IN (SELECT id FROM trainers WHERE uid IN (?,?))', UIDS)
    conn.execute('DELETE FROM operation_log WHERE actor_uid IN (?,?) OR trainer_uid IN (?,?)', (*UIDS, *UIDS))
    conn.execute('DELETE FROM trainers WHERE uid IN (?,?)', UIDS)
    conn.commit()
    conn.close()


def create_users():
    conn = sqlite3.connect(DB)
    for uid in UIDS:
        conn.execute('''INSERT INTO trainers (uid,nickname,hall_name,role,base_slots,note,password_hash)
                        VALUES (?,?,'测试大厅','trainer',2,'2.0安全测试',?)''',
                     (uid, f'安全测试{uid}', generate_password_hash('test-v2')))
    conn.commit()
    conn.close()


def csrf(session):
    response = session.get(f'{BASE}/api/v2/csrf', timeout=10)
    return response.json()['token']


def post(session, path, token=None, **kwargs):
    headers = kwargs.pop('headers', {})
    if token:
        headers['X-CSRF-Token'] = token
    return session.post(f'{BASE}{path}', headers=headers, timeout=20, **kwargs)


print('== 2.0 静态与访问控制 ==')
cleanup()
create_users()
try:
    response = requests.get(f'{BASE}/api/v2/health', timeout=10)
    check('健康检查', response.ok and response.json()['version'] == '2.0-candidate', response.text)
    response = requests.get(f'{BASE}/portal-candidate', timeout=10)
    check('真实联调页面', response.ok and '真实 API 联调' in response.text, response.status_code)
    check('安全响应头', response.headers.get('X-Frame-Options') == 'DENY'
          and "frame-ancestors 'none'" in response.headers.get('Content-Security-Policy', ''), str(response.headers))
    response = requests.get(f'{BASE}/v2/live.js', timeout=10)
    check('真实 API 适配脚本可访问', response.ok and 'liveApi' in response.text, response.status_code)
    response = requests.get(f'{BASE}/api/v2/rewards', timeout=10)
    check('未登录业务接口 401', response.status_code == 401, response.status_code)

    print('== CSRF 与登录 ==')
    session = requests.Session()
    response = post(session, '/api/portal/login', json={'uid': '990001', 'password': 'test-v2'})
    check('无 CSRF 登录拒绝 403', response.status_code == 403, response.text)
    token = csrf(session)
    response = post(session, '/api/portal/login', token, json={'uid': '990001', 'password': 'bad'})
    check('错误密码 401', response.status_code == 401, response.text)
    response = post(session, '/api/portal/login', token, json={'uid': '990001', 'password': 'test-v2'})
    check('正确账号登录成功', response.ok, response.text)
    cookies = response.headers.get('Set-Cookie', '')
    check('独立安全 Cookie', 'trainer_v2_session=' in cookies and 'HttpOnly' in cookies and 'SameSite=Lax' in cookies, cookies)
    response = session.get(f'{BASE}/api/portal/me', timeout=10)
    check('登录态和真实名额数据', response.ok and response.json()['trainer']['uid'] == '990001'
          and response.json()['slots']['total_slots'] == 2, response.text)
    response = session.get(f'{BASE}/api/v2/rewards', timeout=10)
    check('真实奖励列表与历史结构', response.ok and isinstance(response.json()['items'], list)
          and isinstance(response.json()['history'], list), response.text)
    response = post(session, '/api/portal/bind', token, json={'trainee_uid': ''})
    check('绑定服务端 UID 校验', response.status_code == 400, response.text)
    response = post(session, '/api/portal/unbind', token, json={'binding_id': 999999999})
    check('解散不存在或他人绑定 403', response.status_code == 403, response.text)
    response = post(session, '/api/portal/refresh', 'invalid')
    check('错误 CSRF 写操作拒绝', response.status_code == 403, response.text)
    response = post(session, '/api/portal/change-password', token,
                    json={'old_password': 'test-v2', 'new_password': 'new-v2'})
    check('真实改密接口', response.ok, response.text)
    response = post(session, '/api/portal/logout', token, json={})
    check('退出登录', response.ok, response.text)

    print('== 登录限流 ==')
    rate_uid = str(int(time.time() * 1000))
    limited = requests.Session()
    limited_token = csrf(limited)
    for attempt in range(5):
        response = post(limited, '/api/portal/login', limited_token,
                        json={'uid': rate_uid, 'password': 'bad'})
    check('连续5次失败仍返回401', response.status_code == 401, response.status_code)
    response = post(limited, '/api/portal/login', limited_token,
                    json={'uid': rate_uid, 'password': 'bad'})
    check('第6次触发429和Retry-After', response.status_code == 429 and 'Retry-After' in response.headers, response.text)
    response = post(limited, '/api/portal/login', limited_token,
                    json={'uid': rate_uid, 'password': 'test-v2'})
    check('锁定期内正确密码也不放行', response.status_code == 429, response.status_code)

    print('== 限流单元边界 ==')
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from security import LoginRateLimiter
    clock = [0.0]
    limiter = LoginRateLimiter(max_attempts=2, window_seconds=10, lock_seconds=20, clock=lambda: clock[0])
    limiter.record_failure('u1', 'ip1')
    check('单次失败不锁定', limiter.retry_after('u1', 'ip1') == 0)
    limiter.record_failure('u1', 'ip1')
    check('达到阈值锁定', limiter.retry_after('u1', 'ip1') > 0)
    check('不同 UID 不互相影响', limiter.retry_after('u2', 'ip1') == 0)
    clock[0] += 21
    check('锁定期结束恢复', limiter.retry_after('u1', 'ip1') == 0)
    limiter.record_failure('u1', 'ip1')
    limiter.record_success('u1', 'ip1')
    check('成功后清除失败记录', limiter.retry_after('u1', 'ip1') == 0)
    bounded = LoginRateLimiter(max_records=2, clock=lambda: clock[0])
    for index in range(3):
        bounded.record_failure(f'user-{index}', 'ip')
    check('限流记录数量受控，防止内存无限增长', len(bounded._records) <= 2, str(len(bounded._records)))

    print('== 学员详情 UID 路径回归 ==')
    from flask import jsonify, session as flask_session
    import importlib.util
    spec = importlib.util.spec_from_file_location('trainer_v2_candidate_test',
            os.path.join(os.path.dirname(__file__), 'app.py'))
    v2_app = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(v2_app)
    captured = []
    def fake_detail(uid=None):
        captured.append(uid)
        return jsonify({'ok': True, 'result': {'compare': {}}, 'uid': uid})
    v2_app.base.portal_trainee_data = fake_detail
    v2_app._ecology_rows = lambda uid: ([], '')
    with v2_app.app.test_request_context('/api/v2/trainee/999001/detail'):
        flask_session['portal_trainer_id'] = 999001
        detail_response = v2_app.v2_trainee_detail('999001')
    check('路径 UID 原样传递给业务查询', captured == ['999001'], str(captured))
    check('学员详情返回成功而非 uid 为空', detail_response.status_code == 200
          and 'ecology' in detail_response.get_json(), detail_response.get_data(as_text=True))
    from flask import Response
    with v2_app.app.test_request_context('/portal-candidate', base_url='https://candidate.example'):
        secured = v2_app.security_headers(Response('ok'))
    check('HTTPS 请求自动加入 HSTS', secured.headers.get('Strict-Transport-Security') == 'max-age=86400', str(secured.headers))
    check('生产默认启用 Secure Cookie', v2_app.app.config['SESSION_COOKIE_SECURE'] is True)
finally:
    cleanup()
    print(f'\n结果: {passed} passed, {failed} failed')

sys.exit(1 if failed else 0)
