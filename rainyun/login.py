"""纯请求登录（不开浏览器）。

雨云登录接口：``POST https://api.v2.rainyun.com/user/login``
body ``{"field": "<账号>", "password": "<密码>"}``。

验证码是**触发式**的，逻辑与签到/抽奖完全一致（都走 CapCaptcha）：

    先不带 cap_token 提交
      ├─ 成功            → 直接拿到 rain-session
      └─ code 10004      → 说明这次要求人机验证
                           用 rainyun.cap 本地解出 token
                           带上 cap_token 重发

也就是说**登录不需要浏览器**，验证码那一关由 ``rainyun.cap`` 在本地算掉。
（历史上之所以用 Selenium，是因为登录页有腾讯 tcaptcha 且当时没破解；
现在雨云已换成 Cap，纯请求可以全覆盖。）

用法：
    venv/bin/python -m rainyun.login                # 所有账号，登录并回写 cookie
    venv/bin/python -m rainyun.login cocotea         # 指定账号
    venv/bin/python -m rainyun.login --check         # 只验证现有 cookie 是否有效

退出码：0 成功 / 2 有账号失败 / 1 参数或配置问题
"""

import json
import logging
import os
import sys

import requests

from rainyun.account import parse_accounts
from rainyun.api import RainyunClient

logger = logging.getLogger(__name__)

LOGIN_URL = "https://api.v2.rainyun.com/user/login"
LOGIN_PAGE = "https://app.rainyun.com/auth/login"
# 与前端常量一致（chunk-common.js 里 VUE_APP_CAP_SITE_KEY || "d70bd4ba88"）
DEFAULT_CAP_SITE_KEY = "d70bd4ba88"

CODE_CAPTCHA = 10004
CODE_ALREADY_LOGGED_IN = 30004


class LoginError(RuntimeError):
    """登录失败。"""


class LoginNeedsCaptcha(LoginError):
    """服务端要求人机验证（10004）。"""


def _cookie_path(username):
    import hashlib

    digest = hashlib.md5(username.encode()).hexdigest()[:16]
    return os.path.join("temp", "cookies", f"{digest}.json")


def _save_cookies(cookies, path):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(cookies, fh, ensure_ascii=False)
        os.replace(tmp, path)
        return True
    except Exception as exc:
        logger.warning("回写 Cookie 失败: %s", exc)
        return False


def _session_cookies_to_list(session):
    """把 requests 的 cookie 转成与旧 cookies 文件兼容的格式。"""
    out = []
    for c in session.cookies:
        item = {
            "name": c.name,
            "value": c.value,
            "domain": c.domain or ".rainyun.com",
            "path": c.path or "/",
        }
        if c.expires:
            item["expiry"] = int(c.expires)
        if c.secure:
            item["secure"] = True
        out.append(item)
    return out


def _post_login(session, username, password, cap_token=None):
    payload = {"field": username, "password": password}
    if cap_token:
        payload["cap_token"] = cap_token
    resp = session.post(LOGIN_URL, json=payload, timeout=25)
    try:
        data = resp.json()
    except ValueError:
        raise LoginError(f"登录返回非 JSON: {resp.text[:200]}")

    code = data.get("code")
    if code == 200:
        return data
    if code == CODE_CAPTCHA:
        raise LoginNeedsCaptcha(data.get("message") or "需要验证码")
    if code == CODE_ALREADY_LOGGED_IN:
        return data
    raise LoginError(f"{code} {data.get('message') or resp.text[:160]}")


def login(username, password, user_agent=None, site_key=None):
    """完成一次纯请求登录，返回 (cookie 列表, 用户信息)。

    :raises LoginError: 账号密码错误、网络异常等
    """
    ua = user_agent or (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/154.0.0.0 Safari/537.36"
    )
    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": ua,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Content-Type": "application/json",
            "Origin": "https://app.rainyun.com",
            "Referer": LOGIN_PAGE,
        }
    )

    # 访问登录页，让服务端下发前置 cookie（部分风控依赖它）
    try:
        session.get(LOGIN_PAGE, timeout=20)
    except requests.RequestException as exc:
        raise LoginError(f"打开登录页失败: {exc}") from exc

    # 1) 先不带验证码试一次
    try:
        _post_login(session, username, password)
        logger.info("[%s] 登录成功（未触发验证码）", username[:3] + "***")
    except LoginNeedsCaptcha:
        # 2) 触发了人机验证 —— 用 Cap 本地求解，完全不需要浏览器
        logger.info("[%s] 触发人机验证，本地求解 Cap...", username[:3] + "***")
        from rainyun.cap import CapError, solve_cap_token

        try:
            token = solve_cap_token(site_key or DEFAULT_CAP_SITE_KEY, user_agent=ua)
        except CapError as exc:
            raise LoginError(f"验证码求解失败: {exc}") from exc
        _post_login(session, username, password, cap_token=token)
        logger.info("[%s] 带 cap_token 登录成功", username[:3] + "***")

    cookies = _session_cookies_to_list(session)

    # 3) 复核登录态
    client = RainyunClient(cookies=cookies, user_agent=ua)
    if not client.is_logged_in():
        raise LoginError("登录接口返回成功，但复核仍未登录")
    user = client.get_user()

    return cookies, user


def check_cookie(username):
    """检查本地 cookie 是否还有效。返回 (是否有效, 用户信息或错误)。"""
    path = _cookie_path(username)
    if not os.path.exists(path):
        return False, "本地无 Cookie"
    try:
        with open(path, encoding="utf-8") as fh:
            cookies = json.load(fh)
    except Exception as exc:
        return False, f"读取 Cookie 失败: {exc}"

    client = RainyunClient(cookies=cookies)
    try:
        if client.is_logged_in():
            return True, client.get_user()
        return False, "Cookie 已失效"
    except Exception as exc:
        return False, f"检查失败: {exc}"


def main(argv=None):
    argv = argv if argv is not None else sys.argv[1:]
    check_only = "--check" in argv
    args = [a for a in argv if not a.startswith("-")]
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    accounts = parse_accounts()
    if not accounts:
        print("未配置账号（检查 .env 的 RAINYUN_USERNAME / RAINYUN_PASSWORD）")
        return 1

    pairs = list(accounts)
    if args:
        pairs = [(u, p) for u, p in pairs if any(t.lower() in u.lower() for t in args)]
        if not pairs:
            print(f"没匹配到账号：{args}")
            return 1

    rc = 0
    for username, password in pairs:
        masked = username[:3] + "***"
        print(f"\n===== {masked} =====")

        if check_only:
            ok, info = check_cookie(username)
            if ok:
                print(f"  ✅ Cookie 有效：{info.get('Name')}，积分 {info.get('Points')}")
            else:
                print(f"  ❌ {info}")
                rc = 2
            continue

        try:
            cookies, user = login(username, password)
        except LoginError as exc:
            print(f"  ❌ 登录失败: {exc}")
            rc = 2
            continue
        except requests.RequestException as exc:
            print(f"  ❌ 网络错误: {exc}")
            rc = 2
            continue

        path = _cookie_path(username)
        saved = _save_cookies(cookies, path)
        print(f"  ✅ 登录成功：{user.get('Name')}，积分 {user.get('Points')}")
        print(f"     拿到 {len(cookies)} 条 Cookie："
              f"{', '.join(c['name'] for c in cookies)}")
        print(f"     {'已回写 ' + path if saved else '⚠️ Cookie 回写失败'}")
    return rc


if __name__ == "__main__":
    sys.exit(main())
