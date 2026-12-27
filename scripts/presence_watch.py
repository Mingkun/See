#!/usr/bin/env python3
# coding: utf-8
"""小米「人在传感器」轮询：米家云 API → see.db 的 presence_samples / presence_sensors。

凭据文件：/etc/see/xiaomi.env（600），内容：
  XIAOMI_USER=小米账号/手机号/邮箱/小米ID
  XIAOMI_PASS=密码
可选：
  XIAOMI_COUNTRY=cn
  PRESENCE_POLL=8

传感器经小爱音箱（蓝牙 Mesh 网关）接入米家，本地读不到，只能走米家云 miotspec/prop/get。
未建凭据文件时本脚本每 30 秒检查一次，不报错退出，等文件出现后自动开始轮询。
"""
from __future__ import annotations

import datetime
import json
import os
import re
import socket
import sqlite3
import sys
import time

from micloud import MiCloud
from micloud.miotspec import MiotSpec
import requests

ROOT = "/work/see"
DB = ROOT + "/data/see.db"
ENV_FILE = "/etc/see/xiaomi.env"
SPEC_CACHE = ROOT + "/data/presence-specs.json"
MANUAL_FILE = ROOT + "/data/presence-sensors.json"   # 可选：{ "sensor名或did": {"siid":2,"piid":1} }
POLL_DEFAULT = 8


socket.setdefaulttimeout(30)   # 米家云偶发挂起连接：无超时会卡死整条轮询循环（2026-12-27 事故）

def log(msg):
    ts = datetime.datetime.now().strftime("%m-%d %H:%M:%S")
    print(f"{ts} {msg}", flush=True)


