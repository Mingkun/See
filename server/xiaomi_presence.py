# coding: utf-8
"""小米人在传感器 Pro（xiaomi.sensor_occupy.p1）状态读取与设置。"""
import os
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'server'))
import xiaomi_dev as xd  # noqa: E402

PRESENCE_MODEL = 'xiaomi.sensor_occupy.p1'
# 读取：key -> (siid, piid)
PROPS = {
    'occupancy': (2, 1),      # 有人无人状态
    'has_duration': (2, 3),   # 有人持续时长（规范标注不支持，返回 0）
    'no_duration': (2, 4),    # 无人持续时长（同上）
    'illumination': (2, 5),   # 光照度 lux
    'radar': (2, 6),          # 雷达开启关闭
    'people': (3, 12),        # 人数
    'installation': (3, 1),   # 安装方位
    'response_speed': (3, 5), # 跨区域响应速度
    'indicator': (36, 1),     # 指示灯
}
WRITABLE = {
    'radar': bool,
    'indicator': bool,
    'response_speed': (0, 1, 2),
}
_CACHE = {'ts': 0.0, 'data': None}
_LOCK = threading.Lock()
_DEV = {'ts': 0.0, 'did': None, 'name': '', 'online': False}


def _presence():
    now = time.time()
    if _DEV['did'] and now - _DEV['ts'] < 600:
        return dict(_DEV)
    m = xd.client()
    for d in xd._devices(m):
        if (d.get('model') or '') == PRESENCE_MODEL:
            _DEV.update(ts=now, did=str(d.get('did') or ''), name=d.get('name') or '人在传感器 Pro',
                        online=bool(d.get('isOnline')))
            return dict(_DEV)
    return None


def status(force=False):
    with _LOCK:
        if not force and _CACHE['data'] is not None and time.time() - _CACHE['ts'] < 2.0:
            return _CACHE['data']
    dev = _presence()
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
        if item.get('code') not in (0, None):
            continue
        k = bykey.get((int(item.get('siid') or 0), int(item.get('piid') or 0)))
        if not k:
            continue
        out[k] = item.get('value')
    with _LOCK:
        _CACHE.update(ts=time.time(), data=out)
    return out


def _invalidate():
    with _LOCK:
        _CACHE.update(ts=0.0, data=None)


def set_prop(name, value):
    if name not in WRITABLE:
        raise ValueError('不支持的设置项')
    rule = WRITABLE[name]
    if rule is bool:
        val = bool(value)
    else:
        if isinstance(value, bool):
            raise ValueError('取值无效')
        try:
            val = int(value)
        except Exception:  # noqa: BLE001
            raise ValueError('取值无效')
        if val not in rule:
            raise ValueError(f'取值必须是 {rule} 之一')
    dev = _presence()
    if not dev:
        raise RuntimeError('未发现人在传感器 Pro')
    siid, piid = PROPS[name]
    m = xd.client()
    res = xd._request(m, '/miotspec/prop/set', {'params': [{'did': dev['did'], 'siid': siid,
                                                           'piid': piid, 'value': val}]})
    for item in res.get('result') or []:
        if item.get('code') not in (0, None):
            raise RuntimeError(f'设备返回错误 code={item.get("code")}')
    _invalidate()
    return True
