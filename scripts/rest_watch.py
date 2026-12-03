#!/usr/bin/env python3
"""设备休息监控：判定选定设备进入/结束「休息」，供 OpenClaw 定时触发调用。

口径与流量负载分析一致：
- 每分钟取该分钟内最高一次采样的上行+下行合计（库内单位=字节/10秒，繁忙线 25000 = 20Kbps）
- 繁忙=peak>=25000；低位=在线且<25000；离线/无采样=静默但不计在线低位
- 休息启动：最近 10 个完整分钟全部无繁忙，且其中 >=5 分钟「在线低位」或「夜间离线」
  （夜间离线=23:00-08:59 设备不在网上、且其他设备仍在采样=采集器活着；白天出门离线不报）
  （启动时间=往前回溯最近一个繁忙分钟的后一分钟，最多回看 12 小时）
- 结束=休息期间出现 >=3 个繁忙分钟的簇（结束时间=簇内第一分钟；孤立 1-2 分钟抖动不触发）
  或 白天(09:00-22:59)连续离线 >=60 分钟且采集器仍活着（人带手机出门），
  结束时间=最后一次在线分钟；夜间关机/飞行模式不算结束
设备按「名字」跟踪：同一台设备 DHCP 换 IP 时自动并入（devkey=IP 会变，名字不变）
状态文件 data/rest-watch-state.json：{devkey, name, resting, since, checked_at}
起止消息附带时间线选中列表里其它设备的忙闲（全部空闲=🟢，任一在使用=🟡）。
输出一行 JSON：{action: start|stop|none, message, state, checked_at}
测试：--now <epoch> --state-file <path>（不影响生产状态文件）
"""
from __future__ import annotations

import argparse
import datetime
import json
import sqlite3
import sys
import time

ROOT = "/work/see"
DB = ROOT + "/data/see.db"
STATE_FILE = ROOT + "/data/rest-watch-state.json"
BUSY = 25000          # 繁忙线（字节/10秒）= 合计峰值 20Kbps
TARGET_NAME = "iPhone 16 Pro"  # 监控设备名（devkey=IP 会因 DHCP 变化，故按名字跟踪）
START_MIN = 10        # 休息启动：连续静默分钟数（用户 2026-11-26 起改为 10 分钟）
START_ONLINE = 5      # 其中需「在线低位」的分钟数（防采集器停报误判）
END_BUSY = 3          # 休息结束：窗口内繁忙分钟数（滤掉 1-2 分钟的孤立抖动）
OFFLINE_NIGHT = (23, 9)  # 离线视同休息的夜间窗口（本地小时：23:00-08:59；白天出门不算）
LOOKBACK = 12 * 3600  # 启动时间回溯上限
OFFLINE_END_MIN = 60  # 白天连续离线 >=60 分钟 = 带手机离开局域网（结束休息）
TZ = datetime.timezone(datetime.timedelta(hours=8))
UGDEVS_FILE = ROOT + "/data/gw-config.json"   # 时间线选中设备（其他设备忙闲从这里取）
GW_NAMES_FILE = ROOT + "/data/gw-names.json"  # 设备显示名覆盖
OTHERS_WIN = 600  # 其他设备忙闲回看窗口（秒）：与时间线 10 分钟桶一致


def fmt_hm(ts: int) -> str:
    return datetime.datetime.fromtimestamp(ts, TZ).strftime("%m-%d %H:%M")