def read_env():
    env = {}
    try:
        with open(ENV_FILE, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    except FileNotFoundError:
        return {}
    except Exception as exc:  # noqa: BLE001
        log(f"读取 {ENV_FILE} 失败: {exc}")
        return {}
    return env


def db_conn():
    conn = sqlite3.connect(DB, timeout=20)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS presence_samples(
        ts INTEGER, sid TEXT, present INTEGER DEFAULT 0,
        PRIMARY KEY(ts, sid));
    CREATE INDEX IF NOT EXISTS idx_presence_sid_ts ON presence_samples(sid, ts);
    CREATE TABLE IF NOT EXISTS presence_sensors(
        sid TEXT PRIMARY KEY, name TEXT DEFAULT '', room TEXT DEFAULT '',
        model TEXT DEFAULT '', updated REAL DEFAULT 0);
    """)
    conn.commit()
    return conn




def _has_credentials(env):
    return bool(env.get("XIAOMI_PASS_TOKEN")) or (
        bool(env.get("XIAOMI_USER")) and bool(env.get("XIAOMI_PASS")))


def make_client(env):
    """优先用 passToken 换取 serviceToken/ssecurity（免密码、免短信）；否则用账号密码登录。"""
    pt = env.get("XIAOMI_PASS_TOKEN")
    if pt:
        ck = {"passToken": pt}
        if env.get("XIAOMI_USER_ID"):
            ck["userId"] = env["XIAOMI_USER_ID"]
        if env.get("XIAOMI_CUSER_ID"):
            ck["cUserId"] = env["XIAOMI_CUSER_ID"]
        s = requests.Session()
        s.cookies.update(ck)
        r = s.get("https://account.xiaomi.com/pass/serviceLogin?sid=xiaomiio&_json=true", timeout=20)
        j = json.loads(r.text.replace("&&&START&&&", ""))
        if j.get("result") != "ok":
            raise RuntimeError(f"passToken 登录失败: {j.get('desc') or j.get('code')}")
        loc = j.get("location")
        tok = None
        if loc:
            r3 = s.get(loc, timeout=20)
            tok = r3.cookies.get("serviceToken") or s.cookies.get("serviceToken")
        m = MiCloud(None, None)
        m.user_id = str(j.get("userId") or env.get("XIAOMI_USER_ID") or "")
        m.service_token = tok or env.get("XIAOMI_SERVICE_TOKEN")
        m.ssecurity = j.get("ssecurity") or env.get("XIAOMI_SSECURITY")
        m.cuser_id = j.get("cUserId") or ck.get("cUserId")
        m._init_session()
        if not (m.service_token and m.ssecurity and m.user_id):
            raise RuntimeError("passToken 登录返回缺少 serviceToken/ssecurity/userId")
        return m
    m = MiCloud(env.get("XIAOMI_USER"), env.get("XIAOMI_PASS"))
    if not m.login():
        raise RuntimeError("米家账号密码登录失败")
    return m


def load_spec_cache():
    try:
        with open(SPEC_CACHE, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def save_spec_cache(cache):
    tmp = SPEC_CACHE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False)
    os.replace(tmp, SPEC_CACHE)


def find_occupancy_props(schema):
    """从 miot spec 里找占用/有人属性，返回 [(siid, piid)]。"""
    out = []
    for svc in schema.get("services") or []:
        for prop in svc.get("properties") or []:
            nm = ((prop.get("name") or "") + " " + (prop.get("type") or "")).lower()
            if any(x in nm for x in ("occupancy", "presence", "motion", "someone", "human")):
                out.append((svc.get("iid"), prop.get("iid")))
    return out


UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"


def fetch_spec_by_model(model):
    """按设备型号从 home.miot-spec.com 取 MIoT 规范（设备没有 urn 时用）。"""
    resp = requests.get("https://home.miot-spec.com/api/spec/" + model,
                        headers={"User-Agent": UA}, timeout=20)
    resp.raise_for_status()
    return resp.json()


def discover_sensors(m, devices, cache):
    """返回 {did: {"siid":..,"piid":..,"name":..,"model":..}}。"""
    manual = {}
    try:
        with open(MANUAL_FILE, encoding="utf-8") as f:
            manual = json.load(f) or {}
    except Exception:  # noqa: BLE001
        pass
    result = {}
    dirty = False
    for d in devices:
        did = str(d.get("did") or "")
        name = str(d.get("name") or "")
        model = str(d.get("model") or "")
        urn = str(d.get("urn") or "")
        key = did or name
        if key in manual:
            result[did] = {"siid": int(manual[key]["siid"]), "piid": int(manual[key]["piid"]),
                           "name": name, "model": model}
            continue
        if model in manual:
            result[did] = {"siid": int(manual[model]["siid"]), "piid": int(manual[model]["piid"]),
                           "name": name, "model": model}
            continue
        # 初筛：名字/型号像人在传感器，或有 urn 的蓝牙子设备都试（结果按 urn/型号 缓存）
        looks = any(x in (name + model).lower() for x in ("人在", "presence", "occupancy", "occupy", "人体"))
        cache_key = urn or ("model:" + model)
        if not urn and not model:
            continue
        if not urn and not looks and cache_key not in cache:
            continue
        if cache_key not in cache:
            try:
                if urn:
                    schema = MiotSpec.get_spec_for_urn(urn)
                else:
                    schema = fetch_spec_by_model(model)
                props = find_occupancy_props(schema)
                cache[cache_key] = props
                dirty = True
            except Exception as exc:  # noqa: BLE001
                cache[cache_key] = []
                dirty = True
                log(f"取 spec 失败 {name} {urn or model}: {exc}")
                if not looks:
                    continue
        props = cache.get(cache_key) or []
        if props:
            siid, piid = props[0]
            result[did] = {"siid": siid, "piid": piid, "name": name, "model": model}
    if dirty:
        try:
            save_spec_cache(cache)
        except Exception:  # noqa: BLE001
            pass
    return result


def api_url(m, country):
    return m._get_api_url(country) + "/miotspec/prop/get"


def poll_once(m, sensors, country, conn):
    params = []
    meta = {}
    for did, s in sensors.items():
        params.append({"did": did, "siid": s["siid"], "piid": s["piid"]})
        meta[did] = s
    if not params:
        return 0
    payload = {"params": params, "datatype": 1}
    resp = m.request(api_url(m, country), {"data": json.dumps(payload)})
    if isinstance(resp, bytes):
        resp = resp.decode("utf-8", "replace")
    data = json.loads(resp) if isinstance(resp, str) else resp
    ts = int(time.time())
    rows = []
    for item in (data or {}).get("result") or []:
        did = str(item.get("did") or "")
        if did not in meta:
            continue
        val = item.get("value")
        if isinstance(val, bool):
            present = int(val)
        elif isinstance(val, (int, float)):
            present = 1 if val else 0
        elif isinstance(val, str):
            present = 1 if val.strip().lower() in ("1", "true", "on", "有人") else 0
        else:
            present = 0
        rows.append((ts, did, present))
        if item.get("code") not in (0, None) and not rows:
            log(f"属性读取失败 {meta[did]['name']} code={item.get('code')}")
    if not rows:
        return 0
    conn.executemany(
        "INSERT INTO presence_samples(ts,sid,present) VALUES(?,?,?)"
        " ON CONFLICT(ts,sid) DO UPDATE SET present=excluded.present", rows)
    conn.executemany(
        "INSERT INTO presence_sensors(sid,name,room,model,updated) VALUES(?,?,?,?,?)"
        " ON CONFLICT(sid) DO UPDATE SET name=excluded.name, model=excluded.model, updated=excluded.updated",
        [(did, meta[did]["name"], "", meta[did]["model"], time.time()) for did in meta])
    conn.commit()
    return len(rows)


def main():
    loop_once = "--once" in sys.argv
    env = read_env()
    if not _has_credentials(env):
        log(f"等待凭据：请创建 {ENV_FILE}（XIAOMI_PASS_TOKEN 或 XIAOMI_USER / XIAOMI_PASS，权限 600）")
        if loop_once:
            return 2
        while True:
            time.sleep(30)
            env = read_env()
            if _has_credentials(env):
                break
    country = env.get("XIAOMI_COUNTRY") or "cn"
    try:
        poll_sec = max(3, min(int(env.get("PRESENCE_POLL") or POLL_DEFAULT), 60))
    except Exception:  # noqa: BLE001
        poll_sec = POLL_DEFAULT
    conn = db_conn()
    m = None
    sensors = {}
    last_discover = 0.0
    cache = load_spec_cache()

    def _env_mtime():
        try:
            return os.path.getmtime(ENV_FILE)
        except Exception:  # noqa: BLE001
            return 0.0

    env_mtime = _env_mtime()
    consec_fail = 0
    while True:
        try:
            mt = _env_mtime()
            if mt != env_mtime:
                env_mtime = mt
                env = read_env()
                m = None
                sensors = {}
                log("检测到凭据文件变化，重新登录")
            if m is None:
                m = make_client(env)
                log("米家登录成功")
            now = time.time()
            if now - last_discover > 600 or not sensors:
                devices = m.get_devices(country=country) or []
                new_sensors = discover_sensors(m, devices, cache)
                if new_sensors or not sensors:
                    sensors = new_sensors
                    names = [f"{v['name']}({k[-6:]})" for k, v in sensors.items()]
                    log(f"发现人在传感器 {len(sensors)} 个: {', '.join(names)}")
                last_discover = now
            n = poll_once(m, sensors, country, conn)
            if loop_once:
                return 0 if n >= 0 else 1
            consec_fail = 0
            if not getattr(main, "_beat", 0) or time.time() - main._beat > 3600:
                main._beat = time.time()
                log(f"轮询正常: {n} 条/8s（心跳日志，每小时一条）")
            time.sleep(poll_sec)
        except Exception as exc:  # noqa: BLE001
            log(f"轮询出错: {type(exc).__name__}: {exc}")
            consec_fail += 1
            if loop_once:
                return 1
            if consec_fail >= 40:
                log("连续 40 次轮询失败，退出交由 systemd 重启自愈")
                sys.exit(1)
            m = None
            env = read_env()
            if not _has_credentials(env):
                while not _has_credentials(env):
                    time.sleep(30)
                    env = read_env()
            time.sleep(20)


if __name__ == "__main__":
    sys.exit(main() or 0)
