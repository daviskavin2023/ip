"""
3040 全局兜底：优选 IP 全部失效时，把所有已优选域名一次切回直连（官方隧道 CNAME）。

设计要点（避免"优选挂了、直连也挂"）：
  1. 只有 daemon 连续 ALL_FAIL_ROUNDS 轮都判定"5 个优选 IP 全部失败"才触发；
  2. 触发前先探测直连（默认 Cloudflare IP）；直连也不通就 **不切**，保留优选并告警；
  3. 切换期间写 failover_state.json 标记，rollout_manager 暂停重新优选，防止来回抖动；
  4. 优选恢复（多数 IP 连续健康）后清除标记，并把被切回的域名交给 rollout_manager
     走原有"逐个注册 + 2 轮验证"流程重新优选；
  5. 每次切换/拒绝切换/恢复都写日志，并在配置了 WECOM_WEBHOOK_URL 时推送通知。
"""
import os
import json
import time
import logging
import subprocess
import urllib.request

MANAGED_FILE = os.getenv("MANAGED_HOSTNAMES_FILE", "/opt/3040-tunnel/managed_hostnames.json")
FAILOVER_FILE = os.getenv("FAILOVER_STATE_FILE", "/opt/3040-tunnel/failover_state.json")
TUNNEL_CNAME = os.getenv("TUNNEL_CNAME", "0333ec4f-06b3-45ee-8607-b10da69a5195.cfargotunnel.com")

ALL_FAIL_ROUNDS = int(os.getenv("FAILOVER_ALL_FAIL_ROUNDS", "3"))
RECOVER_OK_ROUNDS = int(os.getenv("FAILOVER_RECOVER_OK_ROUNDS", "5"))
# 直连探测用的"常年直连"域名（PINNED_DIRECT，永远走默认 Cloudflare IP）
DIRECT_PROBE_HOST = os.getenv("DIRECT_PROBE_HOST", "cloudtunnel.808608.xyz")
DIRECT_FALLBACK_IPS = [s for s in os.getenv("DIRECT_PROBE_IPS", "104.21.35.165,172.67.177.165").split(",") if s]
# 只要拿到这些状态码，就说明流量真的到了 Cloudflare 边缘并回源成功
VALID_CODES = (200, 204, 301, 302, 307, 308, 401, 404)


# ---------- 状态文件 ----------
def _load(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _save(path, data):
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def get_failover_state():
    return _load(FAILOVER_FILE, {"active": False})


def is_failover_active():
    return bool(get_failover_state().get("active"))


# ---------- 通知 ----------
def notify(text):
    """未配置 WECOM_WEBHOOK_URL 时只写日志，不静默（日志级别 CRITICAL 便于检索）。"""
    logging.critical(f"[3040-FAILOVER] {text}")
    url = os.getenv("WECOM_WEBHOOK_URL", "").strip()
    if not url:
        return False
    try:
        body = json.dumps({"msgtype": "text", "text": {"content": f"【3040 优选兜底】{text}"}}).encode("utf-8")
        req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=8).read()
        return True
    except Exception as e:
        logging.error(f"[3040-FAILOVER] 推送通知失败: {e}")
        return False


_last_notified = {}


def notify_throttled(key, text, interval=1800):
    """同一类告警 interval 秒内只发一次，避免 29 个域名各发一条。"""
    now = time.time()
    if now - _last_notified.get(key, 0) < interval:
        logging.warning(f"[3040-FAILOVER] (节流) {text}")
        return False
    _last_notified[key] = now
    return notify(text)


# ---------- 直连探测 ----------
def _curl_code(host, ip, timeout=5):
    try:
        res = subprocess.run(
            ["curl", "-k", "-s", "-o", "/dev/null", "-w", "%{http_code}",
             "--resolve", f"{host}:443:{ip}", "-m", str(timeout), f"https://{host}/"],
            capture_output=True, text=True, timeout=timeout + 2)
        return int(res.stdout.strip() or 0) if res.returncode == 0 else 0
    except Exception:
        return 0


def _default_ips_via_doh():
    """用 DoH 取直连域名当前的 Cloudflare 默认 IP（即真实客户端走直连时会连的那几个）。"""
    try:
        req = urllib.request.Request(
            f"https://cloudflare-dns.com/dns-query?name={DIRECT_PROBE_HOST}&type=A",
            headers={"accept": "application/dns-json"})
        d = json.load(urllib.request.urlopen(req, timeout=6))
        return [a["data"] for a in d.get("Answer", []) if a.get("type") == 1]
    except Exception:
        return []


