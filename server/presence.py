# coding: utf-8
"""房间有人（小米人在传感器）统计：采样表 + 区间派生。

数据表（see.db）：
- presence_samples(ts, sid, present)：presence_watch 每 8 秒写入一条
- presence_sensors(sid, name, room, model, updated)：传感器与房间配置
"""
import datetime
import json
import os
import sqlite3
import time

DB_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'data', 'see.db')
TZ = datetime.timezone(datetime.timedelta(hours=8))
MERGE_GAP = 60       # 无人持续 <60s 视为仍有人（可被 data/presence-policy.json 的 absent_debounce_sec 覆盖）
SAMPLE_STEP = 12     # 段尾默认延长（采样周期约 8s）
MIN_SEG = 8          # 小于 8 秒的抖动不算一段
POLICY_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'data', 'presence-policy.json')


def debounce_sec():
    """无人去抖阈值：连续无人超过它才真正记「无人」，默认 60 秒；每次读取，改策略文件即生效。"""
    try:
        with open(POLICY_FILE, encoding='utf-8') as f:
            d = json.load(f)
        v = int(d.get('absent_debounce_sec', MERGE_GAP))
        return max(0, min(v, 600))
    except Exception:  # noqa: BLE001
        return MERGE_GAP


def connect():
    conn = sqlite3.connect(DB_PATH, timeout=20)
    conn.row_factory = sqlite3.Row
    ensure(conn)
    return conn


def ensure(conn):
    conn.executescript('''
    CREATE TABLE IF NOT EXISTS presence_samples(
        ts INTEGER, sid TEXT, present INTEGER DEFAULT 0,
        PRIMARY KEY(ts, sid));
    CREATE INDEX IF NOT EXISTS idx_presence_sid_ts ON presence_samples(sid, ts);
    CREATE TABLE IF NOT EXISTS presence_sensors(
        sid TEXT PRIMARY KEY, name TEXT DEFAULT '', room TEXT DEFAULT '',
        model TEXT DEFAULT '', updated REAL DEFAULT 0);
    ''')
    conn.commit()


def day_start(ts):
    d = datetime.datetime.fromtimestamp(ts, TZ)
    d0 = d.replace(hour=0, minute=0, second=0, microsecond=0)
    return int(d0.timestamp())


def _on_segments(on_ts, now):
    """把 present=1 的时间戳聚成区间列表 [(start,end,ongoing)]。"""
    out = []
    if not on_ts:
        return out
    cur_s = on_ts[0]
    cur_e = on_ts[0]
    for t in on_ts[1:]:
        if t - cur_e <= MERGE_GAP:
            cur_e = t
        else:
            out.append((cur_s, cur_e, False))
            cur_s = cur_e = t
    last_on = cur_e
    ongoing = (now - last_on) <= MERGE_GAP
    out.append((cur_s, last_on, ongoing))
    segs = []
    for s, e, og in out:
        end = now if og else min(e + SAMPLE_STEP, now)
        if end - s < MIN_SEG:
            continue
        segs.append((s, end, og))
    # 相邻段（去掉短抖动后可能贴在一起）合并
    merged = []
    for s, e, og in segs:
        if merged and s - merged[-1][1] <= MERGE_GAP:
            ps, pe, p_og = merged[-1]
            merged[-1] = (ps, max(pe, e), og)
        else:
            merged.append((s, e, og))
    return merged


def _union(seg_lists):
    """合并多个传感器的区间（同一房间多人/多传感器，去重）。"""
    all_seg = []
    for segs in seg_lists:
        for s, e, og in segs:
            all_seg.append((s, e, og))
    all_seg.sort()
    out = []
    for s, e, og in all_seg:
        if out and s <= out[-1][1]:
            ps, pe, p_og = out[-1]
            out[-1] = (ps, max(pe, e), p_og or og)
        else:
            out.append((s, e, og))
    return out


def _clip_days(segments, days, now):
    """按 UTC+8 自然日切分：返回 (today_segments, day_totals)。
    today_segments: [{start,end,sec,ongoing}]（裁剪到今日 00:00 与 now）
    day_totals: [{date,sec,count}] 最近 days 天（新→旧）
    """
    today0 = day_start(now)
    today_seg = []
    for s, e, og in segments:
        if e <= today0:
            continue
        cs, ce = max(s, today0), min(e, now)
        if ce - cs < MIN_SEG:
            continue
        today_seg.append({'start': cs, 'end': ce, 'sec': ce - cs, 'ongoing': bool(og and e >= now - MERGE_GAP)})
    today_seg.sort(key=lambda x: x['start'])
    totals = []
    for i in range(days):
        d0 = today0 - i * 86400
        d1 = d0 + 86400
        sec = 0
        cnt = 0
        for s, e, og in segments:
            a, b = max(s, d0), min(e, min(d1, now + 1))
            if b > a:
                sec += b - a
                cnt += 1
        totals.append({'date': datetime.datetime.fromtimestamp(d0, TZ).strftime('%m-%d'), 'sec': sec, 'count': cnt})
    return today_seg, totals


LAST24 = 86400
BUCKETS24 = 1440


