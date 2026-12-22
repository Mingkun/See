#!/usr/bin/env python3
"""设备休息监控：判定选定设备进入/结束「休息」，供 OpenClaw 定时触发调用。

口径与流量负载分析一致：
- 每分钟取该分钟内最高一次采样的上行+下行合计（库内单位=字节/10秒，繁忙线 25000 = 20Kbps）
- 繁忙=peak>=25000；低位=在线且<25000；离线/无采样=静默但不计在线低位
- 休息启动：最近 10 个完整分钟全部无繁忙，且其中 >=5 分钟「在线低位」；
  非便携设备（Windows/电脑）离线分钟也计入（采集器仍活着即其它设备仍在采样），
  便携设备白天出门离线仍不报
  （启动时间=往前回溯最近一个繁忙分钟的后一分钟，最多回看 12 小时）
- 结束=休息期间出现 >=3 个繁忙分钟的簇（结束时间=簇内第一分钟；孤立 1-2 分钟抖动不触发）
- 便携设备离线口径（用户 2026-12-06 定）：离线前在休息 → 离线期间继续算休息；
  离线前在用 → 无采样 >=15 分钟记为「离开」段（kind=away，第三种状态），设备回来后结束
- 休息启动只认「在线低位」分钟（离线不再视为休息候选）
设备按「名字」跟踪：同一台设备 DHCP 换 IP 时自动并入（devkey=IP 会变，名字不变）
状态文件 data/rest-watch-state.json：{devkey, name, resting, since, checked_at}
起止消息附带时间线选中列表里其它设备的忙闲（全部空闲=🟢，任一在使用=🟡）。
全员休息：选中列表所有设备全部空闲→发「全员休息」通知（action=allrest 同样推送）；
全员休息中任一设备转为繁忙→发「全员休息结束」通知。状态字段 all_resting/all_since。
输出一行 JSON：{action: start|stop|none, message, state, checked_at}
测试：--now <epoch> --state-file <path>（不影响生产状态文件）
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import sqlite3
import sys
import time

ROOT = "/work/see"
DB = ROOT + "/data/see.db"
STATE_FILE = ROOT + "/data/rest-watch-state.json"
BUSY = 25000          # 繁忙线（字节/10秒）= 合计峰值 20Kbps
REAL_MIN = 3          # 非突发设备：一分钟内至少几个「有流量」采样才算人在用
REAL_SAMPLE = 5000    # 「有流量」的单次采样门槛（字节/10秒）
TARGET_NAME = "iPhone 16 Pro"  # 监控设备名（devkey=IP 会因 DHCP 变化，故按名字跟踪）
WIN_NAME = "Windows 11"      # 休息页额外统计的设备（与全员休息同一份判定代码）
START_MIN = 10        # 休息启动：连续静默分钟数（用户 2026-11-26 起改为 10 分钟）
START_ONLINE = 5      # 其中需「在线低位」的分钟数（防采集器停报误判）
END_BUSY = 3          # 休息结束：窗口内繁忙分钟数（滤掉 1-2 分钟的孤立抖动）
LOOKBACK = 12 * 3600  # 启动时间回溯上限
AWAY_MIN = 15         # 便携设备不在休息且连续无采样 >=15 分钟 → 记「离开」段（用户 2026-12-06 定）
IDLE_BACKTRACK = 3600  # 当前离线/在线无流量时，回看多久以内「已满足启动条件」的静默窗口（2026-12-22）
TZ = datetime.timezone(datetime.timedelta(hours=8))
UGDEVS_FILE = ROOT + "/data/gw-config.json"   # 时间线选中设备（其他设备忙闲从这里取）
GW_NAMES_FILE = ROOT + "/data/gw-names.json"  # 设备显示名覆盖
MERGE_FILE = ROOT + "/data/gw-merge.json"    # 同名/手动合并（成员 → 主体），与网页同一份配置
OTHERS_WIN = 600  # 其他设备忙闲回看窗口（秒）：与时间线 10 分钟桶一致
HUMAN_RATIO = 0.045  # 「人在用」上行占比线：突发分钟上行合计 < 4.5%×下行合计 = 纯下载/后台（ACK 为主），判闲
INTER_UP = 5000      # 持续交互签名：单分钟上行 ≥5KB（后台心跳通常 <2KB）
INTER_DOWN = 5000    # 持续交互签名：单分钟下行 ≥5KB（双向同时活跃）
INTER_RATIO = 0.20   # 持续交互签名：上行占比 ≥20%（游戏/语音/聊天；纯下载 ACK 仅 2-4%）
INTER_MAX_RATIO = 3.0  # 持续交互签名：上行不得超过下行的 3 倍（纯上传/云同步后台，实测 4-6 倍）
INTER_MIN = 6        # 10 分钟窗口内 ≥6 个上述分钟才判「在用」（滤掉单分钟抖动）


def fmt_hm(ts: int) -> str:
    return datetime.datetime.fromtimestamp(ts, TZ).strftime("%m-%d %H:%M")


def fmt_dur(sec: float) -> str:
    m = int(sec // 60)
    h, m = divmod(m, 60)
    return (f"{h} 小时 {m} 分钟" if h else f"{m} 分钟")


POLICY_FILE = ROOT + "/data/rest-policy.json"   # 每台设备可调的判定参数（可选覆盖）
_POLICY_CACHE = {"mtime": 0.0, "data": {}}


def _policy_overrides() -> dict:
    try:
        m = os.path.getmtime(POLICY_FILE)
    except OSError:
        return {}
    if _POLICY_CACHE["mtime"] != m:
        try:
            with open(POLICY_FILE, encoding="utf-8") as f:
                d = json.load(f)
        except Exception:  # noqa: BLE001
            d = {}
        _POLICY_CACHE["data"] = d if isinstance(d, dict) else {}
        _POLICY_CACHE["mtime"] = m
    return _POLICY_CACHE["data"]


def _policy(nm: str) -> dict:
    """设备判定参数：一份代码 + 每台设备一组参数。

    默认按设备类型推断；data/rest-policy.json 的 devices.<名字> 可逐项覆盖，
    改参数不用改代码、不用重发版。
      burst_kb    单次下行突发阈值(KB)；null=按分钟峰值 BUSY
      portable    会被人带离局域网（手机/平板）→ 白天长时间离线=结束休息
      human_ratio 突发分钟判「人在用」的上行占比线
      inter_up/inter_down/inter_ratio/inter_max_ratio/inter_min 持续交互签名
    """
    base = {"burst_kb": None, "portable": True, "human_ratio": HUMAN_RATIO,
            "inter_up": INTER_UP, "inter_down": INTER_DOWN,
            "inter_ratio": INTER_RATIO, "inter_max_ratio": INTER_MAX_RATIO,
            "inter_min": INTER_MIN}
    low = str(nm).lower()
    if low.startswith("windows"):
        base.update(burst_kb=100, portable=False)
    elif str(nm).startswith("电脑"):
        base.update(burst_kb=20, portable=False)
    ov = (_policy_overrides().get("devices") or {}).get(str(nm)) or {}
    for k, v in ov.items():
        if k in base and v is not None:
            base[k] = v
    return base


def _dev_policy(nm: str):
    """(阈值字节, 是否突发口径)。"""
    p = _policy(nm)
    if p["burst_kb"]:
        return int(p["burst_kb"]) * 1024, True
    return BUSY, False


def _busy_minutes(conn, nm: str, keys: set, lo: int, hi: int) -> set:
    """该设备（同名 devkey 聚合）在 [lo, hi] 窗口内的「人在用」繁忙分钟集合。

    突发设备（Windows/电脑）：分钟内有 ≥阈值 的单次下行突发，且该分钟上行合计
    ≥ HUMAN_RATIO×下行合计——交互签名。纯下载/后台的 ACK 上行占比实测只有
    2.1–4.0%（打满宽带下载 17GB 也是这个形态），人操作时 5.3–38%；低于线判闲。
    其余设备：任一采样 up+down 峰值 ≥ BUSY。
    """
    if not keys:
        return set()
    marks = ",".join("?" * len(keys))
    args = list(keys) + [lo, hi]
    th, burst = _dev_policy(nm)
    pol = _policy(nm)
    if burst:
        rows = conn.execute(
            f"SELECT (ts/60)*60 m, MAX(down) maxd, SUM(up) su, SUM(down) sd"
            f" FROM gw_samples WHERE devkey IN ({marks})"
            f" AND ts>? AND ts<=? AND present=1 GROUP BY m", args).fetchall()
        busy, inter = set(), []
        for m, maxd, su, sd in rows:
            su = su or 0
            sd = sd or 0
            if maxd >= th and su >= pol["human_ratio"] * max(sd, 1):
                busy.add(m)
            elif (su >= pol["inter_up"] and sd >= pol["inter_down"]
                  and su >= pol["inter_ratio"] * max(sd, 1)
                  and su <= pol["inter_max_ratio"] * max(sd, 1)):
                inter.append(m)
        # 低带宽持续交互（游戏/语音/聊天）：双向流量且方向大致平衡（上行最多 3 倍下行）。
        # 纯上传型后台（云盘同步/备份，实测上行是下行的 4-6 倍）不算人在用。
        # 判定按 10 分钟桶：同一桶内 ≥inter_min 个这样的分钟才算，避免把偶发同步/心跳算进来。
        buckets: dict = {}
        for m in inter:
            buckets.setdefault(m // 600, []).append(m)
        for ms in buckets.values():
            if len(ms) >= pol["inter_min"]:
                busy.update(ms)
        return busy
    # 非突发设备（手机/iPad）追加「持续度」：峰值过线只是前提，该分钟还必须有几个
    # 采样都实际有流量。后台同步/备份的形态是「一个巨峰 + 四五个心跳样本」（实测
    # iPad iCloud 同步只有 1-2 个），人手操作是一分钟内多次持续有流量（iPhone 真实
    # 繁忙分钟 95% 有 4-6 个）。只看峰值会把同步误判成人在用。
    rows = conn.execute(
        f"SELECT (ts/60)*60 m, MAX(up+down) p,"
        f" SUM(CASE WHEN up+down>=? THEN 1 ELSE 0 END) c"
        f" FROM gw_samples WHERE devkey IN ({marks})"
        f" AND ts>? AND ts<=? AND present=1 GROUP BY m HAVING p>=?",
        [REAL_SAMPLE] + list(keys) + [lo, hi, BUSY]).fetchall()
    return {r[0] for r in rows if (r[2] or 0) >= REAL_MIN}


def _last_traffic_minute(conn, keys: set, lo: int, hi: int) -> int:
    """该设备窗口内最后一个「有流量」的分钟（含轻量分钟）。非突发设备休息起点用。"""
    if not keys:
        return 0
    marks = ",".join("?" * len(keys))
    row = conn.execute(
        f"SELECT MAX((ts/60)*60) FROM gw_samples WHERE devkey IN ({marks})"
        f" AND ts>? AND ts<=? AND present=1 AND (up+down)>0",
        (*keys, lo, hi)).fetchone()
    return int(row[0] or 0) if row else 0


ONLINE_WINDOW = 180
NO_TRAFFIC_WINDOW = 300


def _idle_state(conn, dks: set, now: int) -> bool:
    """设备此刻是否处在「在线无流量」或「离线」状态（与休息页状态同口径）。"""
    if not dks:
        return False
    marks = ",".join("?" * len(dks))
    row = conn.execute(
        f"SELECT MAX(ts) FROM gw_samples WHERE devkey IN ({marks})", (*dks,)).fetchone()
    if not row or not row[0] or int(row[0]) < now - ONLINE_WINDOW:
        return True                       # 离线
    r2 = conn.execute(
        f"SELECT MAX(present) FROM gw_samples WHERE devkey IN ({marks}) AND ts=?",
        (*dks, int(row[0]))).fetchone()
    if not (r2 and r2[0]):
        return True                       # 离线
    r3 = conn.execute(
        f"SELECT COUNT(*), SUM(CASE WHEN up+down>0 THEN 1 ELSE 0 END)"
        f" FROM gw_samples WHERE devkey IN ({marks}) AND ts>=? AND ts<=?",
        (*dks, now - NO_TRAFFIC_WINDOW, now)).fetchone()
    if r3 and r3[0] and int(r3[1] or 0) == 0:
        return True                       # 在线无流量
    return False


def _idle_quiet_end(rows: dict, busy: set, end_m: int, now: int) -> int:
    """设备当前离线/在线无流量时，往前找最近一个已满足休息启动的窗口。

    2026-12-22 用户问「iPhone 16 Pro 21:25 后的流量能否纳入休息」：
    使用结束后先有 ≥START_ONLINE 分钟「在线低位且有流量」（心跳级小流量），
    之后才断线；检查任务恰好落在断线后就永远错过启动窗口。
    这里回看 IDLE_BACKTRACK 内最后一个满足「连续 START_MIN 分钟无繁忙 +
    ≥START_ONLINE 分钟在线低位且有流量（peak>0，排除在线无流量的零流量分钟）」
    且其后无繁忙的窗口，返回窗口最后一分钟；找不到返回 0。
    刚用完直接进入在线无流量/离线（无在线低位分钟，如 12-19 17:40）仍不启动。
    """
    last_busy = max((m for m in busy if m >= end_m - IDLE_BACKTRACK), default=0)
    ce = end_m
    while ce >= end_m - IDLE_BACKTRACK and ce > last_busy:
        if ce in busy:
            break
        low = 0
        for i in range(START_MIN):
            m = ce - 60 * i
            v = rows.get(m)
            if v and v[1] and v[0] > 0:
                low += 1
        if low >= START_ONLINE:
            return ce
        ce -= 60
    return 0


def _device_groups(conn, now: int, exclude: set):
    """时间线选中列表展开为 [(显示名, devkey 集合)]（按名字聚合抗换 IP；排除监控目标）。"""
    try:
        cfgd = json.load(open(UGDEVS_FILE, encoding="utf-8")) or {}
        # 休息监控独立设备选择（2026-12-07 与使用时间线分开）；未设置时回退 ugDevs
        devs = cfgd.get("restDevs") or cfgd.get("ugDevs") or []
    except Exception:
        devs = []
    try:
        names_ov = json.load(open(GW_NAMES_FILE, encoding="utf-8")) or {}
    except Exception:
        names_ov = {}
    groups, seen = [], set()
    for dk in [str(d) for d in devs if d]:
        if dk in exclude or dk in seen:
            continue
        row = conn.execute(
            "SELECT name FROM gw_samples WHERE devkey=? AND ts>? ORDER BY ts DESC LIMIT 1",
            (dk, now - 7 * 86400)).fetchone()
        nm = str(names_ov.get(dk) or (row[0] if row else "") or dk)
        keys = {r[0] for r in conn.execute(
            "SELECT devkey FROM gw_samples WHERE name=? AND ts>=? GROUP BY devkey",
            (nm, now - 7 * 86400))}
        keys.add(dk)
        seen |= {k for k in keys}
        groups.append((nm, keys))
    return groups


def _busy_clusters(busy_ms, lo: int, min_len: int = END_BUSY):
    """繁忙分钟按 ≤10 分钟间隔聚簇，只返回 ≥min_len 分钟的簇（与单设备休息结束同口径）。

    1-2 分钟的孤立抖动不算「人在用」——单设备休息的结束条件就是这么定的，
    全员休息必须同口径，否则会出现「设备全休息中、全员却有人使用」的矛盾显示。
    """
    ms = sorted(m for m in busy_ms if m >= lo)
    out = []
    for m in ms:
        if out and m - out[-1][-1] <= 600:
            out[-1].append(m)
        else:
            out.append([m])
    return [c for c in out if len(c) >= min_len]


def all_rest_events(conn, now: int, target_name: str, target_keys: set,
                    all_resting: bool, all_since: int, target_resting: bool = True,
                    target_since: int = 0):
    """全员休息状态机：全部空闲→启动（回溯最后繁忙簇）；任一设备出现繁忙簇→结束。

    返回 (事件文本, all_resting, all_since, info)；info=("start"/"end", start, end) 供台账记录。
    """
    info = None
    groups = [(str(target_name), set(target_keys))]
    groups += _device_groups(conn, now, target_keys)
    if len(groups) < 2:
        return [], all_resting, all_since, info
    win_lo = now - OTHERS_WIN
    busy_now = {}
    for nm, keys in groups:
        bm = _busy_minutes(conn, nm, keys, win_lo, now)
        if bm:
            busy_now[nm] = bm
    # 与单设备同口径：≥END_BUSY 个繁忙分钟的簇才算「人在用」；
    # 孤立 1-2 分钟抖动既不结束全员休息，也不阻止重新开始。
    lo_cl = int(all_since) if (all_resting and all_since) else win_lo
    strong_now = {}
    for nm, keys in groups:
        cs = _busy_clusters(_busy_minutes(conn, nm, keys, lo_cl, now), lo_cl)
        if cs:
            strong_now[nm] = cs[0][0]
    events = []
    if not all_resting:
        if strong_now or not target_resting:
            return [], all_resting, all_since, info
        alive = conn.execute(
            "SELECT COUNT(*) FROM (SELECT DISTINCT (ts/60)*60 FROM gw_samples"
            " WHERE ts>? AND ts<=?)", (now - 900, now)).fetchone()[0] >= 10
        if not alive:
            return [], all_resting, all_since, info
        last_busy = 0
        last_dev = ""
        for nm, keys in groups:
            if target_resting and target_since and nm == str(target_name):
                # 监控目标（iPhone）已判休息：全员休息起点直接用它的休息起点，
                # 避免两处口径（本设备 since 与 _last_traffic_minute）不一致
                if int(target_since) > last_busy:
                    last_busy = int(target_since)
                    last_dev = nm
                continue
            bm = _busy_minutes(conn, nm, keys, now - LOOKBACK, now)
            cs = _busy_clusters(bm, now - LOOKBACK)
            # 有簇按簇尾回溯；没有簇（全是孤立抖动）回退到最后一个繁忙分钟
            endm = cs[-1][-1] if cs else (max(bm) if bm else 0)
            _th, _burst = _dev_policy(nm)
            if not _burst:
                lm = _last_traffic_minute(conn, keys, now - LOOKBACK, now)
                if lm > endm:
                    endm = lm
            if endm and endm + 60 > last_busy:
                last_busy = endm + 60
                last_dev = nm
        all_since = last_busy or win_lo
        all_resting = True
        info = ("start", all_since, 0, last_dev)
        events.append(f"😴 全员休息：选中 {len(groups)} 台设备全部空闲（自 {fmt_hm(all_since)} 起）")
    else:
        if strong_now:
            wake = min(strong_now.values())
            if all_since and wake < all_since:
                wake = all_since
            woke = "、".join(dict.fromkeys(strong_now.keys()))
            dur = fmt_dur(wake - all_since) if all_since else "?"
            events.append(f"⏰ 全员休息结束：{woke} 于 {fmt_hm(wake)} 开始使用"
                          f"（全员休息 {dur}）")
            info = ("end", all_since, wake)
            all_resting, all_since = False, 0
    return events, all_resting, all_since, info


def others_status(conn, now: int, exclude: set) -> str:
    """时间线选中列表里其它设备的忙闲摘要（10 分钟窗口，原始采样口径，同时间线判定）。

    - Windows* / 电脑：突发 + 交互签名（分钟下行突发 ≥100KB/20KB 且上行占比 ≥4.5%；
      纯下载/后台心跳判闲——人点了下载去睡觉、机器自己跑完也算闲）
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
    busy = []
    for dk in devs:
        row = conn.execute(
            "SELECT name FROM gw_samples WHERE devkey=? AND ts>? AND ts<=?"
            " AND present=1 ORDER BY ts DESC LIMIT 1",
            (dk, now - OTHERS_WIN, now)).fetchone()
        if not row:
            continue
        nm = str(names_ov.get(dk) or row[0] or dk)
        if _busy_minutes(conn, nm, {dk}, now - OTHERS_WIN, now):
            busy.append(nm)
    if not busy:
        return "其他设备：🟢 全部空闲"
    return "其他设备：🟡 " + "、".join(dict.fromkeys(busy)) + " 使用中"


