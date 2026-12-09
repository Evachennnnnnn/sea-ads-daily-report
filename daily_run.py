#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一条命令完成：生成昨日 Meta + TikTok 日报 → 推送详细版到飞书私聊。

设计目的：自动化任务只调用这一条命令，减少多步骤编排时后台会话卡死的风险。
生成失败或超时则直接退出，不会推送旧数据；推送失败会返回非零退出码。

用法：
  python daily_run.py                            # 生成昨日日报并推送（自动化用这条）
  python daily_run.py --dry-run                  # 只预览推送内容，不真正发送
  python daily_run.py --dry-run --skip-generate  # 用已有 JSON 预览推送（测试用）
"""

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TO_USER = os.environ.get("FEISHU_OPEN_ID", "ou_af299d39379a6fa2b8315e56023b9d9c")
GENERATE_TIMEOUT = 50 * 60   # 首次全量拉 YTD 可能较慢，放宽到 50 分钟；job 级 60 分钟兜底
PUSH_TIMEOUT = 5 * 60


def report_date():
    """与 daily_report.py 保持一致：按 config.json 的时区取昨日。"""
    config_path = os.path.join(BASE_DIR, "config.json")
    offset = 8
    try:
        with open(config_path, "r", encoding="utf-8") as handle:
            offset = int(json.load(handle).get("timezone_offset_hours", 8))
    except Exception:
        pass
    tz = timezone(timedelta(hours=offset))
    return (datetime.now(tz) - timedelta(days=1)).strftime("%Y-%m-%d")


def run(cmd, timeout):
    print("[运行] " + " ".join(cmd), flush=True)
    try:
        return subprocess.call(cmd, cwd=BASE_DIR, timeout=timeout)
    except subprocess.TimeoutExpired:
        print("[超时] 命令超过 {} 分钟仍未完成，已终止：{}".format(timeout // 60, cmd[1]), file=sys.stderr, flush=True)
        return 124


def main():
    parser = argparse.ArgumentParser(description="生成日报并推送飞书（一条命令）")
    parser.add_argument("--dry-run", action="store_true", help="只预览推送内容，不真正发送")
    parser.add_argument("--skip-generate", action="store_true", help="跳过生成，直接用已有 JSON（测试用）")
    args = parser.parse_args()

    date_str = report_date()
    print("[日期] 统计日期 " + date_str, flush=True)

    if not args.skip_generate:
        rc = run([sys.executable, "daily_report.py", "--mode", "real", "--platform", "all"], GENERATE_TIMEOUT)
        if rc != 0:
            print("[失败] 日报生成失败，退出码 {}".format(rc), file=sys.stderr, flush=True)
            return rc
    else:
        print("[跳过] 未生成，使用已有日报 JSON", flush=True)

    push_cmd = [
        sys.executable, "feishu_push.py",
        "--date", date_str,
        "--as", "bot",
        "--to-user", TO_USER,
        "--detail",
    ]
    if args.dry_run:
        push_cmd.append("--dry-run")
    else:
        push_cmd.append("--yes")

    rc = run(push_cmd, PUSH_TIMEOUT)
    if rc != 0:
        print("[失败] 飞书推送失败，退出码 {}".format(rc), file=sys.stderr, flush=True)
        return rc

    print("[完成] {} 日报已生成并{}".format(date_str, "预览" if args.dry_run else "推送"), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
