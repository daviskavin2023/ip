# 3049 自动发布链路验证用注释（逻辑无改动）
import os
import json
import time
import logging
from cf_client import CloudflareClient, test_ip_https
import failover

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler("/opt/3040-tunnel/hostname_monitor.log", encoding="utf-8")
    ]
)

CF_TOKEN = os.environ["CF_API_TOKEN"]
CF_ZONE_ID = os.environ["CF_ZONE_ID"]
STATE_FILE = os.getenv("MANAGED_HOSTNAMES_FILE", "/opt/3040-tunnel/managed_hostnames.json")
ACTIVE_STATE_FILE = os.getenv("CF_STATE_FILE", "/opt/3040-tunnel/state.json")
CHECK_INTERVAL = int(os.getenv("HOSTNAME_CHECK_INTERVAL", "300"))
FAILURE_THRESHOLD = int(os.getenv("HOSTNAME_FAILURE_THRESHOLD", "3"))


def get_active_ips():
    if not os.path.exists(ACTIVE_STATE_FILE):
        return []
    with open(ACTIVE_STATE_FILE, "r", encoding="utf-8") as f:
        return [r["ip"] for r in json.load(f).get("active_records", [])]


def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"managed": {}}


def save_state(state):
    tmp = f"{STATE_FILE}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)
    os.replace(tmp, STATE_FILE)


def check_hostname(hostname, ips):
    """
    判定规则（2026-10-01 修订）：单个优选 IP 抖动不再触发回滚。
    只有"能通的 IP 不足一半"才算该域名本轮失败——客户端会在多条 A 记录间轮询/重试，
    少数 IP 异常时整体仍可用，daemon 会自行替换坏 IP。
    返回 (ok, bad_ips)。
    """
    bad = []
    for ip in ips:
        code, _, _ = test_ip_https(hostname, ip, timeout_sec=4.0)
        if code not in failover.VALID_CODES:
            bad.append(ip)
    need_ok = (len(ips) + 1) // 2
    ok = (len(ips) - len(bad)) >= need_ok
    return ok, (bad[0] if bad else None), bad


def run_monitor():
    cf = CloudflareClient(CF_TOKEN, CF_ZONE_ID)
    logging.info(f"Starting hostname health monitor: interval={CHECK_INTERVAL}s, failure_threshold={FAILURE_THRESHOLD}")

    while True:
        state = load_state()
        managed = state.setdefault("managed", {})
        active_ips = get_active_ips()

        if not active_ips:
            logging.error(f"{ACTIVE_STATE_FILE} 里没有 active_records，本轮跳过")
            time.sleep(CHECK_INTERVAL)
            continue

        checked = 0
        for hostname, info in list(managed.items()):
            if info.get("status") != "CONVERTED":
                continue
            checked += 1

            ok, bad_ip, bad_all = check_hostname(hostname, active_ips)
            if ok and bad_all:
                logging.info(f"{hostname}: 部分优选IP异常 {bad_all}，多数仍可用，不回滚（由 daemon 负责替换坏IP）")
            if ok:
                if info.get("consecutive_fails", 0) > 0:
                    logging.info(f"{hostname}: 恢复正常，清零失败计数")
                info["consecutive_fails"] = 0
                info["last_checked"] = int(time.time())
                continue

            info["consecutive_fails"] = info.get("consecutive_fails", 0) + 1
            logging.warning(f"{hostname}: 在优选IP {bad_ip} 上探测失败（连续 {info['consecutive_fails']}/{FAILURE_THRESHOLD} 次）")

            if info["consecutive_fails"] >= FAILURE_THRESHOLD:
                # 兜底前置检查：直连也不通时，回滚只会更糟，保留优选并告警
                if failover.is_failover_active():
                    continue
                if not failover.direct_ok():
                    failover.notify_throttled("direct_down", f"{hostname} 等域名优选连续失败，但直连也不通，未回滚，请人工处理")
                    continue
                original = info.get("original_cname")
                if not original:
                    logging.critical(f"{hostname}: 连续失败达到阈值，但没有记录 original_cname，无法自动回滚！需要人工立刻介入")
                    continue
                try:
                    recs = cf.list_dns_records(name=hostname)
                    if not recs:
                        logging.critical(f"{hostname}: 查不到DNS记录，无法自动回滚，需要人工立刻介入")
                        continue
                    cf.update_dns_record(
                        record_id=recs[0]["id"], name=hostname, r_type="CNAME",
                        content=original, ttl=1, proxied=True,
                        comment="3040-auto-hostname-monitor-rollback"
                    )
                    info["status"] = "AUTO_ROLLED_BACK"
                    info["rolled_back_at"] = int(time.time())
                    info["rolled_back_reason"] = f"连续{FAILURE_THRESHOLD}次在优选IP {bad_ip} 上探测失败"
                    logging.critical(f"{hostname}: 已自动回滚 -> {original}（原因: 连续失败）")
                except Exception as e:
                    logging.critical(f"{hostname}: 自动回滚失败: {e}，需要人工立刻介入")

        # Merge with fresh disk state so we don't overwrite concurrent PINNED_DIRECT or rollout changes
        disk_state = load_state()
        disk_managed = disk_state.setdefault("managed", {})
        for h, info in managed.items():
            if info.get("status") == "CONVERTED" and h in disk_managed and disk_managed[h].get("status") == "CONVERTED":
                disk_managed[h]["consecutive_fails"] = info.get("consecutive_fails", 0)
                disk_managed[h]["last_checked"] = info.get("last_checked", disk_managed[h].get("last_checked"))
            elif info.get("status") == "AUTO_ROLLED_BACK" and h in disk_managed:
                disk_managed[h] = info
        save_state(disk_state)
        logging.info(f"本轮巡检完成: 共监控 {checked} 个已转换域名")
        time.sleep(CHECK_INTERVAL)


if __name__ == "__main__":
    run_monitor()