def _portable(name: str) -> bool:
    """会被带离局域网的设备（手机/平板）：白天长时间离线=人出门=休息结束。
    台式机/笔记本关机或休眠留在原地，离线仍算休息。"""
    return bool(_policy(name)["portable"])


def _device_eval(conn, now, name: str, dks: set, resting: bool, since: int,
                 away: bool, away_since: int, kind: str):
    """单设备休息状态机——全项目唯一判定（iPhone / Windows / 全员休息都走这里）。

    繁忙 = rest_watch._busy_minutes（含设备类型策略与交互签名），与全线时间线同源。
    便携设备离线：离线前休息 → 休息延续；离线前在用 → 记「离开」段（kind=away）。
    返回 (resting, since, away, away_since, trans, devkey, note)。
    """
    if not dks:
        return resting, since, away, away_since, [], "", f"未找到设备 {name}"
    marks = ",".join("?" * len(dks))
    busy = _busy_minutes(conn, name, dks, now - LOOKBACK, now)
    rows = {r[0]: (r[1] or 0, r[2] or 0) for r in conn.execute(
        f"SELECT (ts/60)*60 m, MAX(up+down) peak, MAX(present) pres "
        f"FROM gw_samples WHERE devkey IN ({marks}) AND ts>=? AND ts<=? GROUP BY m",
        (*dks, now - LOOKBACK, now + 60))}
    last = conn.execute(
        f"SELECT devkey FROM gw_samples WHERE devkey IN ({marks}) AND present=1 "
        f"ORDER BY ts DESC LIMIT 1", (*dks,)).fetchone()
    devkey = last[0] if last else sorted(dks)[0]

    # 非便携设备（Windows/台式机）：离线即按休息处理（休眠/关机/拔网都留在原地）；
    # 仍要求采集器活着（其它设备在采样）的分钟才算，避免采集器停报把所有设备判成休息。
    non_portable = not _portable(name)
    other_minutes = set()
    if non_portable:
        other_minutes = {
            r[0] for r in conn.execute(
                f"SELECT DISTINCT (ts/60)*60 FROM gw_samples WHERE devkey NOT IN ({marks}) "
                f"AND ts>=? AND ts<=?",
                (*dks, now - 60 * (START_MIN + 10), now + 60))}

    def qualify(m: int) -> bool:
        if m in busy:
            return False
        v = rows.get(m)
        if v and v[1]:
            return True                      # 在线且不在用
        return non_portable and m in other_minutes  # 非便携设备离线（采集器还活着）

    m0 = (now // 60) * 60          # 当前（未完整）分钟
    end_m = m0 - 60                # 最后一个完整分钟
    trans = []

    if not resting:
        # —— 休息启动：最近 START_MIN 个完整分钟无一分钟在用，且足够多分钟在线低位/夜间离线 ——
        window = [end_m - 60 * i for i in range(START_MIN)]
        cand = 0
        if (not any(m in busy for m in window)
                and sum(1 for m in window if qualify(m)) >= START_ONLINE):
            if not _idle_state(conn, dks, now):
                cand = end_m
        if not cand and _idle_state(conn, dks, now):
            # 2026-12-19 定：进入「在线无流量」或「离线」时，前面已是休息才继续；
            # 2026-12-22 补充：若断线前已有一段时间「在线低位有小流量」（使用早已结束、
            # 只是检查时已离线），回看补启动；刚用完→零流量/离线仍不启动。
            cand = _idle_quiet_end(rows, busy, end_m, now)
        if cand:
            start = None
            _th, _burst = _dev_policy(name)
            for m in range(cand, cand - LOOKBACK, -60):
                if m in busy:
                    start = m + 60
                    break
                # 非突发设备（手机/平板）：轻量有流量分钟也算「非空闲」，
                # 休息起点从最后一个有流量分钟之后算起（避免把非空闲分钟算进休息）。
                if not _burst:
                    v = rows.get(m)
                    if v and v[0] > 0:
                        start = m + 60
                        break
            if start is None:
                start = cand - 60 * (START_MIN - 1)
            resting, since = True, start
            trans.append((kind, start, 0))
            if away:                       # 已判休息，不再单记「离开」
                away, away_since = False, 0
    else:
        # —— 休息结束：自休息开始以来出现 >=END_BUSY 个在用分钟的簇 ——
        lo = max(since or now - 600, now - LOOKBACK)
        lo_m = (lo // 60) * 60
        busy_ms = [m for m in range(lo_m, m0, 60) if m in busy]
        clusters = []
        for m in busy_ms:
            if clusters and m - clusters[-1][-1] <= 600:
                clusters[-1].append(m)
            else:
                clusters.append([m])
        hit = next((c for c in clusters if len(c) >= END_BUSY), None)
        if hit:
            trans.append((kind, since, hit[0]))
            resting = False
    # —— 「离开」段（仅便携设备）：不在休息时长时间无采样（用户 2026-12-06 定） ——
    awayk = "away" if kind == "iphone" else kind + "_away"
    if away:
        back = min((m for m, v in rows.items() if v and v[1] and m > away_since), default=0)
        if back:
            trans.append((awayk, away_since, back))
            away, away_since = False, 0
    if not away and not resting and _portable(name):
        last_on = max((m for m, v in rows.items() if v and v[1]), default=0)
        if last_on and (m0 - last_on) >= AWAY_MIN * 60:
            away, away_since = True, last_on + 60
            trans.append((awayk, away_since, 0))
    return resting, since, away, away_since, trans, devkey, ""


def _merge_members() -> dict:
    """gw-merge.json 的 成员→主体 映射（手机换 IP/换私有 MAC 后并成同一台）。"""
    try:
        j = json.load(open(MERGE_FILE, encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if isinstance(j, dict) and ("split" in j or "merge" in j):
        return {str(a): str(b) for a, b in (j.get("merge") or {}).items() if a and b and a != b}
    return {str(a): str(b) for a, b in j.items() if a and b and a != b} if isinstance(j, dict) else {}


def _device_keys(conn, now: int, name: str, devkey: str | None = None) -> set:
    # 同一台设备可能因 DHCP 换 IP（实例：192.168.1.58 于 11-27 02:09 换成 192.168.1.35），按名字聚合
    dks = {r[0] for r in conn.execute(
        "SELECT devkey FROM gw_samples WHERE name=? AND ts>=? GROUP BY devkey",
        (name, now - 7 * 86400))}
    if devkey:
        dks.add(devkey)
    mem = _merge_members()
    if mem:
        for member, canon in mem.items():
            if canon in dks:
                dks.add(member)
    return dks


def _rest_dev_targets(conn, now: int, skip_names) -> list:
    """休息监控设备里除固定 iPhone/Windows 之外的设备（用于休息页逐台卡片）。"""
    try:
        cfg = json.load(open(UGDEVS_FILE, encoding="utf-8")) or {}
    except Exception:  # noqa: BLE001
        cfg = {}
    dks = cfg.get("restDevs") or cfg.get("ugDevs") or []
    try:
        names_ov = json.load(open(GW_NAMES_FILE, encoding="utf-8")) or {}
    except Exception:  # noqa: BLE001
        names_ov = {}
    skip = {str(x) for x in (skip_names or []) if x}
    out, seen = [], set()
    for dk in [str(x) for x in dks if x]:
        if dk in seen:
            continue
        seen.add(dk)
        row = conn.execute(
            "SELECT name FROM gw_samples WHERE devkey=? AND ts>? "
            "ORDER BY ts DESC LIMIT 1", (dk, now - 7 * 86400)).fetchone()
        nm = str(names_ov.get(dk) or (row[0] if row else "") or "").strip()
        if not nm or nm in skip:
            continue
        out.append((dk, nm))
    return out


def evaluate(conn, now: int, st: dict, devkey: str | None = None):
    """单次判定（定时任务与历史回放共用）。

    返回 (new_state, action, message, transitions, note)；
    transitions=[(kind, start, end)]，end=0 表示该段刚开始/仍在进行。
    """
    name = st.get("name") or TARGET_NAME
    dks = _device_keys(conn, now, name, devkey or st.get("devkey"))
    if not dks:
        return dict(st), "none", "", [], f"未找到设备 {name}"
    resting, since, away, away_since, trans, dvk, _ = _device_eval(
        conn, now, name, dks, bool(st.get("resting")), int(st.get("since") or 0),
        bool(st.get("away")), int(st.get("away_since") or 0), "iphone")

    # 单设备起止通报已停用（2026-12-04 用户要求）：状态机照常运行更新 resting/since，
    # 但不再推送；只保留全员休息通报（action=allrest）
    arev, all_resting, all_since, ainfo = all_rest_events(
        conn, now, name, dks,
        bool(st.get("all_resting")), int(st.get("all_since") or 0),
        target_resting=resting, target_since=since if resting else 0)
    last_dev = str(st.get("all_last_dev") or "")
    if ainfo:
        trans.append(("all", ainfo[1], ainfo[2]))
        if ainfo[0] == "start" and len(ainfo) > 3 and ainfo[3]:
            last_dev = str(ainfo[3])
    message = "\n".join(m for m in arev if m)
    action = "allrest" if arev else "none"

    new_state = {"devkey": dvk, "name": name, "resting": resting,
                 "away": away, "away_since": away_since if away else 0,
                 "all_resting": all_resting, "all_since": all_since if all_resting else 0,
                 "all_last_dev": last_dev,
                 "since": since if resting else 0, "checked_at": now}
    return new_state, action, message, trans, ""


def evaluate_named(conn, now: int, name: str, st: dict, kind: str = "win"):
    """任意设备休息判定（同一份 _device_eval；kind 决定台账分类）。"""
    st = dict(st or {})
    dks = _device_keys(conn, now, name, st.get("devkey"))
    if not dks:
        return dict(st), [], f"未找到设备 {name}"
    resting, since, away, away_since, trans, dvk, _ = _device_eval(
        conn, now, name, dks, bool(st.get("resting")), int(st.get("since") or 0),
        bool(st.get("away")), int(st.get("away_since") or 0), kind)
    return ({"devkey": dvk, "name": name, "resting": resting,
             "away": away, "away_since": away_since if away else 0,
             "since": since if resting else 0, "checked_at": now}, trans, "")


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
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=20)
    new_state, action, message, trans, note = evaluate(conn, now, st, args.devkey)
    win_old = st.get("win") if isinstance(st.get("win"), dict) else {}
    wst, wtrans, wnote = evaluate_named(
        conn, now, str(win_old.get("name") or WIN_NAME), win_old)
    if not wnote:
        trans += wtrans
        new_state["win"] = wst
    last_name = str(st.get("all_last_dev") or "")
    if last_name:
        lst, ltrans, lnote = evaluate_named(
            conn, now, last_name, st.get("last"), kind="last")
        if not lnote:
            trans += ltrans
            new_state["last"] = lst
    old_devs = st.get("devs") if isinstance(st.get("devs"), dict) else {}
    new_devs = {}
    skip_names = {str(new_state.get("name") or TARGET_NAME),
                  str((new_state.get("win") or {}).get("name") or WIN_NAME)}
    for dk, nm in _rest_dev_targets(conn, now, skip_names):
        prev = old_devs.get(dk) if isinstance(old_devs.get(dk), dict) else {"devkey": dk}
        dst, dtrans, dnote = evaluate_named(conn, now, nm, prev, kind="dev:" + dk)
        if not dnote:
            trans += dtrans
            new_devs[dk] = dst
    new_state["devs"] = new_devs
    conn.close()
    if trans and args.state_file == STATE_FILE:
        try:
            import rest_periods  # 同目录；延迟导入避免与 rest_periods->rest_watch 循环
            rc = rest_periods.connect()
            try:
                for kind, s, e in trans:
                    rest_periods.record(rc, kind, s, e)
            finally:
                rc.close()
        except Exception:  # noqa: BLE001
            pass
    if args.state_file == STATE_FILE:
        try:
            with open(STATE_FILE, "w", encoding="utf-8") as f:
                json.dump(new_state, f, ensure_ascii=False)
        except OSError:
            pass
    out = {"action": action, "message": message,
           "state": new_state, "checked_at": now}
    if note:
        out["note"] = note
    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
