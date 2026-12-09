#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
飞书日报推送
============
读取日报 JSON，生成核心指标摘要，推送到飞书群或个人。

用法：
  # 预览（不发送）
  python feishu_push.py --date 2026-11-24 --dry-run

  # 发给自己（测试，用你的 open_id）
  python feishu_push.py --date 2026-11-24 --as bot --to-user ou_xxx

  # 发到群（确认群后）
  python feishu_push.py --date 2026-11-24 --to-chat oc_xxx

  # 自动取当天日报（默认昨天）
  python feishu_push.py

依赖：lark-cli（飞书连接器已安装）。
"""

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
OUTPUT_DIR = os.path.join(BASE_DIR, "output")
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")


def load_config():
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def money(v, sym="$"):
    return "{}{:,.2f}".format(sym, v or 0)


def num(v):
    return "{:,.0f}".format(v or 0)


def pct(v):
    return "{:.2f}%".format(v or 0)


def delta(cur, prev):
    if not prev:
        return ""
    d = (cur - prev) / prev * 100
    arrow = "+" if d >= 0 else ""
    return " {}{:.1f}%".format(arrow, d)


def build_summary(data):
    meta = data["meta_info"]
    sym = meta.get("currency_symbol", "$")
    date = meta.get("report_date", "")
    combined = data.get("combined") or {}
    totals = combined.get("totals")
    prev = combined.get("totals_prev") or combined.get("prev_totals") or {}
    if totals is None:
        # 单平台（如 TikTok 未接入）时日报不会生成 combined，
        # 直接取唯一平台的数据，避免推送脚本因空值崩溃。
        platforms_data = data.get("platforms") or {}
        if len(platforms_data) == 1:
            only = next(iter(platforms_data.values()))
            totals = only.get("totals") or {}
            prev = only.get("totals_prev") or {}
    totals = totals or {}

    lines = []
    lines.append("## 广告日报 · " + date)
    lines.append("")

    # 平台覆盖提示
    platforms = meta.get("platforms", [])
    if "tiktok" not in platforms and "google" not in platforms and "meta" in platforms:
        lines.append("> 当前仅 Meta 数据（TikTok / Google 凭证待接入）")
        lines.append("")

    lines.append("**整体表现**：花费 {} · 展示 {} · 点击 {} · CTR {}".format(
        money(totals.get("spend"), sym), num(totals.get("impressions")),
        num(totals.get("clicks")), pct(totals.get("ctr"))))
    lines.append("")

    # 有转化数据显示转化，否则显示互动
    if totals.get("conversions"):
        lines.append("- 转化：{}{}".format(num(totals.get("conversions")),
                                         delta(totals.get("conversions"), prev.get("conversions"))))
        if totals.get("roas"):
            lines.append("- ROAS：{:.2f}x".format(totals.get("roas")))
    if totals.get("video_views"):
        lines.append("- 视频观看：{}".format(num(totals.get("video_views"))))
    if totals.get("link_clicks"):
        lines.append("- 链接点击：{}".format(num(totals.get("link_clicks"))))

    lines.append("")

    # 分平台（遍历实际接入的平台，含 Google）
    for pname in ("meta", "tiktok", "google"):
        pdata = data["platforms"].get(pname)
        if not pdata or pdata.get("mode") == "skipped":
            continue
        label = pdata.get("label") or {"meta": "Meta", "tiktok": "TikTok", "google": "Google"}[pname]
        pt = pdata.get("totals", {})
        accts = pdata.get("accounts", [])
        lines.append("**{}**（{} 账户）：花费 {} · 展示 {} · 点击 {}".format(
            label, len(accts), money(pt.get("spend"), sym),
            num(pt.get("impressions")), num(pt.get("clicks"))))

    # 错误提示
    errors = data.get("errors", [])
    if errors:
        lines.append("")
        lines.append("> 注意：{} 项错误（部分数据拉取失败）".format(len(errors)))

    lines.append("")
    lines.append("完整看板见本地日报文件。")

    return "\n".join(lines)


SHARE_LINK = "https://evachennnnnnn.github.io/sea-ads-daily-report/"


def build_detail(data, config=None):
    """详细版：整体 + 分平台 + 分国家（含全部洞察）+ 账户明细 + 年度 KPI 基准。"""
    meta = data["meta_info"]
    sym = meta.get("currency_symbol", "$")
    date = meta.get("report_date", "")
    combined = data.get("combined") or {}
    totals = combined.get("totals") or {}
    prev = combined.get("totals_prev") or combined.get("prev_totals") or {}

    L = []
    L.append("## 广告日报（详细）· " + date)
    L.append("")
    L.append("**在线看板**：" + SHARE_LINK)
    L.append("")

    # 一、整体表现
    platform_names = {"meta": "Meta", "tiktok": "TikTok", "google": "Google"}
    all_labels = " + ".join(platform_names.get(p, p) for p in meta.get("platforms", []))
    L.append("### 一、整体表现（{}）".format(all_labels or "全平台"))
    L.append("- 花费 {} · 展示 {} · 点击 {}".format(
        money(totals.get("spend"), sym), num(totals.get("impressions")), num(totals.get("clicks"))))
    L.append("- CTR {} · CPC {} · CPM {}".format(
        pct(totals.get("ctr")), money(totals.get("cpc"), sym), money(totals.get("cpm"), sym)))
    L.append("- 视频观看 {} · 互动 {} · 链接点击 {}".format(
        num(totals.get("video_views")), num(totals.get("engagements")), num(totals.get("link_clicks"))))
    if totals.get("conversions"):
        L.append("- 转化 {} · CPA {}".format(
            num(totals.get("conversions")), money(totals.get("cpa"), sym)))
    if prev.get("spend"):
        L.append("- 花费环比：{}".format(delta(totals.get("spend"), prev.get("spend")).strip()))
    L.append("")

    # 二、分平台
    L.append("### 二、分平台")
    for pname in ("meta", "tiktok", "google"):
        pdata = data["platforms"].get(pname)
        if not pdata or pdata.get("mode") == "skipped":
            continue
        label = pdata.get("label") or platform_names.get(pname, pname)
        pt = pdata.get("totals", {})
        accts = pdata.get("accounts", [])
        L.append("**{}**（{} 账户）：花费 {} · 展示 {} · 点击 {} · CTR {}".format(
            label, len(accts), money(pt.get("spend"), sym),
            num(pt.get("impressions")), num(pt.get("clicks")), pct(pt.get("ctr"))))
    L.append("")

    # 三、分国家 + 洞察
    L.append("### 三、分国家表现与洞察")
    countries = data.get("countries", [])
    for c in sorted(countries, key=lambda x: x.get("totals", {}).get("spend", 0), reverse=True):
        t = c.get("totals", {})
        pr = c.get("totals_prev", {}) or {}
        L.append("**{}**（{} 账户）：花费 {}{} · 展示 {} · 点击 {} · CTR {}".format(
            c.get("name", "?"), c.get("account_count", 0), money(t.get("spend"), sym),
            delta(t.get("spend"), pr.get("spend")), num(t.get("impressions")),
            num(t.get("clicks")), pct(t.get("ctr"))))
        for ins in c.get("insights", []):
            L.append("- " + str(ins))
        L.append("")

    # 四、账户明细（按国家分组）
    L.append("### 四、账户明细（按国家分组，按花费降序）")
    account_by_country = {}
    for pname in ("meta", "tiktok", "google"):
        pdata = data["platforms"].get(pname) or {}
        for a in pdata.get("accounts", []):
            cc = a.get("country") or "未分类"
            s = a.get("summary", {}) or {}
            account_by_country.setdefault(cc, []).append((pname, a, s))
    for c in sorted(countries, key=lambda x: x.get("totals", {}).get("spend", 0), reverse=True):
        name = c.get("name")
        rows = account_by_country.get(name, [])
        if not rows:
            continue
        rows.sort(key=lambda x: (x[2].get("spend") or 0), reverse=True)
        cspend = sum((r[2].get("spend") or 0) for r in rows)
        L.append("**{}**（{} 账户，小计 {}）".format(name, len(rows), money(cspend, sym)))
        for pname, a, s in rows:
            L.append("- [{}] {}：花费 {} · 展示 {} · 点击 {} · CTR {}".format(
                platform_names.get(pname, pname), a.get("name", a.get("id", "?")),
                money(s.get("spend"), sym), num(s.get("impressions")),
                num(s.get("clicks")), pct(s.get("ctr"))))
        L.append("")

    # 五、年度 KPI 基准对照（只列基准，不做达成判断）
    kpi_cfg = (config or {}).get("kpi", {}) or {}
    kpi_items = data.get("kpi_config", kpi_cfg).get("items", []) or kpi_cfg.get("items", [])
    all_channel = kpi_cfg.get("all_channel", {}) or {}
    ac_totals = all_channel.get("totals", {}) or {}
    if kpi_items:
        L.append("### 五、年度 KPI 基准（全渠道累计截至 {}，仅作基准，不做达成判断）".format(
            all_channel.get("as_of", "—")))
        L.append("| 指标 | 权重 | 门槛 | 目标 | 挑战 | 全渠道累计 |")
        L.append("|---|---|---|---|---|---|")
        for it in kpi_items:
            key = it.get("key", "")
            unit = it.get("unit", "")
            div = it.get("divisor", 1) or 1
            metric = it.get("metric", "")
            actual = ac_totals.get(metric)
            if actual is None and key == "ctr":
                actual = ac_totals.get("ctr")
            if actual is not None and div != 1 and unit != "%":
                actual_txt = "{:.2f}{}".format(actual / div, unit)
            elif actual is not None and unit == "%":
                actual_txt = "{:.2f}{}".format(actual, unit)
            elif actual is not None:
                actual_txt = "{:,.2f}{}".format(actual, unit)
            else:
                actual_txt = "—"
            L.append("| {} | {}% | {} {} | {} {} | {} {} | {} |".format(
                it.get("name", key), it.get("weight", ""),
                it.get("threshold", "—"), unit, it.get("target", "—"), unit,
                it.get("challenge", "—"), unit, actual_txt))
        L.append("")

    # 平台年度累计（YTD）：Meta / TikTok / Google，已含 Google
    ytd = data.get("kpi_ytd") or {}
    yps = ytd.get("by_platform") or {}
    yrows = []
    for pkey, plabel in (("meta", "Meta"), ("tiktok", "TikTok"), ("google", "Google")):
        s = yps.get(pkey)
        if not s:
            continue
        yrows.append("| {} | {} | {} | {} | {} | {} | {} |".format(
            plabel, money(s.get("spend"), sym), num(s.get("impressions")),
            num(s.get("clicks")), pct(s.get("ctr")),
            money(s.get("cpm"), sym), money(s.get("cpc"), sym)))
    if yrows:
        L.append("**平台年度累计（YTD，含 Google，{} ~ {}）**".format(
            ytd.get("since", "—"), ytd.get("last_date", "—")))
        L.append("| 平台 | 花费 | 展示 | 点击 | CTR | CPM | CPC |")
        L.append("|---|---|---|---|---|---|---|")
        L.extend(yrows)
        L.append("")

    errors = data.get("errors", [])
    if errors:
        L.append("> 注意：{} 项错误（部分数据拉取失败）".format(len(errors)))
        for e in errors[:10]:
            L.append("- " + str(e)[:200])
        L.append("")

    L.append("完整交互看板：" + SHARE_LINK)
    return "\n".join(L)


def _tenant_token():
    """用自建应用 App ID/Secret 换 tenant_access_token（云端无 lark-cli）。"""
    import json as _json
    from urllib.request import Request, urlopen
    from urllib.error import HTTPError
    app_id = os.environ.get("FEISHU_APP_ID", "")
    app_secret = os.environ.get("FEISHU_APP_SECRET", "")
    if not app_id or not app_secret:
        print("错误：缺少 FEISHU_APP_ID / FEISHU_APP_SECRET 环境变量", file=sys.stderr)
        sys.exit(2)
    body = _json.dumps({"app_id": app_id, "app_secret": app_secret}).encode("utf-8")
    req = Request("https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
                  data=body, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urlopen(req, timeout=30) as r:
            resp = _json.loads(r.read().decode("utf-8"))
    except HTTPError as e:
        print("获取 tenant_access_token 失败：HTTP {}".format(e.code), file=sys.stderr)
        sys.exit(1)
    if resp.get("code") != 0:
        print("获取 tenant_access_token 失败：{}".format(str(resp)[:300]), file=sys.stderr)
        sys.exit(1)
    return resp["tenant_access_token"]


def send_markdown(content, chat_id=None, user_id=None, dry_run=False, as_identity="user"):
    """云端版：飞书开放 API 直接发送 post(markdown) 消息到私聊/群。

    markdown 内容用 post 类型承载（与 lark-cli --markdown 等价：
    markdown 文本转为 post 的 md 元素），保证表格/高亮渲染一致。
    """
    import json as _json
    from urllib.request import Request, urlopen
    from urllib.error import HTTPError

    if dry_run:
        return "[DRY-RUN] 将发送 {} 字符到 {}".format(
            len(content), chat_id or user_id or "(未指定)")

    receive_id = chat_id or user_id
    if not receive_id:
        print("错误：缺少推送目标 chat_id/user_id", file=sys.stderr)
        sys.exit(1)
    token = _tenant_token()
    if chat_id:
        receive_type = "chat_id"
    else:
        # 按 ID 前缀自动判断：union_id(on_)、open_id(ou_)、user_id 兜底用 open_id
        receive_type = "union_id" if receive_id.startswith("on_") else "open_id"

    # markdown -> post：按行拆分为 md 元素，飞书渲染与本地 --markdown 一致
    lines = content.split("\n")
    post_content = {"zh_cn": {"title": "广告日报", "content": [[
        {"tag": "md", "text": "\n".join(lines)}
    ]]}}
    payload = {
        "receive_id": receive_id,
        "msg_type": "post",
        "content": _json.dumps(post_content, ensure_ascii=False),
    }
    url = "https://open.feishu.cn/open-apis/im/v1/messages?receive_id_type=" + receive_type
    req = Request(url, data=_json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                  headers={"Content-Type": "application/json",
                           "Authorization": "Bearer " + token}, method="POST")
    try:
        with urlopen(req, timeout=30) as r:
            resp = _json.loads(r.read().decode("utf-8"))
    except HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:400]
        print("发送失败：HTTP {} {}".format(e.code, detail), file=sys.stderr)
        sys.exit(1)
    if resp.get("code") != 0:
        print("发送失败：{}".format(str(resp)[:400]), file=sys.stderr)
        sys.exit(1)
    return _json.dumps(resp, ensure_ascii=False)[:1000]


def main():
    ap = argparse.ArgumentParser(description="飞书日报推送")
    ap.add_argument("--date", help="日报日期 YYYY-MM-DD，默认昨天")
    ap.add_argument("--to-chat", help="飞书群 chat_id (oc_xxx)")
    ap.add_argument("--to-user", help="飞书用户 open_id (ou_xxx)")
    ap.add_argument("--dry-run", action="store_true", help="只预览不发送")
    ap.add_argument("--detail", action="store_true", help="推送详细版（含分国家洞察、账户明细、年度 KPI 基准）")
    ap.add_argument("--yes", action="store_true", help="跳过交互确认（用于自动化）")
    ap.add_argument("--as", dest="identity", choices=["user", "bot"], default="user",
                    help="发送身份，默认 user")
    args = ap.parse_args()

    if not args.date:
        args.date = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")

    json_path = os.path.join(OUTPUT_DIR, "daily_data_{}.json".format(args.date))
    if not os.path.exists(json_path):
        print("错误：找不到日报数据 {}".format(json_path), file=sys.stderr)
        sys.exit(1)
    with open(json_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    if args.detail:
        summary = build_detail(data, load_config())
    else:
        summary = build_summary(data)
    print("=" * 70)
    print("推送内容预览：")
    print(summary)
    print("=" * 70)

    if args.dry_run:
        out = send_markdown(summary, args.to_chat, args.to_user,
                            dry_run=True, as_identity=args.identity)
        print("DRY-RUN 请求：")
        print(out[:1000])
        return

    if args.to_chat:
        target = "群 " + args.to_chat
    elif args.to_user:
        target = "用户 " + args.to_user
    else:
        print("错误：请用 --to-chat 或 --to-user 指定推送目标", file=sys.stderr)
        sys.exit(1)

    if not args.yes:
        confirm = input("确认发送到 {}？(y/N): ".format(target))
        if confirm.strip().lower() != "y":
            print("已取消")
            return

    out = send_markdown(summary, args.to_chat, args.to_user,
                        dry_run=False, as_identity=args.identity)
    print("已发送到 " + target + "：")
    print(out[:1000])


if __name__ == "__main__":
    main()