def direct_ok(probe=_curl_code):
    """直连是否可用：默认 IP 里任意一个在 2 次尝试内返回有效状态码即算可用。"""
    ips = _default_ips_via_doh() or DIRECT_FALLBACK_IPS
    for ip in ips:
        for _ in range(2):
            code = probe(DIRECT_PROBE_HOST, ip)
            if code in VALID_CODES:
                logging.info(f"[直连探测] {ip} -> {code}，直连可用")
                return True
    logging.warning(f"[直连探测] {ips} 全部不可用（直连也不通）")
    return False


# ---------- 全局切回直连 ----------
def rollback_all(cf, reason):
    """
    把 managed 里所有 CONVERTED 域名切回原始隧道 CNAME。
    每个域名只做一次原子 PUT（update_dns_record），绝不先删后建。
    返回 (成功列表, 失败列表)。
    """
    data = _load(MANAGED_FILE, {"managed": {}})
    managed = data.setdefault("managed", {})
    ok, failed = [], []
    now = int(time.time())
    for host, info in list(managed.items()):
        if info.get("status") != "CONVERTED":
            continue
        target = info.get("original_cname") or TUNNEL_CNAME
        try:
            recs = cf.list_dns_records(name=host)
            if not recs:
                raise RuntimeError("查不到 DNS 记录")
            cf.update_dns_record(record_id=recs[0]["id"], name=host, r_type="CNAME",
                                 content=target, ttl=1, proxied=True,
                                 comment="3040-global-failover-rollback")
            info["status"] = "FAILOVER_DIRECT"
            info["failover_at"] = now
            ok.append(host)
        except Exception as e:
            logging.error(f"[全局兜底] {host} 切回直连失败: {e}")
            failed.append(host)
    _save(MANAGED_FILE, data)
    _save(FAILOVER_FILE, {"active": True, "since": now, "reason": reason,
                          "hosts": ok, "failed": failed, "ok_rounds": 0})
    return ok, failed


def trigger_failover(cf, reason, probe=_curl_code):
    """daemon 判定优选全挂后调用。返回 'switched' | 'refused_direct_down' | 'already_active'。"""
    if is_failover_active():
        return "already_active"
    if not direct_ok(probe):
        notify(f"优选 IP 全部失效，但直连探测也不通，为避免越切越糟，保持优选不变，请人工处理。原因: {reason}")
        return "refused_direct_down"
    ok, failed = rollback_all(cf, reason)
    notify(f"优选 IP 全部失效，已把 {len(ok)} 个域名切回直连"
           f"{'，失败 %d 个: %s' % (len(failed), failed) if failed else ''}。原因: {reason}")
    return "switched"


# ---------- 恢复 ----------
def report_preferred_health(healthy, total):
    """
    daemon 每轮调用：healthy/total 是 5 个优选 IP 的健康数。
    兜底期间，多数(>=ceil(total/2)) 健康连续 RECOVER_OK_ROUNDS 轮 → 恢复：
    清标记并删除 FAILOVER_DIRECT 条目，rollout_manager 会逐个重新优选（含验证）。
    """
    st = get_failover_state()
    if not st.get("active"):
        return False
    need = (total + 1) // 2
    if total > 0 and healthy >= need:
        st["ok_rounds"] = st.get("ok_rounds", 0) + 1
    else:
        st["ok_rounds"] = 0
    if st["ok_rounds"] < RECOVER_OK_ROUNDS:
        _save(FAILOVER_FILE, st)
        return False
    data = _load(MANAGED_FILE, {"managed": {}})
    managed = data.setdefault("managed", {})
    back = [h for h, v in managed.items() if v.get("status") == "FAILOVER_DIRECT"]
    for h in back:
        del managed[h]
    _save(MANAGED_FILE, data)
    _save(FAILOVER_FILE, {"active": False, "recovered_at": int(time.time()), "requeued": back})
    notify(f"优选 IP 已连续 {RECOVER_OK_ROUNDS} 轮恢复健康，解除兜底，{len(back)} 个域名交由 rollout_manager 逐个重新优选。")
    return True
