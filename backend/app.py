#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
培训师系统后端（Flask）
功能：培训师/妹妹档案管理、绑定关系管理、UID 数据速查
运行: python -X utf8 backend/app.py
"""
import os
import sys
import json
import re
import threading
import time
import uuid
from datetime import datetime, timedelta

from flask import redirect, Flask, jsonify, request, send_file, session, send_from_directory
from werkzeug.security import generate_password_hash, check_password_hash

BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(BACKEND_DIR)
sys.path.insert(0, os.path.join(PROJECT_ROOT, 'crawler'))

from db import get_db  # noqa: E402
from uid_crawler import UIDCrawler, CookieExpiredError, CAPTAIN_TYPE_LABELS  # noqa: E402
from trainer_db import init_trainer_db  # noqa: E402
from member_weekly_sync import get_trainer_graduates  # noqa: E402
from ecology_crawler import config_status as ecology_config_status, save_admin_token, sync_many, sync_uid  # noqa: E402

app = Flask(__name__, static_folder='static', static_url_path='')

# 登录态：Flask session（密钥持久化在 data/，重启不失效）
def _load_secret_key():
    path = os.path.join(PROJECT_ROOT, 'data', 'flask_secret.txt')
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return f.read().strip()
    except Exception:
        import secrets
        key = secrets.token_hex(32)
        with open(path, 'w', encoding='utf-8') as f:
            f.write(key)
        return key

app.secret_key = _load_secret_key()


@app.errorhandler(Exception)
def unhandled_api_error(error):
    from werkzeug.exceptions import HTTPException
    if isinstance(error, HTTPException):
        return error
    app.logger.exception('Unhandled application error')
    if request.path.startswith('/api/'):
        return jsonify({'ok': False, 'msg': '服务暂时不可用，请稍后重试'}), 500
    return '服务暂时不可用，请稍后重试', 500


def _load_admin_config():
    """管理员账号从 data/admin_config.json 读取（gitignore，不进入代码库）"""
    path = os.path.join(PROJECT_ROOT, 'data', 'admin_config.json')
    try:
        with open(path, 'r', encoding='utf-8') as f:
            cfg = json.load(f)
        return cfg.get('username', 'admin'), cfg.get('password', '112233')
    except Exception:
        return 'admin', '112233'


ADMIN_USER, ADMIN_PASSWORD = _load_admin_config()


def _load_luna_admin_key():
    """LUNA 考试系统管理端共享 key，从 data/admin_config.json 的 luna_admin_key 读取"""
    path = os.path.join(PROJECT_ROOT, 'data', 'admin_config.json')
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f).get('luna_admin_key', '')
    except Exception:
        return ''
PORTAL_CODE_TTL = 300  # 用户端验证码有效期（秒）

PUBLIC_PATHS = {'/login', '/portal', '/portal-v2', '/api/login', '/api/portal/login', '/api/binding/login', '/api/portal/captcha',
                '/app.js', '/style.css', '/brand.css', '/portal.js', '/portal_v2.js', '/shares.js', '/favicon.ico', '/logo.jpg',
                '/wutong.png', '/ludeng.png', '/api/client-config'}


# 用户端登录态也允许访问的只读接口（自助绑定需要查妹妹信息）
PORTAL_ALLOWED_APIS = {'/api/uid-lookup'}


@app.after_request
def _no_cache(resp):
    """静态页面/脚本不缓存，防止微信浏览器长期持有旧版页面"""
    p = request.path
    if p.endswith(('.html', '.js', '.css')) or p in ('/', '/login', '/portal', '/portal-v2'):
        resp.headers['Cache-Control'] = 'no-cache'
    return resp


def _client_config():
    """读取前端公共配置（data/client_config.json 可覆盖默认值）"""
    conf = {'exam_url': 'http://192.168.100.117:5001',
            'portal_preview_url': os.environ.get('PORTAL_PREVIEW_URL', '/portal')}
    try:
        with open('data/client_config.json', encoding='utf-8') as f:
            conf.update(json.load(f))
    except Exception:
        pass
    return conf


@app.get('/api/client-config')
def client_config():
    """前端公共配置：考试系统地址等（改 data/client_config.json 即可，无需改代码）"""
    return jsonify(_client_config())


@app.get('/api/portal/learn-overview')
def learn_overview():
    """服务端代理 LUNA 学习概览（避免浏览器跨域），供 v2 首页展示真实课程数据"""
    if not session.get('portal_trainer_id'):
        return err('未登录或登录已过期', 401)
    uid = request.args.get('uid', '').strip()
    import urllib.request as _urlreq
    url = f"{_client_config()['exam_url']}/api/learn/home?uid={uid}"
    try:
        with _urlreq.urlopen(url, timeout=10) as r:
            return jsonify(json.loads(r.read().decode()))
    except Exception as e:
        return err(f'考试系统连接失败: {e}', 502)


@app.get('/api/portal/apply-status')
def apply_status():
    """服务端代理 LUNA 资质申请状态（我的 tab 用）"""
    if not session.get('portal_trainer_id'):
        return err('未登录或登录已过期', 401)
    uid = request.args.get('uid', '').strip()
    try:
        data = _luna_api(f'/api/apply/status?uid={uid}')
        return jsonify(data)
    except Exception as e:
        return err(f'考试系统连接失败: {e}', 502)


@app.get('/api/portal/my-results')
def my_results():
    """服务端代理 LUNA 我的成绩记录"""
    if not session.get('portal_trainer_id'):
        return err('未登录或登录已过期', 401)
    uid = request.args.get('uid', '').strip()
    try:
        data = _luna_api(f'/api/results/by-uid?uid={uid}')
        return jsonify(data)
    except Exception as e:
        return err(f'考试系统连接失败: {e}', 502)


@app.get('/api/portal/result-detail')
def result_detail():
    """服务端代理 LUNA 单条成绩明细（我的页内直接查看，不再跳转）"""
    if not session.get('portal_trainer_id'):
        return err('未登录或登录已过期', 401)
    rid = request.args.get('id', '').strip()
    try:
        data = _luna_api(f'/api/results/{rid}')
        return jsonify(data)
    except Exception as e:
        return err(f'考试系统连接失败: {e}', 502)


@app.post('/api/portal/apply')
def portal_apply():
    """服务端代理 LUNA 提交资质申请"""
    if not session.get('portal_trainer_id'):
        return err('未登录或登录已过期', 401)
    data = request.get_json(force=True, silent=True) or {}
    try:
        resp = _luna_api('/api/apply', 'POST', {
            'uid': str(data.get('uid', '')).strip(),
            'nickname': str(data.get('nickname', '') or '').strip(),
            'package_key': str(data.get('package_key', '')).strip(),
        })
        return jsonify(resp) if resp.get('success') else err(resp.get('error') or '申请失败', 400)
    except Exception as e:
        return err(f'考试系统连接失败: {e}', 502)


# ────────────────────────────────────────────── 资质审核（LUNA 考试系统联动）

def _luna_api(path, method='GET', body=None):
    """服务端调用 LUNA 考试系统 API（非 200 也会解析错误体返回）"""
    import urllib.request as _urlreq
    url = _client_config()['exam_url'] + path
    data = json.dumps(body, ensure_ascii=False).encode('utf-8') if body is not None else None
    headers = {'Content-Type': 'application/json'}
    admin_key = _load_luna_admin_key()
    if admin_key and path.startswith('/api/admin/'):
        headers['Cookie'] = f'luna_admin={admin_key}'
    req = _urlreq.Request(url, data=data, method=method, headers=headers)
    try:
        with _urlreq.urlopen(req, timeout=15) as r:
            return json.loads(r.read().decode('utf-8'))
    except _urlreq.HTTPError as e:
        try:
            return json.loads(e.read().decode('utf-8'))
        except Exception:
            return {'success': False, 'error': f'HTTP {e.code}'}


@app.get('/api/admin/qualifications')
def qual_list():
    """资质审核列表：LUNA 申请 + 本系统激活状态"""
    try:
        apps = _luna_api('/api/admin/applications').get('data') or []
    except Exception as e:
        return err(f'考试系统连接失败: {e}', 502)
    conn = get_db()
    uids = [a['uid'] for a in apps]
    roles = {}
    if uids:
        marks = ','.join('?' * len(uids))
        for r in conn.execute(f"SELECT uid, role, status FROM trainers WHERE uid IN ({marks})", uids):
            roles[r['uid']] = {'role': r['role'], 'status': r['status']}
    conn.close()
    for a in apps:
        a['local'] = roles.get(a['uid'])
    return ok({'items': apps})


@app.post('/api/admin/qualifications/<int:qid>/approve')
def qual_approve(qid):
    """通过：建档/激活为姐姐或培训师 + 回写 LUNA"""
    try:
        apps = _luna_api('/api/admin/applications').get('data') or []
    except Exception as e:
        return err(f'考试系统连接失败: {e}', 502)
    app_item = next((a for a in apps if a['id'] == qid), None)
    if not app_item:
        return err('申请不存在', 404)
    if app_item['status'] != 'pending':
        return err('该申请已处理', 409)
    requested_role = 'sister' if app_item['package_key'] == 'sister' else 'trainer'
    uid = str(app_item['uid'])
    conn = get_db()
    tr = conn.execute('SELECT * FROM trainers WHERE uid=?', (uid,)).fetchone()
    sister = requested_role == 'sister' or bool(tr and (tr['sister_qualified'] or tr['role'] == 'sister'))
    trainer = requested_role == 'trainer' or bool(tr and (tr['trainer_qualified'] or tr['role'] == 'trainer'))
    role = 'trainer' if trainer else 'sister'
    if tr:
        conn.execute('''UPDATE trainers SET role=?, status='active', sister_qualified=?, trainer_qualified=?,
                       updated_at=CURRENT_TIMESTAMP WHERE id=?''',
                     (role, int(sister), int(trainer), tr['id']))
    else:
        nick, hall = _fetch_nickname_by_uid(uid)
        if not nick or nick in ('-', uid):
            nick = app_item.get('nickname') or uid
        conn.execute(
            '''INSERT INTO trainers (uid, nickname, hall_name, role, base_slots, note, sister_qualified, trainer_qualified)
               VALUES (?,?,?,?,2,'资质审核建档',?,?)''',
            (uid, nick or app_item.get('nickname') or uid, hall or '', role, int(sister), int(trainer)))
    conn.commit()
    conn.close()
    try:
        _luna_api(f'/api/admin/applications/{qid}/review', 'POST', {'action': 'approve'})
    except Exception as e:
        return err(f'本地已激活，但回写考试系统失败: {e}', 502)
    log_operation('admin', None, 'qual_approve', role, uid, None,
                  f"资质审核通过（{app_item.get('nickname') or ''} {app_item.get('percentage')}分）")
    return ok()


@app.post('/api/admin/qualifications/<int:qid>/reject')
def qual_reject(qid):
    """驳回：填写原因回写 LUNA，用户可重新申请"""
    data = request.get_json(force=True, silent=True) or {}
    reason = str(data.get('reason', '') or '').strip()
    if not reason:
        return err('驳回需填写原因')
    try:
        _luna_api(f'/api/admin/applications/{qid}/review', 'POST', {'action': 'reject', 'reason': reason})
    except Exception as e:
        return err(f'考试系统连接失败: {e}', 502)
    log_operation('admin', None, 'qual_reject', None, str(qid), None, f'驳回资质申请：{reason}')
    return ok()


@app.get('/api/admin/qualifications/lookup')
def qual_lookup():
    """UID 回填：本地身份 + UID 基本信息 + 点点开黑平台资质（平台异常不阻断手动兜底）。"""
    uid = str(request.args.get('uid', '') or '').strip()
    if not uid:
        return err('UID 不能为空')
    info = {'found': False}
    uid_error = None
    try:
        result = UIDCrawler().query(uid, 'game')
        if result.get('found'):
            info = {'found': True, 'nickname': result.get('nickname', ''),
                    'hall_name': result.get('schedule_hall', '') or result.get('auth_hall', '')}
        else:
            uid_error = result.get('msg', 'UID 查询系统未找到该用户')
    except Exception as e:
        uid_error = str(e)
    platform = None
    platform_error = None
    try:
        from qualification_crawler import query_qualifications
        platform = query_qualifications(uid)
    except Exception as e:
        platform_error = str(e)
    conn = get_db()
    local = conn.execute('SELECT * FROM trainers WHERE uid=?', (uid,)).fetchone()
    conn.close()
    if local:
        info['found'] = True
        info['nickname'] = info.get('nickname') or local['nickname']
        info['hall_name'] = info.get('hall_name') or local['hall_name']
    if platform and not info.get('nickname') and platform.get('nickname'):
        info['found'] = True
        info['nickname'] = platform['nickname']
    return ok({'uid': uid, 'info': info, 'uid_error': uid_error,
               'local': rows_to_dicts([local])[0] if local else None,
               'platform': platform, 'platform_error': platform_error})


@app.post('/api/admin/qualifications/manual')
def qual_manual_grant():
    """兜底开通：管理员核对后，为 UID 累加姐妹团/培训师资质，不依赖考试申请记录。"""
    data = request.get_json(force=True, silent=True) or {}
    uid = str(data.get('uid', '') or '').strip()
    nickname = str(data.get('nickname', '') or '').strip()
    hall_name = str(data.get('hall_name', '') or '').strip()
    if not uid:
        return err('UID 不能为空')
    if not data.get('sister') and not data.get('trainer'):
        return err('请至少选择一项要开通的资质')
    conn = get_db()
    tr = conn.execute('SELECT * FROM trainers WHERE uid=?', (uid,)).fetchone()
    sister = bool(data.get('sister')) or bool(tr and (tr['sister_qualified'] or tr['role'] == 'sister'))
    trainer = bool(data.get('trainer')) or bool(tr and (tr['trainer_qualified'] or tr['role'] == 'trainer'))
    role = 'trainer' if trainer else 'sister'
    if tr:
        conn.execute('''UPDATE trainers SET nickname=?, hall_name=?, role=?, status='active',
                       sister_qualified=?, trainer_qualified=?, updated_at=CURRENT_TIMESTAMP WHERE id=?''',
                     (nickname or tr['nickname'], hall_name or tr['hall_name'], role,
                      int(sister), int(trainer), tr['id']))
        tid = tr['id']
    else:
        cur = conn.execute('''INSERT INTO trainers
                           (uid, nickname, hall_name, role, base_slots, note, sister_qualified, trainer_qualified)
                           VALUES (?,?,?,?,2,'管理员手动开通资质',?,?)''',
                         (uid, nickname or uid, hall_name, role, int(sister), int(trainer)))
        tid = cur.lastrowid
    conn.commit()
    conn.close()
    sync = _luna_api('/api/admin/qualification-grants', 'POST', {
        'uid': uid, 'sister': sister, 'trainer': trainer,
    })
    if not sync.get('success'):
        return err(f"本地资质已开通，但同步学习考试系统失败：{sync.get('error') or '请重试'}", 502)
    labels = ('姐妹团' if sister else '') + ('、培训师' if trainer else '')
    log_operation('admin', None, 'qual_manual_grant', role, uid, None, f'手动开通资质：{labels}')
    return ok({'id': tid, 'uid': uid, 'role': role, 'sister_qualified': int(sister),
               'trainer_qualified': int(trainer)})


@app.before_request
def _auth_guard():
    path = request.path
    if path in PUBLIC_PATHS or path.startswith(('/portal/', '/api/portal/', '/img/', '/media/')):
        return None
    if session.get('admin'):
        return None
    if session.get('portal_trainer_id') and (path in PORTAL_ALLOWED_APIS or path.startswith('/api/v2/')):
        return None
    if path.startswith('/api/'):
        return jsonify({'ok': False, 'msg': '未登录或登录已过期'}, ), 401
    return app.send_static_file('login.html')


# ────────────────────────────────────────────── 管理员登录

@app.get('/login')
def login_page():
    return app.send_static_file('login.html')


@app.post('/api/login')
def admin_login():
    data = request.get_json(force=True)
    if data.get('username') == ADMIN_USER and data.get('password') == ADMIN_PASSWORD:
        session['admin'] = True
        return ok()
    return err('账号或密码错误', 401)


@app.post('/api/logout')
def admin_logout():
    session.pop('admin', None)
    return ok()


# ────────────────────────────────────────────── 用户端登录（UID + 5位验证码 + 培训师校验）

@app.get('/portal')
def portal_page():
    if os.environ.get('V2_ENABLE_CANDIDATE') == '1':
        session['v2_portal'] = True
        return send_from_directory(os.path.join(BACKEND_DIR, 'v2', 'static'), 'index.html')
    return app.send_static_file('portal.html')


@app.get('/portal-v2')
def portal_v2_page():
    """新版用户端（灰度测试路径）：统一账号登录，绑定入口按资质解锁"""
    return app.send_static_file('portal_v2.html')


@app.get('/admin-bridge')
def admin_bridge():
    """管理端统一入口：中转跳转到 LUNA 管理页（携带共享 key 种植管理 Cookie）。
    本路径不在 PUBLIC_PATHS 中，未登录管理员会被 before_request 拦到登录页。
    跳转目标沿用管理员当前访问的主机名（localhost/IP），保证与 iframe 同源站点，
    SameSite=Lax 的管理 Cookie 才能正常发送。"""
    key = _load_luna_admin_key()
    if not key:
        return err('未配置 luna_admin_key，请联系管理员', 500)
    host = request.host.split(':')[0]
    if host in ('localhost', '127.0.0.1') or host.replace('.', '').isdigit():
        return redirect(f'http://{host}:5001/admin?key={key}')
    return redirect(f"{_client_config()['exam_url']}/admin?key={key}")


def _new_portal_code():
    import random
    import string
    code = ''.join(random.choices(string.ascii_lowercase + string.digits, k=5))
    session['portal_code'] = code
    session['portal_code_at'] = time.time()
    return code


@app.get('/api/portal/captcha')
def portal_captcha():
    return ok({'code': _new_portal_code()})


def _fetch_nickname_by_uid(uid):
    """用 UID 查询爬虫抓昵称/大厅（新人首次登录自动建档用）。失败返回 (None, None)"""
    try:
        r = UIDCrawler().query(uid, 'game')
    except CookieExpiredError:
        try:
            _heal_uid_cookie()
            r = UIDCrawler().query(uid, 'game')
        except Exception:
            return None, None
    except Exception:
        return None, None
    if not r.get('found'):
        return None, None
    return (r.get('nickname') or '').strip(), (r.get('schedule_hall') or r.get('auth_hall') or '').strip()


def _platform_qualifications(uid):
    from qualification_crawler import query_qualifications
    return query_qualifications(uid)


def _merge_platform_qualifications(conn, tr, platform):
    """只补充平台已通过的资质，不撤销人工授权或已有角色。"""
    sister = bool(tr['sister_qualified'] or tr['role'] == 'sister'
                  or platform.get('sister', {}).get('approved'))
    trainer = bool(tr['trainer_qualified'] or tr['role'] == 'trainer'
                   or platform.get('trainer', {}).get('approved'))
    role = 'trainer' if trainer else 'sister' if sister else (tr['role'] or 'new')
    if (int(sister), int(trainer), role) != (tr['sister_qualified'], tr['trainer_qualified'], tr['role']):
        conn.execute('''UPDATE trainers SET role=?, sister_qualified=?, trainer_qualified=?,
                       updated_at=CURRENT_TIMESTAMP WHERE id=?''',
                     (role, int(sister), int(trainer), tr['id']))
        conn.commit()
    return role


def _sync_luna_qualifications(uid, tr, platform):
    """将本系统确认的有效资质同步到学习系统，同步失败不影响已有账号登录。"""
    sister = bool(tr['sister_qualified'] or tr['role'] == 'sister'
                  or (platform or {}).get('sister', {}).get('approved'))
    trainer = bool(tr['trainer_qualified'] or tr['role'] == 'trainer'
                   or (platform or {}).get('trainer', {}).get('approved'))
    if not (sister or trainer):
        return sister, trainer
    try:
        result = _luna_api('/api/admin/qualification-grants', 'POST', {
            'uid': uid, 'sister': sister, 'trainer': trainer,
        })
        if not result.get('success'):
            print(f'[Qualification-Sync] UID={uid} 同步失败: {result.get("error") or "未知错误"}')
    except Exception as exc:
        print(f'[Qualification-Sync] UID={uid} 暂时失败: {type(exc).__name__}')
    return sister, trainer


@app.post('/api/portal/login')
def portal_login():
    """统一登录：已建档账号校验密码；首次建档需通过兔玩 UID 与资质核验。"""
    data = request.get_json(force=True)
    session.pop('portal_uid', None)
    session.pop('portal_trainer_id', None)
    session.pop('portal_preview', None)
    session.pop('v2_portal', None)
    uid = str(data.get('uid', '')).strip()
    password = str(data.get('password', ''))
    nickname = str(data.get('nickname', '') or '').strip()
    if not uid:
        return err('UID 不能为空')
    if not password:
        return err('请输入密码')

    conn = get_db()
    tr = conn.execute("SELECT * FROM trainers WHERE uid=?", (uid,)).fetchone()
    is_new_user = False
    platform = None

    if tr:
        if not tr['password_hash']:
            if password != uid[-5:]:
                conn.close()
                return err('初始密码为 UID 后 5 位，请输入正确的初始密码', 401)
        elif not check_password_hash(tr['password_hash'], password):
            conn.close()
            return err('密码错误', 401)
        role = tr['role'] or 'new'
        try:
            platform = _platform_qualifications(uid)
            role = _merge_platform_qualifications(conn, tr, platform)
        except Exception:
            pass
    else:
        if password != uid[-5:]:
            conn.close()
            return err('初始密码为 UID 后 5 位，请输入正确的初始密码', 401)
        platform_error = False
        try:
            platform = _platform_qualifications(uid)
        except Exception:
            platform_error = True

        nick, hall = _fetch_nickname_by_uid(uid)
        if not nick:
            conn.close()
            return err('未查询到该平台 UID，请确认账号是否正确', 403)
        sister = bool((platform or {}).get('sister', {}).get('approved'))
        trainer = bool((platform or {}).get('trainer', {}).get('approved'))
        if nick in ('-', uid) and not (sister or trainer):
            conn.close()
            return err('未查询到有效的平台账号，请确认 UID 是否正确', 403)
        if platform_error:
            conn.close()
            return err('兔玩资质核验暂时不可用，请稍后重试', 503)
        if nick in ('-', uid):
            nick = platform.get('nickname') or nickname
        if not nick or nick in ('-', uid):
            conn.close()
            return jsonify({'ok': False, 'need_nickname': True,
                            'msg': '平台 UID 已确认，请补充昵称完成建档'}), 422

        role = 'trainer' if trainer else 'sister' if sister else 'new'
        cur = conn.execute(
            '''INSERT INTO trainers (uid,nickname,hall_name,role,base_slots,note,sister_qualified,trainer_qualified)
               VALUES (?,?,?,?,0,'兔玩 UID 核验建档',?,?)''',
            (uid, nick, hall, role, int(sister), int(trainer)))
        conn.commit()
        tr = conn.execute('SELECT * FROM trainers WHERE id=?', (cur.lastrowid,)).fetchone()
        is_new_user = True
        log_operation('portal', uid, 'auto_signup', role, uid, None, f'兔玩核验建档（{nick}）')

    sister, trainer = _sync_luna_qualifications(uid, tr, platform)
    conn.close()
    session.pop('portal_code', None)
    session['portal_uid'] = uid
    session['portal_trainer_id'] = tr['id']
    return ok({'uid': uid, 'nickname': tr['nickname'], 'role': role,
               'sister_qualified': int(sister), 'trainer_qualified': int(trainer),
               'is_new_user': is_new_user})


@app.post('/api/binding/login')
def binding_login():
    """绑定系统独立登录：仅培训师可进入，不影响考试系统新人登录"""
    data = request.get_json(force=True, silent=True) or {}
    uid = str(data.get('uid', '')).strip()
    if not uid:
        return err('UID 不能为空')
    conn = get_db()
    tr = conn.execute('SELECT role FROM trainers WHERE uid=?', (uid,)).fetchone()
    conn.close()
    if not tr or tr['role'] != 'trainer':
        return err('账号无培训师权限', 403)
    return portal_login()


@app.post('/api/portal/logout')
def portal_logout():
    session.pop('portal_uid', None)
    session.pop('portal_trainer_id', None)
    session.pop('portal_preview', None)
    return ok()


@app.post('/api/admin/preview-portal')
def preview_portal():
    """管理员以指定培训师身份预览用户端（不改变该培训师的任何数据）"""
    data = request.get_json(force=True)
    try:
        tid = int(data.get('trainer_id'))
    except (TypeError, ValueError):
        return err('trainer_id 无效')
    conn = get_db()
    tr = conn.execute("SELECT * FROM trainers WHERE id=? AND role='trainer'", (tid,)).fetchone()
    conn.close()
    if not tr:
        return err('培训师不存在', 404)
    session['portal_uid'] = tr['uid']
    session['portal_trainer_id'] = tr['id']
    session['portal_preview'] = True
    log_operation('admin', None, 'preview', 'trainer', tr['uid'], None, '管理员预览用户端')
    return ok({'uid': tr['uid'], 'nickname': tr['nickname']})


def _portal_trainer():
    """返回 (tr, msg)。tr 为 None 时 msg 说明原因：未登录 / 无培训师资质"""
    tid = session.get('portal_trainer_id')
    if not tid:
        return None, '未登录或登录已过期'
    conn = get_db()
    tr = conn.execute('SELECT * FROM trainers WHERE id=?', (tid,)).fetchone()
    conn.close()
    if not tr:
        return None, '账号不存在'
    if tr['role'] != 'trainer':
        return None, '当前账号暂无培训师资质，请完成资质审核或联系管理员开通'
    return tr, None


def _portal_user():
    """当前登录的用户（任意角色：trainer/sister/new），未登录返回 None"""
    tid = session.get('portal_trainer_id')
    if not tid:
        return None
    conn = get_db()
    tr = conn.execute('SELECT * FROM trainers WHERE id=?', (tid,)).fetchone()
    conn.close()
    return tr


@app.post('/api/trainers/<int:tid>/set-password')
def set_trainer_password(tid):
    """管理员为培训师设置/重置密码（只写哈希，不显示旧密码）"""
    data = request.get_json(force=True)
    password = str(data.get('password', ''))
    if len(password) < 6:
        return err('密码至少 6 位')
    conn = get_db()
    cur = conn.execute('UPDATE trainers SET password_hash=? WHERE id=?',
                       (generate_password_hash(password), tid))
    conn.commit()
    conn.close()
    if cur.rowcount == 0:
        return err('培训师不存在', 404)
    return ok()


@app.post('/api/portal/change-password')
def portal_change_password():
    """用户端修改密码：校验旧密码后更新哈希（所有角色可用）"""
    tr = _portal_user()
    if not tr:
        return err('未登录', 401)
    data = request.get_json(force=True)
    old = str(data.get('old_password', ''))
    new = str(data.get('new_password', ''))
    if len(new) < 6:
        return err('新密码至少 6 位')
    # 无哈希（初始密码 = UID 后 5 位）时按初始密码校验，避免 check_password_hash(None) 抛异常
    if tr['password_hash']:
        if not check_password_hash(tr['password_hash'], old):
            return err('原密码错误', 401)
    elif old != tr['uid'][-5:]:
        return err('原密码错误（初始密码为 UID 后 5 位）', 401)
    conn = get_db()
    conn.execute('UPDATE trainers SET password_hash=? WHERE id=?',
                 (generate_password_hash(new), tr['id']))
    conn.commit()
    conn.close()
    return ok()


@app.get('/api/portal/me')
def portal_me():
    """所有角色可调用；非培训师不返回名额面板"""
    tr = _portal_user()
    if not tr:
        return err('未登录', 401)
    role = tr['role'] or 'trainer'
    panel = None
    if role == 'trainer':
        conn = get_db()
        panel = build_slots_panel(conn, tr['id'])
        conn.close()
    return ok({'trainer': {'uid': tr['uid'], 'nickname': tr['nickname'], 'hall_name': tr['hall_name']},
               'role': role, 'slots': panel, 'preview': bool(session.get('portal_preview'))})


@app.post('/api/portal/bind')
def portal_bind():
    """用户自助绑定：培训师 UID 固定为登录者，只需输入妹妹 UID"""
    tr, _msg = _portal_trainer()
    if not tr:
        return err(_msg, 401)
    data = request.get_json(force=True)
    trainee_uid = str(data.get('trainee_uid', '')).strip()
    note = str(data.get('note', '') or '').strip()
    if not trainee_uid:
        return err('妹妹 UID 不能为空')
    if trainee_uid == tr['uid']:
        return err('不能绑定自己')

    allowed, gate_msg, gate_warn = _protection_gate(trainee_uid)
    if not allowed:
        return jsonify({'ok': False, 'msg': gate_msg, 'gate': True}), 422

    conn = get_db()
    try:
        ok2, msg2, _, _, _ = live_sister_conflict(conn, trainee_uid, tr['uid'])
        if not ok2:
            conn.close()
            return jsonify({'ok': False, 'msg': msg2, 'gate': True, 'conflict_sister': True}), 409
        trainee_id, trainee_created = _upsert_person(
            conn, 'trainees', trainee_uid,
            str(data.get('trainee_nickname', '') or '').strip(),
            str(data.get('trainee_hall', '') or '').strip())
        payload, code = _bind_core(conn, tr['id'], trainee_id, note, False, 'trainer')
        if code == 200:
            payload['trainee_created'] = trainee_created
            if gate_msg:
                payload['gate_msg'] = gate_msg
                payload['gate_warn'] = gate_warn
            conn.commit()
            log_operation('portal', tr['uid'], 'bind', 'trainer', tr['uid'], trainee_uid, '用户自助绑定')
        return jsonify(payload), code
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


TRAINER_STATUSES = ('active', 'inactive')
TRAINEE_STATUSES = ('active', 'inactive')

# 长查询任务串行，防止互踢 server1 会话 / SQLite 写冲突
QUERY_LOCK = threading.Lock()


def serialized_query(fn):
    """长查询任务串行执行装饰器"""
    import functools
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with QUERY_LOCK:
            return fn(*args, **kwargs)
    return wrapper

@app.post('/api/portal/refresh')
def portal_refresh():
    """用户端刷新自己学员的数据"""
    tr, _msg = _portal_trainer()
    if not tr:
        return err(_msg, 401)
    return refresh_trainees(tr['id'])


@app.get('/api/portal/trainee-data')
@serialized_query
def portal_trainee_data(uid=None):
    """查看自己某个妹妹的本周/上周数据；支持查询参数或2.0路径传 UID"""
    tr, _msg = _portal_trainer()
    if not tr:
        return err(_msg, 401)
    uid = request.args.get('uid', '').strip() if uid is None else str(uid).strip()
    if not uid:
        return err('uid 不能为空')
    conn = get_db()
    owned = conn.execute(
        'SELECT id FROM bindings WHERE trainer_id=? AND unbound_at IS NULL AND trainee_id=(SELECT id FROM trainees WHERE uid=?)',
        (tr['id'], uid)).fetchone()
    conn.close()
    if not owned:
        return err('只能查看自己绑定的妹妹', 403)
    try:
        result = UIDCrawler().query_with_compare(uid, 'game')
    except CookieExpiredError:
        try:
            _heal_uid_cookie()
            result = UIDCrawler().query_with_compare(uid, 'game')
        except CookieExpiredError as e:
            return err(str(e), 401)
        except Exception as e:
            return err(f'查询失败: {e}', 502)
    except Exception as e:
        return err(f'查询失败: {e}', 502)
    return ok({'result': result})


@app.post('/api/portal/unbind')
def portal_unbind():
    """用户自行解散自己的绑定（名额贡献随绑定结束自动减除）"""
    tr, _msg = _portal_trainer()
    if not tr:
        return err(_msg, 401)
    data = request.get_json(force=True)
    bid = data.get('binding_id')
    conn = get_db()
    b = conn.execute(
        'SELECT * FROM bindings WHERE id=? AND trainer_id=? AND unbound_at IS NULL',
        (bid, tr['id'])).fetchone()
    if not b:
        conn.close()
        return err('绑定不存在或不属于当前登录培训师', 403)
    note = ((b['note'] or '') + ' [用户自行解散]').strip()
    conn.execute('UPDATE bindings SET unbound_at=CURRENT_TIMESTAMP, note=? WHERE id=?', (note, bid))
    conn.commit()
    trainee_uid = conn.execute('SELECT uid FROM trainees WHERE id=?', (b['trainee_id'],)).fetchone()[0]
    conn.close()
    log_operation('portal', tr['uid'], 'unbind', b['bind_type'], tr['uid'], trainee_uid, '用户自行解散')
    return ok()


@app.get('/api/portal/granted-rewards')
def portal_granted_rewards():
    """用户端「已发放奖励」：当前培训师所有已发放记录（按发放时间倒序）"""
    tr, _msg = _portal_trainer()
    if not tr:
        return err(_msg, 401)
    conn = get_db()
    rows = conn.execute(
        '''SELECT g.reward_label, g.amount, g.granted_at,
                  te.uid AS trainee_uid, te.nickname AS trainee_nickname, te.hall_name,
                  b.bind_type
           FROM reward_grants g
           JOIN bindings b ON b.id = g.binding_id
           JOIN trainees te ON te.id = b.trainee_id
           WHERE g.trainer_id = ? AND g.status = 'granted'
           ORDER BY g.granted_at DESC, g.id DESC LIMIT 100''', (tr['id'],)).fetchall()
    conn.close()
    return ok({'items': rows_to_dicts(rows)})


def _refresh_trainer_info(conn, crawler, uid):
    """用 UID 查询同步培训师昵称/大厅。返回是否同步到有效值"""
    r = crawler.query(uid, 'game')
    if not r.get('found'):
        return False
    nick = (r.get('nickname') or '').strip()
    hall = (r.get('schedule_hall') or r.get('auth_hall') or '').strip()
    if hall == '-':
        hall = ''
    if not nick and not hall:
        return False
    conn.execute(
        """UPDATE trainers SET nickname=COALESCE(NULLIF(?, ''), nickname),
           hall_name=COALESCE(NULLIF(?, ''), hall_name), updated_at=CURRENT_TIMESTAMP WHERE uid=?""",
        (nick, hall, uid))
    conn.commit()
    return True


@app.post('/api/trainers/<int:tid>/refresh')
def refresh_trainer(tid):
    """刷新单个培训师的昵称/大厅（解决批量导入后昵称未同步）"""
    conn = get_db()
    tr = conn.execute("SELECT * FROM trainers WHERE id=? AND role='trainer'", (tid,)).fetchone()
    if not tr:
        conn.close()
        return err('培训师不存在', 404)
    try:
        updated = _refresh_trainer_info(conn, UIDCrawler(), tr['uid'])
    except CookieExpiredError:
        try:
            _heal_uid_cookie()
            updated = _refresh_trainer_info(conn, UIDCrawler(), tr['uid'])
        except Exception as e:
            conn.close()
            return err(f'刷新失败: {e}', 502)
    except Exception as e:
        conn.close()
        return err(f'刷新失败: {e}', 502)
    new = conn.execute('SELECT uid, nickname, hall_name FROM trainers WHERE id=?', (tid,)).fetchone()
    conn.close()
    return ok({'updated': updated, 'info': dict(new)})


@app.post('/api/trainers/refresh-all')
def refresh_all_trainers_info():
    """批量补全培训师信息：只处理昵称为 UID 的记录（即批量导入未同步的）"""
    conn = get_db()
    uids = [r['uid'] for r in conn.execute(
        "SELECT uid FROM trainers WHERE role='trainer' AND nickname = uid").fetchall()]
    conn.close()
    if not uids:
        return ok({'updated': 0, 'total': 0})
    crawler = UIDCrawler()
    updated, failed = 0, 0
    for i, uid in enumerate(uids):
        if i:
            time.sleep(0.6)
        try:
            if _refresh_trainer_info(get_db(), crawler, uid):
                updated += 1
        except CookieExpiredError:
            try:
                _heal_uid_cookie()
                crawler = UIDCrawler()
            except Exception:
                failed += 1
                break
        except Exception:
            failed += 1
            continue
    return ok({'updated': updated, 'total': len(uids), 'failed': failed})


@app.post('/api/trainers/<int:tid>/reset-password')
def reset_trainer_password(tid):
    """管理员重置密码：生成一次性随机密码并返回一次（只显示一次）"""
    import secrets
    import string
    conn = get_db()
    tr = conn.execute("SELECT id FROM trainers WHERE id=? AND role='trainer'", (tid,)).fetchone()
    if not tr:
        conn.close()
        return err('培训师不存在', 404)
    alphabet = string.ascii_letters + string.digits
    new_pwd = ''.join(secrets.choice(alphabet) for _ in range(8))
    conn.execute('UPDATE trainers SET password_hash=? WHERE id=?',
                 (generate_password_hash(new_pwd), tid))
    conn.commit()
    conn.close()
    return ok({'password': new_pwd})


# ────────────────────────────────────────────── 操作日志与查询串行锁

def log_operation(actor_type, actor_uid, action, bind_type, trainer_uid, trainee_uid, detail=''):
    conn = get_db()
    conn.execute(
        'INSERT INTO operation_log (actor_type, actor_uid, action, bind_type, trainer_uid, trainee_uid, detail) VALUES (?, ?, ?, ?, ?, ?, ?)',
        (actor_type, actor_uid, action, bind_type, trainer_uid, trainee_uid, detail))
    conn.commit()
    conn.close()


# ────────────────────────────────────────────── 名额与奖励政策

# 等级序列（判定用当周等级）
LEVEL_ORDER = {'': 0, '无': 0, '铜牌': 1, '初级银牌': 2, '银牌': 3, '金牌': 4, '王牌': 5, '大神': 6}
SLOT_CAP = 5                # 总名额上限
REWARD_WINDOW_WEEKS = 4     # 奖励有效期：绑定次周周一起，整四周

# 奖励档位（金额为单人份，实际发放 ×2，培训师和新人各一）
REWARD_TIERS = [
    {'key': 'task6_bronze', 'label': '周任务≥6次 + 铜牌及以上', 'amount': 12.8, 'min_rank': 1, 'need_tasks': True},
    {'key': 'lv_junior_silver', 'label': '晋升初银', 'amount': 12.8, 'min_rank': 2},
    {'key': 'lv_silver', 'label': '晋升银牌', 'amount': 23.3, 'min_rank': 3},
    {'key': 'lv_gold', 'label': '晋升金牌', 'amount': 52.0, 'min_rank': 4},
    {'key': 'lv_ace', 'label': '晋升王牌', 'amount': 131.4, 'min_rank': 5},
]

# 学员当月等级 → 额外名额：初银+1 / 银牌+1 / 金牌+1（累计，金牌学员一人 +3）
def slot_plus(rank):
    return (1 if rank >= 2 else 0) + (1 if rank >= 3 else 0) + (1 if rank >= 4 else 0)


def level_rank(name):
    return LEVEL_ORDER.get((name or '').strip(), 0)


def _current_month():
    return datetime.now().strftime('%Y-%m')


def _last_month():
    first = datetime.now().replace(day=1)
    return (first - timedelta(days=1)).strftime('%Y-%m')


def _last_week_range():
    """上周（周一~周日）日期范围"""
    this_monday = datetime.now() - timedelta(days=datetime.now().weekday())
    last_monday = this_monday - timedelta(days=7)
    fmt = '%Y-%m-%d'
    return last_monday.strftime(fmt), (last_monday + timedelta(days=6)).strftime(fmt)


def get_effective_levels(conn, uids):
    """名额用有效等级：当月有记录用当月最高；当月无记录（月初真空期）用上月最高兜底。
    返回 {uid: {'best_level', 'best_rank', 'last_queried_at', 'from_last_month'}}"""
    if not uids:
        return {}
    month, last = _current_month(), _last_month()
    marks = ','.join('?' * len(uids))
    rows = conn.execute(
        f'''SELECT trainee_uid, month, best_level_active, best_rank_active, last_queried_at
            FROM trainee_level_monthly WHERE trainee_uid IN ({marks}) AND month IN (?, ?)''',
        (*uids, month, last)).fetchall()
    by_uid = {}
    for r in rows:
        cur = by_uid.get(r['trainee_uid'], {})
        if r['month'] == month:
            cur['this'] = r
        else:
            cur['last'] = r
        by_uid[r['trainee_uid']] = cur
    out = {}
    for uid in uids:
        cur = by_uid.get(uid, {})
        rec = cur.get('this') or cur.get('last')
        if rec:
            out[uid] = {
                # 名额贡献用「排档周最高等级」（当周排档天数>0 才计入）
                'best_level': rec['best_level_active'] or '',
                'best_rank': rec['best_rank_active'] or 0,
                'last_queried_at': rec['last_queried_at'],
                'from_last_month': 'this' not in cur,
            }
    return out


def judge_retained(data):
    """留存观察：排档大厅与当周等级均为空需人工跟进，不触发周期内自动解散。
    权限大厅有滞后，不参与判定；空值口径为 None / '' / '-'"""
    if not data.get('found'):
        return None
    def empty(v):
        return v is None or str(v).strip() in ('', '-')
    return not (empty(data.get('schedule_hall')) and empty(data.get('week_level')))


def check_sister_conflict(conn, trainee_uid, trainer_uid):
    """姐姐冲突检查：该妹妹在最新姐妹团快照里若绑定了其他姐姐（不同 UID），则拒绝绑定。
    返回 (allowed, msg, sister_uid, sister_nickname, snapshot_date)"""
    snap = conn.execute('SELECT MAX(snapshot_date) FROM team_detail').fetchone()[0]
    if not snap:
        return True, '姐妹团快照为空，跳过姐姐冲突检查', None, None, None
    today = datetime.now().strftime('%Y-%m-%d')
    row = conn.execute(
        '''SELECT sister_uid, sister_nickname FROM team_detail
           WHERE snapshot_date=? AND CAST(sister_uid2 AS TEXT)=?
             AND (dissolve_date IS NULL OR dissolve_date='' OR dissolve_date>?)
           ORDER BY id DESC LIMIT 1''', (snap, str(trainee_uid), today)).fetchone()
    if not row:
        return True, '未在姐妹团中查到该妹妹', None, None, snap
    sister_uid = str(row['sister_uid'] or '')
    if sister_uid == str(trainer_uid):
        return True, '已绑定同一姐姐，允许', sister_uid, row['sister_nickname'], snap
    return False, f"该妹妹当前已绑定姐姐「{row['sister_nickname']}」（UID:{sister_uid}），不能绑定其他培训师（基于 {snap} 快照）", sister_uid, row['sister_nickname'], snap


def _refresh_bigdata_detail():
    """现场刷新 bigdata 明细快照到 team_detail（用于绑定前姐姐冲突检查）。返回抓取条数"""
    from crawler import SistersCrawler
    from auto_login import refresh_bigdata_cookie
    c = SistersCrawler()
    try:
        data = c.crawl_detail()
    except Exception as e:
        if 'Cookie已过期' in str(e) or '登录' in str(e):
            refresh_bigdata_cookie()
            data = SistersCrawler().crawl_detail()
        else:
            raise
    SistersCrawler().save_detail(data)
    return len(data)


def live_sister_conflict(conn, trainee_uid, trainer_uid):
    """绑定前姐姐冲突检查：先现场刷新 bigdata 快照，再按最新数据判断"""
    try:
        count = _refresh_bigdata_detail()
        print(f'[SisterCheck] 已刷新 bigdata 明细 {count} 条', flush=True)
    except Exception as e:
        print(f'[SisterCheck-WARN] bigdata 刷新失败，回退本地快照: {e}', flush=True)
    return check_sister_conflict(conn, trainee_uid, trainer_uid)


def _is_elite_captain(uid):
    """查询该 UID 是否精英队长（查询失败按非精英处理，不拦截，由其他规则兜底）"""
    try:
        r = UIDCrawler().query(uid, 'game')
    except CookieExpiredError:
        try:
            _heal_uid_cookie()
            r = UIDCrawler().query(uid, 'game')
        except Exception:
            return False
    except Exception:
        return False
    return (r.get('is_elite') or '').strip() == '是'


def _protection_gate(uid):
    """培训师绑定门槛：妹妹须在保护期内（UID 查询的保护期结束时间 >= 今天）。
    返回 (allowed, msg, warn)。查不到数据或查询失败一律拒绝（保护期无法确认）"""
    try:
        r = UIDCrawler().query(uid, 'game')
    except CookieExpiredError:
        try:
            _heal_uid_cookie()
            r = UIDCrawler().query(uid, 'game')
        except Exception as e:
            return False, f'保护期查询异常（请稍后重试）: {e}', False
    except Exception as e:
        return False, f'保护期查询异常（请稍后重试）: {e}', False
    if not r.get('found'):
        return False, '未查到该 UID 的数据，保护期无法确认，不能绑定', False
    if (r.get('is_elite') or '').strip() == '是':
        return False, '该 UID 是精英队长，不能绑定为妹妹', False
    raw = (r.get('protection_end') or '').strip()
    m = re.search(r'(\d{4})-(\d{1,2})-(\d{1,2})', raw)
    if not m:
        return False, f'该妹妹无保护期结束时间记录，不在保护期内，不能绑定培训师', False
    end = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3))).date()
    if end >= datetime.now().date():
        return True, f'保护期内（至 {end}）', False
    return False, f'该妹妹保护期已于 {end} 结束，不能绑定培训师', False


def judge_side_retained(data):
    """侧方（培训师/姐姐）留存判定：排档大厅 / 权限大厅 / 当周等级 任一非空即算留存。
    侧方本人不排档很常见，不能只看排档+等级（会误判成未留存而不发奖）"""
    if not data.get('found'):
        return None
    def empty(v):
        return v is None or str(v).strip() in ('', '-')
    return not (empty(data.get('schedule_hall')) and empty(data.get('auth_hall'))
                and empty(data.get('week_level')))


def record_trainee_query(conn, uid, data, last_week_data=None, side=False):
    """速查成功后落库当月等级记录（best = 当月最高周等级；含留存判定）。
    last_week_data 可选：用于任务档奖励口径「上周任务 + 当周牌子」。
    side=True 表示侧方（培训师/姐姐），留存用任一非空的宽松口径。
    返回 (retained, prev_retained)：本次判定与上次记录（None=首次查询）"""
    if not data.get('found'):
        return None, None
    month = _current_month()
    lvl = (data.get('week_level') or '').strip()
    rank = level_rank(lvl)
    tasks = int(data.get('daily_task_count') or 0)
    sched_days = int(data.get('week_schedule_days') or 0)
    prev_tasks = int(last_week_data.get('daily_task_count') or 0) if last_week_data and last_week_data.get('found') else None
    retained = judge_side_retained(data) if side else judge_retained(data)
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    row = conn.execute(
        'SELECT * FROM trainee_level_monthly WHERE trainee_uid=? AND month=?', (uid, month)).fetchone()
    prev = row['last_retained'] if row else None
    # 排档周等级：仅当周排档天数>0 的查询才计入名额贡献
    if row:
        best_lvl = lvl if rank > row['best_rank'] else row['best_level']
        best_rk = max(rank, row['best_rank'])
        act_rk = row['best_rank_active'] or 0
        act_lvl = row['best_level_active'] or ''
        if sched_days > 0 and rank > act_rk:
            act_rk, act_lvl = rank, lvl
        conn.execute(
            '''UPDATE trainee_level_monthly
               SET best_level=?, best_rank=?, last_week_level=?, last_daily_task_count=?, last_queried_at=?, last_retained=?,
                   best_rank_active=?, best_level_active=?, prev_week_tasks=COALESCE(?, prev_week_tasks)
               WHERE id=?''', (best_lvl, best_rk, lvl, tasks, now, retained, act_rk, act_lvl, prev_tasks, row['id']))
    else:
        act_rk, act_lvl = (rank, lvl) if sched_days > 0 else (0, '')
        conn.execute(
            '''INSERT INTO trainee_level_monthly
               (trainee_uid, month, best_level, best_rank, last_week_level, last_daily_task_count, last_queried_at, last_retained,
                best_rank_active, best_level_active, prev_week_tasks)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
            (uid, month, lvl, rank, lvl, tasks, now, retained, act_rk, act_lvl, prev_tasks))
    # 保护期结束时间同步到档案（空值不覆盖旧值）
    prot = (data.get('protection_end') or '').strip()
    if prot and prot != '-':
        conn.execute('UPDATE trainees SET protection_end=? WHERE uid=?', (prot, uid))
    # 昵称/大厅同步到档案（有值才覆盖；side=True 时同步到 trainers 表）
    nick = (data.get('nickname') or '').strip()
    hall = (data.get('schedule_hall') or data.get('auth_hall') or '').strip()
    if hall == '-':
        hall = ''
    if nick or hall:
        table = 'trainers' if side else 'trainees'
        conn.execute(
            f"""UPDATE {table} SET nickname=COALESCE(NULLIF(?, ''), nickname),
               hall_name=COALESCE(NULLIF(?, ''), hall_name), updated_at=CURRENT_TIMESTAMP WHERE uid=?""",
            (nick, hall, uid))
    conn.commit()
    return retained, prev


def _parse_ts(s):
    """SQLite CURRENT_TIMESTAMP 存的是 UTC"""
    return datetime.strptime(s, '%Y-%m-%d %H:%M:%S')


def reward_window(bound_at_str):
    """奖励窗口（本地时间）：绑定次周周一 00:00 起，整四周（到第四周后的周一 00:00 止，不含）"""
    local_bound = _parse_ts(bound_at_str) + timedelta(hours=8)
    days_to_next_monday = (7 - local_bound.weekday()) % 7 or 7
    start = (local_bound + timedelta(days=days_to_next_monday)).replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(weeks=REWARD_WINDOW_WEEKS)
    return start, end


def reward_window_status(bound_at_str, now=None):
    """返回 (start, end, status)，status: not_started / in_window / expired"""
    start, end = reward_window(bound_at_str)
    now = now or datetime.now()
    if now < start:
        return start, end, 'not_started'
    if now >= end:
        return start, end, 'expired'
    return start, end, 'in_window'


def binding_reward_anchor_at(conn, b):
    if b['bind_type'] == 'trainer':
        return conn.execute(
            "SELECT MIN(bound_at) FROM bindings WHERE trainee_id=? AND bind_type='trainer'",
            (b['trainee_id'],)).fetchone()[0]
    return b['bound_at']


def binding_reward_context(conn, b, now=None):
    """培训师奖励按妹妹首次绑定统一计算；姐妹团仍按当前绑定独立计算"""
    if b['bind_type'] == 'trainer':
        row = conn.execute(
            '''SELECT MIN(bound_at) AS anchor_at, COALESCE(SUM(weeks_consumed), 0) AS consumed
               FROM bindings WHERE trainee_id=? AND bind_type='trainer' ''', (b['trainee_id'],)).fetchone()
        anchor_at, consumed = row['anchor_at'], row['consumed']
    else:
        anchor_at, consumed = b['bound_at'], b['weeks_consumed']
    start, end, status = reward_window_status(anchor_at, now)
    return start, end, status, int(consumed or 0)


def reward_weeks_left(status, consumed):
    if status == 'in_window':
        return max(REWARD_WINDOW_WEEKS - consumed, 0)
    return REWARD_WINDOW_WEEKS if status == 'not_started' else 0


def reward_history_ids(conn, b):
    if b['bind_type'] != 'trainer':
        return [b['id']]
    return [r[0] for r in conn.execute(
        "SELECT id FROM bindings WHERE trainee_id=? AND bind_type='trainer'", (b['trainee_id'],)).fetchall()]


def side_retained(conn, side_uid):
    """侧方（培训师/姐姐）留存状态：取最近一次月度记录的判定。None=未查询过（不拦截）"""
    r = conn.execute(
        'SELECT last_retained FROM trainee_level_monthly WHERE trainee_uid=? ORDER BY month DESC, last_queried_at DESC LIMIT 1',
        (side_uid,)).fetchone()
    return r['last_retained'] if r else None


def reward_metrics(conn, b):
    """奖励判定指标：首次绑定当月起至今的最高等级与上周任务次数。"""
    anchor_at = binding_reward_anchor_at(conn, b)
    bind_month = (_parse_ts(anchor_at) + timedelta(hours=8)).strftime('%Y-%m')
    recs = conn.execute(
        'SELECT best_rank, last_daily_task_count, prev_week_tasks, last_queried_at FROM trainee_level_monthly WHERE trainee_uid=? AND month>=?',
        (b['trainee_uid'], bind_month)).fetchall()
    best_rank = max((r['best_rank'] for r in recs), default=0)
    last_week_tasks = 0
    for r in sorted(recs, key=lambda x: x['last_queried_at'] or '', reverse=True):
        if r['prev_week_tasks'] is not None:
            last_week_tasks = r['prev_week_tasks']
            break
        if r['last_daily_task_count'] is not None:
            last_week_tasks = r['last_daily_task_count']
            break
    return best_rank, last_week_tasks


def sync_pending_rewards(conn, trainee_id):
    """在妹妹唯一奖励周期内生成 pending；换绑不重置周期、周数或已领档位。"""
    bindings = conn.execute(
        '''SELECT b.*, t.uid AS trainee_uid, tr.uid AS side_uid FROM bindings b
           JOIN trainees t ON t.id=b.trainee_id JOIN trainers tr ON tr.id=b.trainer_id
           WHERE b.trainee_id=? AND b.unbound_at IS NULL''', (trainee_id,)).fetchall()
    level_tiers = [t for t in REWARD_TIERS if not t.get('need_tasks')]
    level_keys = tuple(t['key'] for t in level_tiers)
    for b in bindings:
        _, _, status, consumed = binding_reward_context(conn, b)
        if status != 'in_window' or consumed >= REWARD_WINDOW_WEEKS:
            continue
        if side_retained(conn, b['side_uid']) == 0:
            continue
        history_ids = reward_history_ids(conn, b)
        history_marks = ','.join('?' * len(history_ids))
        existing_keys = {r[0] for r in conn.execute(
            f'SELECT reward_key FROM reward_grants WHERE binding_id IN ({history_marks})', history_ids).fetchall()}

        def insert_grant(tier):
            if tier['key'] in existing_keys:
                return
            conn.execute(
                '''INSERT OR IGNORE INTO reward_grants
                   (binding_id, trainee_uid, trainer_id, reward_key, reward_label, amount)
                   VALUES (?, ?, ?, ?, ?, ?)''',
                (b['id'], b['trainee_uid'], b['trainer_id'], tier['key'], tier['label'], tier['amount']))
            existing_keys.add(tier['key'])

        best_rank, last_week_tasks = reward_metrics(conn, b)
        task_tier = next(t for t in REWARD_TIERS if t.get('need_tasks'))
        if best_rank >= 1 and last_week_tasks >= 6:
            insert_grant(task_tier)
        achieved = None
        for t in level_tiers:
            if best_rank >= t['min_rank']:
                achieved = t
        if achieved:
            insert_grant(achieved)
            # 同一妹妹历史绑定中的低档 pending 也被更高档覆盖；已发放记录不动
            level_marks = ','.join('?' * len(level_keys))
            conn.execute(
                f"DELETE FROM reward_grants WHERE binding_id IN ({history_marks}) AND status='pending' AND reward_key IN ({level_marks}) AND reward_key != ?",
                (*history_ids, *level_keys, achieved['key']))
    conn.commit()


def build_slots_panel(conn, trainer_id):
    """名额面板：基础名额 + 生效绑定学员有效等级贡献（当月最高，月初无记录用上月兜底），上限 5"""
    tr = conn.execute('SELECT * FROM trainers WHERE id=?', (trainer_id,)).fetchone()
    if not tr:
        return None
    month = _current_month()
    rows = conn.execute(
        '''SELECT t.uid, t.nickname, b.bound_at, b.id AS binding_id, b.weeks_consumed, b.bind_type, b.trainee_id
           FROM bindings b JOIN trainees t ON t.id = b.trainee_id
           WHERE b.trainer_id = ? AND b.bind_type='trainer' AND b.unbound_at IS NULL
           ORDER BY b.bound_at''', (trainer_id,)).fetchall()
    levels = get_effective_levels(conn, [r['uid'] for r in rows])
    trainees = []
    extra = 0
    for r in rows:
        lv = levels.get(r['uid'])
        rank = lv['best_rank'] if lv else 0
        plus = slot_plus(rank)
        extra += plus
        label = lv['best_level'] if lv else '（本月未查询）'
        if lv and lv['from_last_month']:
            label += '（上月兜底）'
        # 奖励窗口与已发周数均按妹妹全部培训师绑定累计
        start, end, wstatus, consumed = binding_reward_context(conn, r)
        weeks_left = reward_weeks_left(wstatus, consumed)
        trainees.append({
            'uid': r['uid'], 'nickname': r['nickname'], 'bound_at': r['bound_at'],
            'binding_id': r['binding_id'],
            'best_level': label, 'slot_plus': plus,
            'from_last_month': lv['from_last_month'] if lv else False,
            'last_queried_at': lv['last_queried_at'] if lv else None,
            'window_status': wstatus, 'weeks_left': weeks_left,
            'window_start': start.strftime('%Y-%m-%d'), 'window_end': end.strftime('%Y-%m-%d'),
        })
    base = tr['base_slots']
    total = min(base + extra, SLOT_CAP)
    # 扩充有效期：当月达标当月生效，次月按新月等级重算 → 截至本月底
    first_of_month = datetime.now().replace(day=1)
    next_month = first_of_month + timedelta(days=32)
    month_end = (next_month.replace(day=1) - timedelta(days=1)).strftime('%Y-%m-%d')
    return {
        'trainer': {'id': tr['id'], 'uid': tr['uid'], 'nickname': tr['nickname']},
        'month': month,
        'base_slots': base, 'extra_slots': extra, 'total_slots': total,
        'used_slots': len(rows), 'over': len(rows) > total,
        'slot_cap': SLOT_CAP,
        'extra_valid_until': month_end,
        'trainees': trainees,
    }


def build_rewards_panel(conn, trainee_id):
    """奖励面板：当前绑定奖励状态 + 只读的历史培训师绑定及各自奖励记录"""
    t = conn.execute('SELECT * FROM trainees WHERE id=?', (trainee_id,)).fetchone()
    if not t:
        return None
    bindings = conn.execute(
        '''SELECT b.*, tr.nickname AS side_nickname, tr.uid AS side_uid, t.uid AS trainee_uid
           FROM bindings b
           JOIN trainers tr ON tr.id = b.trainer_id
           JOIN trainees t ON t.id = b.trainee_id
           WHERE b.trainee_id=? AND b.unbound_at IS NULL
           ORDER BY b.bind_type, b.bound_at''', (trainee_id,)).fetchall()
    grants = conn.execute(
        'SELECT * FROM reward_grants WHERE trainee_uid=? ORDER BY id', (t['uid'],)).fetchall()
    history_rows = conn.execute(
        '''SELECT b.*, tr.nickname AS side_nickname, tr.uid AS side_uid FROM bindings b
           JOIN trainers tr ON tr.id=b.trainer_id
           WHERE b.trainee_id=? AND b.bind_type='trainer' AND b.unbound_at IS NOT NULL
           ORDER BY b.bound_at DESC, b.id DESC''', (trainee_id,)).fetchall()
    trainer_history = []
    for b in history_rows:
        start, end, status, total_consumed = binding_reward_context(conn, b)
        trainer_history.append({
            'binding_id': b['id'], 'side_nickname': b['side_nickname'], 'side_uid': b['side_uid'],
            'bound_at': b['bound_at'], 'unbound_at': b['unbound_at'], 'note': b['note'] or '',
            'weeks_consumed': b['weeks_consumed'] or 0, 'total_weeks_consumed': total_consumed,
            'window_start': start.strftime('%Y-%m-%d'), 'window_end': end.strftime('%Y-%m-%d'),
            'window_status': status,
            'rewards': [{'key': g['reward_key'], 'label': g['reward_label'], 'amount': g['amount'],
                         'status': g['status'], 'granted_at': g['granted_at']}
                        for g in grants if g['binding_id'] == b['id']],
        })
    mrec = conn.execute(
        'SELECT last_retained, last_queried_at FROM trainee_level_monthly WHERE trainee_uid=? AND month=?',
        (t['uid'], _current_month())).fetchone()

    panels = []
    for b in bindings:
        start, end, status, consumed = binding_reward_context(conn, b)
        history_ids = reward_history_ids(conn, b)
        bg = {}
        for g in grants:
            if g['binding_id'] in history_ids and (g['reward_key'] not in bg or g['status'] == 'granted'):
                bg[g['reward_key']] = g
        best_rank, last_week_tasks = reward_metrics(conn, b)
        rewards = []
        for tier in REWARD_TIERS:
            g = bg.get(tier['key'])
            if g and g['status'] == 'granted':
                st = 'granted'
            elif tier.get('need_tasks'):
                st = 'pending' if g else 'ineligible'
            elif best_rank > tier['min_rank']:
                st = 'achieved'      # 已被更高档覆盖，不单独发
            elif best_rank == tier['min_rank'] and g:
                st = 'pending'
            elif best_rank == tier['min_rank']:
                st = 'achieved'      # 已达但未生成（窗口未开始/已过期）
            else:
                st = 'ineligible'
            rewards.append({
                'key': tier['key'], 'label': tier['label'], 'amount': tier['amount'],
                'status': st,
                'grant_id': g['id'] if g else None,
                'granted_at': g['granted_at'] if g else None,
            })
        panels.append({
            'bind_type': b['bind_type'],
            'type_label': '姐妹团三胎' if b['bind_type'] == 'sister' else '培训师',
            'side_label': '姐姐' if b['bind_type'] == 'sister' else '培训师',
            'side_retained': side_retained(conn, b['side_uid']),  # 0=未留存 → 暂停发奖
            'best_rank': best_rank,
            'last_week_tasks': last_week_tasks,
            'binding': {
                'id': b['id'], 'bound_at': b['bound_at'],
                'side_nickname': b['side_nickname'], 'side_uid': b['side_uid'],
            },
            'window_status': status,
            'in_window': status == 'in_window',
            'window_start': start.strftime('%Y-%m-%d'),
            'window_end': end.strftime('%Y-%m-%d'),
            'days_left': max((end - datetime.now()).days, 0) if status == 'in_window' else None,
            'rewards': rewards,
        })
    panel = {
        'trainee': {'id': t['id'], 'uid': t['uid'], 'nickname': t['nickname']},
        'window_weeks': REWARD_WINDOW_WEEKS,
        'retained': mrec['last_retained'] if mrec else None,
        'panels': panels,
        'trainer_history': trainer_history,
    }
    return panel


# ────────────────────────────────────────────── 工具

def err(msg, code=400):
    return jsonify({'ok': False, 'msg': msg}), code


def ok(data=None):
    payload = {'ok': True}
    if data is not None:
        payload.update(data)
    return jsonify(payload)


# ────────────────────────────────────────────── 首页

import gzip
from io import BytesIO

GZIP_TYPES = ('text/html', 'text/css', 'application/javascript', 'text/javascript', 'application/json')
CACHE_LONG = {'/logo.jpg', '/wutong.png', '/ludeng.png'}
CACHE_SHORT = {'/app.js', '/style.css', '/brand.css', '/portal.js'}


@app.after_request
def _no_cache_static(resp):
    """页面/静态资源缓存与压缩优化：HTML 不缓存，JS/CSS 短缓存协商，图片长缓存，文本 gzip"""
    path = request.path
    if path in CACHE_LONG:
        resp.headers['Cache-Control'] = 'public, max-age=86400'
    elif path in CACHE_SHORT:
        resp.headers['Cache-Control'] = 'no-cache'  # 有修改才全量下载，否则 304
    elif path in ('/', '/login', '/portal'):
        resp.headers['Cache-Control'] = 'no-store'

    # 文本响应 gzip（>500 字节且客户端支持）
    if (resp.status_code == 200 and not resp.is_streamed and resp.content_length and resp.content_length > 500
            and resp.mimetype in GZIP_TYPES and 'gzip' in request.headers.get('Accept-Encoding', '')):
        raw = resp.get_data()
        buf = BytesIO()
        with gzip.GzipFile(fileobj=buf, mode='wb') as f:
            f.write(raw)
        resp.set_data(buf.getvalue())
        resp.headers['Content-Encoding'] = 'gzip'
        resp.headers['Vary'] = 'Accept-Encoding'
        resp.content_length = len(resp.get_data())
    return resp


@app.get('/')
def index():
    return app.send_static_file('index.html')


def rows_to_dicts(rows):
    return [dict(r) for r in rows]


def _page_args():
    """分页参数：page 从 1 开始，page_size 默认 20，上限 100"""
    try:
        page = max(int(request.args.get('page', 1)), 1)
    except (TypeError, ValueError):
        page = 1
    try:
        page_size = min(max(int(request.args.get('page_size', 20)), 1), 100)
    except (TypeError, ValueError):
        page_size = 20
    return page, page_size


def _validate_person(data, statuses, with_slots=False):
    uid = str(data.get('uid', '')).strip()
    nickname = str(data.get('nickname', '')).strip()
    status = data.get('status', 'active')
    if not uid:
        return None, 'uid 不能为空'
    if not nickname:
        return None, 'nickname 不能为空'
    if status not in statuses:
        return None, f'status 必须是 {" / ".join(statuses)} 之一'
    person = {
        'uid': uid,
        'nickname': nickname,
        'hall_name': str(data.get('hall_name', '') or '').strip(),
        'status': status,
        'note': str(data.get('note', '') or '').strip(),
    }
    if with_slots:
        try:
            base_slots = int(data.get('base_slots', 2))
        except (TypeError, ValueError):
            return None, 'base_slots 必须是整数'
        if not 0 <= base_slots <= SLOT_CAP:
            return None, f'基础名额必须在 0~{SLOT_CAP} 之间'
        person['base_slots'] = base_slots
    return person, None


# ────────────────────────────────────────────── 培训师档案

@app.get('/api/trainers')
def list_trainers():
    kw = request.args.get('kw', '').strip()
    role = request.args.get('role', 'trainer').strip()  # trainer(默认) / sister / all
    page, page_size = _page_args()
    conn = get_db()
    where = 'WHERE 1=1'
    params = []
    if role != 'all':
        where += ' AND role = ?'
        params.append(role)
    if kw:
        where += ' AND (uid LIKE ? OR nickname LIKE ?)'
        params += [f'%{kw}%', f'%{kw}%']
    total = conn.execute(f'SELECT COUNT(*) FROM trainers {where}', params).fetchone()[0]
    rows = conn.execute(
        f'SELECT * FROM trainers {where} ORDER BY id DESC LIMIT ? OFFSET ?',
        params + [page_size, (page - 1) * page_size]).fetchall()
    # 附带当前带的妹妹数与名额（只统计培训师类型绑定；有效等级 = 当月最高，月初用上月兜底）
    counts = dict(conn.execute(
        "SELECT trainer_id, COUNT(*) FROM bindings WHERE unbound_at IS NULL AND bind_type='trainer' GROUP BY trainer_id"
    ).fetchall())
    bound_rows = conn.execute(
        '''SELECT b.trainer_id, t.uid FROM bindings b
           JOIN trainees t ON t.id = b.trainee_id
           WHERE b.unbound_at IS NULL AND b.bind_type='trainer' ''').fetchall()
    levels = get_effective_levels(conn, [r['uid'] for r in bound_rows])
    extras = {}
    for r in bound_rows:
        lv = levels.get(r['uid'])
        extras[r['trainer_id']] = extras.get(r['trainer_id'], 0) + slot_plus(lv['best_rank'] if lv else 0)
    conn.close()
    items = rows_to_dicts(rows)
    for it in items:
        it['active_trainee_count'] = counts.get(it['id'], 0)
        it['total_slots'] = min(it['base_slots'] + extras.get(it['id'], 0), SLOT_CAP)
    return ok({'items': items, 'total': total, 'page': page, 'page_size': page_size})


@app.post('/api/trainers')
def create_trainer():
    person, msg = _validate_person(request.get_json(force=True), TRAINER_STATUSES, with_slots=True)
    if msg:
        return err(msg)
    conn = get_db()
    try:
        cur = conn.execute(
            'INSERT INTO trainers (uid, nickname, hall_name, status, note, base_slots) VALUES (?, ?, ?, ?, ?, ?)',
            (person['uid'], person['nickname'], person['hall_name'], person['status'], person['note'], person['base_slots']))
        conn.commit()
        return ok({'id': cur.lastrowid})
    except Exception as e:
        if 'UNIQUE' in str(e):
            # 已存在但是姐姐角色（先作为姐妹团姐姐建档）：转换为培训师
            row = conn.execute('SELECT id, role FROM trainers WHERE uid=?', (person['uid'],)).fetchone()
            if row and row['role'] != 'trainer':
                conn.execute("UPDATE trainers SET role='trainer', updated_at=CURRENT_TIMESTAMP WHERE id=?", (row['id'],))
                conn.commit()
                return ok({'id': row['id'], 'converted': True})
            return err(f"UID {person['uid']} 的培训师已存在", 409)
        raise
    finally:
        conn.close()


@app.post('/api/trainers/bulk-import')
def bulk_import_trainers():
    """批量录入培训师：uids 为逗号/空格/换行分隔的 UID 文本，默认基础名额 2，重复跳过。
    新增的成功后自动用 UID 查询补全昵称/大厅（查不到的保留 UID 当昵称）"""
    data = request.get_json(force=True)
    raw = str(data.get('uids', ''))
    uids = [u.strip() for u in re.split(r'[,\s，、;；\n\r]+', raw) if u.strip()]
    if not uids:
        return err('请输入至少一个 UID（逗号分隔）')
    conn = get_db()
    created, skipped = [], []
    for uid in dict.fromkeys(uids):  # 保序去重
        try:
            conn.execute('INSERT INTO trainers (uid, nickname, base_slots) VALUES (?, ?, 2)', (uid, uid))
            created.append(uid)
        except Exception as e:
            if 'UNIQUE' in str(e):
                # 已存在但角色不是 trainer（如先作为姐姐建档）：更新角色而不是跳过
                conn.execute("UPDATE trainers SET role='trainer' WHERE uid=? AND role != 'trainer'", (uid,))
                skipped.append(uid)
            else:
                conn.rollback()
                conn.close()
                raise
    conn.commit()
    conn.close()

    # 逐个补全昵称/大厅（有间隔，失败自动重登一次）
    filled = 0
    if created:
        crawler = UIDCrawler()
        healed = False
        for i, uid in enumerate(created):
            if i:
                time.sleep(0.6)
            try:
                r = crawler.query(uid, 'game')
                if not r.get('found'):
                    continue
                nick = (r.get('nickname') or '').strip()
                hall = (r.get('schedule_hall') or r.get('auth_hall') or '').strip()
                if hall == '-':
                    hall = ''
                conn = get_db()
                conn.execute(
                    """UPDATE trainers SET nickname=COALESCE(NULLIF(?, ''), nickname),
                       hall_name=COALESCE(NULLIF(?, ''), hall_name) WHERE uid=?""",
                    (nick, hall, uid))
                conn.commit()
                conn.close()
                if nick or hall:
                    filled += 1
            except CookieExpiredError:
                if healed:
                    break
                healed = True
                try:
                    _heal_uid_cookie()
                    crawler = UIDCrawler()
                except Exception:
                    break
            except Exception:
                continue
    return ok({'created': created, 'skipped': skipped, 'created_count': len(created), 'filled': filled})


@app.put('/api/trainers/<int:tid>')
def update_trainer(tid):
    person, msg = _validate_person(request.get_json(force=True), TRAINER_STATUSES, with_slots=True)
    if msg:
        return err(msg)
    conn = get_db()
    try:
        cur = conn.execute(
            'UPDATE trainers SET uid=?, nickname=?, hall_name=?, status=?, note=?, base_slots=?, updated_at=CURRENT_TIMESTAMP WHERE id=?',
            (person['uid'], person['nickname'], person['hall_name'], person['status'], person['note'], person['base_slots'], tid))
        conn.commit()
        if cur.rowcount == 0:
            return err('培训师不存在', 404)
        return ok()
    except Exception as e:
        if 'UNIQUE' in str(e):
            return err(f"UID {person['uid']} 已被其他培训师使用", 409)
        raise
    finally:
        conn.close()


@app.delete('/api/trainers/<int:tid>')
def delete_trainer(tid):
    conn = get_db()
    active = conn.execute(
        'SELECT COUNT(*) FROM bindings WHERE trainer_id=? AND unbound_at IS NULL', (tid,)).fetchone()[0]
    if active:
        conn.close()
        return err(f'该培训师还有 {active} 个生效绑定，请先解绑', 409)
    cur = conn.execute('DELETE FROM trainers WHERE id=?', (tid,))
    conn.commit()
    conn.close()
    if cur.rowcount == 0:
        return err('培训师不存在', 404)
    return ok()


@app.get('/api/trainers/<int:tid>/trainees')
def trainer_trainees(tid):
    conn = get_db()
    rows = conn.execute(
        '''SELECT t.*, b.id AS binding_id, b.bound_at, b.note AS binding_note
           FROM bindings b JOIN trainees t ON t.id = b.trainee_id
           WHERE b.trainer_id=? AND b.bind_type='trainer' AND b.unbound_at IS NULL
           ORDER BY b.bound_at DESC''', (tid,)).fetchall()
    conn.close()
    return ok({'items': rows_to_dicts(rows)})


# ────────────────────────────────────────────── 妹妹档案

@app.get('/api/trainees')
def list_trainees():
    kw = request.args.get('kw', '').strip()
    status = request.args.get('status', '').strip()
    page, page_size = _page_args()
    where = 'WHERE 1=1'
    params = []
    if kw:
        where += ' AND (uid LIKE ? OR nickname LIKE ?)'
        params += [f'%{kw}%', f'%{kw}%']
    if status:
        where += ' AND status = ?'
        params.append(status)
    conn = get_db()
    total = conn.execute(f'SELECT COUNT(*) FROM trainees {where}', params).fetchone()[0]
    rows = conn.execute(
        f'SELECT * FROM trainees {where} ORDER BY id DESC LIMIT ? OFFSET ?',
        params + [page_size, (page - 1) * page_size]).fetchall()
    # 附带当前绑定（培训师 + 姐妹团姐姐）
    bound_rows = conn.execute(
        '''SELECT b.trainee_id, b.bind_type, tr.nickname AS side_nickname, tr.uid AS side_uid
           FROM bindings b JOIN trainers tr ON tr.id = b.trainer_id
           WHERE b.unbound_at IS NULL''').fetchall()
    conn.close()
    bound = {}
    for r in bound_rows:
        bound.setdefault(r['trainee_id'], {})[r['bind_type']] = r
    items = rows_to_dicts(rows)
    for it in items:
        bs = bound.get(it['id'], {})
        tr_b = bs.get('trainer')
        it['trainer_nickname'] = tr_b['side_nickname'] if tr_b else None
        it['trainer_uid'] = tr_b['side_uid'] if tr_b else None
        st_b = bs.get('sister')
        it['sister_nickname'] = st_b['side_nickname'] if st_b else None
        it['sister_uid'] = st_b['side_uid'] if st_b else None
    return ok({'items': items, 'total': total, 'page': page, 'page_size': page_size})


@app.post('/api/trainees')
def create_trainee():
    person, msg = _validate_person(request.get_json(force=True), TRAINEE_STATUSES)
    if msg:
        return err(msg)
    conn = get_db()
    try:
        cur = conn.execute(
            'INSERT INTO trainees (uid, nickname, hall_name, status, note) VALUES (?, ?, ?, ?, ?)',
            (person['uid'], person['nickname'], person['hall_name'], person['status'], person['note']))
        conn.commit()
        return ok({'id': cur.lastrowid})
    except Exception as e:
        if 'UNIQUE' in str(e):
            return err(f"UID {person['uid']} 的妹妹已存在", 409)
        raise
    finally:
        conn.close()


@app.put('/api/trainees/<int:tid>')
def update_trainee(tid):
    person, msg = _validate_person(request.get_json(force=True), TRAINEE_STATUSES)
    if msg:
        return err(msg)
    conn = get_db()
    try:
        cur = conn.execute(
            'UPDATE trainees SET uid=?, nickname=?, hall_name=?, status=?, note=?, updated_at=CURRENT_TIMESTAMP WHERE id=?',
            (person['uid'], person['nickname'], person['hall_name'], person['status'], person['note'], tid))
        conn.commit()
        if cur.rowcount == 0:
            return err('妹妹不存在', 404)
        return ok()
    except Exception as e:
        if 'UNIQUE' in str(e):
            return err(f"UID {person['uid']} 已被其他妹妹使用", 409)
        raise
    finally:
        conn.close()


@app.delete('/api/trainees/<int:tid>')
def delete_trainee(tid):
    conn = get_db()
    active = conn.execute(
        'SELECT COUNT(*) FROM bindings WHERE trainee_id=? AND unbound_at IS NULL', (tid,)).fetchone()[0]
    if active:
        conn.close()
        return err('该妹妹当前有生效绑定，请先解绑', 409)
    cur = conn.execute('DELETE FROM trainees WHERE id=?', (tid,))
    conn.commit()
    conn.close()
    if cur.rowcount == 0:
        return err('妹妹不存在', 404)
    return ok()


# ────────────────────────────────────────────── 历史数据导入（team_detail 快照）

def _latest_snapshot_trainees(conn):
    snap = conn.execute('SELECT MAX(snapshot_date) FROM team_detail').fetchone()[0]
    if not snap:
        return [], None
    rows = conn.execute(
        '''SELECT sister_uid2 AS uid, sister_nickname2 AS nickname, hall_name,
                  MAX(COALESCE(dissolve_date, '') = '') AS active
           FROM team_detail
           WHERE snapshot_date=? AND sister_uid2 IS NOT NULL
           GROUP BY sister_uid2''', (snap,)).fetchall()
    return rows_to_dicts(rows), snap


@app.get('/api/trainees/import-candidates')
def import_candidates():
    conn = get_db()
    items, snap = _latest_snapshot_trainees(conn)
    existing = {r[0] for r in conn.execute('SELECT uid FROM trainees').fetchall()}
    conn.close()
    for it in items:
        it['uid'] = str(it['uid'])
        it['already'] = it['uid'] in existing
        it['active'] = bool(it['active'])
    items.sort(key=lambda x: (x['already'], not x['active'], x['uid']))
    return ok({'items': items, 'snapshot_date': snap})


@app.post('/api/trainees/import')
def import_trainees():
    uids = [str(u).strip() for u in (request.get_json(force=True).get('uids') or []) if str(u).strip()]
    if not uids:
        return err('uids 不能为空')
    conn = get_db()
    candidates, _ = _latest_snapshot_trainees(conn)
    by_uid = {str(c['uid']): c for c in candidates}
    imported, skipped = 0, []
    for uid in uids:
        c = by_uid.get(uid)
        if not c:
            skipped.append({'uid': uid, 'reason': '快照中不存在'})
            continue
        try:
            conn.execute(
                'INSERT INTO trainees (uid, nickname, hall_name) VALUES (?, ?, ?)',
                (uid, c['nickname'] or uid, c['hall_name'] or ''))
            imported += 1
        except Exception as e:
            if 'UNIQUE' in str(e):
                skipped.append({'uid': uid, 'reason': '已建档'})
            else:
                conn.rollback()
                conn.close()
                raise
    conn.commit()
    conn.close()
    return ok({'imported': imported, 'skipped': skipped})


# ────────────────────────────────────────────── 绑定关系

@app.get('/api/bindings')
def list_bindings():
    active = request.args.get('active', '1') != '0'
    conn = get_db()
    rows = conn.execute(
        '''SELECT b.id, b.bind_type, b.bound_at, b.unbound_at, b.note, b.weeks_consumed,
                  tr.id AS trainer_id, tr.uid AS trainer_uid, tr.nickname AS trainer_nickname, tr.role AS side_role,
                  te.id AS trainee_id, te.uid AS trainee_uid, te.nickname AS trainee_nickname, te.hall_name, te.protection_end
           FROM bindings b
           JOIN trainers tr ON tr.id = b.trainer_id
           JOIN trainees te ON te.id = b.trainee_id
           WHERE b.unbound_at IS {} NULL
           ORDER BY b.id DESC'''.format('' if active else 'NOT')).fetchall()
    items = rows_to_dicts(rows)
    btype = request.args.get('bind_type', '').strip()
    if btype in BIND_TYPES:
        items = [b for b in items if b['bind_type'] == btype]
    kw = request.args.get('kw', '').strip()
    if kw:
        k = kw.lower()
        items = [b for b in items if k in str(b['trainer_nickname']).lower()
                 or k in str(b['trainee_nickname']).lower()
                 or k in str(b['trainer_uid']) or k in str(b['trainee_uid'])]
    # 每行附奖励窗口信息：结束日期 / 状态 / 剩余周数
    month = _current_month()
    retained_map = {r['trainee_uid']: r['last_retained'] for r in conn.execute(
        'SELECT trainee_uid, last_retained FROM trainee_level_monthly WHERE month=?', (month,)).fetchall()}
    for b in items:
        start, end, status, consumed = binding_reward_context(conn, b)
        b['window_start'] = start.strftime('%Y-%m-%d')
        b['window_end'] = end.strftime('%Y-%m-%d')
        b['window_status'] = status
        b['retained'] = retained_map.get(b['trainee_uid'])  # None=本月未查询
        b['weeks_left'] = reward_weeks_left(status, consumed)
    total = len(items)
    page, page_size = _page_args()
    conn.close()
    return ok({'items': items[(page - 1) * page_size: page * page_size],
               'total': total, 'page': page, 'page_size': page_size})


BIND_TYPES = {'trainer': '培训师', 'sister': '姐妹团三胎'}


def _check_third_child(conn, trainer_row):
    """三胎（第3个姐妹团绑定）条件校验。返回 (ok, missing_list)
    ① 姐姐最近连续两周排档且金牌及以上 ② 60天内有一位妹妹达到金牌及以上 ③ 系统已绑定两个妹妹（调用方保证）
    """
    missing = []
    uid = trainer_row['uid']

    # ① 姐姐连续两周金牌：现场查 UID 双周数据
    try:
        r = UIDCrawler().query_with_compare(uid, 'game')
    except CookieExpiredError:
        try:
            _heal_uid_cookie()
            r = UIDCrawler().query_with_compare(uid, 'game')
        except Exception:
            r = {}
    except Exception:
        r = {}
    tw = (r.get('this_week') or {}).get('data') or {}
    lw = (r.get('last_week') or {}).get('data') or {}
    def _gold_with_schedule(d):
        return level_rank(d.get('week_level', '')) >= 4 and (d.get('week_schedule_days') or 0) > 0
    if not (_gold_with_schedule(tw) and _gold_with_schedule(lw)):
        missing.append('姐姐最近连续两周排档且金牌及以上（本周：%s，上周：%s）' % (
            tw.get('week_level') or '未排档', lw.get('week_level') or '未排档'))

    # ② 60 天内（本月+上月）有一位妹妹金牌以上
    sisters = conn.execute(
        '''SELECT te.uid, te.nickname FROM bindings b JOIN trainees te ON te.id=b.trainee_id
           WHERE b.trainer_id=? AND b.unbound_at IS NULL''',
        (trainer_row['id'],)).fetchall()
    month, last = _current_month(), _last_month()
    gold_sister = None
    for s in sisters:
        row = conn.execute(
            '''SELECT best_level, best_rank FROM trainee_level_monthly
               WHERE trainee_uid=? AND month IN (?,?) ORDER BY best_rank DESC LIMIT 1''',
            (s['uid'], month, last)).fetchone()
        if row and (row['best_rank'] or 0) >= 4:
            gold_sister = s['nickname']
            break
    if not gold_sister:
        missing.append('60 天内有一位妹妹达到金牌及以上（当前名下妹妹均未达标）')

    return (len(missing) == 0), missing


def _bind_core(conn, trainer_id, trainee_id, note, force, bind_type='trainer'):
    """绑定核心逻辑（调用方负责 commit/rollback）。返回 (payload, http_code)"""
    side_label = BIND_TYPES.get(bind_type)
    if not side_label:
        return {'ok': False, 'msg': 'bind_type 必须是 trainer / sister'}, 400
    trainer = conn.execute('SELECT id, uid, nickname FROM trainers WHERE id=?', (trainer_id,)).fetchone()
    trainee = conn.execute('SELECT id, nickname FROM trainees WHERE id=?', (trainee_id,)).fetchone()
    if not trainer:
        return {'ok': False, 'msg': '左侧人员（培训师/姐姐）不存在'}, 404
    if not trainee:
        return {'ok': False, 'msg': '妹妹不存在'}, 404

    rebound = False
    # 培训师绑定：名额硬限制（超额不可绑；管理端确认后可 force 特批，portal 自助绑定无 force 直接拦截）
    if bind_type == 'trainer':
        panel = build_slots_panel(conn, trainer_id)
        if panel and panel['used_slots'] >= panel['total_slots'] and not force:
            return {
                'ok': False, 'conflict': True, 'over_slots': True,
                'msg': f"培训师「{trainer['nickname']}」名额已满（{panel['used_slots']}/{panel['total_slots']}），不能再绑定妹妹；确认管理员特批超额绑定？",
            }, 409
    if bind_type == 'sister':
        active = conn.execute(
            '''SELECT b.id, t.nickname FROM bindings b JOIN trainees t ON t.id=b.trainee_id
               WHERE b.trainer_id=? AND b.bind_type='sister' AND b.unbound_at IS NULL''',
            (trainer_id,)).fetchall()
        if len(active) >= 3:
            return {'ok': False, 'msg': '姐妹团最多绑定 3 个妹妹（含三胎），请先解绑'}, 409
        if len(active) == 2:
            # 第三胎：需满足三条件，或管理员特批
            ok3, missing = _check_third_child(conn, trainer)
            if not ok3 and not force:
                return {
                    'ok': False, 'conflict': True, 'third_unmet': True,
                    'msg': '三胎条件未满足：\n· ' + '\n· '.join(missing) + '\n确认管理员特批绑定？',
                }, 409
            note = (note + ' ' if note else '') + ('三胎（管理员特批）' if not ok3 else '三胎（条件达标）')

    # 同一妹妹同类型最多一条生效绑定（培训师与姐妹团相互独立，可各有一条）
    current = conn.execute(
        '''SELECT b.id, tr.nickname FROM bindings b JOIN trainers tr ON tr.id=b.trainer_id
           WHERE b.trainee_id=? AND b.bind_type=? AND b.unbound_at IS NULL''',
        (trainee_id, bind_type)).fetchone()
    if current:
        if not force:
            return {
                'ok': False, 'conflict': True,
                'msg': f"「{trainee['nickname']}」当前已有{side_label}绑定（{current['nickname']}），确认换绑？",
            }, 409
        conn.execute('UPDATE bindings SET unbound_at=CURRENT_TIMESTAMP WHERE id=?', (current['id'],))
        rebound = True

    cur = conn.execute(
        'INSERT INTO bindings (trainer_id, trainee_id, bind_type, note) VALUES (?, ?, ?, ?)',
        (trainer_id, trainee_id, bind_type, note))
    return {'ok': True, 'id': cur.lastrowid, 'rebound': rebound, 'bind_type': bind_type}, 200


@app.post('/api/bindings')
def create_binding():
    data = request.get_json(force=True)
    trainer_id = data.get('trainer_id')
    trainee_id = data.get('trainee_id')
    note = str(data.get('note', '') or '').strip()
    force = bool(data.get('force'))
    bind_type = data.get('bind_type', 'trainer')
    if not trainer_id or not trainee_id:
        return err('trainer_id 和 trainee_id 不能为空')

    conn = get_db()
    try:
        payload, code = _bind_core(conn, trainer_id, trainee_id, note, force, bind_type)
        if code == 200:
            conn.commit()
        return jsonify(payload), code
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _upsert_person(conn, table, uid, nickname, hall_name, role=None):
    """按 UID 查档案，不存在则用速查回填的信息自动建档。返回 (id, created)"""
    row = conn.execute(f'SELECT id FROM {table} WHERE uid=?', (uid,)).fetchone()
    if row:
        return row['id'], False
    if table == 'trainers':
        cur = conn.execute(
            'INSERT INTO trainers (uid, nickname, hall_name, role) VALUES (?, ?, ?, ?)',
            (uid, nickname or uid, hall_name or '', role or 'trainer'))
    else:
        cur = conn.execute(
            'INSERT INTO trainees (uid, nickname, hall_name) VALUES (?, ?, ?)',
            (uid, nickname or uid, hall_name or ''))
    return cur.lastrowid, True


@app.post('/api/bindings/by-uid')
def create_binding_by_uid():
    """输 UID 直接绑定：未建档的培训师/姐姐/妹妹用前端速查回填的昵称/大厅自动建档"""
    data = request.get_json(force=True)
    bind_type = data.get('bind_type', 'trainer')
    if bind_type not in BIND_TYPES:
        return err('bind_type 必须是 trainer / sister')
    trainer_uid = str(data.get('trainer_uid', '')).strip()
    trainee_uid = str(data.get('trainee_uid', '')).strip()
    note = str(data.get('note', '') or '').strip()
    force = bool(data.get('force'))
    if not trainer_uid or not trainee_uid:
        return err('trainer_uid 和 trainee_uid 不能为空')
    if trainer_uid == trainee_uid:
        return err('两侧不能是同一人')

    # 培训师绑定门槛：妹妹须在保护期内
    if bind_type == 'trainer':
        allowed, gate_msg, gate_warn = _protection_gate(trainee_uid)
        if not allowed:
            return jsonify({'ok': False, 'msg': gate_msg, 'gate': True}), 422
    else:
        # 精英队长不能绑定为妹妹（姐妹团三胎同样适用）
        if _is_elite_captain(trainee_uid):
            return jsonify({'ok': False, 'msg': '该 UID 是精英队长，不能绑定为妹妹', 'gate': True}), 422
        gate_msg, gate_warn = None, False

    conn = get_db()
    try:
        if bind_type == 'trainer':
            ok2, msg2, _, _, _ = live_sister_conflict(conn, trainee_uid, trainer_uid)
            if not ok2:
                conn.close()
                return jsonify({'ok': False, 'msg': msg2, 'gate': True, 'conflict_sister': True}), 409
        trainer_id, trainer_created = _upsert_person(
            conn, 'trainers', trainer_uid,
            str(data.get('trainer_nickname', '') or '').strip(),
            str(data.get('trainer_hall', '') or '').strip(),
            role='sister' if bind_type == 'sister' else 'trainer')
        trainee_id, trainee_created = _upsert_person(
            conn, 'trainees', trainee_uid,
            str(data.get('trainee_nickname', '') or '').strip(),
            str(data.get('trainee_hall', '') or '').strip())
        payload, code = _bind_core(conn, trainer_id, trainee_id, note, force, bind_type)
        if code == 200:
            payload['trainer_created'] = trainer_created
            payload['trainee_created'] = trainee_created
            if gate_msg:
                payload['gate_msg'] = gate_msg
                payload['gate_warn'] = gate_warn
            conn.commit()
            log_operation('admin', None, 'bind', bind_type, trainer_uid, trainee_uid,
                          '强制换绑' if payload.get('rebound') else '新建绑定')
        return jsonify(payload), code
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@app.post('/api/bindings/<int:bid>/unbind')
def unbind(bid):
    conn = get_db()
    cur = conn.execute(
        'UPDATE bindings SET unbound_at=CURRENT_TIMESTAMP WHERE id=? AND unbound_at IS NULL', (bid,))
    conn.commit()
    if cur.rowcount == 0:
        conn.close()
        return err('绑定不存在或已解绑', 404)
    info = conn.execute(
        '''SELECT b.bind_type, tr.uid AS trainer_uid, te.uid AS trainee_uid FROM bindings b
           JOIN trainers tr ON tr.id=b.trainer_id JOIN trainees te ON te.id=b.trainee_id WHERE b.id=?''',
        (bid,)).fetchone()
    conn.close()
    log_operation('admin', None, 'unbind', info['bind_type'], info['trainer_uid'], info['trainee_uid'], '管理员解绑')
    return ok()


@app.post('/api/bindings/<int:bid>/restore')
def restore_binding(bid):
    """从历史记录恢复绑定（置回生效）。与现有唯一约束冲突时 409"""
    conn = get_db()
    b = conn.execute('SELECT * FROM bindings WHERE id=?', (bid,)).fetchone()
    if not b:
        conn.close()
        return err('绑定不存在', 404)
    if b['unbound_at'] is None:
        conn.close()
        return err('该绑定已是生效状态，无需恢复', 409)
    conflict = conn.execute(
        'SELECT id FROM bindings WHERE trainee_id=? AND bind_type=? AND unbound_at IS NULL AND id != ?',
        (b['trainee_id'], b['bind_type'], bid)).fetchone()
    if conflict:
        conn.close()
        return err('该妹妹当前已有同类型生效绑定，请先解绑再恢复', 409)
    if b['bind_type'] == 'sister':
        busy = conn.execute(
            "SELECT id FROM bindings WHERE trainer_id=? AND bind_type='sister' AND unbound_at IS NULL AND id != ?",
            (b['trainer_id'], bid)).fetchone()
        if busy:
            conn.close()
            return err('该姐姐当前已有生效的三胎绑定（一对一），请先解绑再恢复', 409)
    conn.execute('UPDATE bindings SET unbound_at=NULL WHERE id=?', (bid,))
    conn.execute("UPDATE trainees SET status='active', updated_at=CURRENT_TIMESTAMP WHERE id=?", (b['trainee_id'],))
    conn.commit()
    info = conn.execute(
        '''SELECT b.bind_type, tr.uid AS trainer_uid, te.uid AS trainee_uid FROM bindings b
           JOIN trainers tr ON tr.id=b.trainer_id JOIN trainees te ON te.id=b.trainee_id WHERE b.id=?''',
        (bid,)).fetchone()
    conn.close()
    log_operation('admin', None, 'restore', info['bind_type'], info['trainer_uid'], info['trainee_uid'], '从历史恢复')
    return ok()


@app.post('/api/rewards/grant-week')
def grant_week():
    """妹妹在唯一窗口内累计最多发放4周；历史绑定中的 pending 一并标记。"""
    data = request.get_json(force=True, silent=True) or {}
    id_filter = data.get('binding_ids')
    conn = get_db()
    bindings = conn.execute('SELECT * FROM bindings WHERE unbound_at IS NULL').fetchall()
    touched_ids = []
    for b in bindings:
        if id_filter and b['id'] not in id_filter:
            continue
        _, _, status, consumed = binding_reward_context(conn, b)
        if status != 'in_window' or consumed >= REWARD_WINDOW_WEEKS:
            continue
        conn.execute(
            'UPDATE bindings SET weeks_consumed = MIN(weeks_consumed + 1, ?) WHERE id=?',
            (REWARD_WINDOW_WEEKS, b['id']))
        touched_ids.append(b['id'])
    grant_ids = set()
    for bid in touched_ids:
        b = conn.execute('SELECT * FROM bindings WHERE id=?', (bid,)).fetchone()
        grant_ids.update(reward_history_ids(conn, b))
    granted = 0
    if grant_ids:
        grant_ids = list(grant_ids)
        marks = ','.join('?' * len(grant_ids))
        granted = conn.execute(
            f"""UPDATE reward_grants SET status='granted', granted_at=CURRENT_TIMESTAMP
                WHERE status='pending' AND binding_id IN ({marks})""", grant_ids).rowcount
    conn.commit()
    conn.close()
    return ok({'bindings': len(touched_ids), 'granted': granted})


@app.post('/api/bindings/<int:bid>/set-remaining')
def set_remaining(bid):
    """修改妹妹全局剩余奖励周数；当前绑定只保存调整差额，历史消耗不清零"""
    data = request.get_json(force=True)
    try:
        remaining = int(data.get('remaining'))
    except (TypeError, ValueError):
        return err('remaining 必须是 0~4 的整数')
    if not 0 <= remaining <= REWARD_WINDOW_WEEKS:
        return err(f'remaining 必须在 0~{REWARD_WINDOW_WEEKS} 之间')
    conn = get_db()
    b = conn.execute('SELECT * FROM bindings WHERE id=?', (bid,)).fetchone()
    if not b or b['unbound_at'] is not None:
        conn.close()
        return err('绑定不存在或已解绑', 404)
    _, _, status, consumed = binding_reward_context(conn, b)
    if status != 'in_window':
        conn.close()
        return err('只能修改窗口内的绑定（未开始/已结束不可改）', 409)
    other_consumed = consumed - (b['weeks_consumed'] or 0)
    available = max(REWARD_WINDOW_WEEKS - other_consumed, 0)
    if remaining > available:
        conn.close()
        return err(f'历史绑定已累计消耗 {other_consumed} 周，当前最多只能设置剩余 {available} 周', 409)
    current_consumed = available - remaining
    conn.execute('UPDATE bindings SET weeks_consumed=? WHERE id=?', (current_consumed, bid))
    conn.commit()
    conn.close()
    return ok({'weeks_consumed': current_consumed, 'weeks_left': remaining,
               'total_weeks_consumed': other_consumed + current_consumed})


# ────────────────────────────────────────────── 操作日志查看

@app.get('/api/operations')
def list_operations():
    try:
        limit = min(int(request.args.get('limit', 50)), 200)
    except (TypeError, ValueError):
        limit = 50
    conn = get_db()
    rows = conn.execute(
        'SELECT * FROM operation_log ORDER BY id DESC LIMIT ?', (limit,)).fetchall()
    conn.close()
    return ok({'items': rows_to_dicts(rows)})


# ────────────────────────────── 首页海报管理

def _banner_items(conn, only_enabled=False):
    where = 'WHERE enabled=1' if only_enabled else ''
    return rows_to_dicts(conn.execute(
        f'SELECT * FROM home_banners {where} ORDER BY sort,id').fetchall())


@app.get('/api/portal/banners')
def portal_banners():
    conn = get_db()
    items = _banner_items(conn, only_enabled=True)
    conn.close()
    return ok({'items': items})


@app.get('/api/admin/banners')
def admin_banners():
    conn = get_db()
    items = _banner_items(conn)
    conn.close()
    return ok({'items': items})


@app.post('/api/admin/banners/upload')
def upload_banner():
    file = request.files.get('file')
    if not file or not file.filename:
        return err('请选择图片')
    ext = os.path.splitext(file.filename)[1].lower()
    if ext not in ('.png', '.jpg', '.jpeg', '.webp', '.gif'):
        return err('仅支持 PNG、JPG、WebP 或 GIF 图片')
    content = file.read(5 * 1024 * 1024 + 1)
    if len(content) > 5 * 1024 * 1024:
        return err('海报图片不能超过 5MB')
    directory = os.path.join(PROJECT_ROOT, 'data', 'banner_uploads')
    os.makedirs(directory, exist_ok=True)
    filename = f'{datetime.now():%Y%m%d%H%M%S}-{uuid.uuid4().hex[:8]}{ext}'
    with open(os.path.join(directory, filename), 'wb') as f:
        f.write(content)
    return ok({'path': f'/media/banners/{filename}'})


@app.get('/media/banners/<path:filename>')
def serve_banner_upload(filename):
    return send_from_directory(os.path.join(PROJECT_ROOT, 'data', 'banner_uploads'), filename)


@app.post('/api/admin/banners')


@app.post('/api/admin/banners')
def create_banner():
    data = request.get_json(force=True, silent=True) or {}
    title = str(data.get('title', '') or '').strip()
    image_path = str(data.get('image_path', '') or '').strip()
    if not title or not image_path:
        return err('标题和图片不能为空')
    conn = get_db()
    sort = conn.execute('SELECT COALESCE(MAX(sort), 0) + 10 FROM home_banners').fetchone()[0]
    cur = conn.execute('''INSERT INTO home_banners (title, subtitle, image_path, action, sort, enabled)
                       VALUES (?, ?, ?, ?, ?, 1)''',
                       (title, str(data.get('subtitle', '') or ''), image_path,
                        'modal' if data.get('action') == 'modal' else 'none', sort))
    conn.commit()
    conn.close()
    log_operation('admin', None, 'banner_create', 'banner', None, None, f'新增首页海报：{title}')
    return ok({'id': cur.lastrowid})


@app.put('/api/admin/banners/reorder')
def reorder_banners():
    data = request.get_json(force=True, silent=True) or {}
    try:
        ids = [int(x) for x in data.get('ids', [])]
    except (TypeError, ValueError):
        return err('排序 ID 必须是数字')
    if not ids:
        return err('排序列表不能为空')
    conn = get_db()
    for index, banner_id in enumerate(ids, 1):
        conn.execute('UPDATE home_banners SET sort=?, updated_at=CURRENT_TIMESTAMP WHERE id=?',
                     (index * 10, banner_id))
    conn.commit()
    conn.close()
    return ok()


@app.put('/api/admin/banners/<int:bid>')
def update_banner(bid):
    data = request.get_json(force=True, silent=True) or {}
    conn = get_db()
    existing = conn.execute('SELECT * FROM home_banners WHERE id=?', (bid,)).fetchone()
    if not existing:
        conn.close()
        return err('海报不存在', 404)
    title = str(data.get('title', existing['title']) or '').strip()
    image_path = str(data.get('image_path', existing['image_path']) or '').strip()
    if not title or not image_path:
        conn.close()
        return err('标题和图片不能为空')
    conn.execute('''UPDATE home_banners SET title=?, subtitle=?, image_path=?, action=?,
                   enabled=?, updated_at=CURRENT_TIMESTAMP WHERE id=?''',
                 (title, str(data.get('subtitle', existing['subtitle']) or ''), image_path,
                  'modal' if data.get('action', existing['action']) == 'modal' else 'none',
                  1 if data.get('enabled', bool(existing['enabled'])) else 0, bid))
    conn.commit()
    conn.close()
    return ok()


@app.delete('/api/admin/banners/<int:bid>')
def delete_banner(bid):
    conn = get_db()
    existing = conn.execute('SELECT title FROM home_banners WHERE id=?', (bid,)).fetchone()
    if not existing:
        conn.close()
        return err('海报不存在', 404)
    conn.execute('DELETE FROM home_banners WHERE id=?', (bid,))
    conn.commit()
    conn.close()
    log_operation('admin', None, 'banner_delete', 'banner', None, None,
                  f'删除首页海报：{existing["title"]}')
    return ok()


# ────────────────────────────────────────────── 数据看板

def _local_date(utc_str):
    return (_parse_ts(utc_str) + timedelta(hours=8)).date()


def _week_monday(d):
    return d - timedelta(days=d.weekday())


def _post_graduation_metrics(conn, today):
    """培训师毕业后自然周指标；未同步周只记缺口，不进入留存率分母。"""
    graduates = get_trainer_graduates(conn)
    if not graduates:
        return {
            'total': 0, 'tracked_total': 0, 'latest_week': None,
            'week1': None, 'week4': None, 'production_week1': None,
        }
    uids = [g['uid'] for g in graduates]
    marks = ','.join('?' * len(uids))
    weekly_rows = conn.execute(
        f'SELECT uid, week_start, schedule_days, revenue, queried_at FROM member_weekly WHERE uid IN ({marks})',
        uids).fetchall()
    weekly_map = {(r['uid'], r['week_start']): r for r in weekly_rows}
    current_monday = _week_monday(today)

    def week_stats(offset, production=False):
        retained = achieved = 0
        matured = []
        for g in graduates:
            week_start = g['grad_date'] + timedelta(weeks=offset)
            if week_start <= current_monday:
                matured.append((g, week_start))
        tracked = 0
        for g, week_start in matured:
            row = weekly_map.get((g['uid'], week_start.strftime('%Y-%m-%d')))
            if not row:
                continue
            tracked += 1
            if (row['schedule_days'] or 0) > 0:
                retained += 1
            if float(row['revenue'] or 0) >= 1344:
                achieved += 1
        numerator = achieved if production else retained
        return {
            'cohort': len(matured), 'tracked': tracked, 'missing': len(matured) - tracked,
            'retained': retained, 'left': tracked - retained, 'achieved': achieved,
            'rate': round(numerator / tracked * 100, 1) if tracked else None,
        }

    return {
        'total': len(graduates),
        'tracked_total': len({r['uid'] for r in weekly_rows}),
        'latest_week': max((r['week_start'] for r in weekly_rows), default=None),
        'latest_queried_at': max((r['queried_at'] or '' for r in weekly_rows), default='') or None,
        'week1': week_stats(0),
        'week4': week_stats(3),
        'production_week1': week_stats(0, production=True),
    }


def _dashboard_ecology(conn):
    rows = conn.execute('''SELECT e.* FROM ecology_weekly e
                           WHERE e.uid IN (
                               SELECT t.uid FROM bindings b
                               JOIN trainees t ON t.id=b.trainee_id
                               WHERE b.bind_type='trainer' AND b.unbound_at IS NULL
                           )
                           ORDER BY e.uid, e.week_start DESC''').fetchall()
    grouped = {}
    for row in rows:
        if len(grouped.setdefault(row['uid'], [])) < 4:
            grouped[row['uid']].append(row)
    latest = [history[0] for history in grouped.values() if history]
    scored = [row for row in latest if row['score'] is not None]
    compared = []
    negative_hints = {'主持不活跃', '承接转化差', '邀请码闲置', '队长互刷多'}
    for uid, history in grouped.items():
        current = history[0]
        previous = history[1] if len(history) > 1 else None
        scored_history = [row for row in history if row['score'] is not None]
        delta = (round(current['score'] - previous['score'], 1)
                 if current['score'] is not None and previous and previous['score'] is not None else None)
        progress_delta = (round(scored_history[0]['score'] - scored_history[-1]['score'], 1)
                          if len(scored_history) >= 2 else None)
        maintenance = []
        for row in history:
            if row['score'] is None:
                continue
            try:
                raw = json.loads(row['raw_json']) if row['raw_json'] else {}
            except Exception:
                raw = {}
            maintenance.append(round((row['maintain_score'] or 0) + (raw.get('bonusKeep') or 0), 1))
        maintenance_delta = round(maintenance[0] - maintenance[-1], 1) if len(maintenance) >= 2 else None
        active_weeks = sum(1 for row in history if row['score'] is not None and (row['active_hall'] or 0) > 0)
        stable = len(history) >= 2 and active_weeks == len(history)
        try:
            hints = json.loads(current['hints_json']) if current['hints_json'] else []
        except Exception:
            hints = []
        reasons = []
        if current['score'] is None:
            reasons.append('本周未评分')
        if len(scored_history) >= 3 and scored_history[0]['score'] < scored_history[1]['score'] < scored_history[2]['score']:
            reasons.append('连续两周下降')
        if previous and (current['active_hall'] or 0) <= 0 and (previous['active_hall'] or 0) > 0:
            reasons.append('活跃中断')
        reasons.extend(hint for hint in hints if hint in negative_hints)
        compared.append({
            'uid': uid, 'nickname': current['nickname'], 'hall_name': current['hall_name'],
            'eco_grade': current['eco_grade'], 'score': current['score'], 'delta': delta,
            'progress_delta': progress_delta, 'maintenance_delta': maintenance_delta,
            'active_weeks': active_weeks, 'stable': stable, 'reasons': reasons,
        })
    grades = {}
    for row in latest:
        grade = row['eco_grade'] or '未评分'
        grades[grade] = grades.get(grade, 0) + 1
    top = sorted([row for row in compared if row['score'] is not None], key=lambda x: x['score'], reverse=True)[:5]
    declines = sorted([row for row in compared if row['delta'] is not None and row['delta'] < 0],
                      key=lambda x: x['delta'])[:5]
    progress = sorted([row for row in compared if row['progress_delta'] is not None and row['progress_delta'] > 0],
                      key=lambda x: x['progress_delta'], reverse=True)[:5]
    maintenance = sorted([row for row in compared if row['maintenance_delta'] is not None and row['maintenance_delta'] > 0],
                         key=lambda x: x['maintenance_delta'], reverse=True)[:5]
    warnings = sorted([row for row in compared if row['reasons']], key=lambda x: len(x['reasons']), reverse=True)[:5]
    comparable = [row for row in compared if row['progress_delta'] is not None]
    return {
        'scope': 'active_trainees',
        'latest_week': max((row['week_start'] for row in latest), default=None),
        'total': len(latest), 'scored': len(scored), 'unscored': len(latest) - len(scored),
        'average': round(sum(row['score'] for row in scored) / len(scored), 1) if scored else None,
        'excellent': grades.get('S', 0) + grades.get('S+', 0), 'grades': grades,
        'improving': sum(1 for row in compared if row['delta'] is not None and row['delta'] > 0),
        'declining': sum(1 for row in compared if row['delta'] is not None and row['delta'] < 0),
        'progress_count': len(progress), 'comparable': len(comparable),
        'progress_rate': round(sum(1 for row in compared if row['progress_delta'] is not None and row['progress_delta'] > 0)
                               / len(comparable) * 100, 1) if comparable else None,
        'stable': sum(1 for row in compared if row['stable']),
        'stable_rate': round(sum(1 for row in compared if row['stable']) / len(compared) * 100, 1) if compared else None,
        'maintenance_improved': sum(1 for row in compared if row['maintenance_delta'] is not None and row['maintenance_delta'] > 0),
        'warning_count': sum(1 for row in compared if row['reasons']),
        'top': top, 'declines': declines, 'progress': progress, 'maintenance': maintenance, 'warnings': warnings,
    }


@app.get('/api/dashboard/summary')
def dashboard_summary():
    conn = get_db()
    bindings = conn.execute(
        '''SELECT b.bind_type, b.bound_at, b.unbound_at, b.note, t.uid AS trainee_uid,
                  CASE WHEN b.bind_type='trainer' THEN
                      (SELECT MIN(h.bound_at) FROM bindings h
                       WHERE h.trainee_id=b.trainee_id AND h.bind_type='trainer')
                       ELSE b.bound_at END AS reward_anchor_at
           FROM bindings b JOIN trainees t ON t.id=b.trainee_id''').fetchall()
    conn.close()

    # 周选择：week=YYYY-MM-DD（该周任意一天），默认本周
    today = datetime.now().date()
    try:
        anchor = datetime.strptime(request.args.get('week', ''), '%Y-%m-%d').date()
    except (TypeError, ValueError):
        anchor = today
    this_monday = _week_monday(anchor)
    trend_anchor = _week_monday(today)
    weeks = [trend_anchor - timedelta(weeks=i) for i in range(7, -1, -1)]  # 近 8 周（含本周）
    weekly = {w: {'bound': 0, 'unbound': 0} for w in weeks}

    active_trainer = active_sister = 0
    reasons = {}
    reasons_week = {}
    sel_bound = sel_unbound = 0
    cohort_retained = cohort_dissolved = 0
    dissolved_reasons = {}
    dissolved_uids = set()
    cutoff = today - timedelta(days=28)
    for b in bindings:
        bd = _local_date(b['bound_at'])
        reward_day = _local_date(b['reward_anchor_at'])
        w = _week_monday(bd)
        if w in weekly:
            weekly[w]['bound'] += 1
        if w == this_monday:
            sel_bound += 1
        ud = _local_date(b['unbound_at']) if b['unbound_at'] else None
        if ud is None:
            if b['bind_type'] == 'sister':
                active_sister += 1
            else:
                active_trainer += 1
        else:
            uw = _week_monday(ud)
            if uw in weekly:
                weekly[uw]['unbound'] += 1
            if uw == this_monday:
                sel_unbound += 1
        # 4 周留存/解散按首次绑定观察，换绑不重置起点
        if b['bind_type'] == 'trainer' and reward_day <= cutoff:
            if ud is None or (ud - reward_day).days >= 28:
                cohort_retained += 1
            else:
                cohort_dissolved += 1
                dissolved_uids.add(b['trainee_uid'])
        if ud is None:
            continue
        # 解散原因归类（从备注解析）
        note = b['note'] or ''
        if '自动解散：4周带教周期' in note:
            reason = '自动解散（4周周期结束）'
        elif '系统判定解散：留存字段为空' in note:
            reason = '妹妹未留存（系统）'
        elif '系统判定解散：培训师未留存' in note:
            reason = '培训师未留存（系统）'
        elif '系统判定解散：姐姐未留存' in note:
            reason = '姐姐未留存（系统）'
        elif '人工确认解散' in note:
            reason = '人工确认解散'
        else:
            reason = '手动解绑'
        reasons[reason] = reasons.get(reason, 0) + 1
        # 4 周解散样本（仅培训师）单独按原因归类
        if b['bind_type'] == 'trainer' and reward_day <= cutoff and (ud - reward_day).days < 28:
            dissolved_reasons[reason] = dissolved_reasons.get(reason, 0) + 1
        if uw == this_monday:
            reasons_week[reason] = reasons_week.get(reason, 0) + 1

    # 逐周 4 周留存率（仅培训师）：历史周以该周周日为观察日，当前周以今天为观察日（与卡片口径一致）
    retention_weekly = []
    for w in weeks:
        ref = min(w + timedelta(days=6), today)
        cutoff_w = ref - timedelta(days=28)
        rw = dw = 0
        for b in bindings:
            if b['bind_type'] != 'trainer':
                continue
            reward_day = _local_date(b['reward_anchor_at'])
            if reward_day > cutoff_w:
                continue
            ud = _local_date(b['unbound_at']) if b['unbound_at'] else None
            if ud is None or (ud - reward_day).days >= 28:
                rw += 1
            else:
                dw += 1
        total_w = rw + dw
        retention_weekly.append({
            'week_start': f'{w:%m-%d}',
            'label': f'{w:%m-%d}~{w + timedelta(days=6):%m-%d}',
            'cohort': total_w,
            'retained': rw, 'dissolved': dw,
            'rate': round(rw / total_w * 100, 1) if total_w else None,
        })

    conn = get_db()
    pending_rewards = conn.execute(
        "SELECT COUNT(*) FROM reward_grants WHERE status='pending'").fetchone()[0]
    granted_rewards = conn.execute(
        "SELECT COUNT(*) FROM reward_grants WHERE status='granted'").fetchone()[0]
    # 解绑后仍留在平台的妹妹：全部已解绑 UID ∩ 最近一次查询判定留存
    unbound_uids = {r[0] for r in conn.execute(
        '''SELECT DISTINCT t.uid FROM bindings b JOIN trainees t ON t.id=b.trainee_id
           WHERE b.unbound_at IS NOT NULL''').fetchall()}
    latest = conn.execute(
        '''SELECT trainee_uid, last_retained FROM trainee_level_monthly
           WHERE (trainee_uid, last_queried_at) IN
             (SELECT trainee_uid, MAX(last_queried_at) FROM trainee_level_monthly GROUP BY trainee_uid)''').fetchall()
    retained_uids = {r['trainee_uid'] for r in latest if r['last_retained']}
    unbound_retained = len(unbound_uids & retained_uids)
    # 4 周解散样本的「解散但留存 / 解散未留存」拆解
    dissolved_retained = len(dissolved_uids & retained_uids)
    dissolved_left = len(dissolved_uids) - dissolved_retained
    post_graduation = _post_graduation_metrics(conn, today)
    ecology = _dashboard_ecology(conn)
    conn.close()

    cohort = cohort_retained + cohort_dissolved
    retention_rate = round(cohort_retained / cohort * 100, 1) if cohort else 0.0
    dissolution_rate = round(cohort_dissolved / cohort * 100, 1) if cohort else 0.0

    return ok({
        'this_week': {
            'bound': sel_bound,
            'unbound': sel_unbound,
            'label': f'{this_monday:%m-%d} ~ {this_monday + timedelta(days=6):%m-%d}',
        },
        'active': {'trainer': active_trainer, 'sister': active_sister,
                   'total': active_trainer + active_sister},
        'weekly': [{
            'week_start': f'{w:%m-%d}',
            'label': f'{w:%m-%d}~{w + timedelta(days=6):%m-%d}',
            'bound': weekly[w]['bound'], 'unbound': weekly[w]['unbound'],
        } for w in weeks],
        'dissolve_reasons': [{'reason': k, 'count': v} for k, v in
                             sorted(reasons.items(), key=lambda x: -x[1])],
        'dissolve_reasons_week': [{'reason': k, 'count': v} for k, v in
                                  sorted(reasons_week.items(), key=lambda x: -x[1])],
        'retention_4w': {
            'cohort': cohort, 'retained': cohort_retained, 'dissolved': cohort_dissolved,
            'retention_rate': retention_rate, 'dissolution_rate': dissolution_rate,
            'dissolved_reasons': [{'reason': k, 'count': v} for k, v in
                                  sorted(dissolved_reasons.items(), key=lambda x: -x[1])],
            'dissolved_retention': {
                'retained': dissolved_retained, 'left': dissolved_left,
                'rate': round(dissolved_retained / len(dissolved_uids) * 100, 1) if dissolved_uids else 0.0,
            },
        },
        'unbound_retention': {
            'total': len(unbound_uids), 'retained': unbound_retained,
            'rate': round(unbound_retained / len(unbound_uids) * 100, 1) if unbound_uids else 0.0,
        },
        'rewards': {'pending': pending_rewards, 'granted': granted_rewards},
        'retention_4w_weekly': retention_weekly,
        'post_graduation': post_graduation,
        'ecology': ecology,
    })


# ────────────────────────────────────────────── 档案与绑定列表导出（XLSX）

def _xlsx_response(filename, sheet_name, headers, rows, widths, text_columns=()):
    from io import BytesIO
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    ws = wb.active
    ws.title = sheet_name
    ws.append(headers)
    for row in rows:
        ws.append(row)
    for cell in ws[1]:
        cell.fill = PatternFill('solid', fgColor='27233A')
        cell.font = Font(color='FFFFFF', bold=True)
        cell.alignment = Alignment(horizontal='center', vertical='center')
    ws.row_dimensions[1].height = 24
    ws.freeze_panes = 'A2'
    ws.auto_filter.ref = f'A1:{get_column_letter(len(headers))}{ws.max_row}'
    for idx, width in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(idx)].width = width
    for col in text_columns:
        for row_idx in range(2, ws.max_row + 1):
            ws.cell(row=row_idx, column=col).number_format = '@'
    for row in ws.iter_rows(min_row=2):
        for cell in row:
            cell.alignment = Alignment(vertical='center')
    buf = BytesIO()
    wb.save(buf)
    wb.close()
    buf.seek(0)
    return send_file(buf, as_attachment=True, download_name=filename,
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


def _export_stamp():
    return datetime.now().strftime('%Y%m%d_%H%M%S')


@app.get('/api/export/trainers')
def export_trainers():
    kw = request.args.get('kw', '').strip()
    where = "WHERE role='trainer'"
    params = []
    if kw:
        where += ' AND (uid LIKE ? OR nickname LIKE ?)'
        params += [f'%{kw}%', f'%{kw}%']
    conn = get_db()
    rows = conn.execute(
        f'SELECT * FROM trainers {where} ORDER BY id DESC', params).fetchall()
    counts = dict(conn.execute(
        "SELECT trainer_id, COUNT(*) FROM bindings WHERE unbound_at IS NULL AND bind_type='trainer' GROUP BY trainer_id"
    ).fetchall())
    bound_rows = conn.execute(
        '''SELECT b.trainer_id, t.uid FROM bindings b
           JOIN trainees t ON t.id = b.trainee_id
           WHERE b.unbound_at IS NULL AND b.bind_type='trainer' ''').fetchall()
    levels = get_effective_levels(conn, [r['uid'] for r in bound_rows])
    extras = {}
    for r in bound_rows:
        lv = levels.get(r['uid'])
        extras[r['trainer_id']] = extras.get(r['trainer_id'], 0) + slot_plus(lv['best_rank'] if lv else 0)
    conn.close()
    output = []
    for r in rows:
        output.append([
            r['uid'], r['nickname'], r['hall_name'] or '',
            '活跃' if r['status'] == 'active' else '退出',
            counts.get(r['id'], 0), min(r['base_slots'] + extras.get(r['id'], 0), SLOT_CAP),
            r['note'] or '',
        ])
    return _xlsx_response(
        f'培训师档案_{_export_stamp()}.xlsx', '培训师档案',
        ['UID', '昵称', '大厅', '状态', '已用名额', '总名额', '备注'],
        output, [16, 22, 24, 10, 12, 12, 32], text_columns=(1,))


@app.get('/api/export/trainees')
def export_trainees():
    kw = request.args.get('kw', '').strip()
    status = request.args.get('status', '').strip()
    if status and status not in TRAINEE_STATUSES:
        return err('status 必须是 active / inactive')
    where = 'WHERE 1=1'
    params = []
    if kw:
        where += ' AND (uid LIKE ? OR nickname LIKE ?)'
        params += [f'%{kw}%', f'%{kw}%']
    if status:
        where += ' AND status = ?'
        params.append(status)
    conn = get_db()
    rows = conn.execute(
        f'SELECT * FROM trainees {where} ORDER BY id DESC', params).fetchall()
    bound_rows = conn.execute(
        '''SELECT b.trainee_id, b.bind_type, tr.nickname AS side_nickname, tr.uid AS side_uid
           FROM bindings b JOIN trainers tr ON tr.id = b.trainer_id
           WHERE b.unbound_at IS NULL''').fetchall()
    conn.close()
    bound = {}
    for r in bound_rows:
        bound.setdefault(r['trainee_id'], {})[r['bind_type']] = r
    output = []
    for r in rows:
        current = bound.get(r['id'], {})
        trainer = current.get('trainer')
        sister = current.get('sister')
        output.append([
            r['uid'], r['nickname'], r['hall_name'] or '',
            '活跃' if r['status'] == 'active' else '退出',
            trainer['side_nickname'] if trainer else '', trainer['side_uid'] if trainer else '',
            sister['side_nickname'] if sister else '', sister['side_uid'] if sister else '',
            r['note'] or '',
        ])
    return _xlsx_response(
        f'妹妹档案_{_export_stamp()}.xlsx', '妹妹档案',
        ['UID', '昵称', '大厅', '状态', '培训师昵称', '培训师UID', '姐妹团姐姐昵称', '姐妹团姐姐UID', '备注'],
        output, [16, 22, 24, 10, 22, 16, 22, 16, 32], text_columns=(1, 6, 8))


@app.get('/api/export/bindings')
def export_bindings():
    active = request.args.get('active', '1') != '0'
    bind_type = request.args.get('bind_type', '').strip()
    if bind_type and bind_type not in BIND_TYPES:
        return err('bind_type 必须是 trainer / sister')
    kw = request.args.get('kw', '').strip()
    where = 'WHERE b.unbound_at IS NULL' if active else 'WHERE b.unbound_at IS NOT NULL'
    params = []
    if bind_type:
        where += ' AND b.bind_type = ?'
        params.append(bind_type)
    if kw:
        where += ''' AND (tr.nickname LIKE ? OR te.nickname LIKE ?
                         OR tr.uid LIKE ? OR te.uid LIKE ?)'''
        params += [f'%{kw}%'] * 4
    conn = get_db()
    rows = conn.execute(
        f'''SELECT b.id, b.bind_type, b.trainee_id, b.bound_at, b.unbound_at, b.note, b.weeks_consumed,
                   tr.uid AS trainer_uid, tr.nickname AS trainer_nickname,
                   te.uid AS trainee_uid, te.nickname AS trainee_nickname, te.hall_name, te.protection_end
            FROM bindings b
            JOIN trainers tr ON tr.id = b.trainer_id
            JOIN trainees te ON te.id = b.trainee_id
            {where} ORDER BY b.id DESC''', params).fetchall()
    retained_map = {r['trainee_uid']: r['last_retained'] for r in conn.execute(
        'SELECT trainee_uid, last_retained FROM trainee_level_monthly WHERE month=?', (_current_month(),)).fetchall()}
    output = []
    window_labels = {'in_window': '进行中', 'not_started': '未开始', 'expired': '已结束'}
    for r in rows:
        start, end, window_status, consumed = binding_reward_context(conn, r)
        weeks_left = reward_weeks_left(window_status, consumed)
        retained = retained_map.get(r['trainee_uid'])
        output.append([
            BIND_TYPES.get(r['bind_type'], r['bind_type']), r['trainer_nickname'], r['trainer_uid'],
            r['trainee_nickname'], r['trainee_uid'], r['hall_name'] or '',
            '当前生效' if active else '已解绑', r['protection_end'] or '',
            '未查询' if retained is None else ('留存' if retained else '活跃待观察'),
            r['bound_at'], start.strftime('%Y-%m-%d'), end.strftime('%Y-%m-%d'),
            window_labels.get(window_status, window_status), weeks_left, r['unbound_at'] or '', r['note'] or '',
        ])
    conn.close()
    scope = '当前生效' if active else '历史记录'
    return _xlsx_response(
        f'绑定列表_{scope}_{_export_stamp()}.xlsx', scope,
        ['类型', '培训师/姐姐昵称', '培训师/姐姐UID', '妹妹昵称', '妹妹UID', '大厅', '绑定状态',
         '保护期结束', '留存', '绑定时间', '奖励开始日期', '结束日期', '奖励窗口状态', '剩余奖励周数', '解绑时间', '备注'],
        output, [14, 22, 18, 22, 16, 24, 12, 16, 12, 20, 16, 16, 14, 14, 20, 32], text_columns=(3, 5))


# ────────────────────────────────────────────── 周奖励导出（XLSX）

# 导出金额口径（与参考文件一致）：任务奖固定 12.8（周任务≥6次且当周铜牌及以上）；等级奖按牌子
TASK_REWARD_MIN = 6
TASK_REWARD_AMOUNT = 12.8
LEVEL_REWARD = {'初级银牌': 12.8, '银牌': 23.3, '金牌': 52.0, '王牌': 131.4}


def _reward_row(binding):
    return {
        'binding_id': binding['id'], 'side_uid': str(binding['side_uid']),
        'side_nickname': binding['side_nickname'], 'trainee_uid': str(binding['trainee_uid']),
        'trainee_nickname': binding['trainee_nickname'], 'hall': binding['hall_name'] or '',
        'tasks': 0, 'task_reward': '无', 'revenue': 0, 'level': '', 'level_reward': '无',
        'error': '',
    }


def _reward_bindings(bind_type):
    conn = get_db()
    all_bindings = conn.execute(
        '''SELECT b.id, b.bind_type, b.trainee_id, b.bound_at, b.weeks_consumed,
                  tr.uid AS side_uid, tr.nickname AS side_nickname,
                  te.uid AS trainee_uid, te.nickname AS trainee_nickname, te.hall_name
           FROM bindings b
           JOIN trainers tr ON tr.id = b.trainer_id
           JOIN trainees te ON te.id = b.trainee_id
           WHERE b.bind_type=? AND b.unbound_at IS NULL
           ORDER BY b.bound_at''', (bind_type,)).fetchall()
    eligible = []
    for b in all_bindings:
        _, _, status, consumed = binding_reward_context(conn, b)
        if status == 'in_window' and consumed < REWARD_WINDOW_WEEKS:
            eligible.append(b)
    conn.close()
    return eligible


def collect_reward_rows(bind_type, date_text):
    """任务次数/流水取所选日期的上一周，牌子取当周；失败人员保留在预览中。"""
    d = datetime.strptime(date_text, '%Y-%m-%d')
    this_monday = d - timedelta(days=d.weekday())
    last_monday = this_monday - timedelta(days=7)
    fmt = '%Y-%m-%d'
    this_range = (this_monday.strftime(fmt), (this_monday + timedelta(days=6)).strftime(fmt))
    last_range = (last_monday.strftime(fmt), (last_monday + timedelta(days=6)).strftime(fmt))
    bindings = _reward_bindings(bind_type)
    crawler = UIDCrawler()
    healed = False
    side_cache = {}
    rows, errors = [], []
    for i, b in enumerate(bindings):
        if i:
            time.sleep(0.6)
        item = _reward_row(b)
        side_label = '姐姐' if bind_type == 'sister' else '培训师'
        conn = get_db()
        stored_retained = side_retained(conn, b['side_uid'])
        conn.close()
        if stored_retained == 0:
            item['error'] = f'{side_label}未留存，暂停发放'
            errors.append(f"{b['trainee_nickname']}({b['trainee_uid']}): {item['error']}")
            rows.append(item)
            continue
        try:
            cur = crawler.query(b['trainee_uid'], 'game', *this_range)
            last = crawler.query(b['trainee_uid'], 'game', *last_range)
            if b['side_uid'] not in side_cache:
                side_cache[b['side_uid']] = crawler.query(b['side_uid'], 'game', *this_range)
        except CookieExpiredError:
            if healed:
                error = f'导出到第 {i + 1} 行时 Cookie 再次过期'
                item['error'] = error
                errors.append(f"{b['trainee_nickname']}({b['trainee_uid']}): {error}")
                rows.append(item)
                continue
            healed = True
            try:
                _heal_uid_cookie()
                crawler = UIDCrawler()
                cur = crawler.query(b['trainee_uid'], 'game', *this_range)
                last = crawler.query(b['trainee_uid'], 'game', *last_range)
                if b['side_uid'] not in side_cache:
                    side_cache[b['side_uid']] = crawler.query(b['side_uid'], 'game', *this_range)
            except Exception as e:
                item['error'] = f'自动重登后查询仍失败: {e}'
                errors.append(f"{b['trainee_nickname']}({b['trainee_uid']}): {e}")
                rows.append(item)
                continue
        except Exception as e:
            item['error'] = str(e)
            errors.append(f"{b['trainee_nickname']}({b['trainee_uid']}): {e}")
            rows.append(item)
            continue

        sc = side_cache.get(b['side_uid'])
        if sc and sc.get('found'):
            conn = get_db()
            record_trainee_query(conn, b['side_uid'], sc, side=True)
            conn.close()
        level = (cur.get('week_level') or '').strip() if cur.get('found') else ''
        tasks = int(last.get('daily_task_count') or 0) if last.get('found') else 0
        revenue = float(last.get('week_revenue') or 0) if last.get('found') else 0
        hall = (cur.get('schedule_hall') or cur.get('auth_hall')
                or last.get('schedule_hall') or last.get('auth_hall') or b['hall_name'] or '')
        item.update({'level': level, 'tasks': tasks, 'revenue': revenue, 'hall': hall})
        if not sc or not sc.get('found'):
            item['error'] = f'{side_label}留存信息未确认，暂停发放'
            errors.append(f"{b['trainee_nickname']}({b['trainee_uid']}): {item['error']}")
        elif judge_side_retained(sc) is False:
            item['error'] = f'{side_label}未留存，暂停发放'
            errors.append(f"{b['trainee_nickname']}({b['trainee_uid']}): {item['error']}")
        else:
            item['task_reward'] = TASK_REWARD_AMOUNT if tasks >= TASK_REWARD_MIN and level_rank(level) >= 1 else '无'
            item['level_reward'] = LEVEL_REWARD.get(level, '无')
        rows.append(item)
    return rows, errors, d


def _edited_reward_row(row, allowed_ids):
    try:
        binding_id = int(row.get('binding_id'))
    except (TypeError, ValueError):
        raise ValueError('预览行缺少绑定 ID')
    if binding_id not in allowed_ids:
        raise ValueError(f'绑定 ID {binding_id} 已不在当前奖励范围内')
    side_uid = str(row.get('side_uid', '')).strip()
    trainee_uid = str(row.get('trainee_uid', '')).strip()
    if not side_uid.isdigit() or not trainee_uid.isdigit():
        raise ValueError(f'绑定 ID {binding_id} 的 UID 必须为数字')
    try:
        tasks = int(row.get('tasks', 0))
        revenue = float(row.get('revenue', 0))
        if tasks < 0 or revenue < 0:
            raise ValueError
    except (TypeError, ValueError):
        raise ValueError(f'绑定 ID {binding_id} 的任务次数或流水格式不正确')
    rewards = []
    for key in ('task_reward', 'level_reward'):
        value = row.get(key, '无')
        if value in (None, '', '无'):
            rewards.append('无')
            continue
        try:
            amount = float(value)
        except (TypeError, ValueError):
            raise ValueError(f'绑定 ID {binding_id} 的奖励金额格式不正确')
        if amount < 0:
            raise ValueError(f'绑定 ID {binding_id} 的奖励金额不能为负数')
        rewards.append(amount)
    return {
        'binding_id': binding_id, 'side_uid': side_uid,
        'side_nickname': str(row.get('side_nickname', '')).strip()[:100],
        'trainee_uid': trainee_uid,
        'trainee_nickname': str(row.get('trainee_nickname', '')).strip()[:100],
        'hall': str(row.get('hall', '')).strip()[:200], 'tasks': tasks,
        'task_reward': rewards[0], 'revenue': revenue,
        'level': str(row.get('level', '')).strip()[:50], 'level_reward': rewards[1], 'error': '',
    }


def _save_reward_draft(bind_type, date_text, rows):
    allowed_ids = {b['id'] for b in _reward_bindings(bind_type)}
    clean_rows = []
    for row in rows:
        clean = _edited_reward_row(row, allowed_ids)
        clean['error'] = str(row.get('error') or '')
        clean_rows.append(clean)
    conn = get_db()
    conn.execute('''INSERT INTO reward_preview_drafts (bind_type,date_text,rows_json,updated_at)
                    VALUES (?,?,?,CURRENT_TIMESTAMP)
                    ON CONFLICT(bind_type,date_text) DO UPDATE SET
                    rows_json=excluded.rows_json, updated_at=CURRENT_TIMESTAMP''',
                 (bind_type, date_text, json.dumps(clean_rows, ensure_ascii=False)))
    conn.commit()
    conn.close()


def _reward_draft_response(bind_type, date_text=''):
    conn = get_db()
    if date_text and bind_type:
        row = conn.execute('SELECT * FROM reward_preview_drafts WHERE bind_type=? AND date_text=?',
                           (bind_type, date_text)).fetchone()
    elif bind_type:
        row = conn.execute('''SELECT * FROM reward_preview_drafts WHERE bind_type=?
                              ORDER BY updated_at DESC LIMIT 1''', (bind_type,)).fetchone()
    else:
        row = conn.execute('SELECT * FROM reward_preview_drafts ORDER BY updated_at DESC LIMIT 1').fetchone()
    conn.close()
    if not row:
        return ok({'items': [], 'errors': [], 'date': date_text, 'total': 0, 'failed': 0, 'draft': False})
    rows = json.loads(row['rows_json'])
    errors = [item['error'] for item in rows if item.get('error')]
    return ok({'items': rows, 'errors': errors, 'date': row['date_text'],
               'bind_type': row['bind_type'], 'total': len(rows), 'failed': len(errors),
               'draft': True, 'updated_at': row['updated_at']})


@app.get('/api/rewards/draft')
def reward_draft():
    bind_type = request.args.get('bind_type', '')
    if bind_type and bind_type not in BIND_TYPES:
        return err('bind_type 必须是 trainer / sister')
    return _reward_draft_response(bind_type, request.args.get('date', '').strip())


@app.put('/api/rewards/draft')
def reward_draft_save():
    data = request.get_json(force=True, silent=True) or {}
    bind_type = data.get('bind_type', 'trainer')
    date_text = str(data.get('date', '')).strip()
    if bind_type not in BIND_TYPES:
        return err('bind_type 必须是 trainer / sister')
    try:
        datetime.strptime(date_text, '%Y-%m-%d')
        rows = data.get('rows') or []
        if not isinstance(rows, list):
            raise ValueError('草稿行格式不正确')
        _save_reward_draft(bind_type, date_text, rows)
    except (TypeError, ValueError) as exc:
        return err(str(exc) or 'date 格式应为 YYYY-MM-DD')
    return _reward_draft_response(bind_type, date_text)


@app.post('/api/rewards/preview')
@serialized_query
def preview_rewards():
    data = request.get_json(force=True)
    bind_type = data.get('bind_type', 'trainer')
    if bind_type not in BIND_TYPES:
        return err('bind_type 必须是 trainer / sister')
    date_text = str(data.get('date', '')).strip()
    try:
        rows, errors, d = collect_reward_rows(bind_type, date_text)
    except ValueError:
        return err('date 格式应为 YYYY-MM-DD')
    _save_reward_draft(bind_type, d.strftime('%Y-%m-%d'), rows)
    return ok({'items': rows, 'errors': errors, 'date': d.strftime('%Y-%m-%d'),
               'total': len(rows), 'failed': len(errors)})


@app.post('/api/export/rewards')
@serialized_query
def export_rewards():
    data = request.get_json(force=True)
    bind_type = data.get('bind_type', 'trainer')
    if bind_type not in BIND_TYPES:
        return err('bind_type 必须是 trainer / sister')
    date_text = str(data.get('date', '')).strip()
    try:
        d = datetime.strptime(date_text, '%Y-%m-%d')
    except ValueError:
        return err('date 格式应为 YYYY-MM-DD')
    edited = 'rows' in data
    if edited:
        if any(str(row.get('error') or '').strip() for row in data['rows']):
            return err('存在留存未通过或查询失败的记录，请核对并移出后再导出')
        allowed_ids = {b['id'] for b in _reward_bindings(bind_type)}
        try:
            rows = [_edited_reward_row(row, allowed_ids) for row in data['rows']]
        except (TypeError, ValueError) as e:
            return err(str(e))
        if len({row['binding_id'] for row in rows}) != len(rows):
            return err('同一条绑定不能重复导出')
        errors = []
    else:
        rows, errors, d = collect_reward_rows(bind_type, date_text)
        rows = [row for row in rows if not row['error']]

    from io import BytesIO
    from openpyxl import Workbook
    from openpyxl.utils import get_column_letter
    side = '姐姐' if bind_type == 'sister' else '培训师'
    wb = Workbook()
    ws = wb.active
    ws.title = 'Sheet1'
    ws.append([])
    ws.append([])
    ws.append([f'{side}UID', f'{side}昵称', '妹妹UID', '妹妹昵称', '所属大厅',
               '完成任务次数', '奖励', '礼物流水', '牌子', '奖励'])
    ws.append([])
    for row in rows:
        ws.append([
            int(row['side_uid']), row['side_nickname'], int(row['trainee_uid']), row['trainee_nickname'],
            row['hall'], row['tasks'], row['task_reward'], row['revenue'], row['level'], row['level_reward'],
        ])
    widths = [15.5, 21.8, 14, 17.2, 27.5, 13.3, 9, 13.3, 12, 9]
    for idx, width in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(idx)].width = width
    buf = BytesIO()
    wb.save(buf)
    wb.close()
    buf.seek(0)
    filename = f"{d.strftime('%Y%m%d')}{'三胎' if bind_type == 'sister' else '培训师'}奖励.xlsx"
    resp = send_file(buf, as_attachment=True, download_name=filename,
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    if errors:
        resp.headers['X-Export-Errors'] = '; '.join(errors)[:500]
    if edited:
        conn = get_db()
        conn.execute('DELETE FROM reward_preview_drafts WHERE bind_type=? AND date_text=?',
                     (bind_type, date_text))
        conn.commit()
        conn.close()
        log_operation('admin', None, 'reward_export_edited', bind_type, None, None,
                      f'导出预览编辑后的奖励表：{len(rows)} 条，日期 {date_text}')
    return resp


# ────────────────────────────────────────────── 名额与奖励

def _heal_uid_cookie():
    """Cookie 过期时自动 OCR 重登（ddddocr 首次 import 较慢）"""
    import auto_login
    auto_login.refresh_uid_cookie()


@app.get('/api/trainers/<int:tid>/slots')
def trainer_slots(tid):
    conn = get_db()
    panel = build_slots_panel(conn, tid)
    conn.close()
    if not panel:
        return err('培训师不存在', 404)
    return ok({'slots': panel})


@app.post('/api/trainers/<int:tid>/refresh-trainees')
@serialized_query
def refresh_trainees(tid):
    """逐个实时查询该培训师生效绑定的学员，刷新当月等级并重新判定奖励"""
    conn = get_db()
    tr = conn.execute('SELECT id FROM trainers WHERE id=?', (tid,)).fetchone()
    if not tr:
        conn.close()
        return err('培训师不存在', 404)
    bindings = conn.execute(
        '''SELECT b.trainee_id, t.uid, t.nickname FROM bindings b JOIN trainees t ON t.id=b.trainee_id
           WHERE b.trainer_id=? AND b.bind_type='trainer' AND b.unbound_at IS NULL ORDER BY b.bound_at''', (tid,)).fetchall()
    conn.close()

    crawler = UIDCrawler()
    healed = False
    last_start, last_end = _last_week_range()
    queried, errors = [], []
    for i, b in enumerate(bindings):
        if i:
            time.sleep(0.6)  # server1 会话 TTL 短，控制频率
        try:
            r = crawler.query(b['uid'], 'game')
            r_last = crawler.query(b['uid'], 'game', last_start, last_end)
        except CookieExpiredError as e:
            if healed:
                return err(f'已刷新 {len(queried)}/{len(bindings)} 人时 Cookie 再次过期: {e}', 401)
            healed = True
            try:
                _heal_uid_cookie()
                crawler = UIDCrawler()
                r = crawler.query(b['uid'], 'game')
                r_last = crawler.query(b['uid'], 'game', last_start, last_end)
            except CookieExpiredError as e2:
                return err(f'自动重登后 Cookie 仍无效: {e2}', 401)
            except Exception as e2:
                return err(f'自动重登失败: {e2}', 502)
        except Exception as e:
            errors.append({'uid': b['uid'], 'nickname': b['nickname'], 'msg': str(e)})
            continue
        conn = get_db()
        retained, prev = record_trainee_query(conn, b['uid'], r, r_last)
        if r.get('found'):
            sync_pending_rewards(conn, b['trainee_id'])
            queried.append({'uid': b['uid'], 'nickname': b['nickname'], 'week_level': r.get('week_level', '')})
        else:
            errors.append({'uid': b['uid'], 'nickname': b['nickname'], 'msg': r.get('msg', '未查到数据')})
        conn.close()

    conn = get_db()
    panel = build_slots_panel(conn, tid)
    conn.close()
    return ok({'slots': panel, 'queried': queried, 'errors': errors})


@app.get('/api/trainees/<int:tid>/rewards')
def trainee_rewards(tid):
    conn = get_db()
    sync_pending_rewards(conn, tid)  # 纯本地按月度记录重算，幂等
    panel = build_rewards_panel(conn, tid)
    conn.close()
    if not panel:
        return err('妹妹不存在', 404)
    return ok({'rewards_panel': panel})


@app.post('/api/trainees/<int:tid>/refresh')
@serialized_query
def refresh_trainee(tid):
    """实时查询该学员并更新档案（大厅/昵称）+ 当月等级记录 + 留存判定"""
    conn = get_db()
    t = conn.execute('SELECT * FROM trainees WHERE id=?', (tid,)).fetchone()
    conn.close()
    if not t:
        return err('妹妹不存在', 404)
    try:
        last_start, last_end = _last_week_range()
        r = UIDCrawler().query(t['uid'], 'game')
        r_last = UIDCrawler().query(t['uid'], 'game', last_start, last_end)
    except CookieExpiredError:
        try:
            _heal_uid_cookie()
            r = UIDCrawler().query(t['uid'], 'game')
            r_last = UIDCrawler().query(t['uid'], 'game', last_start, last_end)
        except CookieExpiredError as e:
            return err(str(e), 401)
        except Exception as e:
            return err(f'自动重登后查询仍失败: {e}', 502)
    except Exception as e:
        return err(f'查询失败: {e}', 502)
    if not r.get('found'):
        return err(r.get('msg', '未查到数据'), 502)

    hall = (r.get('schedule_hall') or '').strip()
    if hall in ('', '-'):
        hall = (r.get('auth_hall') or '').strip()
    if hall == '-':
        hall = ''
    nick = (r.get('nickname') or '').strip()
    conn = get_db()
    if hall or nick:
        conn.execute(
            """UPDATE trainees SET hall_name=COALESCE(NULLIF(?, ''), hall_name),
               nickname=COALESCE(NULLIF(?, ''), nickname), updated_at=CURRENT_TIMESTAMP WHERE id=?""",
            (hall, nick, tid))
    retained, prev = record_trainee_query(conn, t['uid'], r, r_last)
    # 单人刷新只更新数据；周期到期解散由全量刷新统一处理
    sync_pending_rewards(conn, tid)
    conn.commit()
    conn.close()
    return ok({'info': {'nickname': nick, 'hall_name': hall, 'week_level': r.get('week_level', '')},
               'retained': retained, 'dissolved': False})


@app.post('/api/rewards/grant-all')
def grant_all_rewards():
    """一键标记该妹妹当前奖励类型全部历史绑定中的待发放奖励"""
    data = request.get_json(force=True)
    binding_id = data.get('binding_id')
    if not binding_id:
        return err('binding_id 不能为空')
    conn = get_db()
    b = conn.execute('SELECT * FROM bindings WHERE id=?', (binding_id,)).fetchone()
    if not b:
        conn.close()
        return err('绑定不存在', 404)
    history_ids = reward_history_ids(conn, b)
    marks = ','.join('?' * len(history_ids))
    cur = conn.execute(
        f"UPDATE reward_grants SET status='granted', granted_at=CURRENT_TIMESTAMP WHERE binding_id IN ({marks}) AND status='pending'",
        history_ids)
    conn.commit()
    conn.close()
    return ok({'granted': cur.rowcount})


@app.post('/api/rewards/<int:rid>/grant')
def grant_reward(rid):
    conn = get_db()
    cur = conn.execute(
        "UPDATE reward_grants SET status='granted', granted_at=CURRENT_TIMESTAMP WHERE id=? AND status='pending'",
        (rid,))
    conn.commit()
    conn.close()
    if cur.rowcount == 0:
        return err('奖励记录不存在或已发放', 404)
    return ok()


@app.post('/api/rewards/<int:rid>/revoke')
def revoke_reward(rid):
    conn = get_db()
    cur = conn.execute(
        "UPDATE reward_grants SET status='pending', granted_at=NULL WHERE id=? AND status='granted'", (rid,))
    conn.commit()
    conn.close()
    if cur.rowcount == 0:
        return err('奖励记录不存在或未发放', 404)
    return ok()


# ────────────────────────────────────────────── UID 速查

@app.get('/api/uid-query/types')
def uid_query_types():
    return ok({'items': [{'key': k, 'label': v} for k, v in CAPTAIN_TYPE_LABELS.items()]})


@app.post('/api/uid-query')
@serialized_query
def uid_query():
    data = request.get_json(force=True)
    uid = str(data.get('uid', '')).strip()
    captain_type = data.get('captain_type', 'game')
    if not uid:
        return err('uid 不能为空')
    if captain_type not in CAPTAIN_TYPE_LABELS:
        return err(f"captain_type 必须是 {' / '.join(CAPTAIN_TYPE_LABELS)} 之一")
    try:
        result = UIDCrawler().query_with_compare(uid, captain_type)
    except CookieExpiredError:
        try:
            _heal_uid_cookie()
            result = UIDCrawler().query_with_compare(uid, captain_type)
        except CookieExpiredError as e:
            return err(str(e), 401)
        except Exception as e:
            return err(f'自动重登后查询仍失败: {e}', 502)
    except Exception as e:
        return err(f'查询失败: {e}', 502)

    payload = {'result': result}
    week_data = result.get('this_week', {}).get('data', {})
    if week_data.get('found'):
        retained = judge_retained(week_data)
        payload['retention'] = {
            'retained': retained,
            'msg': '留存正常' if retained else '活跃待观察：排档大厅 / 当周等级均为空，仅供人工跟进，4周内不自动解散',
        }
    ecology_error = ''
    try:
        sync_uid(uid, weeks=4)
    except Exception as e:
        ecology_error = str(e)
    conn = get_db()
    try:
        ecology_rows = conn.execute(
            'SELECT * FROM ecology_weekly WHERE uid=? ORDER BY week_start DESC LIMIT 4', (uid,)).fetchall()
        payload['ecology'] = {'history': [_ecology_public_row(r, detail=True) for r in ecology_rows]}
        if ecology_error:
            payload['ecology_error'] = ecology_error
        tr = conn.execute('SELECT id FROM trainers WHERE uid=?', (uid,)).fetchone()
        if tr:
            if week_data.get('found'):
                record_trainee_query(conn, uid, week_data, side=True)  # 侧方留存判定（只标记，不自动解散）
            payload['slots'] = build_slots_panel(conn, tr['id'])
        te = conn.execute('SELECT id FROM trainees WHERE uid=?', (uid,)).fetchone()
        if te:
            if week_data.get('found'):
                record_trainee_query(
                    conn, uid, week_data, result.get('last_week', {}).get('data'))
                sync_pending_rewards(conn, te['id'])
            payload['rewards_panel'] = build_rewards_panel(conn, te['id'])
    finally:
        conn.close()
    return ok(payload)


@app.get('/api/uid-lookup')
def uid_lookup():
    """轻量本周单查，取昵称/大厅/等级，用于档案表单自动回填"""
    uid = request.args.get('uid', '').strip()
    captain_type = request.args.get('captain_type', 'game')
    if not uid:
        return err('uid 不能为空')
    try:
        r = UIDCrawler().query(uid, captain_type)
    except CookieExpiredError:
        try:
            _heal_uid_cookie()
            r = UIDCrawler().query(uid, captain_type)
        except CookieExpiredError as e:
            return err(str(e), 401)
        except Exception as e:
            return err(f'自动重登后查询仍失败: {e}', 502)
    except Exception as e:
        return err(f'查询失败: {e}', 502)
    if not r.get('found'):
        return ok({'found': False, 'msg': r.get('msg', '未找到该 UID')})
    return ok({'found': True, 'info': {
        'uid': uid,
        'nickname': r.get('nickname', ''),
        'hall_name': r.get('schedule_hall', '') or r.get('auth_hall', ''),
        'week_level': r.get('week_level', ''),
        'protection_end': (r.get('protection_end') or '').strip(),
        'is_elite': (r.get('is_elite') or '').strip(),
    }})


@app.post('/api/admin/refresh-all-trainees')
def refresh_all_trainees_api():
    """手动全量刷新：先解散已到第5周的培训师绑定，再刷新其余人员"""
    queried, errors, auto_unbound = refresh_all_bound_trainees()
    return ok({'queried': len(queried), 'errors': errors, 'auto_unbound': auto_unbound})


# ────────────────────────────────────────────── 生态分（队长生态管理）

ECOLOGY_JOB_LOCK = threading.Lock()
ECOLOGY_JOB = {}


def _ecology_people():
    conn = get_db()
    rows = conn.execute('''SELECT uid, nickname, hall_name, role, status FROM trainers
                           UNION ALL
                           SELECT uid, nickname, hall_name, 'trainee' AS role, status FROM trainees''').fetchall()
    conn.close()
    return [dict(r) for r in rows]


def _ecology_public_row(row, detail=False):
    if not row:
        return None
    item = dict(row)
    raw_hints = item.pop('hints_json', None)
    raw_items = item.pop('eco_items_json', None)
    item.pop('raw_json', None)
    try:
        item['hints'] = json.loads(raw_hints) if raw_hints else []
    except Exception:
        item['hints'] = []
    if detail:
        try:
            item['eco_items'] = json.loads(raw_items) if raw_items else {}
        except Exception:
            item['eco_items'] = {}
    return item


def _start_ecology_refresh(uids, weeks):
    global ECOLOGY_JOB
    with ECOLOGY_JOB_LOCK:
        if ECOLOGY_JOB.get('running'):
            return dict(ECOLOGY_JOB), True
        job_id = uuid.uuid4().hex[:12]
        ECOLOGY_JOB = {
            'id': job_id, 'running': True, 'total': len(uids), 'completed': 0,
            'success': 0, 'failed': 0, 'saved': 0, 'errors': [],
            'started_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'), 'finished_at': None,
        }

        def work():
            def progress(uid, ok, saved, error):
                with ECOLOGY_JOB_LOCK:
                    ECOLOGY_JOB['completed'] += 1
                    ECOLOGY_JOB['success' if ok else 'failed'] += 1
                    ECOLOGY_JOB['saved'] += saved
                    if error and len(ECOLOGY_JOB['errors']) < 50:
                        ECOLOGY_JOB['errors'].append({'uid': uid, 'msg': error})
            try:
                sync_many(uids, weeks=weeks, workers=4, progress=progress)
            except Exception as e:
                with ECOLOGY_JOB_LOCK:
                    ECOLOGY_JOB['errors'].append({'uid': '-', 'msg': str(e)})
            finally:
                with ECOLOGY_JOB_LOCK:
                    ECOLOGY_JOB['running'] = False
                    ECOLOGY_JOB['finished_at'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

        threading.Thread(target=work, daemon=True).start()
        return dict(ECOLOGY_JOB), False


@app.get('/api/ecology/config')
def ecology_config():
    return ok(ecology_config_status())


@app.post('/api/ecology/config')
def ecology_config_update():
    data = request.get_json(force=True, silent=True) or {}
    try:
        status = save_admin_token(data.get('admin_token'))
    except ValueError as e:
        return err(str(e))
    log_operation('admin', None, 'ecology_config', None, None, None, '更新生态分接口登录态')
    return ok(status)


@app.get('/api/ecology/members')
def ecology_members():
    kw = request.args.get('kw', '').strip().lower()
    role = request.args.get('role', '').strip()
    grade = request.args.get('grade', '').strip()
    page = max(int(request.args.get('page', 1) or 1), 1)
    page_size = min(max(int(request.args.get('page_size', 20) or 20), 1), 100)
    conn = get_db()
    latest_rows = conn.execute('''SELECT e.* FROM ecology_weekly e
                                  JOIN (SELECT uid, MAX(week_start) AS week_start FROM ecology_weekly GROUP BY uid) x
                                  ON e.uid=x.uid AND e.week_start=x.week_start''').fetchall()
    conn.close()
    latest = {r['uid']: _ecology_public_row(r) for r in latest_rows}
    items = []
    for person in _ecology_people():
        if role and person['role'] != role:
            continue
        haystack = f"{person['uid']} {person['nickname'] or ''} {person['hall_name'] or ''}".lower()
        if kw and kw not in haystack:
            continue
        current = latest.get(person['uid'])
        if grade and (not current or current.get('eco_grade') != grade):
            continue
        item = dict(person)
        item['latest'] = current
        items.append(item)
    items.sort(key=lambda x: (x['latest']['score'] if x['latest'] and x['latest'].get('score') is not None else -1), reverse=True)
    scored = [x['latest']['score'] for x in items if x['latest'] and x['latest'].get('score') is not None]
    grades = {}
    for item in items:
        key = item['latest'].get('eco_grade') or '未评分' if item['latest'] else '未评分'
        grades[key] = grades.get(key, 0) + 1
    total = len(items)
    start = (page - 1) * page_size
    return ok({
        'items': items[start:start + page_size], 'total': total, 'page': page, 'page_size': page_size,
        'stats': {
            'scored': len(scored), 'average': round(sum(scored) / len(scored), 1) if scored else None,
            'grades': grades, 'excellent': grades.get('S', 0) + grades.get('S+', 0),
        },
    })


@app.get('/api/ecology/members/<uid>')
def ecology_member_detail(uid):
    people = [p for p in _ecology_people() if p['uid'] == str(uid)]
    conn = get_db()
    rows = conn.execute('SELECT * FROM ecology_weekly WHERE uid=? ORDER BY week_start DESC LIMIT 4', (str(uid),)).fetchall()
    conn.close()
    if not people and not rows:
        return err('未找到该 UID 的档案或生态分记录', 404)
    return ok({'people': people, 'history': [_ecology_public_row(r, detail=True) for r in rows]})


@app.post('/api/ecology/refresh')
def ecology_refresh():
    data = request.get_json(force=True, silent=True) or {}
    weeks = min(max(int(data.get('weeks', 2) or 2), 1), 4)
    if data.get('uids'):
        uids = list(dict.fromkeys(str(uid).strip() for uid in data['uids'] if str(uid).strip()))
    else:
        uids = list(dict.fromkeys(p['uid'] for p in _ecology_people()))
    if not uids:
        return err('没有需要刷新的人员')
    if any(not uid.isdigit() for uid in uids):
        return err('UID 格式不正确')
    job, already_running = _start_ecology_refresh(uids, weeks)
    return jsonify({'ok': True, 'job': job, 'already_running': already_running}), 202


@app.get('/api/ecology/refresh/<job_id>')
def ecology_refresh_status(job_id):
    with ECOLOGY_JOB_LOCK:
        job = dict(ECOLOGY_JOB)
    if not job or job['id'] != job_id:
        return err('刷新任务不存在或已过期', 404)
    return ok(job)


@app.get('/api/export/ecology')
def export_ecology():
    conn = get_db()
    bindings = conn.execute('''SELECT b.id AS binding_id, b.bound_at,
                                      tr.uid AS trainer_uid, tr.nickname AS trainer_nickname,
                                      te.uid AS trainee_uid, te.nickname AS trainee_nickname,
                                      COALESCE(NULLIF(te.hall_name,''), NULLIF(tr.hall_name,''), '') AS hall_name
                               FROM bindings b
                               JOIN trainers tr ON tr.id=b.trainer_id
                               JOIN trainees te ON te.id=b.trainee_id
                               WHERE b.bind_type='trainer' AND b.unbound_at IS NULL
                               ORDER BY tr.nickname, te.nickname''').fetchall()
    trainee_uids = [b['trainee_uid'] for b in bindings]
    history_rows = []
    if trainee_uids:
        marks = ','.join('?' for _ in trainee_uids)
        history_rows = conn.execute(f'''SELECT * FROM ecology_weekly WHERE uid IN ({marks})
                                        ORDER BY uid, week_start DESC''', trainee_uids).fetchall()
    latest_week = conn.execute('SELECT MAX(week_start) FROM ecology_weekly').fetchone()[0]
    conn.close()

    from io import BytesIO
    from openpyxl import Workbook
    from openpyxl.formatting.rule import CellIsRule
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    if latest_week:
        latest_date = datetime.strptime(latest_week, '%Y-%m-%d').date()
    else:
        latest_date = (datetime.now() - timedelta(days=datetime.now().weekday() + 7)).date()
    week_starts = [(latest_date - timedelta(days=7 * offset)).strftime('%Y-%m-%d') for offset in (3, 2, 1, 0)]
    histories = {}
    for row in history_rows:
        if len(histories.setdefault(row['uid'], [])) < 4:
            histories[row['uid']].append(dict(row))

    base_headers = ['培训师昵称', '培训师UID', '妹妹昵称', '妹妹UID', '大厅名', '绑定开始日期']
    weekly_headers = []
    for week in week_starts:
        weekly_headers += [f'{week}生态等级', f'{week}生态分']
    summary_headers = base_headers + weekly_headers + [
        '最新生态分', '4周分数变化', '等级轨迹', '活跃大厅变化', '维护老板变化', '最新流水', '最新生态提示', '进步情况',
    ]
    detail_headers = base_headers[:5] + [
        '周起始', '生态等级', '等级变化', '生态分', '活跃大厅', '参加活动', '板块游戏', '获客',
        'ARPU提升', '维护老板', '用户挽回', '发帖相册', '流水', '队长牌子',
    ]
    summary_rows, detail_rows = [], []
    for binding in bindings:
        history = list(reversed(histories.get(binding['trainee_uid'], [])))
        by_week = {row['week_start']: row for row in history}
        latest = history[-1] if history else None
        scored = [row for row in history if row.get('score') is not None]
        score_change = round(scored[-1]['score'] - scored[0]['score'], 1) if len(scored) >= 2 else None
        active_change = (round(history[-1]['active_hall'] - history[0]['active_hall'], 1)
                         if len(history) >= 2 and history[-1].get('active_hall') is not None and history[0].get('active_hall') is not None else None)
        maintain_change = (round(history[-1]['maintain_score'] - history[0]['maintain_score'], 1)
                           if len(history) >= 2 and history[-1].get('maintain_score') is not None and history[0].get('maintain_score') is not None else None)
        grades = [row['eco_grade'] for row in history if row.get('eco_grade')]
        grade_path = ' → '.join(grades) if grades else '暂无等级'
        progress = '数据不足' if score_change is None else '上升' if score_change > 0 else '下降' if score_change < 0 else '持平'
        try:
            hints = json.loads(latest['hints_json']) if latest and latest.get('hints_json') else []
        except Exception:
            hints = []
        base = [binding['trainer_nickname'], binding['trainer_uid'], binding['trainee_nickname'],
                binding['trainee_uid'], binding['hall_name'], binding['bound_at']]
        weekly = []
        for week in week_starts:
            row = by_week.get(week)
            weekly += [row.get('eco_grade') if row else '', row.get('score') if row else None]
        summary_rows.append(base + weekly + [
            latest.get('score') if latest else None, score_change, grade_path, active_change, maintain_change,
            latest.get('flow') if latest else None, '、'.join(hints), progress,
        ])
        for row in history:
            detail_rows.append(base[:5] + [
                row['week_start'], row.get('eco_grade'), row.get('eco_grade_change'), row.get('score'),
                row.get('active_hall'), row.get('event_score'), row.get('board_score'), row.get('acquire_score'),
                row.get('arpu_score'), row.get('maintain_score'), row.get('back_score'), row.get('home_score'),
                row.get('flow'), row.get('level'),
            ])

    wb = Workbook()
    summary = wb.active
    summary.title = '妹妹生态进步'
    summary.append(summary_headers)
    for row in summary_rows:
        summary.append(row)
    detail = wb.create_sheet('每周生态明细')
    detail.append(detail_headers)
    for row in detail_rows:
        detail.append(row)

    def format_sheet(ws, widths, uid_columns, freeze):
        for cell in ws[1]:
            cell.fill = PatternFill('solid', fgColor='27233A')
            cell.font = Font(color='FFFFFF', bold=True)
            cell.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
        ws.row_dimensions[1].height = 34
        ws.freeze_panes = freeze
        ws.auto_filter.ref = f'A1:{get_column_letter(ws.max_column)}{ws.max_row}'
        for index, width in enumerate(widths, 1):
            ws.column_dimensions[get_column_letter(index)].width = width
        for row in ws.iter_rows(min_row=2):
            for cell in row:
                cell.alignment = Alignment(vertical='center', wrap_text=True)
        for column in uid_columns:
            for index in range(2, ws.max_row + 1):
                ws.cell(index, column).number_format = '@'

    format_sheet(summary, [18, 15, 18, 15, 25, 19] + [12, 13] * 4 + [14, 14, 22, 15, 15, 14, 20, 12], (2, 4), 'G2')
    format_sheet(detail, [18, 15, 18, 15, 25, 13, 11, 11, 13, 13, 12, 12, 11, 12, 12, 12, 12, 13, 12], (2, 4), 'F2')
    change_column = len(base_headers) + len(weekly_headers) + 2
    letter = get_column_letter(change_column)
    if summary.max_row > 1:
        summary.conditional_formatting.add(f'{letter}2:{letter}{summary.max_row}',
            CellIsRule(operator='greaterThan', formula=['0'], font=Font(color='16803C', bold=True)))
        summary.conditional_formatting.add(f'{letter}2:{letter}{summary.max_row}',
            CellIsRule(operator='lessThan', formula=['0'], font=Font(color='C2415D', bold=True)))
    buf = BytesIO()
    wb.save(buf)
    wb.close()
    buf.seek(0)
    return send_file(buf, as_attachment=True, download_name=f'生态分四周进步_{_export_stamp()}.xlsx',
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


# ────────────────────────────────────────────── 每周自动刷新（周一统计用）

WEEKLY_REFRESH_DAY = 0       # 周一
WEEKLY_REFRESH_HOUR = 9      # 09:00 后执行
WEEKLY_REFRESH_STATE = os.path.join(PROJECT_ROOT, 'data', 'weekly_refresh_status.json')


def auto_unbind_expired_trainers(conn, binding_ids=None, now=None):
    """按妹妹首次绑定周期解散已到第5周的培训师绑定；binding_ids 用于限定范围"""
    params = []
    id_filter = ''
    if binding_ids is not None:
        binding_ids = list(binding_ids)
        if not binding_ids:
            return []
        id_filter = ' AND b.id IN ({})'.format(','.join('?' * len(binding_ids)))
        params.extend(binding_ids)
    rows = conn.execute(
        '''SELECT b.id AS binding_id, b.*, tr.uid AS side_uid, te.uid AS trainee_uid
           FROM bindings b JOIN trainers tr ON tr.id=b.trainer_id
           JOIN trainees te ON te.id=b.trainee_id
           WHERE b.bind_type='trainer' AND b.unbound_at IS NULL''' + id_filter, params).fetchall()
    now = now or datetime.now()
    expired = []
    for b in rows:
        _, end, status, _ = binding_reward_context(conn, b, now)
        if status != 'expired':
            continue
        reason = f'自动解散：4周带教周期已于{end:%Y-%m-%d}结束'
        note = (b['note'] or '') + ('；' if b['note'] else '') + reason
        cur = conn.execute(
            'UPDATE bindings SET unbound_at=CURRENT_TIMESTAMP, note=? WHERE id=? AND unbound_at IS NULL',
            (note, b['binding_id']))
        if cur.rowcount == 1:
            expired.append({'binding_id': b['binding_id'], 'uid': b['trainee_uid'],
                            'side_uid': b['side_uid'], 'bind_type': b['bind_type'], 'reason': reason})
    conn.commit()
    for b in expired:
        log_operation('system', None, 'auto_unbind_expired', b['bind_type'],
                      b['side_uid'], b['uid'], b['reason'])
    return expired


@serialized_query
def refresh_all_bound_trainees():
    """先解散到期培训师绑定，再刷新其余生效绑定人员的等级与奖励"""
    conn = get_db()
    auto_unbound = auto_unbind_expired_trainers(conn)
    rows = conn.execute(
        '''SELECT DISTINCT t.id AS trainee_id, t.uid, t.nickname
           FROM bindings b JOIN trainees t ON t.id = b.trainee_id
           WHERE b.unbound_at IS NULL ORDER BY t.uid''').fetchall()
    sides = conn.execute(
        '''SELECT DISTINCT tr.uid, tr.nickname
           FROM bindings b JOIN trainers tr ON tr.id = b.trainer_id
           WHERE b.unbound_at IS NULL ORDER BY tr.uid''').fetchall()
    conn.close()

    from concurrent.futures import ThreadPoolExecutor, as_completed
    import threading

    heal_lock = threading.Lock()
    healed = [False]
    last_start, last_end = _last_week_range()

    def _query(uid, need_last=False):
        """每线程独立爬虫会话；Cookie 过期时加锁重登一次后重试。返回 (r, r_last, errmsg)"""
        crawler = UIDCrawler()
        try:
            r = crawler.query(uid, 'game')
        except CookieExpiredError:
            try:
                with heal_lock:
                    if not healed[0]:
                        _heal_uid_cookie()
                        healed[0] = True
                crawler = UIDCrawler()
                r = crawler.query(uid, 'game')
            except Exception as e:
                return None, None, str(e)
        except Exception as e:
            return None, None, str(e)
        r_last = None
        if need_last:
            try:
                r_last = crawler.query(uid, 'game', last_start, last_end)
            except Exception:
                pass
        return r, r_last, None

    queried, errors = [], []

    # 先刷侧方（留存判定供奖励拦截用），4 路并发；DB 写操作全部在主线程串行
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = {pool.submit(_query, s['uid']): s for s in sides}
        for fut in as_completed(futures):
            s = futures[fut]
            r, _, errmsg = fut.result()
            if r is None:
                errors.append({'uid': s['uid'], 'nickname': s['nickname'], 'msg': errmsg})
                continue
            conn = get_db()
            record_trainee_query(conn, s['uid'], r, side=True)   # 侧方留存判定（只标记，不自动解散）
            conn.close()

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = {pool.submit(_query, b['uid'], True): b for b in rows}
        for fut in as_completed(futures):
            b = futures[fut]
            r, r_last, errmsg = fut.result()
            if r is None:
                errors.append({'uid': b['uid'], 'nickname': b['nickname'], 'msg': errmsg})
                continue
            conn = get_db()
            retained, prev = record_trainee_query(conn, b['uid'], r, r_last)
            if r.get('found'):
                sync_pending_rewards(conn, b['trainee_id'])
                queried.append({'uid': b['uid'], 'nickname': b['nickname'], 'week_level': r.get('week_level', '')})
            else:
                errors.append({'uid': b['uid'], 'nickname': b['nickname'], 'msg': r.get('msg', '未查到数据')})
            conn.close()
    return queried, errors, auto_unbound


def _weekly_refresh_loop():
    """每周一 09:00 后自动刷新全部生效绑定学员（每周只跑一次，状态落盘防重启重复）"""
    while True:
        try:
            now = datetime.now()
            if now.weekday() == WEEKLY_REFRESH_DAY and now.hour >= WEEKLY_REFRESH_HOUR:
                week_key = (now - timedelta(days=now.weekday())).strftime('%Y-%m-%d')
                state = {}
                try:
                    with open(WEEKLY_REFRESH_STATE, 'r', encoding='utf-8') as f:
                        state = json.load(f)
                except Exception:
                    pass
                if state.get('last_week') != week_key:
                    print(f'[WeeklyRefresh] 开始本周({week_key})学员刷新…', flush=True)
                    queried, errors, auto_unbound = refresh_all_bound_trainees()
                    print(f'[WeeklyRefresh] 开始同步毕业妹妹本周与上周数据…', flush=True)
                    from member_weekly_sync import sync as sync_member_weekly
                    sync_member_weekly(weeks=2)
                    with open(WEEKLY_REFRESH_STATE, 'w', encoding='utf-8') as f:
                        json.dump({'last_week': week_key, 'ran_at': now.strftime('%Y-%m-%d %H:%M:%S'),
                                   'queried': len(queried), 'errors': len(errors),
                                   'auto_unbound': len(auto_unbound)}, f, ensure_ascii=False)
                    print(f'[WeeklyRefresh] 完成: {len(queried)} 人, 失败 {len(errors)}, 到期解散 {len(auto_unbound)} 条', flush=True)
        except Exception as e:
            print(f'[WeeklyRefresh-ERROR] {e}', flush=True)
        time.sleep(1800)


# ────────────────────────────────────────────── Cookie 保活后台线程

def _keepalive_loop():
    time.sleep(60)
    while True:
        try:
            import cookie_keepalive
            status = cookie_keepalive.run_keepalive()
            print(f'[Keepalive] {status}', flush=True)
        except Exception as e:
            print(f'[Keepalive-ERROR] {e}', flush=True)
        time.sleep(1800)


# ────────────────────────────────────────────── 启动

init_trainer_db()
if os.environ.get('V2_ENABLE_CANDIDATE') == '1':
    sys.modules.setdefault('app', sys.modules[__name__])
    os.environ['V2_INTEGRATED'] = '1'
    import v2.app  # noqa
if os.environ.get('TRAINER_DISABLE_BACKGROUND') != '1':
    threading.Thread(target=_keepalive_loop, daemon=True).start()
    threading.Thread(target=_weekly_refresh_loop, daemon=True).start()

if __name__ == '__main__':
    app.run(
        host=os.environ.get('FLASK_HOST', '127.0.0.1'),
        port=int(os.environ.get('FLASK_PORT', '5000')),
        debug=False,
    )
