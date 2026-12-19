# coding: utf-8
"""小米智能门铃 3（madv.cateye.mi3iot）状态读取与设置。"""
import os
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'server'))
import xiaomi_dev as xd  # noqa: E402

DOORBELL_MODEL = 'madv.cateye.mi3iot'
# 读取：key -> (siid, piid)
PROPS = {
    'status': (2, 2), 'night_shot': (2, 3), 'eco': (2, 6), 'ringtone': (2, 7),
    'alarm_interval': (4, 2), 'sensitivity': (4, 3), 'motion': (4, 4),
    'tamper_alarm': (7, 1), 'battery': (8, 1), 'indicator': (11, 1), 'volume': (12, 1),
    'push_type': (10, 7), 'video_delay': (10, 11), 'video_length': (10, 12),
    'autoreply': (10, 13), 'autoreply_week': (10, 14), 'autoreply_time': (10, 15),
    'autoreply_item': (10, 16), 'ringer_time': (10, 18), 'fw_autoupgrade': (10, 19),
    'motion_time': (10, 38), 'ringer_music': (10, 52), 'vistpush': (10, 53),
    'motionpush': (10, 54),
}
_WRITABLE = {
    'night_shot': (0, 1, 2),
    'eco': bool, 'ringtone': (1, 2, 3),
    'alarm_interval': (0, 5, 15, 30, 60, 180),
    'sensitivity': (0, 1, 2), 'motion': bool, 'tamper_alarm': bool,
    'indicator': bool, 'volume': (0, 100),
    'push_type': (0, 1, 2), 'video_delay': (0, 10),
    'video_length': (10, 15, 20, 30), 'autoreply': bool,
    'autoreply_week': str, 'autoreply_time': str, 'autoreply_item': str,
    'ringer_time': str, 'fw_autoupgrade': bool, 'motion_time': str,
    'ringer_music': (3, 4, 5, 6, 7), 'vistpush': bool, 'motionpush': bool,
}
_CACHE = {'ts': 0.0, 'data': None}
_LOCK = threading.Lock()
_DEV = {'ts': 0.0, 'did': None, 'name': '', 'online': False}


def _doorbell():
    now = time.time()
    if _DEV['did'] and now - _DEV['ts'] < 600:
        return dict(_DEV)
    m = xd.client()
    for d in xd._devices(m):
        if (d.get('model') or '') == DOORBELL_MODEL:
            _DEV.update(ts=now, did=str(d.get('did') or ''), name=d.get('name') or '智能门铃',
                        online=bool(d.get('isOnline')))
            return dict(_DEV)
    return None


def status(force=False):
    with _LOCK:
        if not force and _CACHE['data'] is not None and time.time() - _CACHE['ts'] < 3.0:
            return _CACHE['data']
    dev = _doorbell()
    if not dev:
        return {'ok': True, 'device': None}
    m = xd.client()
    params = [{'did': dev['did'], 'siid': s, 'piid': p} for s, p in PROPS.values()]
    res = xd._request(m, '/miotspec/prop/get', {'params': params, 'datatype': 1})
    bykey = {v: k for k, v in PROPS.items()}
    out = {'ok': True, 'device': {'did': dev['did'], 'name': dev['name'], 'online': dev['online']}}
    for item in res.get('result') or []:
        if str(item.get('did') or '') != dev['did']:
            continue
        k = bykey.get((int(item.get('siid') or 0), int(item.get('piid') or 0)))
        if not k or item.get('code') not in (0, None):
            continue
        out[k] = item.get('value')
    with _LOCK:
        _CACHE.update(ts=time.time(), data=out)
    return out


def _invalidate():
    with _LOCK:
        _CACHE.update(ts=0.0, data=None)


def set_prop(name, value):
    if name not in _WRITABLE:
        raise ValueError('不支持的设置项')
    rule = _WRITABLE[name]
    if rule is bool:
        val = bool(value)
    elif rule is str:
        val = str(value or '').strip()
        if not val:
            raise ValueError('内容不能为空')
    elif isinstance(rule, tuple) and len(rule) == 2 and name == 'volume':
        val = int(value)
        if not (rule[0] <= val <= rule[1]):
            raise ValueError('音量范围 0-100')
    elif isinstance(rule, tuple):
        val = int(value)
        if val not in rule:
            raise ValueError(f'取值必须是 {rule} 之一')
    else:
        val = value
    dev = _doorbell()
    if not dev:
        raise RuntimeError('未发现智能门铃')
    siid, piid = PROPS[name]
    m = xd.client()
    res = xd._request(m, '/miotspec/prop/set', {'params': [{'did': dev['did'], 'siid': siid,
                                                           'piid': piid, 'value': val}]})
    for item in res.get('result') or []:
        if item.get('code') not in (0, None):
            raise RuntimeError(f'设备返回错误 code={item.get("code")}')
    _invalidate()
    return True
