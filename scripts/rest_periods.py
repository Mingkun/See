#!/usr/bin/env python3
"""休息时段台账：rest_periods 表 + 历史回放 + 统计聚合。

rest_watch.py 在每次状态切换时写入（kind=iphone / all）；
首次查询时按 10 分钟步长重放最近 24 小时（gw_samples 的保留期），
回放直接调用 rest_watch.evaluate，保证与线上判定完全同一套代码。
"""
from __future__ import annotations

import datetime
import json
import sqlite3
import time

import rest_watch as rw

ROOT = "/work/see"
DB = ROOT + "/data/see.db"
STATE_FILE = ROOT + "/data/rest-watch-state.json"
TZ = datetime.timezone(datetime.timedelta(hours=8))
SCHEMA = (
    "CREATE TABLE IF NOT EXISTS rest_periods ("
    "kind TEXT NOT NULL, start_ts INTEGER NOT NULL, "
    "end_ts INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(kind, start_ts))",
    "CREATE TABLE IF NOT EXISTS rest_meta (k TEXT PRIMARY KEY, v TEXT)",
)
BACKFILL_KEY = "backfill_v2"
WIN_BACKFILL_KEY = "win_backfill_v3"
LAST_BACKFILL_KEY = "last_backfill_v1"
STEP = 600
ONLINE_WINDOW = 180
NO_TRAFFIC_WINDOW = 300


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB, timeout=20)
    conn.execute("PRAGMA busy_timeout=20000")
    for sql in SCHEMA:
        conn.execute(sql)
    conn.commit()
    return conn


def record(conn: sqlite3.Connection, kind: str, start: int, end: int = 0) -> None:
    """写入/更新一段休息：end=0 表示仍在进行。"""
    if not start:
        return
    conn.execute(
        "INSERT INTO rest_periods(kind,start_ts,end_ts) VALUES(?,?,?) "
        "ON CONFLICT(kind,start_ts) DO UPDATE SET end_ts=excluded.end_ts",
        (kind, int(start), int(end or 0)))
    conn.commit()


