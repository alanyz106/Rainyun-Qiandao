"""每日签到主流程（纯请求版）。

设计原则
--------
1. **默认全程不发浏览器**。签到只是一个 HTTP 请求；浏览器既慢又占内存
   （本机 1.8G，双开 Chrome 会直接 OOM → "chrome not reachable"）。
2. **Cookie 有效就不登录**。只有接口明确回「未登录」才走登录流程。
3. **验证码交给专门的求解器**。雨云每日签到用 CapCaptcha，
   `rainyun.cap` 能在纯 Python 里算出来（见该包文档）。
4. **失败要能说清原因**，便于定时任务排查。

旧版 Selenium 流程保留在 `rainyun/checkin_legacy.py`，仅供登录兜底与排查。
"""

import logging
import os
import time

from rainyun.account import parse_accounts
from rainyun.api import (
    REWARD_POINT,
    REWARD_TICKET,
    STATUS_CLAIMABLE,
    STATUS_DONE,
    NotLoggedIn,
    RainyunApiError,
    RainyunClient,
)
from rainyun.cap import CapError, solve_cap_token
from rainyun.config import now_local

logger = logging.getLogger(__name__)

DEFAULT_CAP_SITE_KEY = "d70bd4ba88"


# ------------------------------------------------------------------ 工具

def mask_user(username):
    """脱敏用户名，避免日志泄漏完整账号。"""
    if not username:
        return "***"
    if len(username) <= 6:
        return username[:2] + "***"
    return f"{username[:3]}***{username[-3:]}"


def _cookie_path(username):
    import hashlib

    digest = hashlib.md5(username.encode()).hexdigest()[:16]
    return os.path.join("temp", "cookies", f"{digest}.json")


def _load_cookies(username):
    import json

    path = _cookie_path(username)
    if not os.path.exists(path):
        return None, path
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh), path
    except Exception as exc:
        logger.warning("读取 Cookie 失败(%s): %s", path, exc)
        return None, path


def _save_cookies(cookies, path):
    import json

    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(cookies, fh, ensure_ascii=False)
        os.replace(tmp, path)
        logger.info("Cookie 已回写本地")
    except Exception as exc:
        logger.warning("回写 Cookie 失败: %s", exc)


def _pick_reward():
    """按 CHECKIN_REWARD 决定领「积分」还是「抽奖券」。"""
    prefer = (os.getenv("CHECKIN_REWARD") or "积分").strip()
    if "抽奖" in prefer or "券" in prefer or "ticket" in prefer.lower():
        return REWARD_TICKET, "抽奖券 × 1"
    return REWARD_POINT, "500 积分"


# ------------------------------------------------------------------ 登录

def relogin(username, password, user_agent=None):
    """Cookie 失效时的登录 —— 纯请求，不启动浏览器。

    登录接口的验证码是触发式的：先不带 cap_token 试，回 10004 才需要过人机验证。
    那个人机验证就是 CapCaptcha，由 rainyun.cap 在本地算掉，
    所以整条登录链路也不需要浏览器了。

    只有在 `LOGIN_ALLOW_BROWSER=1` 且纯请求登录失败时，才退回旧的 Selenium 实现
    （留作极端情况下的手动兜底）。
    """
    logger.info("[%s] Cookie 已失效，开始纯请求登录", mask_user(username))
    try:
        from rainyun.login import login as pure_login

        cookies, user = pure_login(username, password, user_agent=user_agent)
        logger.info("[%s] 登录成功：%s", mask_user(username), user.get("Name"))
        return cookies
    except Exception as exc:
        logger.error("[%s] 纯请求登录失败: %s", mask_user(username), exc)
        if (os.getenv("LOGIN_ALLOW_BROWSER") or "").strip() not in ("1", "true", "yes"):
            raise
        logger.warning("[%s] 回退到浏览器登录（LOGIN_ALLOW_BROWSER 已开启）", mask_user(username))
        from rainyun.checkin_legacy import selenium_login_cookies

        return selenium_login_cookies(username, password, user_agent=user_agent)


# ------------------------------------------------------------------ 单账号

