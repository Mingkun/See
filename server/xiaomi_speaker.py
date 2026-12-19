# coding: utf-8
"""小爱音箱远程管理（xiaomi.wifispeaker.s12）：音量/静音/播放控制/播放文本/执行指令等。"""
import json
import os
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
import sys  # noqa: E402

sys.path.insert(0, os.path.join(ROOT, 'server'))
import xiaomi_dev as xd  # noqa: E402

SPEAKER_MODEL = 'xiaomi.wifispeaker.s12'
PROPS = [
    (2, 1, 'volume'), (2, 2, 'mute'), (3, 1, 'mic_mute'),
    (4, 1, 'playing'), (5, 3, 'sleep_mode'), (5, 2, 'silent'),
]
ACTIONS = {
    'pause': (4, 1, 0),
    'play': (4, 2, 0),
    'next': (4, 3, 0),
    'prev': (4, 4, 0),
    'play_text': (5, 1, 1),
    'play_music': (5, 2, 0),
    'wake': (5, 3, 0),
    'play_radio': (5, 4, 0),
    'directive': (5, 5, 2),
    'stop_alarm': (6, 1, 0),
}
_CACHE = {'ts': 0.0, 'data': None}
_LOCK = threading.Lock()
_DEV = {'ts': 0.0, 'did': None, 'name': '', 'online': False}


def _speaker():
    now = time.time()
    if _DEV['did'] and now - _DEV['ts'] < 600:
        return dict(_DEV)
    m = xd.client()
    for d in xd._devices(m):
        if (d.get('model') or '') == SPEAKER_MODEL:
            _DEV.update(ts=now, did=str(d.get('did') or ''), name=d.get('name') or '小爱音箱',
                        online=bool(d.get('isOnline')))
            return dict(_DEV)
    return None


def status(force=False):
    with _LOCK:
        if not force and _CACHE['data'] is not None and time.time() - _CACHE['ts'] < 2.0:
            return _CACHE['data']
    dev = _speaker()
    if not dev:
        return {'ok': True, 'device': None}
    m = xd.client()
    params = [{'did': dev['did'], 'siid': s, 'piid': p} for s, p, _ in PROPS]
    res = xd._request(m, '/miotspec/prop/get', {'params': params, 'datatype': 1})
    vals = {}
    for item in res.get('result') or []:
        if str(item.get('did') or '') == dev['did'] and item.get('code') in (0, None):
            vals[(int(item.get('siid')), int(item.get('piid')))] = item.get('value')
    out = {
        'ok': True,
        'device': {'did': dev['did'], 'name': dev['name'], 'online': dev['online']},
        'volume': vals.get((2, 1)),
        'mute': vals.get((2, 2)),
        'mic_mute': vals.get((3, 1)),
        'playing': vals.get((4, 1)),
        'sleep_mode': vals.get((5, 3)),
        'silent': vals.get((5, 2)),
    }
    with _LOCK:
        _CACHE.update(ts=time.time(), data=out)
    return out


def _invalidate():
    with _LOCK:
        _CACHE.update(ts=0.0, data=None)


def set_prop(name, value):
    dev = _speaker()
    if not dev:
        raise RuntimeError('未发现小爱音箱')
    if name == 'volume':
        v = int(value)
        if v < 1 or v > 100:
            raise ValueError('音量范围 1-100')
        siid, piid, val = 2, 1, v
    elif name == 'mute':
        siid, piid, val = 2, 2, bool(value)
    elif name == 'mic_mute':
        siid, piid, val = 3, 1, bool(value)
    elif name == 'sleep_mode':
        siid, piid, val = 5, 3, bool(value)
    elif name == 'silent':
        siid, piid, val = 5, 2, bool(value)
    else:
        raise ValueError('不支持的属性')
    m = xd.client()
    res = xd._request(m, '/miotspec/prop/set', {'params': [{'did': dev['did'], 'siid': siid,
                                                           'piid': piid, 'value': val}]})
    for item in res.get('result') or []:
        if item.get('code') not in (0, None):
            raise RuntimeError(f'设备返回错误 code={item.get("code")}')
    _invalidate()
    return True


def action(name, text='', silent=False):
    if name not in ACTIONS:
        raise ValueError('不支持的操作')
    dev = _speaker()
    if not dev:
        raise RuntimeError('未发现小爱音箱')
    siid, aiid, nargs = ACTIONS[name]
    args = []
    if nargs >= 1:
        t = (text or '').strip()
        if not t:
            raise ValueError('请填写文本内容')
        args.append(t)
    if nargs >= 2:
        args.append(bool(silent))
    payload = {'params': {'did': dev['did'], 'siid': siid, 'aiid': aiid}}
    if args:
        payload['params']['in'] = args
    m = xd.client()
    res = xd._request(m, '/miotspec/action', payload)
    code = res.get('code')
    if code not in (0, None):
        raise RuntimeError(f'设备返回错误 code={code} {res.get("message") or ""}'.strip())
    _invalidate()
    return True
