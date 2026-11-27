"""查抽奖券 / 背包（纯请求，不开浏览器）。

用法：
    venv/bin/python -m rainyun.tickets            # 所有账号
    venv/bin/python -m rainyun.tickets cocoty_     # 指定账号

数据来源是积分抽奖的「我的物品」接口 ``GET /gacha/loot``。
雨云的抽奖券属于 gacha 奖励物品，不体现在 ``/user/`` 的积分字段里，
所以要单独查这个接口。

物品状态的语义取自前端源码（`9075.*.js` 的 `lootStatusText`）：
    pending   待发货      claimed    已领取（= 到手，可用）
    unclaimed 未领取      consumed   已使用
    passed    已发货      rejected   已取消
"""

import json
import logging
import os
import sys
import urllib.parse

from rainyun.account import parse_accounts
from rainyun.api import RainyunClient

logger = logging.getLogger(__name__)

# 与前端 lootStatusText 一致的文案映射
STATUS_TEXT = {
    "pending": "待发货",
    "claimed": "已领取",
    "unclaimed": "未领取",
    "passed": "已发货",
    "rejected": "已取消",
    "consumed": "已使用",
}

# 前端 lootTypeText 的映射
TYPE_TEXT = {
    "goods": "实物",
    "vgoods": "虚拟商品",
    "coupon": "优惠券",
    "point": "积分",
    "raindrop": "雨点",
    "special": "特殊/门票",
}

# 只有这些状态算「还在背包里、能用的」
USABLE = {"claimed", "unclaimed", "pending", "passed"}


def _cookie_path(username):
    import hashlib

    digest = hashlib.md5(username.encode()).hexdigest()[:16]
    return os.path.join("temp", "cookies", f"{digest}.json")


def fetch_loot(client, per_page=100):
    """拉取背包列表（分页取全）。"""
    records = []
    page = 1
    while True:
        opts = urllib.parse.quote(
            json.dumps(
                {"columnFilters": {}, "sort": [], "page": page, "perPage": per_page},
                separators=(",", ":"),
            )
        )
        data = client._request("GET", f"/gacha/loot?options={opts}")
        batch = (data or {}).get("records") or []
        records.extend(batch)
        total = (data or {}).get("totalRecords") or 0
        if len(records) >= total or not batch:
            break
        page += 1
    return records


def check_account(username):
    """返回一个账号的背包摘要。"""
    path = _cookie_path(username)
    if not os.path.exists(path):
        return {"name": username, "error": "本地无 Cookie，需要先登录一次"}

    with open(path, encoding="utf-8") as fh:
        cookies = json.load(fh)

    client = RainyunClient(cookies=cookies)
    try:
        if not client.is_logged_in():
            return {"name": username, "error": "Cookie 已失效，需要重新登录"}
        user = client.get_user()
        records = fetch_loot(client)
    except Exception as exc:
        return {"name": username, "error": f"查询失败: {exc}"}

    tickets = [r for r in records if r.get("type") == "special"]
    usable = [r for r in tickets if r.get("status") in USABLE]

    return {
        "name": user.get("Name") or username,
        "points": user.get("Points"),
        "items": records,
        "tickets": tickets,
        "usable_tickets": usable,
    }


def main(argv=None):
    argv = argv if argv is not None else sys.argv[1:]
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")

    accounts = parse_accounts()
    if not accounts:
        print("未配置账号（检查 .env 的 RAINYUN_USERNAME）")
        return 1

    wanted = [a[0] for a in accounts]
    if argv:
        wanted = [u for u in wanted if any(t.lower() in u.lower() for t in argv)]
        if not wanted:
            print(f"没匹配到账号：{argv}")
            return 1

    rc = 0
    for username in wanted:
        info = check_account(username)
        print(f"\n===== {info['name']} =====")
        if info.get("error"):
            print(f"  ⚠️  {info['error']}")
            rc = 2
            continue

        print(f"  积分: {info['points']}")
        if not info["items"]:
            print("  背包: 空（没有任何奖品/抽奖券）")
            continue

        print(f"  背包: {len(info['items'])} 项")
        for r in info["items"]:
            status = STATUS_TEXT.get(r.get("status"), r.get("status"))
            kind = TYPE_TEXT.get(r.get("type"), r.get("type"))
            mark = "🎟️" if r.get("type") == "special" else "  "
            print(f"    {mark} {r.get('name')} × {r.get('count')}  [{kind}] {status}")

        if info["usable_tickets"]:
            total = sum(int(t.get("count") or 0) for t in info["usable_tickets"])
            print(f"  → 可用抽奖券: {total} 张")
        else:
            print("  → 可用抽奖券: 0 张（有券但已用掉/已取消）")
    return rc


if __name__ == "__main__":
    sys.exit(main())
