"""雨云 API 客户端（纯请求，不依赖浏览器）。

签到相关的事实（2026-11-27 实测）：

- 前端是 SPA，业务接口在 ``https://api.v2.rainyun.com``，不是 app 域名。
- 每个请求必须带：
    * ``Cookie``              登录态（rain-session 等）
    * ``X-CSRF-Token``        与 cookie 里的同名值一致
    * ``RYS``                 ``/fea`` 下发的种子 + 当前秒数；实测填时间戳即可
- 每日签到：
    * ``GET  /user/reward/tasks``            拿任务列表，找「每日签到」的 Status
      Status: 0=未开始 1=可领取 2=已完成
      同一个响应里带 ``cap_site_key``（当前是 d70bd4ba88）
    * ``POST /user/reward/tasks``            提交签到
      body: ``{"task_name":"每日签到","reward":"point","cap_token":"<token>"}``
      reward 可选 ``point``（500 积分）或 ``ticket``（抽奖券）
      成功返回 ``{"code":200,"data":{"rewardType":"point","points":500}}``
      失败返回 ``{"code":10004,"message":"验证码校验失败"}``
- 登录态校验：``GET /user/`` 返回 200 且带 ``Name`` 即为已登录。

注意：签到提交**必须**带 cap_token，服务端会调 Cap 的 siteverify 校验，
token 一次性、约 15 分钟有效。
"""

import logging
import time

import requests

logger = logging.getLogger(__name__)

API_BASE = "https://api.v2.rainyun.com"
APP_BASE = "https://app.rainyun.com"
DEFAULT_TIMEOUT = 20

CHECKIN_TASK_NAME = "每日签到"
REWARD_POINT = "point"
REWARD_TICKET = "ticket"

# 任务状态
STATUS_TODO = 0
STATUS_CLAIMABLE = 1
STATUS_DONE = 2


class RainyunApiError(RuntimeError):
    """接口调用失败。"""


class NotLoggedIn(RainyunApiError):
    """Cookie 已失效，需要重新登录。"""


class RainyunClient:
    """按账号创建的纯请求客户端。"""

    def __init__(self, cookies=None, user_agent=None, timeout=DEFAULT_TIMEOUT, proxy=None):
        self.user_agent = user_agent or (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/154.0.0.0 Safari/537.36"
        )
        self.timeout = timeout
        self.session = requests.Session()
        if proxy:
            self.session.proxies.update({"http": proxy, "https": proxy})
        self.session.headers.update(
            {
                "User-Agent": self.user_agent,
                "Accept": "application/json, text/plain, */*",
                "Accept-Language": "zh-CN,zh;q=0.9",
                "Content-Type": "application/json",
                "Origin": APP_BASE,
                "Referer": f"{APP_BASE}/account/reward/earn",
            }
        )
        self._csrf = None
        if cookies:
            self.set_cookies(cookies)

    # ------------------------------------------------------------ cookies

    def set_cookies(self, cookies):
        """接受 Selenium 导出的 cookie 列表（[{name,value,domain,...}]）。"""
        for item in cookies:
            name = item.get("name")
            value = item.get("value")
            if not name:
                continue
            self.session.cookies.set(name, value, domain=item.get("domain"), path=item.get("path", "/"))
            if name == "X-CSRF-Token":
                self._csrf = value

    def export_cookies(self):
        """导出为与旧 cookies 文件兼容的列表，便于失效后回写。"""
        out = []
        for c in self.session.cookies:
            item = {
                "name": c.name,
                "value": c.value,
                "domain": c.domain,
                "path": c.path or "/",
            }
            if c.expires:
                item["expiry"] = int(c.expires)
            if c.secure:
                item["secure"] = True
            out.append(item)
        return out

    # ------------------------------------------------------------ request

    def _headers(self):
        csrf = self._csrf or self.session.cookies.get("X-CSRF-Token")
        headers = {"RYS": f"{int(time.time())}"}
        if csrf:
            headers["X-CSRF-Token"] = csrf
        return headers

    def _request(self, method, path, **kwargs):
        url = path if path.startswith("http") else API_BASE + path
        kwargs.setdefault("timeout", self.timeout)
        headers = dict(self._headers())
        headers.update(kwargs.pop("headers", {}))
        resp = self.session.request(method, url, headers=headers, **kwargs)

        if resp.status_code in (401, 403):
            raise NotLoggedIn(f"{method} {path} 返回 {resp.status_code}，Cookie 可能已失效")
        if resp.status_code >= 500:
            raise RainyunApiError(f"{method} {path} 服务端错误 {resp.status_code}")

        try:
            data = resp.json()
        except ValueError:
            raise RainyunApiError(f"{method} {path} 返回非 JSON: {resp.text[:200]}")

        code = data.get("code")
        if code not in (None, 200):
            message = data.get("message") or data.get("msg") or ""
            if code in (10001, 401) or "登录" in message or "未登录" in message:
                raise NotLoggedIn(f"{method} {path}: {code} {message}")
            raise RainyunApiError(f"{method} {path}: {code} {message}")
        return data.get("data", data)

    # -------------------------------------------------------------- public

    def get_user(self):
        """获取当前用户信息；未登录会抛 NotLoggedIn。"""
        return self._request("GET", "/user/?no_cache=true")

    def is_logged_in(self):
        try:
            data = self.get_user()
            return bool(data and data.get("Name"))
        except NotLoggedIn:
            return False
        except RainyunApiError:
            return False

    def get_tasks(self):
        """返回任务列表（每个元素含 Name/Status/Points/cap_site_key 等）。"""
        data = self._request("GET", "/user/reward/tasks")
        if isinstance(data, dict):
            data = data.get("data", [])
        return data or []

    def get_checkin_task(self):
        """返回「每日签到」任务；找不到返回 None。"""
        for task in self.get_tasks():
            if task.get("Name") == CHECKIN_TASK_NAME:
                return task
        return None

    def get_points(self):
        user = self.get_user()
        return int(user.get("Points") or 0)

    def submit_checkin(self, cap_token, reward=REWARD_POINT):
        """提交签到。返回接口原始 data。

        :raises RainyunApiError: 验证码失败等原因
        """
        payload = {
            "task_name": CHECKIN_TASK_NAME,
            "reward": reward,
            "cap_token": cap_token,
        }
        return self._request("POST", "/user/reward/tasks", json=payload)
