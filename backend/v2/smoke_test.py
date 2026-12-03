#!/usr/bin/env python3
import os
import sqlite3
import sys
import time

import requests
from werkzeug.security import generate_password_hash

BASE = os.environ.get('V2_TEST_URL', 'http://127.0.0.1:5002')
DB = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', 'data', 'stats.db'))
UIDS = ('990001', '990002', '990003', '990005', '990006')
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
    marks = ','.join('?' * len(UIDS))
    conn.execute(f'DELETE FROM bindings WHERE trainer_id IN (SELECT id FROM trainers WHERE uid IN ({marks}))', UIDS)
    conn.execute(f'DELETE FROM reward_grants WHERE trainer_id IN (SELECT id FROM trainers WHERE uid IN ({marks}))', UIDS)
    conn.execute(f'DELETE FROM operation_log WHERE actor_uid IN ({marks}) OR trainer_uid IN ({marks})', (*UIDS, *UIDS))
    conn.execute(f'DELETE FROM v2_login_attempts WHERE uid IN ({marks})', UIDS)
    conn.execute(f'DELETE FROM trainers WHERE uid IN ({marks})', UIDS)
    conn.commit()
    conn.close()


def create_users():
    conn = sqlite3.connect(DB)
    for uid in UIDS[:2]:
        conn.execute('''INSERT INTO trainers (uid,nickname,hall_name,role,base_slots,note,password_hash)
                        VALUES (?,?,'测试大厅','trainer',2,'2.0安全测试',?)''',
                     (uid, f'安全测试{uid}', generate_password_hash('test-v2')))
    conn.execute('''INSERT INTO trainers (uid,nickname,hall_name,role,base_slots,note,password_hash)
                    VALUES ('990003','首次改密测试','测试大厅','trainer',2,'2.0安全测试',NULL)''')
    for uid, role, nickname in [('990005', 'new', '老板新人账号'), ('990006', 'sister', '姐妹团测试账号')]:
        conn.execute('''INSERT INTO trainers (uid,nickname,hall_name,role,base_slots,note,password_hash)
                        VALUES (?,?,'测试大厅',?,0,'2.0角色测试',?)''',
                     (uid, nickname, role, generate_password_hash('test-v2')))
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
    check('2.0 正式页面', response.ok and '培训师工作台 2.0' in response.text, response.status_code)
    check('安全响应头', response.headers.get('X-Frame-Options') == 'DENY'
          and "frame-ancestors 'none'" in response.headers.get('Content-Security-Policy', ''), str(response.headers))
    check('登录与绑定浮动表单', response.text.count('data-float-field') == 3
          and 'for="login-uid"' in response.text and 'for="login-password"' in response.text
          and 'for="bind-uid"' in response.text and 'id="login-password-toggle"' in response.text, response.status_code)
    response = requests.get(f'{BASE}/v2/live.js', timeout=10)
    check('真实 API 适配脚本可访问', response.ok and 'liveApi' in response.text, response.status_code)
    response = requests.get(f'{BASE}/v2/app.js', timeout=10)
    check('解散按钮不固化演示处理函数', "addEventListener('click', () => confirmUnbind())" in response.text
          and "addEventListener('click', confirmUnbind)" not in response.text, response.status_code)
    response = requests.get(f'{BASE}/api/v2/rewards', timeout=10)
    check('未登录业务接口 401', response.status_code == 401, response.status_code)

    print('== CSRF 与登录 ==')
    session = requests.Session()
    response = post(session, '/api/v2/login', json={'uid': '990001', 'password': 'test-v2'})
    check('无 CSRF 登录拒绝 403', response.status_code == 403, response.text)
    token = csrf(session)
    response = post(session, '/api/v2/login', token, json={'uid': '990001', 'password': 'bad'})
    check('错误密码 401', response.status_code == 401, response.text)
    response = post(session, '/api/v2/login', token, json={'uid': '990001', 'password': 'test-v2'})
    check('正确账号登录成功', response.ok, response.text)
    cookies = response.headers.get('Set-Cookie', '')
    check('管理员预览共享签名 Cookie', 'session=' in cookies and 'HttpOnly' in cookies and 'SameSite=Lax' in cookies, cookies)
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

    print('== 取消首次强制改密 ==')
    initial = requests.Session()
    initial_token = csrf(initial)
    response = post(initial, '/api/v2/login', initial_token,
                    json={'uid': '990003', 'password': '90003'})
    check('初始账号可登录且不强制改密', response.ok
          and not response.json().get('needs_password_change'), response.text)
    response = post(initial, '/api/portal/bind', initial_token, json={'trainee_uid': ''})
    check('初始账号不修改密码也可使用业务接口', response.status_code == 400, response.text)
    response = post(initial, '/api/portal/change-password', initial_token,
                    json={'old_password': 'bad', 'new_password': 'secure-v2'})
    check('错误原密码仍不能修改', response.status_code == 401, response.text)
    response = post(initial, '/api/portal/change-password', initial_token,
                    json={'old_password': '90003', 'new_password': 'secure-v2'})
    check('用户可自愿修改密码', response.ok, response.text)
    response = initial.get(f'{BASE}/api/portal/me', timeout=10)
    check('改密不依赖强制标记', response.ok
          and not response.json().get('needs_password_change'), response.text)

    print('== 新人和姐妹团禁止进入绑定系统 ==')
    for uid, role in [('990005', 'new'), ('990006', 'sister')]:
        role_session = requests.Session()
        role_token = csrf(role_session)
        response = post(role_session, '/api/v2/login', role_token,
                        json={'uid': uid, 'password': 'test-v2'})
        check(f'{role} 无培训师权限不能登录', response.status_code == 403
              and response.json().get('msg') == '账号无培训师权限', response.text)
        response = role_session.get(f'{BASE}/api/portal/me', timeout=10)
        check(f'{role} 登录失败后没有会话', response.status_code == 401, response.status_code)

    print('== 登录限流 ==')
    rate_uid = '990001'
    limited = requests.Session()
    limited_token = csrf(limited)
    for attempt in range(5):
        response = post(limited, '/api/v2/login', limited_token,
                        json={'uid': rate_uid, 'password': 'bad'})
    check('连续5次失败仍返回401', response.status_code == 401, response.status_code)
    response = post(limited, '/api/v2/login', limited_token,
                    json={'uid': rate_uid, 'password': 'bad'})
    check('第6次触发429和Retry-After', response.status_code == 429 and 'Retry-After' in response.headers, response.text)
    response = post(limited, '/api/v2/login', limited_token,
                    json={'uid': rate_uid, 'password': 'test-v2'})
    check('锁定期内正确密码也不放行', response.status_code == 429, response.status_code)

    print('== 限流单元边界 ==')
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from security import LoginRateLimiter, SQLiteLoginRateLimiter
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
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        shared_db = os.path.join(tmp, 'limiter.db')
        def provider():
            shared = sqlite3.connect(shared_db)
            shared.row_factory = sqlite3.Row
            return shared
        first = SQLiteLoginRateLimiter(provider, max_attempts=2)
        second = SQLiteLoginRateLimiter(provider, max_attempts=2)
        first.record_failure('shared-user', 'ip')
        check('SQLite 首次失败不锁定', second.retry_after('shared-user', 'ip') == 0)
        first.record_failure('shared-user', 'ip')
        check('另一个实例可共享锁定状态', second.retry_after('shared-user', 'ip') > 0)
        second.record_success('shared-user', 'ip')
        check('共享成功后清除状态', first.retry_after('shared-user', 'ip') == 0)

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
    preview_client = v2_app.app.test_client()
    with preview_client.session_transaction() as preview_session:
        preview_session['admin'] = True
    conn = v2_app.base.get_db()
    trainer_id = conn.execute("SELECT id FROM trainers WHERE uid='990001'").fetchone()[0]
    conn.close()
    response = preview_client.post('/api/admin/preview-portal', json={'trainer_id': trainer_id})
    check('管理员预览接口设置培训师身份', response.status_code == 200, response.get_data(as_text=True))
    response = preview_client.get('/api/portal/me')
    check('同一签名 Cookie 在新版保留预览身份', response.status_code == 200
          and response.get_json()['trainer']['uid'] == '990001', response.get_data(as_text=True))
    unknown_client = v2_app.app.test_client()
    unknown_token = unknown_client.get('/api/v2/csrf').get_json()['token']
    response = unknown_client.post('/api/v2/login', json={'uid': '990007', 'password': '990007'},
                                   headers={'X-CSRF-Token': unknown_token})
    check('未知账号也不能进入绑定系统', response.status_code == 403
          and response.get_json().get('msg') == '账号无培训师权限', response.get_data(as_text=True))
    from backup import create_backup
    with tempfile.TemporaryDirectory() as tmp:
        first_backup = create_backup(directory=tmp, keep=1)
        second_backup = create_backup(directory=tmp, keep=1)
        backup_conn = sqlite3.connect(second_backup)
        try:
            integrity = backup_conn.execute('PRAGMA integrity_check').fetchone()[0]
        finally:
            backup_conn.close()
        check('备份通过 SQLite 完整性检查', os.path.exists(second_backup) and integrity == 'ok')
        check('备份保留策略自动淘汰旧文件', not os.path.exists(first_backup)
              and len(os.listdir(tmp)) == 1)

    from unittest.mock import patch
    import db as db_module
    class FakeConnection:
        row_factory = None
        def execute(self, sql):
            return self
        def close(self):
            pass
    with patch.object(db_module.sqlite3, 'connect',
                      side_effect=[sqlite3.OperationalError('database is locked'), FakeConnection()]) as connect_mock:
        with patch('time.sleep'):
            recovered = db_module.get_db()
    check('数据库短暂锁定后自动重试成功', isinstance(recovered, FakeConnection)
          and connect_mock.call_count == 2, str(connect_mock.call_count))

    with v2_app.app.test_request_context('/api/test-json-error'):
        try:
            raise RuntimeError('测试异常')
        except RuntimeError as exc:
            error_response = v2_app.app.make_response(v2_app.base.unhandled_api_error(exc))
    check('未处理异常统一返回 JSON 而非 HTML', error_response.status_code == 500
          and error_response.is_json and error_response.get_json()['msg'] == '服务暂时不可用，请稍后重试',
          error_response.get_data(as_text=True))
finally:
    cleanup()
    print(f'\n结果: {passed} passed, {failed} failed')

sys.exit(1 if failed else 0)