def _last24(segments, now):
    """最近 24 小时的区间与逐分钟占用（1440 个 '0'/'1'，第 0 格=窗口起点）。"""
    start = (now - LAST24) // 60 * 60
    end = start + BUCKETS24 * 60
    segs = []
    for s, e, og in segments:
        cs, ce = max(s, start), min(e, end, now)
        if ce - cs < MIN_SEG:
            continue
        segs.append({'start': int(cs), 'end': int(ce), 'sec': int(ce - cs),
                     'ongoing': bool(og and e >= now - MERGE_GAP)})
    buckets = bytearray(b'0' * BUCKETS24)
    for x in segs:
        a = max(0, (x['start'] - start) // 60)
        b = min(BUCKETS24 - 1, max(0, (x['end'] - start - 1) // 60))
        for i in range(a, b + 1):
            buckets[i] = 49
    # 补集：窗口内的「无人」时间段
    idle = []
    cur = start
    for x in segs:
        if x['start'] > cur:
            idle.append((cur, x['start']))
        cur = max(cur, x['end'])
    if cur < now:
        idle.append((cur, now))
    idle_segs = []
    for a, b in idle:
        # 无人段同样走去抖阈值：不足 MERGE_GAP 的「无人」（含有人段尾延 12s 造成的缩水）
        # 一律丢弃，视为仍有人，避免出现 <60s 甚至同一分钟内起止的无人行
        if b - a < max(MIN_SEG, MERGE_GAP):
            continue
        idle_segs.append({'start': int(a), 'end': int(b), 'sec': int(b - a),
                          'ongoing': bool(b >= now and not (segs and segs[-1]['ongoing']))})
    return {'start': int(start), 'end': int(end), 'sec': sum(x['sec'] for x in segs),
            'count': len(segs), 'segments': segs,
            'idle': idle_segs, 'idle_sec': sum(x['sec'] for x in idle_segs),
            'buckets': buckets.decode()}


def stats(days=7, now=None):
    global MERGE_GAP
    MERGE_GAP = debounce_sec()
    now = int(now or time.time())
    days = max(1, min(int(days or 7), 30))
    conn = connect()
    try:
        sensors = [dict(r) for r in conn.execute(
            'SELECT sid,name,room,model,updated FROM presence_sensors ORDER BY room, name, sid')]
        oldest = day_start(now) - (days - 1) * 86400
        samples = {}
        for r in conn.execute(
                'SELECT sid, ts, present FROM presence_samples WHERE ts>=? AND ts<=? ORDER BY ts',
                (oldest, now)):
            samples.setdefault(r['sid'], []).append((r['ts'], r['present']))
        out_sensors = []
        seg_by_sid = {}
        for s in sensors:
            sid = s['sid']
            arr = samples.get(sid, [])
            on_ts = [t for t, p in arr if p]
            segs = _on_segments(on_ts, now)
            seg_by_sid[sid] = segs
            last_ts = arr[-1][0] if arr else 0
            present = bool(segs and segs[-1][2])
            since = 0
            for a, b, og in segs:
                if og:
                    since = a
            # 当前状态起点：有人=本段开始；无人=上一段有人结束（无记录则 0）
            state_since = since if present else (int(segs[-1][1]) if segs else 0)
            if not present and state_since > now:
                state_since = now
            today_seg, totals = _clip_days(segs, days, now)
            out_sensors.append({
                'sid': sid, 'name': s['name'] or sid, 'room': s['room'] or '',
                'model': s['model'] or '', 'present': present, 'since': since,
                'state_since': state_since, 'last_ts': last_ts,
                'today': {'sec': sum(x['sec'] for x in today_seg), 'count': len(today_seg),
                          'segments': today_seg},
                'last24': _last24(segs, now),
                'days': totals,
            })
        # 房间聚合
        rooms = {}
        for s in out_sensors:
            rn = s['room'] or '未分配'
            rooms.setdefault(rn, {'room': rn, 'sensors': [], 'seg_lists': []})
            rooms[rn]['sensors'].append(s['sid'])
            rooms[rn]['seg_lists'].append(seg_by_sid.get(s['sid'], []))
        out_rooms = []
        for rn, g in rooms.items():
            segs = _union(g['seg_lists'])
            today_seg, totals = _clip_days(segs, days, now)
            occupied = any(a <= now <= b or og for a, b, og in segs)
            since = 0
            for a, b, og in segs:
                if og:
                    since = a
            state_since = since if occupied else (int(segs[-1][1]) if segs else 0)
            if not occupied and state_since > now:
                state_since = now
            out_rooms.append({
                'room': rn, 'sensors': g['sensors'], 'occupied': bool(occupied),
                'since': since, 'state_since': state_since,
                'today': {'sec': sum(x['sec'] for x in today_seg), 'count': len(today_seg),
                          'segments': today_seg},
                'last24': _last24(segs, now),
                'days': totals,
            })
        out_rooms.sort(key=lambda r: (r['room'] == '未分配', r['room']))
        return {'now': now, 'days': days, 'sensors': out_sensors, 'rooms': out_rooms}
    finally:
        conn.close()


def set_room(sid, room):
    sid = (sid or '').strip()
    room = (room or '').strip()[:40]
    if not sid:
        return False
    conn = connect()
    try:
        conn.execute('INSERT INTO presence_sensors(sid, room, updated) VALUES(?,?,?)'
                     ' ON CONFLICT(sid) DO UPDATE SET room=excluded.room, updated=excluded.updated',
                     (sid, room, time.time()))
        conn.commit()
        return True
    finally:
        conn.close()