def fmt_dur(sec: float) -> str:
    m = int(sec // 60)
    h, m = divmod(m, 60)
    return (f"{h} 小时 {m} 分钟" if h else f"{m} 分钟")


def others_status(now: int, exclude: set) -> str:
    """时间线选中列表里其它设备的忙闲摘要（10 分钟窗口，原始采样口径，同时间线判定）。

    - Windows* / 电脑：突发口径，窗口内任一采样下行 ≥ 阈值（100KB / 20KB）
    - 其它设备（iPad、手机等）：任一分钟峰值 ≥ BUSY（与休息判定同一条繁忙线）
    - 窗口内无采样（离线）视为空闲；全部空闲=绿灯，任一在使用=黄灯
    """
    try:
        devs = (json.load(open(UGDEVS_FILE, encoding="utf-8")) or {}).get("ugDevs") or []
    except Exception:
        return ""
    devs = [str(d) for d in devs if d and str(d) not in exclude]
    if not devs:
        return ""
    try:
        names_ov = json.load(open(GW_NAMES_FILE, encoding="utf-8")) or {}
    except Exception:
        names_ov = {}
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=20)
    busy = []
    for dk in devs:
        rows = conn.execute(
            "SELECT ts, name, up, down FROM gw_samples"
            " WHERE devkey=? AND ts>? AND ts<=? AND present=1 ORDER BY ts",
            (dk, now - OTHERS_WIN, now)).fetchall()
        if not rows:
            continue
        nm = str(names_ov.get(dk) or rows[-1][1] or dk)
        if nm.lower().startswith("windows"):
            th = 100000
        elif nm.startswith("电脑"):
            th = 20000
        else:
            th = 0
        if th:
            hit = any((r[3] or 0) >= th for r in rows)
        else:
            mins = {}
            for r in rows:
                m = (r[0] // 60) * 60
                v = (r[2] or 0) + (r[3] or 0)
                if v > mins.get(m, 0):
                    mins[m] = v
            hit = any(v >= BUSY for v in mins.values())
        if hit:
            busy.append(nm)
    conn.close()
    if not busy:
        return "其他设备：🟢 全部空闲"
    return "其他设备：🟡 " + "、".join(dict.fromkeys(busy)) + " 使用中"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--now", type=int, default=None)
    ap.add_argument("--state-file", default=STATE_FILE)
    ap.add_argument("--devkey", default=None)
    args = ap.parse_args()
    now = args.now or int(time.time())
    try:
        st = json.load(open(args.state_file, encoding="utf-8"))
    except Exception:
        st = {}
    name = st.get("name") or TARGET_NAME
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=20)
    # 同一台设备可能因 DHCP 换 IP（实例：192.168.1.58 于 11-27 02:09 换成 192.168.1.35），按名字聚合
    dks = {r[0] for r in conn.execute(
        "SELECT devkey FROM gw_samples WHERE name=? AND ts>=? GROUP BY devkey",
        (name, now - 7 * 86400))}
    if args.devkey:
        dks.add(args.devkey)
    elif st.get("devkey"):
        dks.add(st["devkey"])
    if not dks:
        print(json.dumps({"action": "none", "message": "", "state": st,
                          "checked_at": now, "note": f"未找到设备 {name}"}, ensure_ascii=False))
        return 0
    marks = ",".join("?" * len(dks))
    rows = {r[0]: (r[1] or 0, r[2] or 0) for r in conn.execute(
        f"SELECT (ts/60)*60 m, MAX(up+down) peak, MAX(present) pres "
        f"FROM gw_samples WHERE devkey IN ({marks}) AND ts>=? AND ts<=? GROUP BY m",
        (*dks, now - LOOKBACK, now + 60))}
    other_minutes = {
        r[0] for r in conn.execute(
            f"SELECT DISTINCT (ts/60)*60 FROM gw_samples WHERE devkey NOT IN ({marks}) "
            f"AND ts>=? AND ts<=?",
            (*dks, now - 60 * (START_MIN + 10), now + 60))}
    last = conn.execute(
        f"SELECT devkey FROM gw_samples WHERE devkey IN ({marks}) AND present=1 "
        f"ORDER BY ts DESC LIMIT 1", (*dks,)).fetchone()
    devkey = last[0] if last else sorted(dks)[0]
    conn.close()

    def verdict(m: int) -> str:
        v = rows.get(m)
        if v is None or not v[1]:
            return "none"
        return "busy" if v[0] >= BUSY else "low"

    def night(m: int) -> bool:
        h = datetime.datetime.fromtimestamp(m, TZ).hour
        return h >= OFFLINE_NIGHT[0] or h < OFFLINE_NIGHT[1]

    def qualify(m: int) -> bool:
        v = verdict(m)
        if v == "low":
            return True
        return v == "none" and night(m) and m in other_minutes

    m0 = (now // 60) * 60          # 当前（未完整）分钟
    end_m = m0 - 60                # 最后一个完整分钟
    action, message = "none", ""
    resting = bool(st.get("resting"))
    since = int(st.get("since") or 0)

    if not resting:
        # —— 休息启动检测：最近 30 个完整分钟 ——
        window = [end_m - 60 * i for i in range(START_MIN)]
        vs = [verdict(m) for m in window]
        if "busy" not in vs and sum(1 for m in window if qualify(m)) >= START_ONLINE:
            start = None
            for m in range(end_m, end_m - LOOKBACK, -60):
                if verdict(m) == "busy":
                    start = m + 60
                    break
            if start is None:
                start = end_m - 60 * (START_MIN - 1)
            quiet = [rows[m][0] for m in range(start, end_m + 60, 60)
                     if m in rows and rows[m][1]]
            avg_k = (sum(quiet) / len(quiet) / 10 * 8 / 1000) if quiet else 0
            seg_txt = f"段内均值 {avg_k:.2f} Kbps" if quiet else "设备已离线"
            action = "start"
            message = (f"😴 休息监控：{name} 于 {fmt_hm(start)} 进入休息"
                       f"（已连续静默 {(end_m - start) // 60 + 1} 分钟，{seg_txt}）")
            resting, since = True, start
    else:
        # —— 休息结束检测：自休息开始以来，出现 >=END_BUSY 个繁忙分钟的簇即结束 ——
        # 不用「上次检查」窗口：网关停机/漏跑一轮时窗口会漏掉真正的醒来时刻
        lo = max(since or now - 600, now - LOOKBACK)
        lo_m = (lo // 60) * 60
        busy_ms = [m for m in range(lo_m, m0, 60) if verdict(m) == "busy"]
        clusters = []
        for m in busy_ms:
            if clusters and m - clusters[-1][-1] <= 600:
                clusters[-1].append(m)
            else:
                clusters.append([m])
        hit = next((c for c in clusters if len(c) >= END_BUSY), None)
        if hit:
            end = hit[0]
            action = "stop"
            dur = fmt_dur(end - since) if since else "?"
            message = (f"⏰ 休息监控：{name} 于 {fmt_hm(end)} 结束休息"
                       f"（本次休息 {dur}）")
            resting = False
        else:
            # 白天长时间离线：人起床带手机出门，WiFi 上再也看不到繁忙分钟。
            # 夜间离线（关机/飞行模式）继续算休息，不做结束。
            last_on = max((m for m, v in rows.items() if v[1]), default=0)
            if last_on and not night(m0):
                off_min = (m0 - last_on) // 60
                alive = sum(1 for m in range(m0 - 900, m0, 60) if m in other_minutes) >= 10
                if off_min >= OFFLINE_END_MIN and alive and last_on >= since + 1800:
                    dur = fmt_dur(last_on - since) if since else "?"
                    action = "stop"
                    message = (f"⏰ 休息监控：{name} 于 {fmt_hm(last_on)} 结束休息"
                               f"（设备离开局域网，本次休息 {dur}）")
                    resting = False

    if action != "none":
        suffix = others_status(now, dks)
        if suffix:
            message += "｜" + suffix

    new_state = {"devkey": devkey, "name": name, "resting": resting,
                 "since": since if resting else 0, "checked_at": now}
    if args.state_file == STATE_FILE:
        try:
            with open(STATE_FILE, "w", encoding="utf-8") as f:
                json.dump(new_state, f, ensure_ascii=False)
        except OSError:
            pass
    print(json.dumps({"action": action, "message": message,
                      "state": new_state, "checked_at": now}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
