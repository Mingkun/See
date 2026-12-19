# coding: utf-8
"""小米设备远程控制（插座等）：读取属性、写属性（miotspec/prop/get|set）。"""
import json
import os
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'scripts'))
import presence_watch as pw  # noqa: E402

OUTLET_MODEL = 'cuco.plug.sp5'
# (siid, piid, 标签) —— 来自 cuco.plug.sp5 官方 MIoT 规范
OUTLET_SWITCHES = [
    (2, 1, '总控'),
    (3, 1, 's4'),
    (4, 1, 's3'),
    (5, 1, 's2（灯）'),
    (6, 1, 's1'),
    (7, 1, 'USB'),
    (8, 1, '童锁'),
    (10, 1, '指示灯'),
]
CACHE_TTL = 3.0
_LOCK = threading.Lock()
_cache = {'ts': 0.0, 'data': None}
_client = {'key': None, 'm': None, 'ts': 0.0}


def _api(m, country, path):
    return m._get_api_url(country) + path


def _country():
    return (pw.read_env().get('XIAOMI_COUNTRY') or 'cn').strip() or 'cn'


def client():
    env = pw.read_env()
    key = (env.get('XIAOMI_PASS_TOKEN'), env.get('XIAOMI_USER'), env.get('XIAOMI_PASS'))
    with _LOCK:
        now = time.time()
        if _client['m'] is not None and _client['key'] == key and now - _client['ts'] < 1800:
            return _client['m']
    m = pw.make_client(env)
    with _LOCK:
        _client.update(key=key, m=m, ts=time.time())
    return m


def _reset_client():
    with _LOCK:
        _client.update(key=None, m=None, ts=0.0)


def _request(m, path, payload):
    country = _country()
    resp = m.request(_api(m, country, path), {'data': json.dumps(payload)})
    if isinstance(resp, bytes):
        resp = resp.decode('utf-8', 'replace')
    return json.loads(resp) if isinstance(resp, str) else (resp or {})


def _devices(m):
    devs = m.get_devices(country=_country()) or []
    return devs


def outlets(force=False):
    with _LOCK:
        if not force and _cache['data'] is not None and time.time() - _cache['ts'] < CACHE_TTL:
            return _cache['data']
    m = client()
    devs = _devices(m)
    found = [d for d in devs if (d.get('model') or '') == OUTLET_MODEL]
    out = []
    for d in found:
        did = str(d.get('did') or '')
        params = [{'did': did, 'siid': s, 'piid': p} for s, p, _ in OUTLET_SWITCHES]
        try:
            res = _request(m, '/miotspec/prop/get', {'params': params, 'datatype': 1})
            vals = {}
            for item in res.get('result') or []:
                if str(item.get('did') or '') == did:
                    vals[(int(item.get('siid')), int(item.get('piid')))] = item.get('value')
            switches = []
            for s, p, label in OUTLET_SWITCHES:
                v = vals.get((s, p))
                switches.append({'siid': s, 'piid': p, 'label': label,
                                 'on': bool(v) if v is not None else None})
            out.append({'did': did, 'name': d.get('name') or '插座',
                        'model': d.get('model'), 'online': bool(d.get('isOnline')),
                        'ip': d.get('localip') or '', 'switches': switches})
        except Exception as exc:  # noqa: BLE001
            out.append({'did': did, 'name': d.get('name') or '插座',
                        'model': d.get('model'), 'online': bool(d.get('isOnline')),
                        'ip': d.get('localip') or '', 'switches': [],
                        'error': f'{type(exc).__name__}: {str(exc)[:120]}'})
    with _LOCK:
        _cache.update(ts=time.time(), data=out)
    return out


def set_switch(did, siid, piid, on):
    if not did:
        raise ValueError('缺少设备 did')
    siid, piid = int(siid), int(piid)
    if not any((s, p) == (siid, piid) for s, p, _ in OUTLET_SWITCHES):
        raise ValueError('不支持的开关')
    m = client()
    payload = {'params': [{'did': did, 'siid': siid, 'piid': piid, 'value': bool(on)}]}
    try:
        res = _request(m, '/miotspec/prop/set', payload)
    except Exception:
        _reset_client()
        raise
    code = None
    for item in res.get('result') or []:
        c = item.get('code')
        if c not in (0, None):
            code = c
    if code is not None:
        raise RuntimeError(f'设备返回错误 code={code}')
    # 立即回读校验
    time.sleep(0.4)
    with _LOCK:
        _cache.update(ts=0.0, data=None)
    return bool(on)