def backfill(conn: sqlite3.Connection, now: int) -> None:
    """用 rest_watch.evaluate 以 10 分钟步长重放最近 24 小时并落台账（只跑一次）。"""
    row = conn.execute("SELECT v FROM rest_meta WHERE k=?", (BACKFILL_KEY,)).fetchone()
    if row:
        return
    lo = now - 24 * 3600
    st: dict = {}
    t = ((lo + STEP - 1) // STEP) * STEP
    while t <= now:
        try:
            st2, _act, _msg, trans, _note = rw.evaluate(conn, t, st)
        except Exception:  # noqa: BLE001
            t += STEP
            continue
        for kind, s, e in trans:
            record(conn, kind, s, e)
        st = st2
        t += STEP
    if st.get("resting") and st.get("since"):
        record(conn, "iphone", int(st["since"]), 0)
    if st.get("away") and st.get("away_since"):
        record(conn, "away", int(st["away_since"]), 0)
    if st.get("all_resting") and st.get("all_since"):
        record(conn, "all", int(st["all_since"]), 0)
    conn.execute("INSERT OR REPLACE INTO rest_meta(k,v) VALUES(?,?)",
                 (BACKFILL_KEY, str(now)))
    conn.commit()
    _backfill_win(conn, now)


def _backfill_win(conn, now: int) -> None:
    """Windows 与 iPhone 同一份 rest_watch.evaluate_named 回放（独立标记，只跑一次）。"""
    row = conn.execute("SELECT v FROM rest_meta WHERE k=?", (WIN_BACKFILL_KEY,)).fetchone()
    if row:
        return
    lo = now - 24 * 3600
    # 网关对同一 devkey 交替上报 Windows 10 / Windows 11；优先用 Windows 11
    st: dict = {}
    r = conn.execute(
        "SELECT devkey FROM gw_samples WHERE name LIKE 'Windows 11%' AND ts>?"
        " ORDER BY ts DESC LIMIT 1", (now - 7 * 86400,)).fetchone()
    if r:
        st = {"devkey": r[0]}
    t = ((lo + STEP - 1) // STEP) * STEP
    while t <= now:
        try:
            st2, trans, note = rw.evaluate_named(conn, t, rw.WIN_NAME, st)
        except Exception:  # noqa: BLE001
            t += STEP
            continue
        if not note:
            for kind, s0, e in trans:
                record(conn, kind, s0, e)
            st = st2
        t += STEP
    if st.get("resting") and st.get("since"):
        record(conn, "win", int(st["since"]), 0)
    conn.execute("INSERT OR REPLACE INTO rest_meta(k,v) VALUES(?,?)",
                 (WIN_BACKFILL_KEY, str(now)))
    conn.commit()


def _backfill_dev(conn, now: int, devkey: str, name: str) -> None:
    """休息页逐台设备（dev:<devkey>）首次出现时回放最近 24 小时。"""
    mkey = "dev_backfill_v1:" + str(devkey)
    row = conn.execute("SELECT v FROM rest_meta WHERE k=?", (mkey,)).fetchone()
    if row:
        return
    kind = "dev:" + str(devkey)
    st: dict = {"devkey": devkey}
    t = ((now - 24 * 3600 + STEP - 1) // STEP) * STEP
    while t <= now:
        try:
            st2, trans, note = rw.evaluate_named(conn, t, name, st, kind=kind)
        except Exception:  # noqa: BLE001
            t += STEP
            continue
        if not note:
            for k2, s0, e0 in trans:
                record(conn, k2, s0, e0)
            st = st2
        t += STEP
    if st.get("resting") and st.get("since"):
        record(conn, kind, int(st["since"]), 0)
    conn.execute("INSERT OR REPLACE INTO rest_meta(k,v) VALUES(?,?)",
                 (mkey, str(now)))
    conn.commit()


def _backfill_last(conn, now: int, name: str) -> None:
    """全员休息「最后休息设备」台账：首次查询时按 10 分钟步长重放最近 24 小时。"""
    if not name:
        return
    row = conn.execute("SELECT v FROM rest_meta WHERE k=?", (LAST_BACKFILL_KEY,)).fetchone()
    if row:
        return
    st: dict = {}
    t = ((now - 24 * 3600 + STEP - 1) // STEP) * STEP
    while t <= now:
        try:
            st2, trans, note = rw.evaluate_named(conn, t, name, st, kind="last")
        except Exception:  # noqa: BLE001
            t += STEP
            continue
        if not note:
            for k2, s0, e0 in trans:
                record(conn, k2, s0, e0)
            st = st2
        t += STEP
    if st.get("resting") and st.get("since"):
        record(conn, "last", int(st["since"]), 0)
    if st.get("away") and st.get("away_since"):
        record(conn, "last_away", int(st["away_since"]), 0)
    conn.execute("INSERT OR REPLACE INTO rest_meta(k,v) VALUES(?,?)",
                 (LAST_BACKFILL_KEY, str(now)))
    conn.commit()


def _load_state() -> dict:
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _device_online(conn, now: int, name: str, devkey: str | None = None) -> bool | None:
    """设备当前是否在线：取该设备所有合并键的最新一档采样，有 present=1 且足够新。"""
    if not name:
        return None
    try:
        dks = rw._device_keys(conn, now, str(name), devkey)
    except Exception:  # noqa: BLE001
        dks = {str(devkey)} if devkey else set()
    if not dks:
        return False
    marks = ",".join("?" * len(dks))
    row = conn.execute(
        f"SELECT MAX(ts) FROM gw_samples WHERE devkey IN ({marks})", (*dks,)).fetchone()
    if not row or not row[0]:
        return False
    last_ts = int(row[0])
    if last_ts < now - ONLINE_WINDOW:
        return False
    r2 = conn.execute(
        f"SELECT MAX(present) FROM gw_samples WHERE devkey IN ({marks}) AND ts=?",
        (*dks, last_ts)).fetchone()
    return bool(r2 and r2[0])


def _device_no_traffic(conn, now: int, name: str, devkey: str | None = None) -> bool | None:
    """在线但近 5 分钟没有任何上下行流量；离线/无采样不算“无流量”。"""
    if not name:
        return None
    try:
        dks = rw._device_keys(conn, now, str(name), devkey)
    except Exception:  # noqa: BLE001
        dks = {str(devkey)} if devkey else set()
    if not dks:
        return False
    marks = ",".join("?" * len(dks))
    row = conn.execute(
        f"SELECT MAX(present), SUM(CASE WHEN up+down>0 THEN 1 ELSE 0 END) "
        f"FROM gw_samples WHERE devkey IN ({marks}) AND ts>=? AND ts<=?",
        (*dks, now - NO_TRAFFIC_WINDOW, now)).fetchone()
    if not row or not row[0]:
        return False
    return int(row[1] or 0) == 0


def _reconcile(conn, state: dict, now: int) -> None:
    """进行中的时段以实时状态文件为准；线上状态否定的尾部回放段一并清掉。"""
    checked = int(state.get("checked_at") or 0)
    win = state.get("win") if isinstance(state.get("win"), dict) else {}
    last = state.get("last") if isinstance(state.get("last"), dict) else {}
    for kind, flag, since in (
            ("iphone", state.get("resting"), state.get("since")),
            ("away", state.get("away"), state.get("away_since")),
            ("all", state.get("all_resting"), state.get("all_since")),
            ("win", win.get("resting"), win.get("since")),
            ("last", last.get("resting"), last.get("since"))):
        conn.execute("DELETE FROM rest_periods WHERE kind=? AND end_ts=0", (kind,))
        if flag and since:
            conn.execute("DELETE FROM rest_periods WHERE kind=? AND end_ts>?",
                         (kind, int(since) - 60))
            record(conn, kind, int(since), 0)
        elif checked and checked >= now - 1800:
            # 线上刚刚确认「不在休息」：只清「在 checked 时刻仍声称在休息」的幻影段；
            # 正常结束的段（end_ts<=checked）必须保留，否则刚结束的合法休息会被误删
            # （2026-12-25 全员休息 0 分钟事故）
            conn.execute("DELETE FROM rest_periods WHERE kind=? AND start_ts<? AND (end_ts=0 OR end_ts>?)",
                         (kind, checked, checked))
        conn.commit()
    devs = state.get("devs") if isinstance(state.get("devs"), dict) else {}
    for dk, dst in devs.items():
        if not isinstance(dst, dict):
            continue
        kind = "dev:" + str(dk)
        conn.execute("DELETE FROM rest_periods WHERE kind=? AND end_ts=0", (kind,))
        if dst.get("resting") and dst.get("since"):
            since = int(dst.get("since") or 0)
            conn.execute("DELETE FROM rest_periods WHERE kind=? AND end_ts>?",
                         (kind, since - 60))
            record(conn, kind, since, 0)
        elif checked and checked >= now - 1800:
            conn.execute("DELETE FROM rest_periods WHERE kind=? AND start_ts<? AND (end_ts=0 OR end_ts>?)",
                         (kind, checked, checked))
        conn.commit()


def _local_day0(now: int) -> int:
    dt = datetime.datetime.fromtimestamp(now, TZ)
    return int(datetime.datetime(dt.year, dt.month, dt.day, tzinfo=TZ).timestamp())


def stats(days: int = 7, now: int | None = None) -> dict:
    now = int(now or time.time())
    conn = connect()
    try:
        backfill(conn, now)
        _backfill_win(conn, now)
        state = _load_state()
        _backfill_last(conn, now, str((state.get("last") or {}).get("name")
                                     or state.get("all_last_dev") or ""))
        for _dk, _dst in (state.get("devs") or {}).items():
            if isinstance(_dst, dict) and _dst.get("name"):
                _backfill_dev(conn, now, str(_dk), str(_dst.get("name")))
        _reconcile(conn, state, now)
        win = state.get("win") if isinstance(state.get("win"), dict) else {}
        last = state.get("last") if isinstance(state.get("last"), dict) else {}
        day0 = _local_day0(now)
        frm = day0 - (days - 1) * 86400
        rows = conn.execute(
            "SELECT kind,start_ts,end_ts FROM rest_periods"
            " WHERE end_ts=0 OR end_ts>=? ORDER BY start_ts", (frm,)).fetchall()
    except Exception:
        conn.close()
        raise
    out = {}
    specs = [
            ("iphone", str(state.get("name") or rw.TARGET_NAME),
             bool(state.get("resting")), int(state.get("since") or 0),
             str(state.get("name") or rw.TARGET_NAME), state.get("devkey")),
            ("all", "全员休息", bool(state.get("all_resting")),
             int(state.get("all_since") or 0), None, None),
            ("win", str(win.get("name") or rw.WIN_NAME),
             bool(win.get("resting")), int(win.get("since") or 0),
             str(win.get("name") or rw.WIN_NAME), win.get("devkey")),
            ("away", str(state.get("name") or rw.TARGET_NAME),
             bool(state.get("away")), int(state.get("away_since") or 0),
             str(state.get("name") or rw.TARGET_NAME), state.get("devkey")),
            ("last", str(last.get("name") or state.get("all_last_dev") or "最后休息设备"),
             bool(last.get("resting")), int(last.get("since") or 0),
             str(last.get("name") or state.get("all_last_dev") or ""), last.get("devkey"))]
    for _dk, _dst in (state.get("devs") or {}).items():
        if isinstance(_dst, dict) and _dst.get("name"):
            specs.append(("dev:" + str(_dk), str(_dst.get("name")),
                          bool(_dst.get("resting")), int(_dst.get("since") or 0),
                          str(_dst.get("name")), _dst.get("devkey")))
    for kind, label, flag, since, _dname, _dkey in specs:
        online = _device_online(conn, now, _dname, _dkey) if _dname else None
        no_traffic = (_device_no_traffic(conn, now, _dname, _dkey)
                      if _dname and online is True else False)
        periods = []
        for k, s, e in rows:
            if k != kind:
                continue
            e = int(e or now)
            if e <= frm:
                continue
            periods.append((int(s), max(int(s), min(e, now))))
        today_sec = today_cnt = today_longest = 0
        total_sec = total_cnt = 0
        buckets = [0] * days
        max_buckets = [0] * days
        day_segs = [[] for _ in range(days)]
        for s, e in periods:
            dur = e - s
            total_sec += dur
            total_cnt += 1
            if e > day0:
                a, b = max(s, day0), e
                today_sec += b - a
                today_cnt += 1
                today_longest = max(today_longest, b - a)
            # 跨午夜的时段要按天拆分计入（只按开始日归桶会让次日少算）
            if e > frm:
                i0 = max(0, (max(s, frm) - frm) // 86400)
                i1 = min(days - 1, (e - 1 - frm) // 86400)
                for i in range(i0, i1 + 1):
                    b0 = frm + i * 86400
                    seg_s, seg_e = max(s, b0), min(e, b0 + 86400)
                    part = max(0, seg_e - seg_s)
                    buckets[i] += part
                    if part > max_buckets[i]:
                        max_buckets[i] = part
                    if part > 0:
                        day_segs[i].append({"s": seg_s, "e": seg_e, "sec": part})
        day_list = []
        max_day_list = []
        for i in range(days):
            d = datetime.datetime.fromtimestamp(frm + i * 86400, TZ)
            day_list.append({"d": d.strftime("%m-%d"), "sec": buckets[i],
                             "segs": day_segs[i]})
            max_day_list.append({"d": d.strftime("%m-%d"), "sec": max_buckets[i],
                                 "segs": day_segs[i]})
        recent = [{"s": s, "e": e, "sec": e - s}
                  for s, e in reversed(periods[-8:])]
        # 今日全部分段（供休息页「全员休息 今日」点开查看：起止时间/时长/是否进行中）
        today_segments = []
        for s, e in periods:
            if e > day0:
                a = max(s, day0)
                today_segments.append({"s": a, "e": e, "sec": e - a,
                                       "ongoing": e >= now - 30})
        out[kind] = {
            "label": label, "resting": flag, "since": since, "online": online,
            "noTraffic": no_traffic,
            "today": {"sec": today_sec, "count": today_cnt, "longest": today_longest},
            "total": {"sec": total_sec, "count": total_cnt},
            "days": day_list, "max_days": max_day_list, "recent": recent,
            "today_segments": today_segments,
        }
    conn.close()
    return {"now": now, "days": days, "kinds": out}


def _merge_iv(ivs):
    out = []
    for s, e in sorted(ivs):
        if out and s <= out[-1][1]:
            if e > out[-1][1]:
                out[-1][1] = e
        else:
            out.append([s, e])
    return [(a, b) for a, b in out]


def _complement_iv(blocks, lo, hi, min_sec=60):
    """[lo,hi] 内不在 blocks 里的时间（休息的空档=活动）。"""
    out = []
    cur = lo
    for s, e in blocks:
        s, e = max(s, lo), min(e, hi)
        if e <= cur:
            continue
        if s > cur and s - cur >= min_sec:
            out.append((cur, s))
        cur = max(cur, e)
        if cur >= hi:
            break
    if hi - cur >= min_sec:
        out.append((cur, hi))
    return out


def activity_stats(days: int = 7, now: int | None = None) -> dict:
    """活动统计：取休息台账（rest_periods）的空档——设备不在休息的时间段。"""
    now = int(now or time.time())
    base = stats(days=days, now=now)
    conn = connect()
    try:
        day0 = _local_day0(now)
        frm = day0 - (days - 1) * 86400
        rows = conn.execute(
            "SELECT kind, start_ts, end_ts FROM rest_periods"
            " WHERE end_ts=0 OR end_ts>=? ORDER BY start_ts", (frm,)).fetchall()
        firsts = conn.execute(
            "SELECT kind, MIN(start_ts) FROM rest_periods GROUP BY kind").fetchall()
    finally:
        conn.close()
    first_map = {str(k): int(v) for k, v in firsts if v}
    rest_map, away_list = {}, []
    for k, s, e in rows:
        k = str(k)
        se = (int(s), int(e or now))
        if k == 'away':
            away_list.append(se)
        else:
            rest_map.setdefault(k, []).append(se)

    out = {}
    for kind, kd in (base.get('kinds') or {}).items():
        if kind in ('away', 'last'):
            continue
        label = str(kd.get('label') or kind)
        if kind == 'all':
            label = '全员活动'
        lo = max(frm, first_map.get(kind, frm))
        blocks = rest_map.get(kind, [])
        if kind == 'iphone' and away_list:
            blocks = blocks + away_list
        blocks = _merge_iv(blocks)
        acts = [iv for iv in _complement_iv(blocks, lo, now) if iv[1] - iv[0] >= 60]

        today_sec = today_cnt = today_longest = 0
        total_sec = total_cnt = 0
        buckets = [0] * days
        day_segs = [[] for _ in range(days)]
        for s, e in acts:
            dur = e - s
            total_sec += dur
            total_cnt += 1
            if e > day0:
                a = max(s, day0)
                b = e
                today_sec += b - a
                today_cnt += 1
                today_longest = max(today_longest, b - a)
            i0 = max(0, (max(s, frm) - frm) // 86400)
            i1 = min(days - 1, (e - 1 - frm) // 86400)
            for i in range(i0, i1 + 1):
                b0 = frm + i * 86400
                seg_s, seg_e = max(s, b0), min(e, b0 + 86400)
                part = seg_e - seg_s
                if part > 0:
                    buckets[i] += part
                    day_segs[i].append({"s": seg_s, "e": seg_e, "sec": part})
        day_list = []
        for i in range(days):
            d = datetime.datetime.fromtimestamp(frm + i * 86400, TZ)
            day_list.append({"d": d.strftime("%m-%d"), "sec": buckets[i], "segs": day_segs[i]})
        recent = [{"s": s, "e": e, "sec": e - s} for s, e in reversed(acts[-8:])]
        today_segments = []
        for s, e in acts:
            if e > day0:
                a = max(s, day0)
                today_segments.append({"s": a, "e": e, "sec": e - a, "ongoing": e >= now - 30})
        active = bool(acts and acts[-1][1] >= now - 30)
        out[kind] = {
            "label": label, "active": active,
            "since": int(acts[-1][0]) if active else 0,
            "online": kd.get("online"), "noTraffic": kd.get("noTraffic"),
            "today": {"sec": today_sec, "count": today_cnt, "longest": today_longest},
            "total": {"sec": total_sec, "count": total_cnt},
            "days": day_list, "recent": recent, "today_segments": today_segments,
        }
    return {"now": now, "days": days, "kinds": out}


if __name__ == "__main__":
    import sys
    d = int(sys.argv[1]) if len(sys.argv) > 1 else 7
    print(json.dumps(stats(d), ensure_ascii=False, indent=1))
