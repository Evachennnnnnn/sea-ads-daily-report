#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从环境变量（GitHub Secrets）生成运行时配置，凭证绝不写入仓库。

读取 config.template.json / google_config.template.json，把下面环境变量
注入对应字段，输出到 config.json / google_config.json（本地运行时生成，
github Actions 里仅存在于本次 runner，不 commit）。

必需环境变量：
  META_ACCESS_TOKEN       Meta 长期令牌
  TIKTOK_ACCESS_TOKEN     TikTok 长期令牌
  GOOGLE_DEVELOPER_TOKEN  Google Ads Developer Token
  GOOGLE_CLIENT_ID        OAuth client id
  GOOGLE_CLIENT_SECRET    OAuth client secret
  GOOGLE_REFRESH_TOKEN    OAuth refresh token
"""
import json
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_template(name):
    with open(os.path.join(BASE, name), "r", encoding="utf-8") as f:
        return json.load(f)


def write_config(name, data):
    with open(os.path.join(BASE, name), "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def clean_token(value):
    """清洗凭证里可能混入的不可见/装饰字符。

    urllib 对 HTTP header 用 latin-1 编码，token 里一旦混入 →（U+2192）等
    非 ASCII 字符就会抛 UnicodeEncodeError。这里移除常见的复制粘贴污染字符，
    只保留可打印 ASCII，避免再次整批拉取失败。不打印任何凭证内容。
    """
    bad = {"\u2192", "\u2190", "\u2191", "\u2193", "\u2013", "\u2014",
           "\u00a0", "\u200b", "\ufeff", "\u3000"}
    cleaned = "".join(c for c in value if c not in bad)
    # 兜底：任何非 ASCII 且非可打印字符一律剔除
    cleaned = "".join(c for c in cleaned if 32 <= ord(c) < 127)
    if cleaned != value:
        print("提示：{} 含装饰/不可见字符，已自动剔除（值未回显）".format(
            "凭证"), file=sys.stderr)
    return cleaned


def required(name, do_clean=False):
    v = os.environ.get(name, "").strip()
    if not v:
        print("缺少环境变量 {}".format(name), file=sys.stderr)
        sys.exit(2)
    return clean_token(v) if do_clean else v


def main():
    cfg = load_template("config.template.json")
    cfg["access_token"] = required("META_ACCESS_TOKEN", do_clean=True)
    cfg["tiktok"]["access_token"] = required("TIKTOK_ACCESS_TOKEN", do_clean=True)
    write_config("config.json", cfg)

    gcfg = load_template("google_config.template.json")
    gcfg["developer_token"] = required("GOOGLE_DEVELOPER_TOKEN", do_clean=True)
    gcfg["client_id"] = required("GOOGLE_CLIENT_ID", do_clean=True)
    gcfg["client_secret"] = required("GOOGLE_CLIENT_SECRET", do_clean=True)
    gcfg["refresh_token"] = required("GOOGLE_REFRESH_TOKEN", do_clean=True)
    write_config("google_config.json", gcfg)

    print("配置已生成（凭证来自环境变量，未写入仓库）")


if __name__ == "__main__":
    main()
