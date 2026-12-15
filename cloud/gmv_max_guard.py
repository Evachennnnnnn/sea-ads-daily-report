#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""云端 GMV Max 日预算熔断守卫（GitHub Actions）。

与本地守卫 gmv_max_guard.py 对齐的安全兜底：本地电脑关机/断网时，
云端按当前后台预算熔断，防止超支。设计要点：
  - 只读后台 campaign info 的 budget 作为日预算基线（本地改预算后后台即更新，
    云端天然跟随最新预算，无需共享本地 runtime config）。
  - 熔断前先只读查 status，已 DISABLE 则跳过（幂等，不与本地重复停投）。
  - 告警去重由 workflow 的当日 cache 标记控制；脚本本身只输出动作标记到 stdout。
  - 云端只做安全熔断，不做 ROAS 调价（避免与本地 ROI 优化并发冲突）。
  - 绝不打印 token / 凭证。

环境变量：
  TIKTOK_ACCESS_TOKEN   TikTok access token
  FEISHU_APP_ID / FEISHU_APP_SECRET / FEISHU_UNION_ID  飞书推送
  DRY_RUN  'true' 时不发写请求、不推飞书（验证用）
"""
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

API = "https://business-api.tiktok.com/open_api/v1.3"
ADVERTISER_ID = "7310146930376589314"
STORE_ID = "7495470591611865094"
CAMPAIGN_ID = "1884521330356513"
CAMPAIGN_LABEL = "TEST自投_Product GMV Max_AllProducts_1214"
TZ = timezone(timedelta(hours=7))  # 泰国账户时区 UTC+7
# 熔断规则（用户 2026-12-15 最终确认，与本地 gmv_max_guard.py 对齐）：
# - 花到日预算 100%：仅预警，不暂停 campaign
# - 花到日预算 200%（即花超预算 100%）：才熔断停投
# - 取消"预测日末超硬顶"提前熔断，预测值仅作展示参考
PAUSE_RATIO = 2.00   # 熔断线 = 日预算 × 2
WARN_RATIO = 0.80    # 80% 起预警一次（提前提醒），不产生停投动作


def now_thai():
    return datetime.now(TZ)


def money(v):
    return "${:,.2f}".format(v)


def api_get(token, path, params, retries=3):
    url = API + "/" + path.lstrip("/") + "?" + urllib.parse.urlencode(params)
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers={"Access-Token": token})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:
            if i == retries - 1:
                raise
    return {}


def api_post(token, path, body, retries=3):
    url = API + "/" + path.lstrip("/")
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    for i in range(retries):
        try:
            req = urllib.request.Request(
                url, data=data,
                headers={"Access-Token": token, "Content-Type": "application/json"},
                method="POST")
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace")
            try:
                return json.loads(raw)
            except Exception:
                if i == retries - 1:
                    raise RuntimeError("HTTP {}: {}".format(e.code, raw[:200]))
        except Exception:
            if i == retries - 1:
                raise
    return {}


def campaign_info(token):
    r = api_get(token, "campaign/gmv_max/info/", {
        "advertiser_id": ADVERTISER_ID, "campaign_id": CAMPAIGN_ID})
    if r.get("code") != 0:
        raise RuntimeError("info code={} msg={}".format(r.get("code"), str(r.get("message"))[:120]))
    return r.get("data") or {}


def hourly_cost(token, date_str):
    q = {
        "advertiser_id": ADVERTISER_ID,
        "store_ids": json.dumps([STORE_ID]),
        "start_date": date_str, "end_date": date_str,
        "dimensions": json.dumps(["campaign_id", "stat_time_hour"]),
        "metrics": json.dumps(["cost", "gross_revenue", "orders"]),
        "page": 1, "page_size": 500,
    }
    r = api_get(token, "gmv_max/report/get/", q)
    if r.get("code") != 0:
        raise RuntimeError("report code={} msg={}".format(r.get("code"), str(r.get("message"))[:120]))
    cost = revenue = orders = 0.0
    hourly = {}
    for row in (r.get("data") or {}).get("list") or []:
        d = row.get("dimensions") or {}
        if str(d.get("campaign_id", "")) != CAMPAIGN_ID:
            continue
        m = row.get("metrics") or {}
        c = float(m.get("cost") or 0)
        cost += c
        revenue += float(m.get("gross_revenue") or 0)
        orders += float(m.get("orders") or 0)
        h = str(d.get("stat_time_hour", ""))[:13]
        if h:
            hourly[h] = hourly.get(h, 0.0) + c
    return cost, revenue, orders, hourly


def set_status(token, status):
    """启停 GMV Max 计划。

    注意：本计划是 PRODUCT GMV Max，不是 Smart+ 计划。
    用 /smart_plus/campaign/status/update/ 会顶层 code=0 但实际不停投，
    必须走通用 /campaign/status/update/ 并校验 data.error_list。
    """
    r = api_post(token, "campaign/status/update/", {
        "advertiser_id": ADVERTISER_ID,
        "campaign_ids": [CAMPAIGN_ID],
        "operation_status": status,
    })
    data = r.get("data")
    errs = (data or {}).get("error_list") if isinstance(data, dict) else None
    if errs:
        r = dict(r)
        r["code"] = -2
        r["message"] = "status update error_list: {}".format(str(errs)[:200])
    return r


def wait_status(token, want, tries=6, interval=5):
    import time
    for i in range(tries):
        if campaign_info(token).get("operation_status") == want:
            return True
        if i < tries - 1:
            time.sleep(interval)
    return False


def tenant_token(app_id, app_secret):
    body = json.dumps({"app_id": app_id, "app_secret": app_secret}).encode("utf-8")
    req = urllib.request.Request(
        "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
        data=body, headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=30) as r:
        resp = json.loads(r.read().decode("utf-8"))
    if resp.get("code") != 0:
        raise RuntimeError("tenant token code={}".format(resp.get("code")))
    return resp["tenant_access_token"]


ALERT_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "guard_alert.md")


def send_alert(text):
    """把告警正文写文件，由 workflow 依据当日去重标记决定是否真正推送。
    脚本自身不直接推飞书，避免每 30 分钟重复告警。"""
    with open(ALERT_FILE, "w", encoding="utf-8") as f:
        f.write(text)
    print("[告警待推送] 已写入 {}".format(os.path.basename(ALERT_FILE)))


def auto_resume_next_day(token, daily_cap, dry):
    """云端次日自动恢复（用户 2026-12-15 确认：熔断停投次日必须马上恢复）。

    云端每次 GitHub Actions 是全新环境，无本地持久锁文件，故用报表数据判定：
      - 昨日实际花费 >= 熔断线（日预算×2）→ 判定为「熔断停投」→ 自动恢复 ENABLE；
      - 昨日花费未达熔断线 → 视为人工暂停/来源不明，保持停投，绝不误恢复。
    这样能区分人工暂停（花费远低于 2 倍）与超预算熔断（花费达到 2 倍）。
    返回 (是否恢复, 说明, action 标记)。
    """
    if daily_cap <= 0:
        return False, "预算无效，不自动恢复", "skip_no_budget"
    yesterday = (now_thai().date() - timedelta(days=1)).strftime("%Y-%m-%d")
    try:
        cost_y, _, _, _ = hourly_cost(token, yesterday)
    except Exception as e:
        return False, "昨日({})报表拉取失败，保守不自动恢复：{}".format(
            yesterday, str(e)[:100]), "skip_report_error"
    pause_line = daily_cap * PAUSE_RATIO
    if cost_y + 0.01 < pause_line:
        return False, ("昨日({})花费 {} 未达熔断线 {}，判定为人工暂停/来源不明，保持停投".format(
            yesterday, money(cost_y), money(pause_line))), "skip_manual_or_unknown"
    # 昨日花费达熔断线 → 熔断停投 → 次日自动恢复
    if dry:
        return False, "[DRY-RUN] 昨日花费 {} 达熔断线，将自动恢复".format(money(cost_y)), "resume_dry"
    r = set_status(token, "ENABLE")
    ok = wait_status(token, "ENABLE")
    if ok:
        return True, ("昨日({})花费 {} 达熔断线 {}，判定为熔断停投，已自动恢复 ENABLE".format(
            yesterday, money(cost_y), money(pause_line))), "resume"
    return False, "恢复请求已发（code={}）但状态验证未通过，请检查".format(r.get("code")), "resume_failed"


def main():
    dry = os.environ.get("DRY_RUN", "false").lower() == "true"
    token = os.environ.get("TIKTOK_ACCESS_TOKEN", "")
    if not token:
        print("[失败] 缺少 TIKTOK_ACCESS_TOKEN", file=sys.stderr)
        return 2

    info = campaign_info(token)
    status = info.get("operation_status")
    daily_cap = float(info.get("budget") or 0)
    pause_line = daily_cap * PAUSE_RATIO
    today = now_thai().strftime("%Y-%m-%d")
    print("[计划] {} status={} 后台日预算={} 熔断线={}（花超预算100%）".format(
        CAMPAIGN_ID, status, money(daily_cap), money(pause_line)))

    if status != "ENABLE":
        if status == "DISABLE":
            resumed, why, action = auto_resume_next_day(token, daily_cap, dry)
            print("[次日恢复检查] {} → {}".format(why, action))
            if resumed:
                send_alert("# GMV Max 云端守卫：次日已自动恢复投放\n\n"
                           "- 计划：{}\n- {}\n- 新的一天有独立日预算，已恢复为 ENABLE 继续投放。\n"
                           "- 说明：人工暂停（花费未达熔断线）不会被自动恢复。".format(
                               CAMPAIGN_LABEL, why))
                print("ACTION=resume")
                return 0
            print("ACTION={}".format(action))
        else:
            print("[跳过] 计划非 ENABLE（{}），不巡检（幂等：可能本地已处理）".format(status))
            print("ACTION=skip_disabled")
        return 0
    if daily_cap <= 0:
        print("[失败] 后台未返回有效预算，不熔断以免误停")
        return 1

    cost, revenue, orders, hourly = hourly_cost(token, today)
    roi = revenue / cost if cost > 0 else 0
    active = [h for h, c in hourly.items() if c > 0]
    avg_hour = cost / len(active) if active else 0
    hours_left = max(0, 24 - now_thai().hour - 1)
    projected = cost + avg_hour * hours_left if hours_left > 0 else cost
    spend_ratio = cost / daily_cap if daily_cap else 0
    print("[巡检] {} 花费={} ({:.1%}) GMV={} 订单={} ROI={:.2f} 预测日末={}".format(
        today, money(cost), spend_ratio, money(revenue), int(orders), roi, money(projected)))

    # 熔断线：实际花费达到日预算×2（花超预算100%）才停投；100% 只预警不停投。
    pause = cost >= pause_line
    warn = (not pause) and cost >= daily_cap * WARN_RATIO

    if pause:
        print("[熔断] 触发：实际花费 {} 达到熔断线 {}（日预算×2，花超100%）".format(
            money(cost), money(pause_line)))
        if dry:
            print("[DRY-RUN] 不停投、不告警"); print("ACTION=pause_dry")
            return 0
        # 幂等：停投前再查一次状态
        if campaign_info(token).get("operation_status") != "ENABLE":
            print("[跳过] 状态已变化，不重复停投"); print("ACTION=skip_changed")
            return 0
        r = set_status(token, "DISABLE")
        ok = wait_status(token, "DISABLE")
        print("[熔断] code={} 验证={}".format(r.get("code"), ok))
        if ok:
            send_alert("# GMV Max 云端守卫：已熔断停投\n\n"
                       "- 计划：{}\n- 今日花费：{} / 后台预算 {}（{:.1f}%）\n"
                       "- 熔断线：{}（花超预算100%，即日预算×2）；预测日末（仅供参考）：{}\n- ROI：{:.2f}\n"
                       "- 状态：已 DISABLE，今日不再恢复；次日巡检将自动恢复投放\n"
                       "- 说明：此告警由云端发出（本地可能离线）".format(
                           CAMPAIGN_LABEL, money(cost), money(daily_cap), spend_ratio,
                           money(pause_line), money(projected), roi))
        print("ACTION=pause")
        return 0 if ok else 1

    if warn:
        print("[提醒] 花费 {} 达 {}（{:.0%}）".format(
            money(cost), money(daily_cap * WARN_RATIO), WARN_RATIO))
        if dry:
            print("[DRY-RUN] 不告警"); print("ACTION=warn_dry")
            return 0
        send_alert("# GMV Max 云端守卫：接近日预算（预警，不停投）\n\n"
                   "- 计划：{}\n- 今日花费：{} / 预算 {}（{:.1f}%）\n"
                   "- 预测日末（仅供参考）：{}\n"
                   "- 提示：花到日预算 100% 不会停投；实际花费达到 {}（花超预算100%）才熔断。".format(
                       CAMPAIGN_LABEL, money(cost), money(daily_cap), spend_ratio,
                       money(projected), money(pause_line)))
        print("ACTION=warn")
        return 0

    print("ACTION=ok")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        msg = "{} {}".format(type(e).__name__, str(e)[:300])
        print("[失败] " + msg, file=sys.stderr)
        # 失败也要告警（不静默），失败告警本身失败不影响退出码
        if os.environ.get("DRY_RUN", "false").lower() != "true":
            try:
                send_alert("# GMV Max 云端守卫：巡检失败（未熔断）\n\n"
                           "- 错误：{}\n- 影响：本次云端熔断未执行，本地守卫可能仍在运行。\n"
                           "- 请检查 TIKTOK_ACCESS_TOKEN 是否有效、账户授权是否仍包含 "
                           "7310146930376589314。".format(msg))
            except Exception:
                pass
        sys.exit(1)
