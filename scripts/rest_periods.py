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
STEP = 600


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
    if st.get("all_resting") and st.get("all_since"):
        record(conn, "all", int(st["all_since"]), 0)
    conn.execute("INSERT OR REPLACE INTO rest_meta(k,v) VALUES(?,?)",
                 (BACKFILL_KEY, str(now)))
    conn.commit()


def _win_target(conn, now: int):
    """时间线选中列表里的 Windows 设备（即参与「全员休息」判定的那台）。"""
    for nm, keys in rw._device_groups(conn, now, set()):
        if not str(nm).lower().startswith("windows"):
            continue
        marks = ",".join("?" * len(keys))
        row = conn.execute(
            f"SELECT name FROM gw_samples WHERE devkey IN ({marks}) AND name LIKE 'Windows 11%'"
            f" AND ts>? ORDER BY ts DESC LIMIT 1", (*keys, now - 7 * 86400)).fetchone()
        return (str(row[0]) if row else str(nm)), keys
    return "", set()


def _rebuild_win(conn, now: int):
    """按「全员休息」同一套 busy 判定推算 Windows 休息段（最近 24 小时，每次覆盖）。

    无人使用 >=10 分钟即算一段休息；结束=出现使用分钟。设备关机/离网也算无人使用
    （对电脑而言关机就是休息），但要求该分钟网关仍在采样（采集器活着）。
    返回 (显示名, 进行中的 since 或 0)。
    """
    nm, keys = _win_target(conn, now)
    if not keys:
        return "", 0
    lo = now - 24 * 3600
    lo_m = (lo // 60) * 60
    end_m = (now // 60) * 60
    busy = rw._busy_minutes(conn, nm, keys, lo_m, end_m)
    alive = {r[0] for r in conn.execute(
        "SELECT DISTINCT (ts/60)*60 FROM gw_samples WHERE ts>? AND ts<=?",
        (lo_m, end_m))}
    segs = []
    cur = None
    run = 0
    for m in range(lo_m, end_m + 1, 60):
        if m in busy:
            if cur is not None:
                segs.append((cur, m))
                cur = None
            run = 0
            continue
        if m not in alive and cur is None:
            run = 0          # 采集器断档不当作设备休息的开始
            continue
        run += 1
        if cur is None and run >= 10:
            cur = m - (run - 1) * 60
    if cur is not None:
        segs.append((cur, 0))
    conn.execute("DELETE FROM rest_periods WHERE kind='win' AND start_ts>=?",
                 (lo_m - 600,))
    for s0, e0 in segs:
        record(conn, "win", s0, e0)
    since = segs[-1][0] if segs and segs[-1][1] == 0 else 0
    return nm, since


def _load_state() -> dict:
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _reconcile(conn, state: dict, now: int) -> None:
    """进行中的时段以实时状态文件为准；线上状态否定的尾部回放段一并清掉。"""
    checked = int(state.get("checked_at") or 0)
    for kind, flag, since in (
            ("iphone", state.get("resting"), state.get("since")),
            ("all", state.get("all_resting"), state.get("all_since"))):
        conn.execute("DELETE FROM rest_periods WHERE kind=? AND end_ts=0", (kind,))
        if flag and since:
            conn.execute("DELETE FROM rest_periods WHERE kind=? AND end_ts>?",
                         (kind, int(since) - 60))
            record(conn, kind, int(since), 0)
        elif checked and checked >= now - 1800:
            # 线上刚刚确认「不在休息」：回放到现在的尾部段是过期的
            conn.execute("DELETE FROM rest_periods WHERE kind=? AND end_ts>=?",
                         (kind, checked - 600))
        conn.commit()


def _local_day0(now: int) -> int:
    dt = datetime.datetime.fromtimestamp(now, TZ)
    return int(datetime.datetime(dt.year, dt.month, dt.day, tzinfo=TZ).timestamp())


def stats(days: int = 7, now: int | None = None) -> dict:
    now = int(now or time.time())
    conn = connect()
    try:
        backfill(conn, now)
        state = _load_state()
        _reconcile(conn, state, now)
        win_name, win_since = _rebuild_win(conn, now)
        day0 = _local_day0(now)
        frm = day0 - (days - 1) * 86400
        rows = conn.execute(
            "SELECT kind,start_ts,end_ts FROM rest_periods"
            " WHERE end_ts=0 OR end_ts>=? ORDER BY start_ts", (frm,)).fetchall()
    finally:
        conn.close()
    out = {}
    for kind, label, flag, since in (
            ("iphone", str(state.get("name") or rw.TARGET_NAME),
             bool(state.get("resting")), int(state.get("since") or 0)),
            ("all", "全员休息", bool(state.get("all_resting")),
             int(state.get("all_since") or 0)),
            ("win", win_name or "Windows",
             bool(win_since), int(win_since))):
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
        for s, e in periods:
            dur = e - s
            total_sec += dur
            total_cnt += 1
            if e > day0:
                a, b = max(s, day0), e
                today_sec += b - a
                today_cnt += 1
                today_longest = max(today_longest, b - a)
            i = (s - frm) // 86400
            if 0 <= i < days:
                buckets[i] += max(0, min(e, frm + (i + 1) * 86400) - max(s, frm + i * 86400))
        day_list = []
        for i in range(days):
            d = datetime.datetime.fromtimestamp(frm + i * 86400, TZ)
            day_list.append({"d": d.strftime("%m-%d"), "sec": buckets[i]})
        recent = [{"s": s, "e": e, "sec": e - s}
                  for s, e in reversed(periods[-8:])]
        out[kind] = {
            "label": label, "resting": flag, "since": since,
            "today": {"sec": today_sec, "count": today_cnt, "longest": today_longest},
            "total": {"sec": total_sec, "count": total_cnt},
            "days": day_list, "recent": recent,
        }
    return {"now": now, "days": days, "kinds": out}


if __name__ == "__main__":
    import sys
    d = int(sys.argv[1]) if len(sys.argv) > 1 else 7
    print(json.dumps(stats(d), ensure_ascii=False, indent=1))
