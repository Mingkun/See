# coding: utf-8
"""小米账号登录（网页设置页用）：保存账号密码 → 触发安全验证 → 收短信验证码 → 换 serviceToken。

凭据文件：/etc/see/xiaomi.env（600）
  XIAOMI_USER           小米账号/手机号/邮箱/小米ID
  XIAOMI_PASS           密码（只保存、不回传前端）
  XIAOMI_PASS_TOKEN     登录后的长效令牌（presence_watch 优先用它）
  XIAOMI_SSECURITY / XIAOMI_SERVICE_TOKEN / XIAOMI_USER_ID / XIAOMI_CUSER_ID
待验证会话：/work/see/data/xiaomi-pending.json（600，仅保存 cookie 与验证页 URL）
"""
import hashlib
import json
import os
import time

import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENV_FILE = '/etc/see/xiaomi.env'
PENDING_FILE = os.path.join(ROOT, 'data', 'xiaomi-pending.json')
UA = ('Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) '
      'Chrome/148.0.0.0 Safari/537.36')
PENDING_TTL = 600


def read_env():
    env = {}
    try:
        with open(ENV_FILE, encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith('#') or '=' not in line:
                    continue
                k, v = line.split('=', 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    except FileNotFoundError:
        return {}
    return env


def write_env(updates=None, remove=()):
    env = read_env()
    for k in remove or ():
        env.pop(k, None)
    env.update(updates or {})
    os.makedirs(os.path.dirname(ENV_FILE), exist_ok=True)
    tmp = ENV_FILE + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        for k, v in env.items():
            f.write(f'{k}={v}\n')
    os.chmod(tmp, 0o600)
    os.replace(tmp, ENV_FILE)


def _save_pending(state):
    os.makedirs(os.path.dirname(PENDING_FILE), exist_ok=True)
    tmp = PENDING_FILE + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(state, f, ensure_ascii=False)
    os.chmod(tmp, 0o600)
    os.replace(tmp, PENDING_FILE)


def _load_pending():
    try:
        with open(PENDING_FILE, encoding='utf-8') as f:
            st = json.load(f)
        if not isinstance(st, dict):
            return None
        if time.time() - float(st.get('ts') or 0) > PENDING_TTL:
            return None
        return st
    except Exception:  # noqa: BLE001
        return None


def _clear_pending():
    try:
        os.remove(PENDING_FILE)
    except FileNotFoundError:
        pass


def _session_from_cookies(cookies):
    s = requests.Session()
    s.headers.update({'User-Agent': UA})
    for c in cookies or []:
        try:
            s.cookies.set(c['name'], c['value'], domain=c.get('domain'), path=c.get('path', '/'))
        except Exception:  # noqa: BLE001
            pass
    return s


def _dump_cookies(s):
    out = []
    for c in s.cookies:
        out.append({'name': c.name, 'value': c.value, 'domain': c.domain, 'path': c.path})
    return out


def _parse(r):
    try:
        return json.loads(r.text.replace('&&&START&&&', ''))
    except Exception:  # noqa: BLE001
        return {}


def _finish_login(s, j, user):
    """拿到 ssecurity + location → 换 serviceToken → 写 env。"""
    ssecurity = (j or {}).get('ssecurity')
    loc = (j or {}).get('location')
    if not ssecurity or not loc:
        r = s.get('https://account.xiaomi.com/pass/serviceLogin?sid=xiaomiio&_json=true', timeout=20)
        j = _parse(r)
        ssecurity = j.get('ssecurity')
        loc = j.get('location')
    if not ssecurity or not loc:
        raise RuntimeError('登录成功但未拿到 ssecurity/location')
    r3 = s.get(loc, timeout=20)
    tok = r3.cookies.get('serviceToken') or s.cookies.get('serviceToken')
    if not tok:
        raise RuntimeError('未拿到 serviceToken')
    pass_token = j.get('passToken') or s.cookies.get('passToken') or ''
    upd = {
        'XIAOMI_USER': user or read_env().get('XIAOMI_USER', ''),
        'XIAOMI_USER_ID': str(j.get('userId') or read_env().get('XIAOMI_USER_ID', '')),
        'XIAOMI_CUSER_ID': j.get('cUserId') or read_env().get('XIAOMI_CUSER_ID', ''),
        'XIAOMI_SSECURITY': ssecurity,
        'XIAOMI_SERVICE_TOKEN': tok,
    }
    if pass_token:
        upd['XIAOMI_PASS_TOKEN'] = pass_token
    write_env(upd)
    _clear_pending()
    return _public_status(upd)


def _public_status(env=None):
    env = env or read_env()
    token_ok = bool(env.get('XIAOMI_PASS_TOKEN') or env.get('XIAOMI_SERVICE_TOKEN'))
    return {
        'ok': True,
        'configured': bool(env.get('XIAOMI_USER') or env.get('XIAOMI_USER_ID')) and bool(
            env.get('XIAOMI_PASS') or token_ok),
        'user': env.get('XIAOMI_USER', ''),
        'user_id': env.get('XIAOMI_USER_ID', ''),
        'has_password': bool(env.get('XIAOMI_PASS')),
        'has_token': token_ok,
        'pending': bool(_load_pending()),
    }


def status():
    return _public_status()


def save_and_login(user, password):
    """保存账号密码并尝试登录。返回 dict：
    {ok, need_verify, message} 或 {ok, done:true}
    """
    user = (user or '').strip()
    password = password or ''
    env = read_env()
    if not user:
        raise ValueError('请填写小米账号')
    if not password:
        if env.get('XIAOMI_PASS'):
            password = env['XIAOMI_PASS']
        else:
            raise ValueError('请填写密码')
    # 账号或密码变了：清掉旧令牌
    write_env({'XIAOMI_USER': user, 'XIAOMI_PASS': password}, remove=(
        'XIAOMI_PASS_TOKEN', 'XIAOMI_SERVICE_TOKEN', 'XIAOMI_SSECURITY',
        'XIAOMI_USER_ID', 'XIAOMI_CUSER_ID'))
    _clear_pending()

    s = requests.Session()
    s.headers.update({'User-Agent': UA})
    r = s.get('https://account.xiaomi.com/pass/serviceLogin?sid=xiaomiio&_json=true', timeout=20)
    j1 = _parse(r)
    sign = j1.get('_sign', '')
    data = {
        'sid': 'xiaomiio',
        'hash': hashlib.md5(password.encode()).hexdigest().upper(),
        'callback': 'https://sts.api.io.mi.com/sts',
        'qs': '?sid=xiaomiio&_json=true',
        'user': user,
        '_json': 'true',
    }
    if sign:
        data['_sign'] = sign
    r2 = s.post('https://account.xiaomi.com/pass/serviceLoginAuth2', data=data, timeout=20)
    j2 = _parse(r2)
    if j2.get('result') == 'ok':
        return _finish_login(s, j2, user)

    notif = j2.get('notificationUrl') or (j2.get('data') or {}).get('notificationUrl')
    if notif:
        # 打开验证页拿会话 cookie
        try:
            s.get(notif, timeout=20)
        except Exception:  # noqa: BLE001
            pass
        _save_pending({'ts': time.time(), 'url': notif, 'cookies': _dump_cookies(s), 'user': user})
        return {'ok': True, 'need_verify': True,
                'message': '小米账号触发了安全验证，请点「发送验证码」，再填收到的短信验证码。'}
    reason = j2.get('desc') or j2.get('description') or j2.get('message') or j2.get('code') or ''
    return {'ok': False, 'error': f'登录失败：{reason or "账号或密码不正确"}'}


def send_code():
    st = _load_pending()
    if not st:
        return {'ok': False, 'error': '没有待验证的登录，请先点「保存并登录」'}
    s = _session_from_cookies(st.get('cookies'))
    url = st.get('url') or ''
    try:
        if url:
            s.get(url, timeout=20)
        ref = {'Referer': url, 'Origin': 'https://account.xiaomi.com'}
        try:
            s.post('https://account.xiaomi.com/identity/pass/sms/userQuota',
                   data={'addressType': 'PH', 'contentType': '160040', '_json': 'true'},
                   headers=ref, timeout=20)
        except Exception:  # noqa: BLE001
            pass
        r = s.post('https://account.xiaomi.com/identity/auth/sendPhoneTicket',
                   data={'retry': '1', 'icode': '', '_json': 'true'}, headers=ref, timeout=20)
        j = _parse(r)
        st['cookies'] = _dump_cookies(s)
        st['ts'] = time.time()
        _save_pending(st)
    except Exception as exc:  # noqa: BLE001
        return {'ok': False, 'error': f'发送验证码失败：{type(exc).__name__}'}
    code = j.get('code')
    if code in (0, None):
        return {'ok': True, 'message': '验证码已发送到手机，请查收短信。'}
    return {'ok': False, 'error': f'发送验证码失败：{j.get("desc") or j.get("description") or j.get("message") or code}'}


def verify_code(code):
    code = (code or '').strip()
    if not code:
        return {'ok': False, 'error': '请输入验证码'}
    st = _load_pending()
    if not st:
        return {'ok': False, 'error': '没有待验证的登录（验证码可能已过期），请重新点「保存并登录」'}
    s = _session_from_cookies(st.get('cookies'))
    url = st.get('url') or ''
    ref = {'Referer': url, 'Origin': 'https://account.xiaomi.com'}
    try:
        r = s.post('https://account.xiaomi.com/identity/auth/verifyPhone',
                   data={'_flag': '4', 'ticket': code, 'trust': 'false', '_json': 'true'},
                   headers=ref, timeout=20)
        j = _parse(r)
    except Exception as exc:  # noqa: BLE001
        return {'ok': False, 'error': f'验证失败：{type(exc).__name__}'}
    code_v = j.get('code')
    if code_v not in (0, None) and j.get('result') != 'ok':
        return {'ok': False, 'error': f'验证码不对或已过期：{j.get("desc") or j.get("description") or code_v}'}
    try:
        # 验证通过后：验证页会话已具备登录态，重新取 serviceLogin 拿 ssecurity/location
        r2 = s.get('https://account.xiaomi.com/pass/serviceLogin?sid=xiaomiio&_json=true', timeout=20)
        j2 = _parse(r2)
        if j2.get('result') != 'ok':
            # 兜底：按验证页跳转链路
            s.get('https://account.xiaomi.com/identity/result/check?callback=https%3A%2F%2Faccount.xiaomi.com%2Fpass%2FserviceLoginAuth2%2Fend', timeout=20)
            r2 = s.get('https://account.xiaomi.com/pass/serviceLogin?sid=xiaomiio&_json=true', timeout=20)
            j2 = _parse(r2)
        res = _finish_login(s, j2, st.get('user') or read_env().get('XIAOMI_USER', ''))
        return res
    except Exception as exc:  # noqa: BLE001
        return {'ok': False, 'error': f'验证通过但换取令牌失败：{type(exc).__name__}: {exc}'}


def logout():
    write_env(remove=('XIAOMI_PASS', 'XIAOMI_PASS_TOKEN', 'XIAOMI_SERVICE_TOKEN',
                      'XIAOMI_SSECURITY', 'XIAOMI_USER_ID', 'XIAOMI_CUSER_ID'))
    _clear_pending()
    return {'ok': True}
