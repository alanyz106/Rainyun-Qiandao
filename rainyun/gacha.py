"""抽奖：把手上已有的抽奖券用掉（纯请求，不开浏览器）。

用法：
    venv/bin/python -m rainyun.gacha            # 所有账号，有券就抽
    venv/bin/python -m rainyun.gacha cocotea     # 指定账号
    venv/bin/python -m rainyun.gacha --dry-run   # 只报告，不真抽

扣费规则（来自页面「抽奖规则」原文）：
    1. 优先使用抽奖券。券不足且奖池支持积分时，将尝试扣除积分。

所以**有券时扣券、不会动积分**。但为了不误扣积分，本模块默认只抽有券的号，
且用 `--dry-run` 可以先看清楚会扣什么。页面按钮文案能直接印证：
有券显示「普通奖池抽奖券*1 / 次」，没券才显示「2000积分 / 次」。

前置条件：**必须完成实名认证**，否则接口返回
``30060 进行此操作前需要先进行实名认证``（拦截在扣费之前，不会损失券）。
认证状态看 ``GET /user/`` 的 ``Certify`` 字段（1=已认证），
注意 ``CertifyStatus`` 即使显示 passed 也要和 ``Certify`` 一起看。

接口：``POST /gacha/pool/{poolId}/draw/multiple``  body ``{"count": N}``
返回里 ``itemId === -1`` 表示未中奖（前端显示"未中奖"，不是报错）。
"""

import json
import logging
import os
import sys
import urllib.parse

from rainyun.account import parse_accounts
from rainyun.api import RainyunClient

logger = logging.getLogger(__name__)

# 常见奖池；-1 表示自动挑一个「手上有券 + 支持券」的池子
POOLS = {
    1: "常驻祈愿",
    10: "豪华奖池",
}

# 与 tickets.py 保持一致的可用状态
USABLE = {"claimed", "unclaimed", "pending", "passed"}


def _cookie_path(username):
    import hashlib

    digest = hashlib.md5(username.encode()).hexdigest()[:16]
    return os.path.join("temp", "cookies", f"{digest}.json")


def _loot_opts(page=1, per_page=100):
    return urllib.parse.quote(
        json.dumps(
            {"columnFilters": {}, "sort": [], "page": page, "perPage": per_page},
            separators=(",", ":"),
        )
    )


def fetch_tickets(client):
    """拉出所有「可用」抽奖券，按 ticketKey 归组。

    返回 {key: {"name":..., "count":..., "ids":[...]}}，key 如 normal-pool-chance。
    """
    data = client._request("GET", f"/gacha/loot?options={_loot_opts()}") or {}
    records = data.get("records") or []
    out = {}
    for r in records:
        if r.get("type") != "special":
            continue
        if r.get("status") not in USABLE:
            continue
        count = int(r.get("count") or 0)
        if count <= 0:
            continue
        key = r.get("key") or "unknown"
        slot = out.setdefault(key, {"name": r.get("name"), "count": 0, "ids": []})
        slot["count"] += count
        slot["ids"].append(r.get("id"))
    return out


def pool_ticket_key(client, pool_id):
    """查某个奖池要哪种券。"""
    try:
        d = client._request("GET", f"/gacha/pool/{pool_id}") or {}
    except Exception as exc:
        logger.debug("读奖池 %s 失败: %s", pool_id, exc)
        return None
    tickets = d.get("tickets") or []
    return tickets[0].get("key") if tickets else None


def draw(client, pool_id, count=1):
    """抽 count 次，返回接口返回的 data 列表。"""
    return client._request(
        "POST", f"/gacha/pool/{pool_id}/draw/multiple", json={"count": count}
    )


def _summarize(result):
    """把接口返回整理成奖品名列表（itemId=-1 记为未中奖）。"""
    items = []
    for entry in result or []:
        item = (entry or {}).get("itemInPool") or {}
        hist = (entry or {}).get("history") or {}
        if item.get("itemId") == -1 or hist.get("itemId") == -1:
            items.append("未中奖")
        else:
            items.append(item.get("name") or hist.get("itemName") or "奖励已发放")
    return items


def run_account(username, dry_run=False, count=1):
    path = _cookie_path(username)
    if not os.path.exists(path):
        return {"name": username, "error": "本地无 Cookie"}
    with open(path, encoding="utf-8") as fh:
        cookies = json.load(fh)

    client = RainyunClient(cookies=cookies)
    if not client.is_logged_in():
        return {"name": username, "error": "Cookie 已失效"}

    user = client.get_user()
    name = user.get("Name") or username
    certify = user.get("Certify")
    tickets = fetch_tickets(client)

    info = {
        "name": name,
        "points": user.get("Points"),
        "certified": certify == 1,
        "tickets": tickets,
        "drawn": [],
    }

    if not tickets:
        info["note"] = "没有可用抽奖券，跳过（不会扣积分）"
        return info

    if not info["certified"]:
        info["error"] = "未实名认证，无法抽奖（先完成实名）"
        return info

    # 找能用现有券的奖池
    target = None
    for pool_id in POOLS:
        key = pool_ticket_key(client, pool_id)
        if key and key in tickets:
            target = (pool_id, key)
            break
    if target is None:
        info["note"] = "有券但没找到匹配的奖池"
        return info

    pool_id, key = target
    available = tickets[key]["count"]
    n = min(count, available)
    info["pool"] = POOLS.get(pool_id, str(pool_id))
    info["use_ticket"] = f"{tickets[key]['name']} × {n}"

    if dry_run:
        info["note"] = f"[dry-run] 将用 {n} 张券抽「{info['pool']}」，不实际执行"
        return info

    result = draw(client, pool_id, n)
    info["drawn"] = _summarize(result)

    # 复核
    after = client.get_user()
    info["points_after"] = after.get("Points")
    info["points_deducted"] = (info["points"] or 0) - (after.get("Points") or 0)
    info["tickets_left"] = sum(v["count"] for v in fetch_tickets(client).values())
    return info


def main(argv=None):
    argv = argv if argv is not None else sys.argv[1:]
    dry_run = "--dry-run" in argv
    args = [a for a in argv if not a.startswith("-")]
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")

    accounts = parse_accounts()
    if not accounts:
        print("未配置账号（检查 .env 的 RAINYUN_USERNAME）")
        return 1

    wanted = [a[0] for a in accounts]
    if args:
        wanted = [u for u in wanted if any(t.lower() in u.lower() for t in args)]
        if not wanted:
            print(f"没匹配到账号：{args}")
            return 1

    rc = 0
    for username in wanted:
        info = run_account(username, dry_run=dry_run)
        print(f"\n===== {info['name']} =====")
        if info.get("error"):
            print(f"  ⚠️  {info['error']}")
            rc = 2
            continue
        print(f"  实名认证: {'已认证' if info['certified'] else '未认证'}")
        print(f"  积分: {info['points']}")
        if info["tickets"]:
            for k, v in info["tickets"].items():
                print(f"  券: {v['name']} × {v['count']}  ({k})")
        if info.get("note"):
            print(f"  {info['note']}")
        if info.get("use_ticket"):
            print(f"  使用: {info['use_ticket']}")
        if info["drawn"]:
            print(f"  抽奖结果: {', '.join(info['drawn'])}")
            print(
                f"  扣积分: {info.get('points_deducted', 0)}"
                f"   剩余券: {info.get('tickets_left', 0)}"
            )
    return rc


if __name__ == "__main__":
    sys.exit(main())
