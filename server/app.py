# coding: utf-8
"""see — LAN/WiFi client monitor: Flask API + scanner + gateway traffic monitor."""
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import socket
import subprocess
import threading
import time
import urllib.request

from flask import Flask, jsonify, request, send_from_directory

import store as store_mod
from scanner import Scanner
from sniffer import TrafficMonitor

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
START_TS = time.time()
_LAST_PRUNE = [0.0]

import sys as _sys
_sys.path.insert(0, os.path.join(ROOT, 'scripts'))
import rest_watch as rest_mod  # 「是否在用」判定唯一实现（_busy_minutes + rest-policy.json）


def _live_st(sts, now):
    base = (int(now) // 60) * 60
    return [sts.get(base - 600 + i * 60) for i in range(11)]


def _unified_states(keys, name, frm, end):
    """统一判定（唯一实现）：直接复用休息判定的 _busy_minutes 与 rest-policy.json。

    返回 {分钟起点秒: 2 繁忙（人在用）/ 1 轻量（有流量未达门槛）/ 0 空闲（有采样零流量）}，
    仅包含 present 分钟。时间线（usegrid.ub）、分析页（series.st）只消费这里的结果——
    改判定阈值/规则只需改 rest_watch.py 或 rest-policy.json，所有视图自动跟随。
    """
    import sqlite3 as _sql
    keys = set(keys or [])
    if not keys:
        return {}
    conn = _sql.connect(f"file:{rest_mod.DB}?mode=ro", uri=True, timeout=20)
    try:
        busy = rest_mod._busy_minutes(conn, name, keys, frm, end)
        marks = ','.join('?' * len(keys))
        rows = conn.execute(
            f'SELECT (ts/60)*60 m, MAX(present) p, SUM(up+down) s FROM gw_samples'
            f' WHERE devkey IN ({marks}) AND ts>? AND ts<=? GROUP BY m',
            list(keys) + [frm, end]).fetchall()
    finally:
        conn.close()
    st = {}
    for m, pres, totb in rows:
        if not pres:
            continue
        m = int(m)
        st[m] = 2 if m in busy else (1 if (totb or 0) > 0 else 0)
    return st


def load_config():
    cfg = {}
    path = os.path.join(ROOT, 'see.json')
    if os.path.exists(path):
        cfg = json.load(open(path, encoding='utf-8'))
    cfg.setdefault('port', 5040)
    cfg.setdefault('scan_interval', 10)
    cfg.setdefault('offline_after', 30)
    cfg.setdefault('gateway', 'auto')
    return cfg


def sh(cmd):
    try:
        return subprocess.check_output(cmd, shell=True, text=True).strip()
    except Exception:  # noqa: BLE001
        return ''


def detect_iface():
    out = sh("ip route show default | awk '{print $5}' | head -1")
    return out or 'eth0'


def iface_cidr(iface):
    out = sh(f"ip -o addr show dev {iface} | awk '$3==\"inet\" {{print $4}}' | head -1")
    if out:
        return out  # e.g. 10.7.0.3/22
    # Termux 等无 iproute2 环境：UDP 探测本机出口 IP，按 /24 猜测
    try:
        sk = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sk.connect(('8.8.8.8', 80))
        ip = sk.getsockname()[0]
        sk.close()
        return ip + '/24'
    except Exception:  # noqa: BLE001
        return 


cfg = load_config()
IFACE = cfg.get('iface') or detect_iface()
CIDR = iface_cidr(IFACE)
OWN_IP = CIDR.split('/')[0] if '/' in CIDR else ''
SUBNET = str(ipaddress.ip_network(CIDR, strict=False)) if '/' in CIDR else ''

ip_forward = False
try:
    ip_forward = open('/proc/sys/net/ipv4/ip_forward').read().strip() == '1'
except Exception:
    pass
gw_cfg = cfg.get('gateway')
GATEWAY = bool(ip_forward) if gw_cfg == 'auto' else (gw_cfg is True)

store = store_mod.Store()
scanner = Scanner(store, SUBNET, IFACE, interval=cfg['scan_interval'], offline_after=cfg['offline_after'], scan_mode=cfg.get('scan_mode', 'auto'))
scanner.prime_known()
_EXTRA_IPS = {OWN_IP} if OWN_IP else set()
local_ips = lambda: scanner.local_ips() | _EXTRA_IPS  # noqa: E731
monitor = TrafficMonitor(IFACE, local_ips, enabled=GATEWAY)

app = Flask(__name__, static_folder=os.path.join(ROOT, 'static'), static_url_path='')

def _rest_backfill_warm():
    """后台预跑休息台账回放，避免首个 /api/rest-stats 请求等待一分钟。"""
    import sys as _sys, threading as _th, time as _t
    def _run():
        for _ in range(3):
            try:
                scripts = os.path.join(ROOT, 'scripts')
                if scripts not in _sys.path:
                    _sys.path.insert(0, scripts)
                import rest_periods
                conn = rest_periods.connect()
                try:
                    rest_periods.backfill(conn, int(_t.time()))
                finally:
                    conn.close()
                return
            except Exception:  # noqa: BLE001
                _t.sleep(30)
    _th.Thread(target=_run, daemon=True).start()


_rest_backfill_warm()
_last_rolled = {}


def start_background():
    scanner.start()
    monitor.start()
    threading.Thread(target=_tick_loop, daemon=True).start()
    if GATEWAY:
        threading.Thread(target=_rollup_loop, daemon=True).start()


def _tick_loop():
    while True:
        time.sleep(2)
        try:
            monitor.tick()
        except Exception:  # noqa: BLE001
            pass


def _rollup_loop():
    while True:
        time.sleep(60)
        try:
            minute = int(time.time()) // 60 - 1
            rows = {}
            with monitor.lock:
                for ip in set(monitor.up) | set(monitor.down):
                    u, d = monitor.up.get(ip, 0), monitor.down.get(ip, 0)
                    lu, ld = _last_rolled.get(ip, (0, 0))
                    if u - lu > 0 or d - ld > 0:
                        rows[ip] = (u - lu, d - ld)
                    _last_rolled[ip] = (u, d)
            if rows:
                store.merge_minute(minute, rows)
        except Exception:  # noqa: BLE001
            pass


def _live_today(ip):
    """today total = DB rollups + un-rolled live delta."""
    base = store.totals_for(ip)
    with monitor.lock:
        u, d = monitor.up.get(ip, 0), monitor.down.get(ip, 0)
    lu, ld = _last_rolled.get(ip, (0, 0))
    return {'up': base['up'] + max(u - lu, 0), 'down': base['down'] + max(d - ld, 0)}


# ---------- pages ----------
@app.route('/')
def index():
    return send_from_directory(os.path.join(ROOT, 'static'), 'index.html')


# ---------- api ----------
@app.get('/api/status')
def api_status():
    devs = scanner.devices()
    online = sum(1 for d in devs if d['online'])
    tot_sp = {'up': 0, 'down': 0}
    if GATEWAY:
        for d in devs:
            sp = monitor.speeds(d['ip'])
            tot_sp['up'] += sp['up']
            tot_sp['down'] += sp['down']
    return jsonify(ok=True, mode='gateway' if GATEWAY else 'observer', iface=IFACE,
                   subnet=SUBNET, ip=OWN_IP, uptime=int(time.time() - START_TS),
                   online=online, devices=len(devs), total_speed=tot_sp,
                   pkt_count=monitor.pkt_count, scan_error=scanner.last_error,
                   last_sweep=scanner.last_sweep)


@app.get('/api/devices')
def api_devices():
    out = []
    for d in scanner.devices():
        ip = d['ip']
        sp = monitor.speeds(ip) if GATEWAY else {'up': 0, 'down': 0}
        sess = monitor.totals(ip) if GATEWAY else {'up': 0, 'down': 0}
        out.append({'mac': d['mac'], 'ip': ip, 'hostname': d['hostname'],
                    'vendor': d['vendor'] or _vendor_of(d['mac']),
                    'online': d['online'], 'last_seen': d['last_seen'], 'speed': sp,
                    'session': sess, 'today': _live_today(ip) if GATEWAY else {'up': 0, 'down': 0}})
    out.sort(key=lambda x: (not x['online'], -(x['speed']['up'] + x['speed']['down'])))
    return jsonify(ok=True, devices=out)


@app.get('/api/events')
def api_events():
    limit = request.args.get('limit', 60, type=int)
    return jsonify(ok=True, events=store.recent_events(min(limit, 300)))


@app.get('/api/device')
def api_device():
    ip = (request.args.get('ip') or '').strip()
    if not ip:
        return jsonify(ok=False, error='missing ip'), 400
    dev = None
    for d in scanner.devices():
        if d['ip'] == ip:
            dev = d
            break
    if dev is None:
        dev = {'ip': ip, 'mac': '', 'hostname': '', 'vendor': '', 'online': False, 'last_seen': 0}
    dev['vendor'] = dev.get('vendor') or _vendor_of(dev.get('mac'))
    series = store.minute_series(ip, 90)
    return jsonify(ok=True, device=dev, series=series,
                   apps=monitor.apps(ip) if GATEWAY else [],
                   today=_live_today(ip) if GATEWAY else {'up': 0, 'down': 0},
                   session=monitor.totals(ip) if GATEWAY else {'up': 0, 'down': 0})


# 允许携带凭据的来源：公网页 + 手机 app 内置页面(127.0.0.1:5050)。
# 之前是 Access-Control-Allow-Origin: *，等于谁都能从任意站点带着密钥调接口。
ALLOW_ORIGINS = {'https://5130599.best', 'http://127.0.0.1:5050', 'http://localhost:5050'}


def _origin_ok(org):
    if not org:
        return False
    if org in ALLOW_ORIGINS:
        return True
    # 手机上用局域网 IP 打开内置页面时也要能用
    return bool(re.fullmatch(r'http://(127\.0\.0\.1|localhost|(?:10|192\.168|172\.(?:1[6-9]|2\d|3[01]))[\d\.]*):5050', org))


@app.after_request
def _cors(resp):
    if request.path.startswith('/api/'):
        org = request.headers.get('Origin') or ''
        if _origin_ok(org):
            resp.headers['Access-Control-Allow-Origin'] = org
            resp.headers['Vary'] = 'Origin'
        resp.headers['Access-Control-Allow-Headers'] = 'Content-Type, X-See-Key, X-See-Session'
        resp.headers['Access-Control-Allow-Methods'] = 'GET, POST, OPTIONS'
        resp.headers['Cache-Control'] = 'no-store'
    elif request.path == '/downloads/see-version.json':
        resp.headers['Access-Control-Allow-Origin'] = '*'
    return resp


CFG_PATH = os.path.join(ROOT, 'data', 'gw-config.json')
PREF_PATH = os.path.join(ROOT, 'data', 'ui-prefs.json')
# 允许存到后端的界面偏好（白名单，值是类型），换设备登录也认这份
PREF_KEYS = {'hour_desc': bool, 'obsSrc': str}   # obsSrc: collector|local（观察页数据源）
KEY_PATH = os.path.join(ROOT, 'data', 'api-key.txt')
# 换密钥时的过渡：旧密钥放这里，只在 KEY_GRACE_HOURS 内认（到期自动作废，文件不用删）
KEY_PREV_PATH = os.path.join(ROOT, 'data', 'api-key.prev')
KEY_GRACE_HOURS = 72

# 休息页热加载缓存：/api/gw/keys（120s，设备键列表极少变化）、/api/rest-stats（10s，
# 与 gw_samples 10s 采样节奏一致；页面本身 60s 才整页刷新，10s 内的滞后不可感知）
_GWKEYS_CACHE = {'ts': 0.0, 'days': None, 'keys': None}
_RESTSTATS_CACHE = {'ts': 0.0, 'days': None, 'data': None}
_ACTSTATS_CACHE = {'ts': 0.0, 'days': None, 'data': None}


def _api_key():
    try:
        with open(KEY_PATH, encoding='utf-8') as f:
            k = f.read().strip()
        if k:
            return k
    except Exception:  # noqa: BLE001
        pass
    import secrets as _s
    k = _s.token_hex(16)
    os.makedirs(os.path.dirname(KEY_PATH), exist_ok=True)
    with open(KEY_PATH, 'w', encoding='utf-8') as f:
        f.write(k)
    try:
        os.chmod(KEY_PATH, 0o600)
    except Exception:  # noqa: BLE001
        pass
    return k


def _load_gwcfg():
    try:
        with open(CFG_PATH, encoding='utf-8') as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return {}


def _save_gwcfg(cfg):
    os.makedirs(os.path.dirname(CFG_PATH), exist_ok=True)
    tmp = CFG_PATH + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(cfg, f, ensure_ascii=False)
    try:
        os.chmod(tmp, 0o600)
    except Exception:  # noqa: BLE001
        pass
    os.replace(tmp, CFG_PATH)


LINK_OV_PATH = os.path.join(ROOT, 'data', 'gw-link-overrides.json')

# 这些品类的设备只可能是无线接入；网关把它们记成「有线」，多半是挂在
# 子路由/AP（如 华为路由BE7）的 WiFi 下 —— 默认按无线显示，还可以再手动改。
_WIFI_ONLY_KEYS = (
    '音箱', '音响', '智能屏', '插座', '摄像头', '摄像机', '门铃',
    '扫地', '拖扫', '扫拖', '吸尘', '机器人', '冰箱', '冷柜', '冰柜',
    '洗衣机', '干衣', '空调', '电视', '投影', '净化', '加湿', '风扇',
    '窗帘', '灯', '开关', '传感器', '门锁', '热水', '净水', '马桶',
    '体重秤', '手环', '手表', '手机', 'phone',
)


def _wifi_only_default(name):
    n = str(name or '').lower()
    return any(k in n for k in _WIFI_ONLY_KEYS)


def _load_link_ov():
    try:
        with open(LINK_OV_PATH, encoding='utf-8') as f:
            j = json.load(f)
        return j if isinstance(j, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _save_link_ov(ov):
    os.makedirs(os.path.dirname(LINK_OV_PATH), exist_ok=True)
    tmp = LINK_OV_PATH + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(ov, f, ensure_ascii=False)
    try:
        os.chmod(tmp, 0o600)
    except Exception:  # noqa: BLE001
        pass
    os.replace(tmp, LINK_OV_PATH)


AP_OV_PATH = os.path.join(ROOT, 'data', 'gw-ap-assign.json')


def _load_ap_ov():
    try:
        with open(AP_OV_PATH, encoding='utf-8') as f:
            j = json.load(f)
        return j if isinstance(j, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _save_ap_ov(ov):
    os.makedirs(os.path.dirname(AP_OV_PATH), exist_ok=True)
    tmp = AP_OV_PATH + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(ov, f, ensure_ascii=False)
    try:
        os.chmod(tmp, 0o600)
    except Exception:  # noqa: BLE001
        pass
    os.replace(tmp, AP_OV_PATH)


MERGE_PATH = os.path.join(ROOT, 'data', 'gw-merge.json')


def _load_merge_file():
    """{'split': [不参与同名合并的键], 'merge': {手动指定合并}}；兼容旧格式 {成员:主体}。"""
    try:
        with open(MERGE_PATH, encoding='utf-8') as f:
            j = json.load(f)
    except Exception:  # noqa: BLE001
        return {'split': [], 'merge': {}}
    if isinstance(j, dict) and ('split' in j or 'merge' in j):
        return {'split': [str(x) for x in (j.get('split') or [])],
                'merge': {str(a): str(b) for a, b in (j.get('merge') or {}).items() if a and b and a != b}}
    return {'split': [], 'merge': {str(a): str(b) for a, b in j.items() if a and b and a != b}}


def _save_merge_file(cfg2):
    os.makedirs(os.path.dirname(MERGE_PATH), exist_ok=True)
    tmp = MERGE_PATH + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(cfg2, f, ensure_ascii=False)
    try:
        os.chmod(tmp, 0o600)
    except Exception:  # noqa: BLE001
        pass
    os.replace(tmp, MERGE_PATH)
    _MERGE_CACHE[0] = 0.0     # 立刻失效重算


_MERGE_CACHE = [0.0, {}]


def _merge_map():
    """同名设备缺省合并：同名组里最近活跃的当主体、其余并进去（主网关同一台设备换 IP 后
    历史不再被拆开）；split 名单里的键除外，merge 里的手动指定最优先。60s 缓存。"""
    now = time.time()
    if now - _MERGE_CACHE[0] < 60:
        return dict(_MERGE_CACHE[1])
    mf = _load_merge_file()
    splits = set(mf['split'])
    m = {}
    try:
        keys = store.gw_keys(int(now) - 30 * 86400)
    except Exception:  # noqa: BLE001
        keys = []
    groups = {}
    nm_ov = _load_names()
    for k in keys:
        nm = (nm_ov.get(k['key']) or k.get('name') or '').strip()
        if nm:
            groups.setdefault(nm, []).append(k)
    for ks in groups.values():
        if len(ks) < 2:
            continue
        ks = sorted(ks, key=lambda x: (-(x.get('last_ts') or 0), -int(x.get('present') or 0)))
        canon = ks[0]['key']
        for k in ks[1:]:
            if k['key'] not in splits:
                m[k['key']] = canon
    m.update(mf['merge'])
    _MERGE_CACHE[0] = now
    _MERGE_CACHE[1] = m
    return dict(m)


def _merge_keys(m, key):
    """key 以及挂在它名下的所有成员（含传递链，防 A→B、B→C）。"""
    out = [key]
    grew = True
    while grew:
        grew = False
        for mem, canon in m.items():
            if canon in out and mem not in out:
                out.append(mem)
                grew = True
    return out


def _merge_rows(m, key, frm, to):
    """key+成员的采样按 ts 合并：同一时刻多行优先在线那条（正常换 IP 不重叠，兜底）。"""
    rows = []
    for kk in _merge_keys(m, key):
        try:
            rows.extend(store.gw_series(kk, frm, to))
        except Exception:  # noqa: BLE001
            pass
    rows.sort(key=lambda r: int(r['ts']))
    out = []
    for r in rows:
        t = int(r['ts'])
        if out and int(out[-1]['ts']) == t:
            if r['present'] and not out[-1]['present']:
                out[-1] = r
            continue
        out.append(r)
    return out


NAME_OV_PATH = os.path.join(ROOT, 'data', 'gw-names.json')


def _load_names():
    # 手动改的设备显示名（覆盖网关返回的名字）
    try:
        with open(NAME_OV_PATH, encoding='utf-8') as f:
            j = json.load(f)
        return {str(a): str(b)[:24] for a, b in j.items() if a and b}
    except Exception:  # noqa: BLE001
        return {}


def _save_names(m):
    os.makedirs(os.path.dirname(NAME_OV_PATH), exist_ok=True)
    tmp = NAME_OV_PATH + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(m, f, ensure_ascii=False)
    try:
        os.chmod(tmp, 0o600)
    except Exception:  # noqa: BLE001
        pass
    os.replace(tmp, NAME_OV_PATH)
    _MERGE_CACHE[0] = 0.0     # 改名影响同名分组，立即重算


OUI_PATH = os.path.join(ROOT, 'data', 'oui.json')
_OUI_DB = {}


def _load_oui():
    """IEEE OUI 官方数据库（Wireshark manuf 解析，4 万条）→ MAC 前缀 → 厂商。"""
    global _OUI_DB
    try:
        with open(OUI_PATH, encoding='utf-8') as f:
            _OUI_DB = json.load(f)
    except Exception:  # noqa: BLE001
        _OUI_DB = {}


VENDOR_CACHE_PATH = os.path.join(ROOT, 'data', 'vendor-cache.json')
_VENDOR_CACHE = {}
_VENDOR_QUEUE = []          # 待查 macvendors 的前缀（限速 1.2s/次）


def _load_vendor_cache():
    global _VENDOR_CACHE
    try:
        with open(VENDOR_CACHE_PATH, encoding='utf-8') as f:
            _VENDOR_CACHE = json.load(f)
    except Exception:  # noqa: BLE001
        _VENDOR_CACHE = {}


def _save_vendor_cache():
    try:
        tmp = VENDOR_CACHE_PATH + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(_VENDOR_CACHE, f, ensure_ascii=False)
        os.replace(tmp, VENDOR_CACHE_PATH)
    except Exception:  # noqa: BLE001
        pass


def _vendor_fetch_loop():
    """后台线程：macvendors.com 兜底（限速 1.2s/次，结果持久缓存）。"""
    import urllib.request
    while True:
        try:
            if _VENDOR_QUEUE:
                mac6 = _VENDOR_QUEUE.pop(0)
                if mac6 not in _VENDOR_CACHE:
                    try:
                        req = urllib.request.Request('https://api.macvendors.com/' + mac6,
                                                     headers={'User-Agent': 'see-monitor/1.0'})
                        with urllib.request.urlopen(req, timeout=5) as r:
                            v = r.read().decode('utf-8', 'ignore').strip()[:28]
                        if v and 'errors' not in v[:40].lower() and v != 'Not Found':
                            _VENDOR_CACHE[mac6] = v
                            _save_vendor_cache()
                    except Exception:  # noqa: BLE001
                        pass
                time.sleep(1.2)
            else:
                time.sleep(10)
        except Exception:  # noqa: BLE001
            time.sleep(5)


def _vendor_of(mac):
    """24/28/36 位前缀依次查（58k 条 IEEE 库）→ 本地缓存 → 排队 macvendors 兜底。"""
    h = str(mac or '').replace(':', '').upper()
    if not h or len(h) < 6:
        return ''
    if not _OUI_DB:
        _load_oui()
    for ln in (6, 7, 9):
        v = _OUI_DB.get(h[:ln])
        if v:
            return v
    if h[:6] in _VENDOR_CACHE:
        return _VENDOR_CACHE[h[:6]]
    if h[:6] not in _VENDOR_QUEUE and len(_VENDOR_QUEUE) < 64:
        _VENDOR_QUEUE.append(h[:6])
    return ''


import threading as _threading
threading.Thread(target=_vendor_fetch_loop, daemon=True).start()


OFF_MAX_MIN = 1440          # 「暂停 N 分钟」上限（24 小时）


def _eff_on(cfg):
    """采集总开关的有效值。

    cfg.on=False 且 cfg.offUntil>0 表示「暂停到那个时间点自动恢复」；
    到期后这里自动把 on 拧回 True 并清掉 offUntil（并落盘），
    这样采集器不需要自己做定时逻辑，网页刷新也能看到已经恢复。
    """
    off = float(cfg.get('offUntil') or 0)
    if cfg.get('on'):
        if off:
            cfg['offUntil'] = 0
            _save_gwcfg(cfg)
        return True
    if off and time.time() >= off:
        cfg['on'] = True
        cfg['offUntil'] = 0
        _save_gwcfg(cfg)
        return True
    return False


# ---------- 鉴权：机器密钥（只给采集器）+ 网页会话（口令登录）----------
# 背景：以前网页里内嵌一把万能密钥（谁看源码都能拿到）→ 能读到网关管理员密码。
# 现在拆成两层：公开产物里一个密钥都不留；网页/App 靠用户口令换会话令牌。
UIPASS_PATH = os.path.join(ROOT, 'data', 'ui-pass.json')
SESS_PATH = os.path.join(ROOT, 'data', 'sessions.json')
LOGIN_FAIL = {}
# 会话不设过期：一台设备登录一次就一直有效，只有「改口令（全端重登）」或主动退出才失效。
# 0 = 永不过期（只有设备自己把令牌弄丢了才会重新登录）。
SESSION_TTL = 0


def _sess_ok(s):
    """会话是否有效：exp=0 表示永久。"""
    if not isinstance(s, dict):
        return False
    exp = int(s.get('exp', 0) or 0)
    return exp == 0 or exp > time.time()


def _opt(methods='GET, POST, OPTIONS'):
    resp = jsonify(ok=True)
    resp.headers['Access-Control-Allow-Methods'] = methods
    return resp


def _hash_pass(pw, salt=None):
    salt = salt or secrets.token_hex(8)
    h = hashlib.pbkdf2_hmac('sha256', pw.encode('utf-8'), bytes.fromhex(salt), 120000)
    return salt, h.hex()


def _load_uipass():
    try:
        with open(UIPASS_PATH, encoding='utf-8') as f:
            d = json.load(f)
        if d.get('salt') and d.get('hash'):
            return d
    except Exception:  # noqa: BLE001
        pass
    return None


def _save_uipass(pw):
    salt, h = _hash_pass(pw)
    tmp = UIPASS_PATH + '.tmp'
    os.makedirs(os.path.dirname(UIPASS_PATH), exist_ok=True)
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump({'salt': salt, 'hash': h, 'set_ts': int(time.time())}, f)
    os.chmod(tmp, 0o600)
    os.replace(tmp, UIPASS_PATH)


def _check_pass(pw):
    d = _load_uipass()
    if not d or not pw:
        return False
    _, h = _hash_pass(pw, d['salt'])
    return hmac.compare_digest(h, d['hash'])


def _load_sessions():
    try:
        with open(SESS_PATH, encoding='utf-8') as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _save_sessions(d):
    d = {k: v for k, v in d.items() if _sess_ok(v)}
    os.makedirs(os.path.dirname(SESS_PATH), exist_ok=True)
    tmp = SESS_PATH + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(d, f)
    os.chmod(tmp, 0o600)
    os.replace(tmp, SESS_PATH)


def _new_session():
    tok = secrets.token_hex(24)
    d = _load_sessions()
    d[tok] = {'exp': (int(time.time()) + SESSION_TTL) if SESSION_TTL else 0, 'ts': int(time.time()),
              'ip': (request.headers.get('X-Real-IP') or request.remote_addr or '')[:45],
              'ua': (request.headers.get('User-Agent') or '')[:120]}
    _save_sessions(d)
    return tok


def _client_ip():
    return (request.headers.get('X-Real-IP') or request.remote_addr or '')[:45]


def _key_ok(k):
    """机器密钥校验：当前密钥，或过渡期内的旧密钥（api-key.prev，按文件时间自动过期）。"""
    if not k:
        return False
    if hmac.compare_digest(k, _api_key()):
        return True
    try:
        age = time.time() - os.path.getmtime(KEY_PREV_PATH)
        if age > KEY_GRACE_HOURS * 3600:
            return False
        with open(KEY_PREV_PATH, encoding='utf-8') as f:
            prev = f.read().strip()
        return bool(prev) and hmac.compare_digest(k, prev)
    except Exception:  # noqa: BLE001
        return False


def _auth_kind():
    """'key' = 采集器机器密钥；'sess' = 网页/App 会话令牌；None = 匿名。"""
    k = (request.headers.get('X-See-Key') or request.args.get('key') or '').strip()
    if _key_ok(k):
        return 'key'
    tok = (request.headers.get('X-See-Session') or request.args.get('sess') or '').strip()
    if tok:
        if _sess_ok(_load_sessions().get(tok)):
            return 'sess'
    return None


def _deny():
    return jsonify(ok=False, error='unauthorized'), 401


def _load_prefs():
    try:
        with open(PREF_PATH, encoding='utf-8') as f:
            d = json.load(f)
        if not isinstance(d, dict):
            return {}
        return {k: v for k, v in d.items() if k in PREF_KEYS and isinstance(v, PREF_KEYS[k])}
    except Exception:  # noqa: BLE001
        return {}


def _save_prefs(d):
    os.makedirs(os.path.dirname(PREF_PATH), exist_ok=True)
    tmp = PREF_PATH + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(d, f)
    os.chmod(tmp, 0o600)
    os.replace(tmp, PREF_PATH)


def _public_cfg(cfg):
    """给网页/App 的配置：网关密码只报「有没有、几位」，永不回明文。"""
    out = dict(cfg)
    p = out.pop('pass', '') or ''
    out['has_pass'] = bool(p)
    out['pass_len'] = len(p)
    return out


def _login_blocked(ip):
    c = LOGIN_FAIL.get(ip)
    return bool(c and time.time() - c[1] < 300 and c[0] >= 8)


def _login_failed(ip):
    now = time.time()
    c = LOGIN_FAIL.get(ip)
    if not c or now - c[1] > 300:
        LOGIN_FAIL[ip] = [1, now]
    else:
        c[0] += 1


# ---------- 登录 / 会话 ----------

@app.route('/api/session', methods=['OPTIONS', 'GET'])
def api_session():
    if request.method == 'OPTIONS':
        return _opt('GET, OPTIONS')
    kind = _auth_kind()
    return jsonify(ok=True, authed=bool(kind), kind=kind or '',
                   need_setup=(_load_uipass() is None))


@app.route('/api/setup', methods=['OPTIONS', 'POST'])
def api_setup():
    """首次设置访问口令（只允许设一次，原子占位）。"""
    if request.method == 'OPTIONS':
        return _opt('POST, OPTIONS')
    data = request.get_json(force=True, silent=True) or {}
    pw = (data.get('pass') or '').strip()
    if len(pw) < 6:
        return jsonify(ok=False, error='口令至少 6 位'), 400
    try:
        fd = os.open(UIPASS_PATH + '.lock', os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.close(fd)
    except FileExistsError:
        return jsonify(ok=False, error='口令已经设置过了'), 403
    except Exception:  # noqa: BLE001
        pass
    _save_uipass(pw)
    return jsonify(ok=True, token=_new_session())


@app.route('/api/login', methods=['OPTIONS', 'POST'])
def api_login():
    if request.method == 'OPTIONS':
        return _opt('POST, OPTIONS')
    ip = _client_ip()
    if _login_blocked(ip):
        return jsonify(ok=False, error='失败次数过多，请 5 分钟后再试'), 429
    if _load_uipass() is None:
        return jsonify(ok=False, error='还没有设置访问口令', need_setup=True), 403
    data = request.get_json(force=True, silent=True) or {}
    if not _check_pass((data.get('pass') or '').strip()):
        _login_failed(ip)
        return jsonify(ok=False, error='口令错误'), 401
    LOGIN_FAIL.pop(ip, None)
    return jsonify(ok=True, token=_new_session())


@app.route('/api/logout', methods=['OPTIONS', 'POST'])
def api_logout():
    if request.method == 'OPTIONS':
        return _opt('POST, OPTIONS')
    tok = (request.headers.get('X-See-Session') or '').strip()
    if tok:
        d = _load_sessions()
        d.pop(tok, None)
        _save_sessions(d)
    return jsonify(ok=True)


@app.route('/api/pass', methods=['OPTIONS', 'POST'])
def api_pass():
    """改访问口令：必须已登录，且要带原口令校验。"""
    if request.method == 'OPTIONS':
        return _opt('POST, OPTIONS')
    if _auth_kind() != 'sess':
        return _deny()
    ip = _client_ip()
    if _login_blocked(ip):
        return jsonify(ok=False, error='失败次数过多，请 5 分钟后再试'), 429
    data = request.get_json(force=True, silent=True) or {}
    cur = (data.get('cur') or '').strip()
    new = (data.get('new') or '').strip()
    if not _check_pass(cur):
        _login_failed(ip)
        return jsonify(ok=False, error='原口令不对'), 401
    if len(new) < 6:
        return jsonify(ok=False, error='新口令至少 6 位'), 400
    if new == cur:
        return jsonify(ok=False, error='新口令和原口令一样'), 400
    LOGIN_FAIL.pop(ip, None)
    _save_uipass(new)
    # 口令变了 → 所有设备的旧令牌立即作废（别的设备要重新登录）；
    # 改口令的这台设备当场换发新令牌，不用重登。
    _save_sessions({})
    return jsonify(ok=True, token=_new_session())


@app.route('/api/session/all', methods=['OPTIONS', 'POST'])
def api_session_kill():
    """退出所有设备。"""
    if request.method == 'OPTIONS':
        return _opt('POST, OPTIONS')
    if _auth_kind() != 'sess':
        return _deny()
    _save_sessions({})
    return jsonify(ok=True)


@app.route('/api/prefs', methods=['OPTIONS', 'GET', 'POST'])
def api_prefs():
    """界面偏好存后端：登录后可见可改，换设备/重登都认这份。"""
    if request.method == 'OPTIONS':
        return _opt('GET, POST, OPTIONS')
    kind = _auth_kind()
    if kind is None:
        return _deny()
    if request.method == 'GET':
        return jsonify(ok=True, prefs=_load_prefs())
    if kind != 'sess':
        return _deny()
    data = request.get_json(force=True, silent=True) or {}
    k = data.get('key')
    if k not in PREF_KEYS:
        return jsonify(ok=False, error='不认识的偏好项'), 400
    v = data.get('value')
    if not isinstance(v, PREF_KEYS[k]):
        return jsonify(ok=False, error='值类型不对'), 400
    d = _load_prefs()
    d[k] = v
    _save_prefs(d)
    return jsonify(ok=True, prefs=d)


@app.route('/api/machine-key', methods=['OPTIONS', 'GET'])
def api_machine_key():
    """登录后才给看：采集器（微服）要用的机器密钥。"""
    if request.method == 'OPTIONS':
        return _opt('GET, OPTIONS')
    if _auth_kind() != 'sess':
        return _deny()
    return jsonify(ok=True, key=_api_key())


@app.route('/api/config', methods=['OPTIONS', 'GET', 'POST'])
def api_config():
    if request.method == 'OPTIONS':
        return _opt('GET, POST, OPTIONS')
    kind = _auth_kind()
    if kind is None:
        return _deny()
    if request.method == 'GET':
        cfg = _load_gwcfg()
        # 只有采集器（机器密钥）能拿到明文密码；网页/App 只知道「有没有、几位」
        out = cfg if kind == 'key' else _public_cfg(cfg)
        out['on'] = _eff_on(cfg)                 # 开关报「有效值」（自动恢复后就是 True）
        out['off_until'] = int(float(cfg.get('offUntil') or 0))
        last = store.gw_last_ts()
        return jsonify(ok=True, cfg=out, now=int(time.time()),
                       last_sample=last, sample_age=(int(time.time() - last) if last else -1))
    data = request.get_json(force=True, silent=True) or {}
    cfg = _load_gwcfg()
    for k in ('ip', 'user', 'on', 'anDev', 'anWin'):
        if k in data:
            cfg[k] = bool(data[k]) if k == 'on' else data[k]
    # 使用时间线：多选设备（devkey 列表）+ 周期持久化，App/网页重开后恢复勾选
    if isinstance(data.get('ugDevs'), list):
        cfg['ugDevs'] = [str(x)[:64] for x in data['ugDevs'] if x][:8]
    # 休息监控：独立的设备选择（与使用时间线分开；未设置时回退 ugDevs）
    if isinstance(data.get('restDevs'), list):
        cfg['restDevs'] = [str(x)[:64] for x in data['restDevs'] if x][:16]
    # 使用时间线：自动选全部苹果设备（默认开；用户手动勾选后前端置 false 持久化）
    if 'ugAuto' in data:
        cfg['ugAuto'] = bool(data['ugAuto'])
    if data.get('ugWin'):
        try:
            uw = int(data['ugWin'])
        except Exception:  # noqa: BLE001
            uw = 0
        if uw in (6, 12, 24):
            cfg['ugWin'] = uw
    # 采集节奏（秒）：采样/上传间隔由服务器下发，采集器整配置拉取（≤5分钟）后生效
    for k in ('sampleEvery', 'uploadEvery'):
        if k in data:
            try:
                v = int(data[k])
            except Exception:  # noqa: BLE001
                v = 0
            if 10 <= v <= 86400:
                cfg[k] = v
    # offMin：暂停多少分钟后自动恢复（0 或没传 = 一直停到手动恢复）
    try:
        off_min = int(data.get('offMin') or 0)
    except Exception:  # noqa: BLE001
        off_min = 0
    off_min = max(0, min(off_min, OFF_MAX_MIN))
    cfg['offUntil'] = (time.time() + off_min * 60) if (not cfg.get('on') and off_min) else 0
    # 密码是「只写不读」：传空字符串表示不动它
    if (data.get('pass') or '') != '':
        cfg['pass'] = data['pass']
    _save_gwcfg(cfg)
    out = cfg if kind == 'key' else _public_cfg(cfg)
    out['on'] = _eff_on(cfg)
    out['off_until'] = int(float(cfg.get('offUntil') or 0))
    return jsonify(ok=True, cfg=out)


# ---------- 网关设备流量采样（app 上传 / 网页读取）----------

@app.route('/api/obs/report', methods=['OPTIONS', 'POST'])
def api_obs_report():
    """采集器上报的局域网发现（观察页数据源：MAC/厂商/在线）。仅机器密钥。"""
    if request.method == 'OPTIONS':
        return _opt('POST, OPTIONS')
    if _auth_kind() != 'key':
        return _deny()
    data = request.get_json(force=True, silent=True) or {}
    rows = data.get('devices') or []
    if not isinstance(rows, list):
        return jsonify(ok=False, error='devices 应为数组'), 400
    for r in rows[:512]:
        if not r.get('vendor'):
            r['vendor'] = _vendor_of(r.get('mac') or '')
    n = scanner.apply_report(rows[:512])
    return jsonify(ok=True, n=n)


@app.route('/api/gw/samples', methods=['OPTIONS', 'POST'])
def api_gw_samples():
    if request.method == 'OPTIONS':
        return _opt('POST, OPTIONS')
    if _auth_kind() != 'key':
        return _deny()
    data = request.get_json(force=True, silent=True) or {}
    rows = data.get('samples') or []
    n = store.add_gw_samples(rows[:2000])
    # 采集器顺带上报光猫自身指标（CPU 使用率 %），老采集器不带则跳过
    if data.get('cpu') is not None:
        try:
            store.add_gw_stats(int(data.get('ts') or time.time()),
                               float(data.get('cpu')), int(data.get('uptime') or 0))
        except Exception:  # noqa: BLE001
            pass
    # 顺带清理：只保留最近 24 小时采样（控制数据量；分析窗 anWin=24 与此对齐）
    try:
        if time.time() - _LAST_PRUNE[0] > 3600:
            _LAST_PRUNE[0] = time.time()
            store.prune_gw_samples(int(time.time()) - 86400)
            store.wal_truncate_if_big()
    except Exception:  # noqa: BLE001
        pass
    return jsonify(ok=True, n=n)


@app.route('/api/gw/stats', methods=['OPTIONS', 'GET'])
def api_gw_stats():
    """光猫自身指标（CPU 使用率）。网页/App 走会话，采集器走机器密钥。"""
    if request.method == 'OPTIONS':
        return _opt('GET, OPTIONS')
    if _auth_kind() is None:
        return _deny()
    try:
        secs = int(request.args.get('secs') or 3600)
    except Exception:  # noqa: BLE001
        secs = 3600
    secs = max(60, min(secs, 86400))
    now = int(time.time())
    latest = store.gw_stats_latest()
    return jsonify(ok=True, now=now, secs=secs,
                   latest=latest,
                   age=(now - latest['ts']) if latest else -1,
                   series=store.gw_stats_series(now - secs, now))


def _battery_token():
    """快捷指令上报令牌：首次读取自动生成，存 data/battery-token.txt（600）。"""
    from pathlib import Path as _P
    p = _P(__file__).resolve().parent.parent / 'data' / 'battery-token.txt'
    try:
        t = p.read_text(encoding='utf-8').strip()
        if t:
            return t
    except Exception:
        pass
    import secrets as _secrets
    t = _secrets.token_hex(12)
    try:
        p.write_text(t, encoding='utf-8')
        p.chmod(0o600)
    except Exception:
        pass
    return t


@app.route('/api/battery-token', methods=['OPTIONS', 'GET'])
def api_battery_token():
    """查看快捷指令上报令牌（需登录会话或机器密钥）。"""
    if request.method == 'OPTIONS':
        return _opt('GET, OPTIONS')
    if _auth_kind() is None:
        return _deny()
    return jsonify(ok=True, token=_battery_token())


@app.route('/api/gw/battery', methods=['OPTIONS', 'POST'])
def api_gw_battery():
    """App 上报自身电量；iPhone/iPad 快捷指令可按设备名上报（token 鉴权，无局域网 IP）。"""
    if request.method == 'OPTIONS':
        return _opt('POST, OPTIONS')
    try:
        import json as _json
        from pathlib import Path as _P
        data = request.get_json(silent=True) or {}
        tok = str(data.get('token') or request.headers.get('X-Report-Token') or '').strip()
        if _auth_kind() is None and (not tok or tok != _battery_token()):
            return _deny()
        ip = str(data.get('ip', '')).strip()
        name = str(data.get('name', '')).strip()[:40]
        battery = int(data.get('battery', -1))
        if not ip and not name:
            return jsonify(ok=False, error='缺少 ip 或 name'), 400
        if battery < 0 or battery > 100:
            return jsonify(ok=False, error='参数错误'), 400
        key = ip if ip else 'name:' + name
        bp = _P(__file__).resolve().parent.parent / 'data' / 'battery.json'
        store = {}
        try:
            store = _json.loads(bp.read_text(encoding='utf-8'))
        except Exception:
            pass
        prev = store.get(key) or {}
        # charging 未随报（定时上报）时保留上次值，避免冲掉充电状态
        charging = bool(data['charging']) if 'charging' in data else bool(prev.get('charging', False))
        store[key] = {'battery': battery, 'charging': charging, 'ts': int(time.time()),
                      'name': name or str(prev.get('name', ''))}
        bp.write_text(_json.dumps(store, ensure_ascii=False), encoding='utf-8')
        return jsonify(ok=True)
    except Exception as e:
        return jsonify(ok=False, error=str(e)[:120]), 500

@app.route('/api/gw/devices', methods=['OPTIONS', 'GET'])
def api_gw_devices():
    """监控页数据源：采集器最近一轮的设备快照。

    手机端不再登网关，监控页改成读这份数据（网页/app 同一份口径）。
    """
    if request.method == 'OPTIONS':
        return _opt('GET, OPTIONS')
    if _auth_kind() is None:
        return _deny()
    now = int(time.time())
    try:
        devs = store.gw_latest(now - 900)
    except Exception as e:  # noqa: BLE001
        return jsonify(ok=False, error='读取采样失败：%s' % str(e)[:120]), 500
    m = _merge_map()
    if m:
        canon = {d['key']: d for d in devs if d['key'] not in m}
        by = {}
        for d in devs:
            kk = m.get(d['key'], d['key'])
            d['key'] = kk
            o = by.get(kk)
            if o is None or d['ts'] > o['ts'] or (d['ts'] == o['ts'] and d.get('present') and not o.get('present')):
                by[kk] = d
        for kk, o in by.items():
            c = canon.get(kk)
            if c:
                o['name'] = c.get('name') or o.get('name')
                o['ip'] = c.get('ip') or o.get('ip')
                o['present'] = 1 if (o.get('present') or c.get('present')) else 0
        devs = sorted(by.values(), key=lambda d: -d['ts'])
    nm_ov = _load_names()
    if nm_ov:
        for d in devs:
            if d.get('key') in nm_ov:
                d['name'] = nm_ov[d['key']]
    try:
        import json as _json
        from pathlib import Path as _P
        bp = _P(__file__).resolve().parent.parent / 'data' / 'battery.json'
        bat = _json.loads(bp.read_text(encoding='utf-8')) if bp.exists() else {}
        now = int(time.time())
        for d in devs:
            b = bat.get(d.get('ip', ''))
            if b and now - b.get('ts', 0) >= 1800:
                b = None
            if not b:
                # 快捷指令按设备名上报（键 name:xxx）：先精确同名，再前缀匹配；2 小时内有效
                nm = str(d.get('name') or '').strip()
                cand = None
                for k2, v2 in bat.items() if nm else ():
                    if not str(k2).startswith('name:') or now - v2.get('ts', 0) >= 7200:
                        continue
                    n2 = str(v2.get('name') or '')
                    if n2 and n2 == nm:
                        cand = v2
                        break
                    if not cand and n2 and (nm.startswith(n2) or n2.startswith(nm)):
                        cand = v2
                b = cand
            if b:
                d['battery'] = b.get('battery', -1)
                d['charging'] = b.get('charging', False)
    except Exception:
        pass
    try:
        links = store.gw_last_link()
    except Exception:  # noqa: BLE001
        links = {}
    ov = _load_link_ov()
    for d in devs:
        if not d.get('link'):
            d['link'] = links.get(d['key'], '')
        d['link_raw'] = d.get('link') or ''   # 网关原始口径：拓扑图判断「挂在 AP 下」用
        if d.get('link') != 'wifi' and _wifi_only_default(d.get('name')):
            d['link'] = 'wifi'          # 只可能无线的品类：挂在子路由/AP 下也按无线
        if d.get('key') in ov:
            d['link'] = ov[d['key']]    # 手动指定的最优先
            d['link_fixed'] = 1
    aov = _load_ap_ov()
    for d in devs:
        if d.get('key') in aov:
            d['ap'] = aov[d['key']]     # 手动指定挂在哪台 AP 下（拓扑分层用）
            d['ap_fixed'] = 1
    wired = [d for d in devs if d.get('link') == 'wired']
    wireless = [d for d in devs if d.get('link') == 'wifi']
    age = (now - max([d['ts'] for d in devs])) if devs else -1
    totals = {
        'wdown': sum(d['down'] for d in wired), 'wup': sum(d['up'] for d in wired),
        'wldown': sum(d['down'] for d in wireless), 'wlup': sum(d['up'] for d in wireless),
        'wired': len(wired), 'wireless': len(wireless),
    }
    try:
        last_ts = store.gw_last_ts()
    except Exception:  # noqa: BLE001
        last_ts = 0
    last_age = (now - last_ts) if last_ts else -1
    return jsonify(ok=True, ts=now, age=age, last_sample_ts=last_ts,
                   last_sample_age=last_age, src='collector', devices=devs, totals=totals)


@app.route('/api/gw/link', methods=['OPTIONS', 'POST'])
def api_gw_link():
    """手动指定某台设备的有线/无线；link 为空 = 恢复自动判定。"""
    if request.method == 'OPTIONS':
        return _opt('POST, OPTIONS')
    if _auth_kind() is None:
        return _deny()
    data = request.get_json(force=True, silent=True) or {}
    key = str(data.get('key') or '').strip()[:64]
    link = str(data.get('link') or '')
    if not key:
        return jsonify(ok=False, error='缺少设备标识'), 400
    if link not in ('', 'wifi', 'wired'):
        return jsonify(ok=False, error='link 只能是 wifi / wired / 空字符串'), 400
    ov = _load_link_ov()
    if link:
        ov[key] = link
    else:
        ov.pop(key, None)
    _save_link_ov(ov)
    return jsonify(ok=True, key=key, link=link)


@app.route('/api/gw/ap', methods=['OPTIONS', 'POST'])
def api_gw_ap():
    """手动指定某台设备挂在哪台 AP 下（ap 为空 = 未指定）。"""
    if request.method == 'OPTIONS':
        return _opt('POST, OPTIONS')
    if _auth_kind() is None:
        return _deny()
    data = request.get_json(force=True, silent=True) or {}
    key = str(data.get('key') or '').strip()[:64]
    ap = str(data.get('ap') or '').strip()[:64]
    if not key:
        return jsonify(ok=False, error='缺少设备标识'), 400
    ov = _load_ap_ov()
    if ap:
        ov[key] = ap
    else:
        ov.pop(key, None)
    _save_ap_ov(ov)
    return jsonify(ok=True, key=key, ap=ap)


@app.route('/api/gw/name', methods=['OPTIONS', 'GET'])
def api_gw_name():
    # 手动改的设备名表
    if request.method == 'OPTIONS':
        return _opt('GET, OPTIONS')
    if _auth_kind() is None:
        return _deny()
    return jsonify(ok=True, map=_load_names())


@app.route('/api/gw/name/set', methods=['OPTIONS', 'POST'])
def api_gw_name_set():
    # 手动改设备显示名（name 为空 = 恢复网关名）；改名会让同名合并按新名字重新分组
    if request.method == 'OPTIONS':
        return _opt('POST, OPTIONS')
    if _auth_kind() is None:
        return _deny()
    data = request.get_json(force=True, silent=True) or {}
    key = str(data.get('key') or '').strip()[:64]
    name = str(data.get('name') or '').strip()[:24]
    if not key:
        return jsonify(ok=False, error='缺少设备标识'), 400
    m = _load_names()
    if name:
        m[key] = name
    else:
        m.pop(key, None)
    _save_names(m)
    return jsonify(ok=True, key=key, name=name)


@app.route('/api/vendor', methods=['OPTIONS', 'GET'])
def api_vendor():
    """批量 MAC → 厂商（58k OUI 库 + macvendors 兜底）。本机客户端模式用来补齐厂商列。"""
    if request.method == 'OPTIONS':
        return _opt('GET, OPTIONS')
    if _auth_kind() is None:
        return _deny()
    macs = (request.args.get('macs') or '').split(',')[:128]
    out = {}
    for m in macs:
        m = m.strip()
        if m:
            v = _vendor_of(m)
            if v:
                out[m.upper()] = v
    return jsonify(ok=True, vendors=out)


@app.route('/api/gw/cred', methods=['OPTIONS', 'GET'])
def api_gw_cred():
    """采集器专用：取网关登录凭据（含明文密码）。仅机器密钥可用。"""
    if request.method == 'OPTIONS':
        return _opt('GET, OPTIONS')
    if _auth_kind() != 'key':
        return _deny()
    cfg = _load_gwcfg()
    return jsonify(ok=True, ip=cfg.get('ip') or '', user=cfg.get('user') or '',
                   **{'pass': cfg.get('pass') or ''}, on=_eff_on(cfg),
                   anDev=cfg.get('anDev') or '', anWin=cfg.get('anWin') or 24,
                   sampleEvery=cfg.get('sampleEvery') or 0,
                   uploadEvery=cfg.get('uploadEvery') or 0,
                   dnsOn=bool(cfg.get('dnsOn')))


DNS_KEEP_DAYS = 30
_DNS_PRUNE_TS = 0.0
_DNS_QTYPE = {1: 'A', 2: 'NS', 5: 'CNAME', 6: 'SOA', 12: 'PTR', 15: 'MX', 16: 'TXT',
              28: 'AAAA', 33: 'SRV', 64: 'SVCB', 65: 'HTTPS', 255: 'ANY'}


def _dns_conn():
    import sqlite3
    conn = sqlite3.connect(os.path.join(ROOT, 'data', 'see.db'), timeout=20)
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS dns_queries(
        ts INTEGER, ip TEXT, name TEXT, qtype INTEGER);
    CREATE INDEX IF NOT EXISTS idx_dns_ts ON dns_queries(ts);
    CREATE INDEX IF NOT EXISTS idx_dns_name_ts ON dns_queries(name, ts);
    CREATE INDEX IF NOT EXISTS idx_dns_ip_ts ON dns_queries(ip, ts);
    """)
    conn.commit()
    return conn


@app.route('/api/gw/dns', methods=['OPTIONS', 'POST'])
def api_gw_dns():
    """采集器 DNS 转发记录上报（仅机器密钥）。body: {'queries': [[ts, ip, name, qtype], ...]}"""
    if request.method == 'OPTIONS':
        return _opt('POST, OPTIONS')
    if _auth_kind() != 'key':
        return _deny()
    global _DNS_PRUNE_TS
    try:
        data = request.get_json(silent=True) or {}
        rows = data.get('queries')
        if not isinstance(rows, list):
            return jsonify(ok=False, error='queries 必须是数组'), 400
        now = int(time.time())
        clean = []
        for r in rows[:5000]:
            try:
                ts = int(r[0]); ip = str(r[1])[:45]
                name = str(r[2]).strip().lower()[:253]; qt = int(r[3])
                if not name or ts < now - 3 * 86400 or ts > now + 300:
                    continue
                clean.append((ts, ip, name, qt))
            except Exception:
                continue
        if not clean:
            return jsonify(ok=True, saved=0)
        conn = _dns_conn()
        with conn:
            conn.executemany('INSERT INTO dns_queries(ts, ip, name, qtype) VALUES(?,?,?,?)', clean)
        conn.close()
        if now - _DNS_PRUNE_TS > 3600:
            _DNS_PRUNE_TS = now
            conn = _dns_conn()
            with conn:
                conn.execute('DELETE FROM dns_queries WHERE ts < ?', (now - DNS_KEEP_DAYS * 86400,))
            conn.close()
        return jsonify(ok=True, saved=len(clean))
    except Exception as e:
        return jsonify(ok=False, error=str(e)[:120]), 500


@app.route('/api/gw/dns/stats', methods=['OPTIONS', 'GET'])
def api_gw_dns_stats():
    """DNS 记录查询：近 N 小时总量、Top 域名、按设备、最近查询。"""
    if request.method == 'OPTIONS':
        return _opt('GET, OPTIONS')
    if _auth_kind() is None:
        return _deny()
    try:
        try:
            hours = max(1, min(int(request.args.get('hours', '24')), 24 * 7))
        except Exception:
            hours = 24
        now = int(time.time())
        since = now - hours * 3600
        conn = _dns_conn()
        total = conn.execute('SELECT COUNT(*) FROM dns_queries WHERE ts>=?', (since,)).fetchone()[0]
        top = [{'name': r[0], 'count': r[1]} for r in conn.execute(
            'SELECT name, COUNT(*) c FROM dns_queries WHERE ts>=? GROUP BY name ORDER BY c DESC LIMIT 50',
            (since,))]
        clients = [{'ip': r[0], 'count': r[1], 'last': r[2]} for r in conn.execute(
            'SELECT ip, COUNT(*) c, MAX(ts) last FROM dns_queries WHERE ts>=? GROUP BY ip ORDER BY c DESC LIMIT 30',
            (since,))]
        recent = [{'ts': r[0], 'ip': r[1], 'name': r[2], 'type': _DNS_QTYPE.get(r[3], r[3])}
                  for r in conn.execute(
            'SELECT ts, ip, name, qtype FROM dns_queries WHERE ts>=? ORDER BY ts DESC LIMIT 50', (since,))]
        conn.close()
        return jsonify(ok=True, now=now, hours=hours, total=total,
                       top=top, clients=clients, recent=recent)
    except Exception as e:
        return jsonify(ok=False, error=str(e)[:120]), 500


@app.route('/api/gw/on', methods=['OPTIONS', 'GET'])
def api_gw_on():
    """采集器专用的极简开关口：只回 on，不含任何凭据。

    整配置（含密码）还是每 5 分钟拉一次；采集器另用这个口每 20 秒对一次，
    这样「暂停/恢复」在最坏 20 秒内生效，而不是等 5 分钟。
    """
    if request.method == 'OPTIONS':
        return _opt('GET, OPTIONS')
    if _auth_kind() != 'key':
        return _deny()
    cfg = _load_gwcfg()
    return jsonify(ok=True, on=_eff_on(cfg), now=int(time.time()))


_GW_CMD = {'cmd': '', 'ts': 0, 'payload': {}}   # 内存指令（GET 给采集器、POST 写入/清除）


@app.route('/api/gw/cmd', methods=['OPTIONS', 'GET', 'POST'])
def api_gw_cmd():
    """采集器指令通道：GET 拿指令（one-shot），POST 由采集器回报 done 清除；会话可发 relogin/diag。"""
    if request.method == 'OPTIONS':
        return _opt('GET, POST, OPTIONS')
    kind = _auth_kind()
    if kind not in ('key', 'sess'):
        return _deny()
    if request.method == 'POST':
        data = request.get_json(silent=True) or {}
        if data.get('done'):
            _GW_CMD['cmd'] = ''
            _GW_CMD['payload'] = {}
            return jsonify(ok=True)
        # 会话发指令（网页/APP 按钮）；采集器（key）只允许 done 回报
        if kind in ('sess', 'key') and data.get('cmd') in ('gw_relogin', 'gw_diag', 'gw_get', 'gw_post', 'gw_login'):
            _GW_CMD['cmd'] = data['cmd']
            _GW_CMD['ts'] = int(time.time())
            _GW_CMD['payload'] = {k: data.get(k) for k in ('path', 'paths', 'posts', 'form', 'name') if data.get(k)}
            return jsonify(ok=True)
        return jsonify(ok=False, error='无效指令'), 400
    # GET：采集器取指令（one-shot 不清——由 POST done 清，防采集器没收到）
    if time.time() - _GW_CMD['ts'] > 300:   # 5 分钟过期
        _GW_CMD['cmd'] = ''
        _GW_CMD['payload'] = {}
    return jsonify(ok=True, cmd=_GW_CMD['cmd'], payload=_GW_CMD['payload'])


@app.route('/api/gw/diag', methods=['OPTIONS', 'GET', 'POST'])
def api_gw_diag():
    """采集器上报网关诊断结果（POST，仅机器密钥）；网页/App 可 GET 读回（登录探测等）。"""
    if request.method == 'OPTIONS':
        return _opt('GET, POST, OPTIONS')
    kind = _auth_kind()
    if request.method == 'GET':
        if kind is None:
            return _deny()
        name = re.sub(r'[^A-Za-z0-9_-]', '', str(request.args.get('name') or ''))[:32]
        fn = 'gw-diag-%s.json' % name if name else 'gw-diag.json'
        try:
            with open(os.path.join(ROOT, 'data', fn), 'r', encoding='utf-8') as f:
                return jsonify(ok=True, file=fn, data=json.load(f))
        except (OSError, ValueError):
            return jsonify(ok=False, error='还没有诊断数据'), 404
    if kind != 'key':
        return _deny()
    data = request.get_json(silent=True) or {}
    if data.get('pages'):
        out = {'ts': int(time.time()), 'pages': data.get('pages')}
    else:
        out = {'ts': int(time.time()), 'status': data.get('status'),
               'body': str(data.get('body') or '')[:8192]}
    # name 只允许字母数字下划线横线，防路径穿越；无 name 沿用 gw-diag.json
    name = re.sub(r'[^A-Za-z0-9_-]', '', str(data.get('name') or ''))[:32]
    fn = 'gw-diag-%s.json' % name if name else 'gw-diag.json'
    try:
        import json as _j
        with open(os.path.join(ROOT, 'data', fn), 'w', encoding='utf-8') as f:
            _j.dump(out, f, ensure_ascii=False, indent=1)
    except OSError:
        pass
    return jsonify(ok=True, file=fn)


@app.route('/api/gw/keys', methods=['OPTIONS', 'GET'])
def api_gw_keys():
    if request.method == 'OPTIONS':
        return _opt('GET, OPTIONS')
    if _auth_kind() is None:
        return _deny()
    days = int(request.args.get('days', 7))
    now = int(time.time())
    if (_GWKEYS_CACHE['keys'] is not None and _GWKEYS_CACHE['days'] == days
            and now - _GWKEYS_CACHE['ts'] < 120):
        return jsonify(ok=True, now=now, keys=_GWKEYS_CACHE['keys'])
    keys = store.gw_keys(now - days * 86400)
    m = _merge_map()
    if m:
        # 合并后名字/IP 认「主体键自己的采样」，别被成员键（旧 IP/旧私有 MAC）覆盖
        canon = {k['key']: k for k in keys if k['key'] not in m}
        by = {}
        for k in keys:
            kk = m.get(k['key'], k['key'])
            o = by.get(kk)
            if o is None:
                k2 = dict(k)
                k2['key'] = kk
                by[kk] = k2
            else:
                o['last_ts'] = max(o.get('last_ts', 0), k.get('last_ts', 0))
        for kk, o in by.items():
            c = canon.get(kk)
            if c:
                o['name'] = c.get('name') or o.get('name')
                o['ip'] = c.get('ip') or o.get('ip')
                o['present'] = 1 if (o.get('present') or c.get('present')) else 0
        keys = sorted(by.values(), key=lambda x: -x.get('last_ts', 0))
    nm_ov = _load_names()
    if nm_ov:
        for k in keys:
            if k.get('key') in nm_ov:
                k['name'] = nm_ov[k['key']]
                k['name_fixed'] = 1
    _GWKEYS_CACHE.update(ts=time.time(), days=days, keys=keys)
    return jsonify(ok=True, now=now, keys=keys)


@app.route('/api/gw/merge', methods=['OPTIONS', 'GET'])
def api_gw_merge():
    """同名设备分组 + 缺省合并状态（设置页「同名设备合并」用）。"""
    if request.method == 'OPTIONS':
        return _opt('GET, OPTIONS')
    if _auth_kind() is None:
        return _deny()
    now = int(time.time())
    keys = store.gw_keys(now - 30 * 86400)
    mf = _load_merge_file()
    splits = set(mf['split'])
    groups = {}
    nm_ov = _load_names()
    for k in keys:
        nm = (nm_ov.get(k['key']) or k.get('name') or '').strip()
        if nm:
            groups.setdefault(nm, []).append(k)
    out = []
    for nm, ks in groups.items():
        if len(ks) < 2:
            continue
        ks = sorted(ks, key=lambda x: (-(x.get('last_ts') or 0), -int(x.get('present') or 0)))
        items = [{'key': k['key'], 'ip': k.get('ip') or k['key'],
                  'last_ts': int(k.get('last_ts') or 0),
                  'active': int(k.get('last_ts') or 0) >= now - 1800,
                  'split': k['key'] in splits} for k in ks]
        out.append({'name': nm, 'items': items, 'canonical': ks[0]['key'],
                    'merged': any(not i['split'] for i in items[1:]),
                    'overlap': sum(1 for i in items if i['active']) > 1})
    return jsonify(ok=True, groups=out, split=sorted(splits), merge=mf['merge'])


@app.route('/api/gw/merge/set', methods=['OPTIONS', 'POST'])
def api_gw_merge_set():
    """同名缺省合并的例外管理：on=false 拆分这组（成员进 split 名单）；on=true 恢复默认合并。"""
    if request.method == 'OPTIONS':
        return _opt('POST, OPTIONS')
    if _auth_kind() is None:
        return _deny()
    data = request.get_json(force=True, silent=True) or {}
    keys = [str(k)[:64] for k in (data.get('keys') or []) if k]
    keys = [k for k in dict.fromkeys(keys)]
    if len(keys) < 2:
        return jsonify(ok=False, error='至少要两台设备'), 400
    mf = _load_merge_file()
    splits = set(mf['split'])
    if data.get('on'):
        for k in keys:
            splits.discard(k)
    else:
        for k in keys[1:]:            # 成员进 split 名单（主体不需要）
            splits.add(k)
    for k in keys:
        mf['merge'].pop(k, None)
    mf['split'] = sorted(splits)
    _save_merge_file(mf)
    return jsonify(ok=True, keys=keys, on=bool(data.get('on')), split=mf['split'], merge=mf['merge'])


@app.route('/api/gw/series', methods=['OPTIONS', 'GET'])
def api_gw_series():
    if request.method == 'OPTIONS':
        return _opt('GET, OPTIONS')
    if _auth_kind() is None:
        return _deny()
    key = (request.args.get('dev') or '').strip()
    hours = max(1, min(int(request.args.get('hours', 24)), 72))
    if not key:
        return jsonify(ok=False, error='未指定设备'), 400
    now = int(time.time())
    # 分时桶对齐整点：末端取当前整点的下一个整点，向前推 hours 个整点，
    # 这样每格都是天然的 1 小时（如 11:00–12:00），而不是 now-24h 的滚动偏移。
    end = (now // 3600) * 3600 + 3600
    frm = end - hours * 3600
    n = hours * 60
    speed = [0.0] * n
    sup = [0.0] * n   # 上行均值（图表下半段用下行、上半段用上行）
    sdn = [0.0] * n   # 下行均值
    cnt = [0] * n
    pres = [0] * n
    has = [0] * n
    samp = [[] for _ in range(n)]   # 每格内每次采样的合计速率（用于「单次速率」与「近5次均值」）
    name = ''
    ip = ''
    for r in _merge_rows(_merge_map(), key, frm, end):
        m = (int(r['ts']) - frm) // 60
        if m < 0 or m >= n:
            continue
        has[m] = 1
        if r['present']:
            pres[m] = 1
            _v = float(r['up'] or 0) + float(r['down'] or 0)
            speed[m] += _v
            sup[m] += float(r['up'] or 0)
            sdn[m] += float(r['down'] or 0)
            cnt[m] += 1
            samp[m].append(_v)
    for i in range(n):
        if cnt[i]:
            speed[i] = speed[i] / cnt[i]
            sup[i] = sup[i] / cnt[i]
            sdn[i] = sdn[i] / cnt[i]
    # 峰值：该分钟里最高的那一次采样（10 秒一采，故一分钟约 6 次）
    # 「平均速率」不在这里算：前端直接用 speed[i]（该分钟所有采样的算术平均）
    peak1 = [max(v) if v else 0.0 for v in samp]
    mkeys = _merge_keys(_merge_map(), key)
    for k in store.gw_keys(frm):
        if k['key'] in mkeys:
            name = k.get('name') or ''
            ip = k.get('ip') or ''
    name = _load_names().get(key, name)
    sts = _unified_states(mkeys, name, frm, end)
    st = [sts.get(frm + i * 60) for i in range(n)]
    # 休息标记：与 rest_watch 同口径，供流量负载分析把休息时段的柱子画成浅绿。
    #   ① 繁忙 = st>=2；孤立 1-2 分钟繁忙按规则容忍（≥3 连续繁忙才算结束）
    #   ② 夜间离线（23:00-08:59 无采样）计入休息；白天离线不算（出门不报）
    #   ③ 连续 ≥10 分钟满足以上条件 = 休息
    rest = [0] * n
    _busy = [1 if (st[_i] is not None and st[_i] >= 2) else 0 for _i in range(n)]
    _sm = list(_busy)
    _i = 0
    while _i < n:
        if _busy[_i]:
            _j = _i
            while _j < n and _busy[_j]:
                _j += 1
            if _j - _i < 3:
                for _k in range(_i, _j):
                    _sm[_k] = 0
            _i = _j
        else:
            _i += 1
    try:
        _is_portable = rest_mod._portable(name)
    except Exception:  # noqa: BLE001
        _is_portable = True
    _rs = -1
    for _i in range(n + 1):
        if _i < n:
            _s = st[_i]
            if _s is None:
                if not _is_portable:
                    _q = True          # 非便携设备离线即休息（休眠/关机）
                else:
                    _h = time.localtime(frm + _i * 60).tm_hour
                    _q = (_h >= 23) or (_h < 9)
            else:
                _q = (_sm[_i] == 0)
        else:
            _q = False
        if _q:
            if _rs < 0:
                _rs = _i
        else:
            if _rs >= 0 and _i - _rs >= 10:
                for _k in range(_rs, _i):
                    rest[_k] = 1
            _rs = -1
    try:
        _th2, _is_burst = rest_mod._dev_policy(name)
    except Exception:  # noqa: BLE001
        _is_burst = False
    return jsonify(ok=True, key=key, name=name, ip=ip, frm=frm, now=now, end=end, minutes=n,
                   speed=speed, up=sup, down=sdn, present=pres, has=has,
                   peak1=peak1, st=st, rest=rest, burst=1 if _is_burst else 0)


def _ug_med(a):
    s = sorted(a)
    m2 = len(s) // 2
    return s[m2] if len(s) % 2 else (s[m2 - 1] + s[m2]) / 2


@app.route('/api/gw/usegrid', methods=['OPTIONS', 'GET'])
def api_gw_usegrid():
    """分析页「使用时间线」：多设备 × 10 分钟桶的判定依据指标。

    每桶只统计 present=1 的采样，指标口径与前端场景分析（anSceneCalc）完全一致：
    上行小包=0.5–15K 的上行采样个数、静默=合计<2K 占比、中位数、变异系数、合计字节、单次下行峰值。
    「是否有人使用」的判定在前端 ugVerdict（阈值同 anSceneVerdict）：
    小包≥5 还必须有内容消费（下行中位≥3K 或单次下行≥300KB），否则是挂机/心跳。
    桶只到最近一个完整的 10 分钟边界，当前未走完的桶不显示。
    """
    if request.method == 'OPTIONS':
        return _opt('GET, OPTIONS')
    if _auth_kind() is None:
        return _deny()
    devs = [d.strip() for d in (request.args.get('devs') or '').split(',') if d.strip()]
    try:
        hours = max(1, min(int(request.args.get('hours', 24)), 24))
    except Exception:  # noqa: BLE001
        hours = 24
    if not devs:
        return jsonify(ok=False, error='未指定设备'), 400
    devs = devs[:8]
    now = int(time.time())
    end = (now // 600) * 600
    frm = end - hours * 3600
    nb = hours * 6
    m = _merge_map()
    keys = store.gw_keys(frm)
    names = {k['key']: (k.get('name') or '') for k in keys}
    ips = {k['key']: (k.get('ip') or '') for k in keys}
    ov = _load_names()
    out = []
    for key in devs:
        ups = [[] for _ in range(nb)]
        dns = [[] for _ in range(nb)]
        for r in _merge_rows(m, key, frm, end):
            if not r.get('present'):
                continue
            b = (int(r['ts']) - frm) // 600
            if b < 0 or b >= nb:
                continue
            ups[b].append(float(r['up'] or 0))
            dns[b].append(float(r['down'] or 0))
        bk = []
        for i in range(nb):
            us, ds = ups[i], dns[i]
            if not us:
                bk.append(None)
                continue
            n = len(us)
            tot = [u + d for u, d in zip(us, ds)]
            mt = sum(us) / n + sum(ds) / n
            med_u = _ug_med(us)
            med_d = _ug_med(ds)
            q = sum(1 for x in tot if x < 2048) / n
            var = sum((x - mt) ** 2 for x in tot) / n
            cv = (var ** 0.5 / mt) if mt > 0 else 0.0
            upsmall = sum(1 for u in us if 512 < u < 15360)
            ratio = (med_u / med_d) if med_d > 1 else (99.0 if med_u > 1 else 1.0)
            mxd = max(ds)
            # sumU/sumD：供前端判「人在用」（突发设备的交互签名 = 上行占比 ≥4.5%）
            bk.append([n, round(med_u), round(med_d), round(ratio, 2), round(q, 2),
                       round(cv, 2), upsmall, round(mt * 10 * n), round(mt), round(mxd),
                       round(sum(us)), round(sum(ds))])
        disp = ov.get(key, names.get(key, ''))
        sts = _unified_states(_merge_keys(m, key), disp, frm, end)
        ub = [None] * nb
        for m2, v2 in sts.items():
            i2 = (m2 - frm) // 600
            if 0 <= i2 < nb:
                ub[i2] = v2 if ub[i2] is None else max(ub[i2], v2)
        out.append({'key': key, 'name': disp, 'ip': ips.get(key, ''),
                    'bk': bk, 'ub': ub})
    return jsonify(ok=True, frm=frm, now=now, step=600, nb=nb, hours=hours, devs=out)


@app.route('/api/gw/live', methods=['OPTIONS', 'GET'])
def api_gw_live():
    """分析页「实时」卡片：选定终端最近几分钟的逐条采样（上/下行分开）。

    新鲜度只看两个数：采样间隔（默认 10 秒）和上传间隔（默认 10 秒），
    所以最坏也就十几秒。这里把原始逐条采样直接回给前端，前端每 3 秒轮一次。
    """
    if request.method == 'OPTIONS':
        return _opt('GET, OPTIONS')
    if _auth_kind() is None:
        return _deny()
    key = (request.args.get('dev') or '').strip()
    if not key:
        return jsonify(ok=False, error='未指定设备'), 400
    try:
        secs = int(float(request.args.get('secs', 300)))
    except Exception:  # noqa: BLE001
        secs = 300
    secs = max(60, min(secs, 3600))
    now = int(time.time())
    try:
        rows = _merge_rows(_merge_map(), key, now - secs, now + 1)
    except Exception as e:  # noqa: BLE001
        return jsonify(ok=False, error='读取采样失败：%s' % str(e)[:120]), 500
    name = ''
    ip = ''
    try:
        for k in store.gw_keys(now - 7 * 86400):
            if k['key'] == key:
                name = k.get('name') or ''
                ip = k.get('ip') or ''
                break
    except Exception:  # noqa: BLE001
        pass
    name = _load_names().get(key, name)
    try:
        link = store.gw_last_link().get(key, '')
    except Exception:  # noqa: BLE001
        link = ''
    if link != 'wifi' and _wifi_only_default(name):
        link = 'wifi'
    link = _load_link_ov().get(key, link)
    try:
        sts10 = _unified_states(_merge_keys(_merge_map(), key), name, now - 660, now)
    except Exception:  # noqa: BLE001
        sts10 = {}
    try:
        _th3, _isb2 = rest_mod._dev_policy(name)
    except Exception:  # noqa: BLE001
        _isb2 = False
    samples = [[int(r['ts']), float(r['up'] or 0), float(r['down'] or 0),
                1 if r['present'] else 0] for r in rows]
    on = [s for s in samples if s[3]]
    last = samples[-1] if samples else None
    return jsonify(ok=True, now=now, key=key, name=name, ip=ip, link=link, win=secs,
                   n=len(samples), on_n=len(on),
                   ts=(last[0] if last else 0),
                   age=((now - last[0]) if last else -1),
                   present=(last[3] if last else 0),
                   up=(last[1] if last else 0.0), down=(last[2] if last else 0.0),
                   avg_up=(sum(s[1] for s in on) / len(on) if on else 0.0),
                   avg_down=(sum(s[2] for s in on) / len(on) if on else 0.0),
                   peak_up=(max(s[1] for s in on) if on else 0.0),
                   peak_down=(max(s[2] for s in on) if on else 0.0),
                   samples=samples, st=_live_st(sts10, now), burst=(1 if _isb2 else 0))


@app.route('/api/gw/plan', methods=['OPTIONS', 'POST'])
def api_gw_plan():
    if request.method == 'OPTIONS':
        return _opt('POST, OPTIONS')
    if _auth_kind() is None:
        return _deny()
    try:
        with open(os.path.join(ROOT, 'data', 'gw-plan.json'), encoding='utf-8') as f:
            plan = json.load(f)
    except Exception:
        plan = {'steps': []}
    resp = jsonify(plan)
    resp.headers['Access-Control-Allow-Origin'] = '*'
    resp.headers['Cache-Control'] = 'no-store'
    return resp


@app.route('/api/activity-stats', methods=['OPTIONS', 'GET'])
def api_activity_stats():
    """活动统计：休息台账的空档（设备不在休息的时间段），结构同 rest-stats。"""
    if request.method == 'OPTIONS':
        return _opt('GET, OPTIONS')
    if _auth_kind() is None:
        return _deny()
    try:
        days = max(1, min(int(request.args.get('days', 7)), 30))
    except Exception:  # noqa: BLE001
        days = 7
    now = int(time.time())
    c = _ACTSTATS_CACHE
    if c['data'] is not None and c['days'] == days and now - c['ts'] < 10:
        out = dict(c['data'])
        out['now'] = now
        return jsonify(ok=True, **out)
    try:
        import sys as _sys
        scripts = os.path.join(ROOT, 'scripts')
        if scripts not in _sys.path:
            _sys.path.insert(0, scripts)
        import rest_periods
        data = rest_periods.activity_stats(days=days)
    except Exception as exc:  # noqa: BLE001
        return jsonify(ok=False, error=str(exc)[:200]), 500
    _ACTSTATS_CACHE.update(ts=time.time(), days=days, data=data)
    return jsonify(ok=True, **data)


@app.route('/api/rest-stats', methods=['OPTIONS', 'GET'])
def api_rest_stats():
    """休息统计：iPhone 与全员休息的今日/近 N 天时长、次数与最近记录。

    数据来自 rest_periods 台账（rest_watch 状态切换时写入，首次用 gw_samples 回放 24h）。
    """
    if request.method == 'OPTIONS':
        return _opt('GET, OPTIONS')
    if _auth_kind() is None:
        return _deny()
    try:
        days = max(1, min(int(request.args.get('days', 7)), 30))
    except Exception:  # noqa: BLE001
        days = 7
    now = int(time.time())
    c = _RESTSTATS_CACHE
    if c['data'] is not None and c['days'] == days and now - c['ts'] < 10:
        out = dict(c['data'])
        out['now'] = now
        return jsonify(ok=True, **out)
    try:
        import sys as _sys
        scripts = os.path.join(ROOT, 'scripts')
        if scripts not in _sys.path:
            _sys.path.insert(0, scripts)
        import rest_periods
        data = rest_periods.stats(days=days)
    except Exception as exc:  # noqa: BLE001
        return jsonify(ok=False, error=str(exc)[:200]), 500
    _RESTSTATS_CACHE.update(ts=time.time(), days=days, data=data)
    return jsonify(ok=True, **data)


@app.route('/api/presence/stats', methods=['OPTIONS', 'GET'])
def api_presence_stats():
    """房间有人统计（小米人在传感器）：每个房间/传感器今日在房时段、时长与近 N 天。"""
    if request.method == 'OPTIONS':
        return _opt('GET, OPTIONS')
    if _auth_kind() is None:
        return _deny()
    try:
        days = max(1, min(int(request.args.get('days', 7)), 30))
    except Exception:  # noqa: BLE001
        days = 7
    try:
        import presence as _presence
        data = _presence.stats(days=days)
    except Exception as exc:  # noqa: BLE001
        return jsonify(ok=False, error=str(exc)[:200]), 500
    return jsonify(ok=True, **data)


@app.route('/api/presence/room', methods=['OPTIONS', 'POST'])
def api_presence_room():
    """给传感器设置房间名。"""
    if request.method == 'OPTIONS':
        return _opt('POST, OPTIONS')
    if _auth_kind() is None:
        return _deny()
    data = request.get_json(silent=True) or {}
    sid = str(data.get('sid', '')).strip()
    room = str(data.get('room', '')).strip()[:40]
    if not sid:
        return jsonify(ok=False, error='缺少 sid'), 400
    try:
        import presence as _presence
        _presence.set_room(sid, room)
    except Exception as exc:  # noqa: BLE001
        return jsonify(ok=False, error=str(exc)[:200]), 500
    return jsonify(ok=True, sid=sid, room=room)


@app.route('/api/xiaomi/doorbell', methods=['OPTIONS', 'GET'])
def api_xiaomi_doorbell():
    """智能门铃状态：电池/夜视/移动侦测/推送/自动回复等。"""
    if request.method == 'OPTIONS':
        return _opt('GET, OPTIONS')
    if _auth_kind() is None:
        return _deny()
    try:
        import xiaomi_doorbell
        return jsonify(xiaomi_doorbell.status(force=request.args.get('force') == '1'))
    except Exception as exc:  # noqa: BLE001
        return jsonify(ok=False, error=str(exc)[:200]), 500


@app.route('/api/xiaomi/doorbell/control', methods=['OPTIONS', 'POST'])
def api_xiaomi_doorbell_control():
    """设置智能门铃属性（夜视/ECO/指示灯/音量/移动侦测/推送/自动回复等）。"""
    if request.method == 'OPTIONS':
        return _opt('POST, OPTIONS')
    if _auth_kind() is None:
        return _deny()
    data = request.get_json(force=True, silent=True) or {}
    name = str(data.get('name') or '')
    try:
        import xiaomi_doorbell
        xiaomi_doorbell.set_prop(name, data.get('value'))
        return jsonify(ok=True)
    except ValueError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    except Exception as exc:  # noqa: BLE001
        return jsonify(ok=False, error=str(exc)[:200]), 500


@app.route('/api/xiaomi/presence', methods=['OPTIONS', 'GET'])
def api_xiaomi_presence():
    """人在传感器 Pro 状态：有人/无人、光照、人数、雷达/指示灯等。"""
    if request.method == 'OPTIONS':
        return _opt('GET, OPTIONS')
    if _auth_kind() is None:
        return _deny()
    try:
        import xiaomi_presence
        return jsonify(xiaomi_presence.status(force=request.args.get('force') == '1'))
    except Exception as exc:  # noqa: BLE001
        return jsonify(ok=False, error=str(exc)[:200]), 500


@app.route('/api/xiaomi/narwal', methods=['OPTIONS', 'GET'])
def api_xiaomi_narwal():
    """云鲸扫拖机器人状态：电量/模式/工作状态/清扫历史。"""
    if request.method == 'OPTIONS':
        return _opt('GET, OPTIONS')
    if _auth_kind() is None:
        return _deny()
    try:
        import xiaomi_narwal
        return jsonify(xiaomi_narwal.status(force=request.args.get('force') == '1'))
    except Exception as exc:  # noqa: BLE001
        return jsonify(ok=False, error=str(exc)[:200]), 500


@app.route('/api/xiaomi/narwal/action', methods=['OPTIONS', 'POST'])
def api_xiaomi_narwal_action():
    """云鲸动作：start（按当前模式开始清洁）/ stop（停止）/ gocharge（回充）。会真实触发机器人。"""
    if request.method == 'OPTIONS':
        return _opt('POST, OPTIONS')
    if _auth_kind() is None:
        return _deny()
    data = request.get_json(silent=True) or {}
    act = str(data.get('action') or '').strip()
    try:
        import xiaomi_narwal
        if act == 'start':
            xiaomi_narwal.start_clean_by_mode()
            return jsonify(ok=True, action='start')
        if act == 'stop':
            xiaomi_narwal.stop_working()
            return jsonify(ok=True, action='stop')
        if act == 'gocharge':
            xiaomi_narwal.gocharge()
            return jsonify(ok=True, action='gocharge')
        if act == 'mop_wash':
            xiaomi_narwal.start_mop_wash()
            return jsonify(ok=True, action='mop_wash')
        if act == 'dry':
            xiaomi_narwal.start_dry()
            return jsonify(ok=True, action='dry')
        return jsonify(ok=False, error='未知动作'), 400
    except Exception as exc:  # noqa: BLE001
        return jsonify(ok=False, error=str(exc)[:200]), 500


@app.route('/api/xiaomi/narwal/mode', methods=['OPTIONS', 'POST'])
def api_xiaomi_narwal_mode():
    """云鲸清扫模式切换（mode: 1扫地/2拖地/3扫拖同时/4先扫后拖）。下发后机器人按新模式工作。"""
    if request.method == 'OPTIONS':
        return _opt('POST, OPTIONS')
    if _auth_kind() is None:
        return _deny()
    data = request.get_json(silent=True) or {}
    try:
        import xiaomi_narwal
        mode = int(data.get('mode'))
    except Exception:
        return jsonify(ok=False, error='mode 无效'), 400
    try:
        import xiaomi_narwal
        xiaomi_narwal.set_mode(mode)
        return jsonify(ok=True, mode=mode, mode_name=xiaomi_narwal.MODES.get(mode))
    except ValueError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    except Exception as exc:  # noqa: BLE001
        return jsonify(ok=False, error=str(exc)[:200]), 500


@app.route('/api/xiaomi/presence/control', methods=['OPTIONS', 'POST'])
def api_xiaomi_presence_control():
    """设置人在传感器 Pro 属性（雷达开关/指示灯/跨区域响应速度）。"""
    if request.method == 'OPTIONS':
        return _opt('POST, OPTIONS')
    if _auth_kind() is None:
        return _deny()
    data = request.get_json(force=True, silent=True) or {}
    name = str(data.get('name') or '')
    try:
        import xiaomi_presence
        xiaomi_presence.set_prop(name, data.get('value'))
        return jsonify(ok=True)
    except ValueError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    except Exception as exc:  # noqa: BLE001
        return jsonify(ok=False, error=str(exc)[:200]), 500


@app.route('/api/xiaomi/speaker', methods=['OPTIONS', 'GET'])
def api_xiaomi_speaker():
    """小爱音箱状态（音量/静音/麦克风/播放状态）。"""
    if request.method == 'OPTIONS':
        return _opt('GET, OPTIONS')
    if _auth_kind() is None:
        return _deny()
    try:
        import xiaomi_speaker
        return jsonify(xiaomi_speaker.status(force=request.args.get('force') == '1'))
    except Exception as exc:  # noqa: BLE001
        return jsonify(ok=False, error=str(exc)[:200]), 500


@app.route('/api/xiaomi/speaker/control', methods=['OPTIONS', 'POST'])
def api_xiaomi_speaker_control():
    """控制小爱音箱：set 属性（音量/静音/麦克风静音）或 action 动作（播放/暂停/文本/指令…）。"""
    if request.method == 'OPTIONS':
        return _opt('POST, OPTIONS')
    if _auth_kind() is None:
        return _deny()
    data = request.get_json(force=True, silent=True) or {}
    kind = str(data.get('kind') or '')
    try:
        import xiaomi_speaker
        if kind == 'set':
            name = str(data.get('name') or '')
            val = data.get('value')
            if name == 'volume':
                val = int(val)
            xiaomi_speaker.set_prop(name, val)
            return jsonify(ok=True)
        if kind == 'action':
            name = str(data.get('name') or '')
            xiaomi_speaker.action(name, str(data.get('text') or ''), bool(data.get('silent')))
            return jsonify(ok=True)
        return jsonify(ok=False, error='未知操作类型'), 400
    except ValueError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    except Exception as exc:  # noqa: BLE001
        return jsonify(ok=False, error=str(exc)[:200]), 500


@app.route('/api/xiaomi/outlets', methods=['OPTIONS', 'GET'])
def api_xiaomi_outlets():
    """小米插座列表与各开关状态。"""
    if request.method == 'OPTIONS':
        return _opt('GET, OPTIONS')
    if _auth_kind() is None:
        return _deny()
    try:
        import xiaomi_dev
        return jsonify(ok=True, outlets=xiaomi_dev.outlets(force=request.args.get('force') == '1'))
    except Exception as exc:  # noqa: BLE001
        return jsonify(ok=False, error=str(exc)[:200]), 500


@app.route('/api/xiaomi/switch', methods=['OPTIONS', 'POST'])
def api_xiaomi_switch():
    """切换插座某个开关（总控/分控/USB/童锁/指示灯）。"""
    if request.method == 'OPTIONS':
        return _opt('POST, OPTIONS')
    if _auth_kind() is None:
        return _deny()
    data = request.get_json(force=True, silent=True) or {}
    try:
        import xiaomi_dev
        on = bool(data.get('on'))
        xiaomi_dev.set_switch(str(data.get('did') or ''), data.get('siid'), data.get('piid'), on)
        return jsonify(ok=True, on=on)
    except ValueError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    except Exception as exc:  # noqa: BLE001
        return jsonify(ok=False, error=str(exc)[:200]), 500


@app.route('/api/xiaomi/status', methods=['OPTIONS', 'GET'])
def api_xiaomi_status():
    """小米账号配置状态（不返回密码/令牌）。"""
    if request.method == 'OPTIONS':
        return _opt('GET, OPTIONS')
    if _auth_kind() is None:
        return _deny()
    try:
        import xiaomi_auth
        return jsonify(xiaomi_auth.status())
    except Exception as exc:  # noqa: BLE001
        return jsonify(ok=False, error=str(exc)[:200]), 500


@app.route('/api/xiaomi/config', methods=['OPTIONS', 'POST'])
def api_xiaomi_config():
    """保存小米账号+密码并尝试登录；需要短信验证时返回 need_verify。"""
    if request.method == 'OPTIONS':
        return _opt('POST, OPTIONS')
    if _auth_kind() is None:
        return _deny()
    data = request.get_json(force=True, silent=True) or {}
    user = str(data.get('user') or '').strip()
    password = str(data.get('password') or '')
    try:
        import xiaomi_auth
        res = xiaomi_auth.save_and_login(user, password)
    except ValueError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    except Exception as exc:  # noqa: BLE001
        return jsonify(ok=False, error=str(exc)[:200]), 500
    return jsonify(res)


@app.route('/api/xiaomi/send-code', methods=['OPTIONS', 'POST'])
def api_xiaomi_send_code():
    """给待验证的小米登录发送短信验证码。"""
    if request.method == 'OPTIONS':
        return _opt('POST, OPTIONS')
    if _auth_kind() is None:
        return _deny()
    try:
        import xiaomi_auth
        res = xiaomi_auth.send_code()
    except Exception as exc:  # noqa: BLE001
        return jsonify(ok=False, error=str(exc)[:200]), 500
    return jsonify(res)


@app.route('/api/xiaomi/verify', methods=['OPTIONS', 'POST'])
def api_xiaomi_verify():
    """提交短信验证码完成登录，保存令牌。"""
    if request.method == 'OPTIONS':
        return _opt('POST, OPTIONS')
    if _auth_kind() is None:
        return _deny()
    data = request.get_json(force=True, silent=True) or {}
    code = str(data.get('code') or '').strip()
    try:
        import xiaomi_auth
        res = xiaomi_auth.verify_code(code)
    except Exception as exc:  # noqa: BLE001
        return jsonify(ok=False, error=str(exc)[:200]), 500
    return jsonify(res)


@app.route('/api/gw/report', methods=['OPTIONS'])
def api_gw_report_options():
    return _opt('POST, OPTIONS')


@app.post('/api/gw/report')
def api_gw_report():
    if _auth_kind() is None:
        return _deny()
    data = request.get_json(force=True, silent=True) or {}
    try:
        with open(os.path.join(ROOT, 'data', 'gw-probes.log'), 'a', encoding='utf-8') as f:
            f.write(json.dumps({'ts': int(time.time()), 'data': data}, ensure_ascii=False) + '\n')
    except Exception:
        pass
    return jsonify(ok=True)