def checkin_account(username, password, user_agent=None):
    """单账号签到，返回与旧版兼容的 result dict。"""
    masked = mask_user(username)
    started = time.time()
    result = {
        "status": False,
        "msg": "",
        "points": 0,
        "username": masked,
        "retries": 0,
        "screenshot": None,
        "proxy": None,
        "proxy_failed": False,
        "mode": "pure-request",
    }

    cookies, cookie_path = _load_cookies(username)
    client = RainyunClient(cookies=cookies, user_agent=user_agent)

    # 1) 登录态
    if not _ensure_logged_in(username, password, client, cookie_path, masked, result, user_agent):
        return result
    client = result.pop("_client")

    # 2) 查任务状态
    try:
        task = client.get_checkin_task()
    except NotLoggedIn:
        result["msg"] = "查询任务时提示未登录"
        logger.error("[%s] %s", masked, result["msg"])
        return result
    except RainyunApiError as exc:
        result["msg"] = f"查询任务失败: {exc}"
        logger.error("[%s] %s", masked, result["msg"])
        return result

    if task is None:
        result["msg"] = "未找到「每日签到」任务（页面结构可能已变）"
        logger.error("[%s] %s", masked, result["msg"])
        return result

    status = task.get("Status")
    points_before = _safe_points(client)
    result["points"] = points_before

    if status == STATUS_DONE:
        logger.info("[%s] 今日已签到（Status=%s），当前积分 %s", masked, status, points_before)
        result.update(status=True, msg="今日已签到")
        return result

    if status != STATUS_CLAIMABLE:
        result["msg"] = f"签到任务状态异常: Status={status}"
        logger.error("[%s] %s", masked, result["msg"])
        return result

    # 3) 过验证码（纯请求）
    site_key = task.get("cap_site_key") or DEFAULT_CAP_SITE_KEY
    reward, reward_label = _pick_reward()
    logger.info(
        "[%s] 开始签到：site_key=%s，目标奖励=%s", masked, site_key, reward_label
    )
    try:
        cap_token = solve_cap_token(site_key, user_agent=user_agent)
    except CapError as exc:
        result["msg"] = f"验证码求解失败: {exc}"
        logger.error("[%s] %s", masked, result["msg"])
        return result
    except Exception as exc:
        result["msg"] = f"验证码求解异常: {exc}"
        logger.error("[%s] %s", masked, result["msg"])
        return result

    # 4) 提交签到
    try:
        client.submit_checkin(cap_token, reward=reward)
    except NotLoggedIn:
        result["msg"] = "提交签到时提示未登录"
        logger.error("[%s] %s", masked, result["msg"])
        return result
    except RainyunApiError as exc:
        result["msg"] = f"签到提交失败: {exc}"
        logger.error("[%s] %s", masked, result["msg"])
        return result

    # 5) 复核
    if not _verify_done(client):
        result["msg"] = "签到接口已返回成功，但任务状态未变更"
        logger.warning("[%s] %s", masked, result["msg"])
        return result

    points_after = _safe_points(client)
    result.update(status=True, msg="签到成功", points=points_after)
    logger.info(
        "[%s] 签到成功，奖励=%s，积分 %s → %s（耗时 %.1fs）",
        masked, reward_label, points_before, points_after, time.time() - started,
    )
    _save_cookies(client.export_cookies(), cookie_path)
    return result


def _ensure_logged_in(username, password, client, cookie_path, masked, result, user_agent):
    """确保处于登录态；必要时走一次登录。成功后把 client 放进 result["_client"]。"""
    try:
        if client.is_logged_in():
            logger.info("[%s] Cookie 有效，免密登录成功 🎉", masked)
            result["_client"] = client
            return True
    except NotLoggedIn:
        pass
    except RainyunApiError as exc:
        result["msg"] = f"登录态检查失败: {exc}"
        logger.error("[%s] %s", masked, result["msg"])
        return False

    logger.info("[%s] 本地 Cookie 不存在或已失效，需要登录", masked)
    try:
        cookies = relogin(username, password, user_agent=user_agent)
    except Exception as exc:
        result["msg"] = f"登录失败: {exc}"
        logger.error("[%s] %s", masked, result["msg"])
        return False

    client = RainyunClient(cookies=cookies, user_agent=user_agent)
    if not client.is_logged_in():
        result["msg"] = "登录失败：登录后仍非登录态"
        logger.error("[%s] %s", masked, result["msg"])
        return False

    _save_cookies(client.export_cookies(), cookie_path)
    result["_client"] = client
    return True


def _safe_points(client):
    try:
        return client.get_points()
    except Exception:
        return 0


def _verify_done(client, tries=3, interval=2):
    """提交后复核任务状态，避免「接口 200 但实际没生效」。"""
    for i in range(tries):
        time.sleep(interval)
        try:
            task = client.get_checkin_task()
        except Exception as exc:
            logger.debug("复核查询失败: %s", exc)
            continue
        if task and task.get("Status") == STATUS_DONE:
            return True
        logger.debug(
            "复核第 %d 次：Status=%s", i + 1, task.get("Status") if task else None
        )
    return False


# ------------------------------------------------------------------ 多账号

