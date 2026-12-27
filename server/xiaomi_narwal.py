# coding: utf-8
"""云鲸扫拖机器人（米家第三方云接入，did 以 x. 开头）状态读取与模式切换。

设备：云鲸拖扫一体机器人，米家 App「设备ID」即 x. 开头的完整串。
映射（2026-12-26 与用户逐模式校准）：
  s11.p1 = 电量(%)；s2.p4 = 模式（1扫地/2拖地/3扫拖同时/4先扫后拖，可写）
  s2.p2 = 工作状态原始值（1=单项清洁，14=扫拖组合）；s2.p3 = 原始状态0
  s9.p3 = 清扫历史 JSON（history_list[{area,clean_time,end_time,start_time,task_res}]）
"""
import json
import threading
import time

import xiaomi_dev as xd

NARWAL_DID = 'x.12053.1077320575.QoEsI5qYXO#e1b2dcbfd43748b680ee94b4f6e54d66'
NARWAL_NAME = '云鲸扫拖机器人'
MODES = {1: '扫地', 2: '拖地', 3: '扫拖同时', 4: '先扫后拖'}
_CACHE = {'ts': 0.0, 'data': None}
_LOCK = threading.Lock()


def _invalidate():
    with _LOCK:
        _CACHE.update(ts=0.0, data=None)


def status(force=False):
    """读取云鲸状态：电量/模式/工作状态/清扫历史。8 秒缓存。"""
    with _LOCK:
        if not force and _CACHE['data'] is not None and time.time() - _CACHE['ts'] < 8:
            return _CACHE['data']
    m = xd.client()
    props = [(11, 1), (11, 2), (2, 2), (2, 3), (2, 4), (2, 18), (9, 3)]
    params = [{'did': NARWAL_DID, 'siid': s, 'piid': p} for s, p in props]
    out = {'ok': True, 'device': {'did': NARWAL_DID, 'name': NARWAL_NAME}}
    res = xd._request(m, '/miotspec/prop/get', {'params': params})
    vals = {}
    for item in res.get('result') or []:
        key = (int(item.get('siid') or 0), int(item.get('piid') or 0))
        if item.get('code') == 0:
            vals[key] = item.get('value')
    out['battery'] = int(vals.get((11, 1))) if isinstance(vals.get((11, 1)), (int, float)) else None
    out['battery_state'] = vals.get((11, 2))
    out['work_raw'] = vals.get((2, 2))
    out['station_raw'] = vals.get((2, 18))
    out['state_raw'] = vals.get((2, 3))
    mode = vals.get((2, 4))
    try:
        mode = int(mode)
    except (TypeError, ValueError):
        mode = None
    out['mode'] = mode
    out['mode_name'] = MODES.get(mode)
    hist = []
    try:
        hj = json.loads(vals.get((9, 3)) or '{}')
        for h in hj.get('history_list') or []:
            hist.append({'start': int(h.get('start_time') or 0), 'end': int(h.get('end_time') or 0),
                         'area': h.get('area'), 'clean_time': h.get('clean_time'),
                         'task_res': h.get('task_res')})
        hist.sort(key=lambda x: -x['start'])
        out['total_area'] = hj.get('total_area')
        out['total_count'] = hj.get('total_count')
        out['total_time'] = hj.get('total_time')
    except Exception:
        pass
    out['history'] = hist
    out['updated'] = int(time.time())
    with _LOCK:
        _CACHE.update(ts=time.time(), data=out)
    return out


MODE_START_ACTIONS = {1: 4, 2: 5, 3: 6, 4: 51}   # 扫地→Start Only Sweep，拖地→Start Mop，
                                                   # 扫拖同时→Start Sweep Mop，先扫后拖→Start Sweep Before Mopping
ACTIONS = {'start_mode': (2, None), 'stop': (2, 2), 'gocharge': (2, 3)}


def run_action(siid, aiid, in_list=None):
    """执行 miot 动作（会真实触发机器人行为）。"""
    m = xd.client()
    payload = {'did': NARWAL_DID, 'siid': int(siid), 'aiid': int(aiid), 'in': in_list or []}
    res = xd._request(m, '/miotspec/action', payload)
    for item in res.get('result') or []:
        if item.get('code') not in (0, None):
            raise RuntimeError('动作返回错误 code=%s' % item.get('code'))
    _invalidate()
    return True


def start_clean_by_mode():
    """按当前所选模式启动清洁：扫地→a4，拖地→a5，扫拖同时→a6，先扫后拖→a51。"""
    mode = (status().get('mode') or 3)
    aiid = MODE_START_ACTIONS.get(int(mode), 1)
    return run_action(2, aiid)


def start_mop_wash():
    """基站洗拖布（会真实进水洗拖布）。"""
    return run_action(2, 19)


def start_dry():
    """基站烘干（会真实加热烘干拖布）。"""
    return run_action(2, 20)


def stop_working():
    return run_action(2, 2)


def gocharge():
    return run_action(2, 3)


def set_mode(value):
    """切换清扫模式（1扫地/2拖地/3扫拖同时/4先扫后拖）。下发后机器人按新模式工作。"""
    try:
        value = int(value)
    except (TypeError, ValueError):
        raise ValueError('mode 必须是 1-4')
    if value not in MODES:
        raise ValueError('mode 必须是 %s 之一' % sorted(MODES.keys()))
    m = xd.client()
    res = xd._request(m, '/miotspec/prop/set',
                      {'params': [{'did': NARWAL_DID, 'siid': 2, 'piid': 4, 'value': value}]})
    for item in res.get('result') or []:
        if item.get('code') not in (0, None):
            raise RuntimeError('设备返回错误 code=%s' % item.get('code'))
    _invalidate()
    return True