def run_all_accounts():
    """所有账号依次签到（纯请求，成本极低；默认串行避免任何并发风险）。"""
    accounts = parse_accounts()
    if not accounts:
        logger.error("未配置任何账号")
        return False

    # 串行执行：纯请求成本极低，并发没有任何收益；
    # 而本机只有 1.8G 内存，一旦并发触发浏览器登录就会 OOM。
    # （MAX_WORKERS 保留在 .env 里仅为兼容旧配置，此处刻意不读。）
    max_retries = max(0, int(os.getenv("CHECKIN_MAX_RETRIES", "1")))

    results = {
        username: {"result": None, "retry_count": 0, "index": idx}
        for idx, (username, _) in enumerate(accounts, 1)
    }

    pending = list(accounts)
    attempt = 0
    while pending and attempt <= max_retries:
        if attempt:
            logger.info(
                "========== 第 %d 次重试（%d 个账号） ==========", attempt, len(pending)
            )
            time.sleep(min(30, 10 * attempt))

        failed = []
        for username, password in pending:
            idx = results[username]["index"]
            logger.info("========== 账号 %d/%d 开始签到 ==========", idx, len(accounts))
            try:
                res = checkin_account(username, password)
            except Exception as exc:
                logger.exception("账号 %d 执行异常", idx)
                res = {
                    "status": False,
                    "msg": f"执行异常: {exc}",
                    "points": 0,
                    "username": mask_user(username),
                    "retries": 0,
                    "screenshot": None,
                }
            results[username]["result"] = res
            if res["status"]:
                logger.info("✅ 账号 %d 完成：%s", idx, res["msg"])
            else:
                logger.error("❌ 账号 %d 失败：%s", idx, res["msg"])
                results[username]["retry_count"] += 1
                if results[username]["retry_count"] <= max_retries:
                    failed.append((username, password))
        pending = failed
        attempt += 1

    final = [results[u]["result"] for u, _ in accounts]
    success = [r for r in final if r and r["status"] and r.get("msg") != "今日已签到"]
    already = [r for r in final if r and r["status"] and r.get("msg") == "今日已签到"]

    _notify(final, success, already, accounts)
    return bool(success or already)


def _notify(final_results, success, already, accounts):
    """推送结果（沿用旧版通知/报表模块）。"""
    try:
        from rainyun.notifications import (
            DingTalkProvider,
            EmailProvider,
            NotificationManager,
            PushPlusProvider,
            WXPusherProvider,
        )
        from rainyun.report import (
            generate_html_report,
            generate_markdown_report,
            generate_summary_report,
            save_daily_record,
        )
    except Exception as exc:
        logger.debug("通知模块加载失败: %s", exc)
        return

    manager = NotificationManager()

    token = os.getenv("PUSHPLUS_TOKEN")
    if token:
        manager.add_provider(PushPlusProvider(token))
    app_token = os.getenv("WXPUSHER_APP_TOKEN")
    uids = os.getenv("WXPUSHER_UIDS")
    topics = os.getenv("WXPUSHER_TOPIC_IDS")
    if app_token and (uids or topics):
        manager.add_provider(WXPusherProvider(app_token, uids, topics))
    ding = os.getenv("DINGTALK_ACCESS_TOKEN")
    if ding:
        manager.add_provider(DingTalkProvider(ding, os.getenv("DINGTALK_SECRET")))

    smtp_host, smtp_port, smtp_user = (
        os.getenv("SMTP_HOST"), os.getenv("SMTP_PORT"), os.getenv("SMTP_USER"),
    )
    smtp_pass, smtp_to = os.getenv("SMTP_PASS"), os.getenv("SMTP_TO")
    if smtp_host and smtp_port and smtp_user and smtp_pass:
        if not smtp_to and accounts and "@" in accounts[0][0]:
            smtp_to = accounts[0][0]
        if smtp_to:
            manager.add_provider(
                EmailProvider(smtp_host, smtp_port, smtp_user, smtp_pass, smtp_to)
            )

    if not manager.providers:
        logger.info("未配置通知渠道，跳过推送")
        return

    try:
        save_daily_record(final_results)
        mode = (os.getenv("SCREENSHOT_MODE") or "none").strip().lower()
        if mode not in ("all", "failed_only", "none"):
            mode = "none"
        context = {
            "html_email": generate_html_report(final_results, screenshot_mode="none"),
            "html_full": generate_html_report(final_results, screenshot_mode=mode),
            "html_lite": generate_html_report(final_results, screenshot_mode="none"),
            "markdown_full": generate_markdown_report(final_results, compact=False),
            "markdown_lite": generate_markdown_report(final_results, compact=True),
            "summary_html": generate_summary_report(final_results, fmt="html"),
            "summary_markdown": generate_summary_report(final_results, fmt="markdown"),
        }
        total = len(accounts)
        title = (
            f"雨云签到: {len(success)}成功 {len(already)}已签到 "
            f"{total - len(success) - len(already)}失败"
        )
        manager.send_all(title, context)
    except Exception:
        logger.exception("推送失败")


def scheduled_checkin():
    """供旧调度器调用（RUN_MODE=schedule 时使用）。"""
    logger.info("定时任务触发 - %s", now_local().strftime("%Y-%m-%d %H:%M:%S"))
    ok = run_all_accounts()
    if ok:
        logger.info("定时签到任务执行成功")
    else:
        logger.error("定时签到任务执行失败")
    return ok
