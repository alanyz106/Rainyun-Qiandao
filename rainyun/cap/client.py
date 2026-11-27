"""CapCaptcha 纯请求客户端。

雨云签到用的验证码是自建 Cap（https://github.com/tiagozip/cap）。
流程分三步，全部可以用普通 HTTP 请求完成，无需浏览器：

1. ``POST {endpoint}challenge``
   拿到 token 与若干道题：
     - 4× ``hashwx``        工作量证明（WASM 算力题）
     - 1× ``instrumentation`` 环境探针（脚本以 base64+deflate 下发）

2. 本地解题
     - ``hashwx`` 用 ``pow.solve_hashwx``（跑官方 WASM）
     - ``instrumentation`` 用 ``instr.solve_instrumentation``（反混淆 + 复算 state）

3. ``POST {endpoint}redeem``
   提交 ``{token, solutions}``，成功返回最终 token，可拿去调业务接口。

注意 token 有效期很短（约 15 分钟），拿到后要立即使用。
"""

import base64
import json
import logging
import time
import zlib

import requests

from rainyun.cap.instr import solve_instrumentation
from rainyun.cap.pow import solve_hashwx

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 25


class CapError(RuntimeError):
    """Cap 解题或兑换失败。"""


class CapSolver:
    """针对单个 site key 的 Cap 求解器。"""

    def __init__(self, site_key, endpoint=None, user_agent=None, include_behavior=True):
        self.site_key = site_key
        self.base_url = (endpoint or f"https://cap.rainyun.cn/{site_key}/").rstrip("/") + "/"
        self.user_agent = user_agent or (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/154.0.0.0 Safari/537.36"
        )
        self.include_behavior = include_behavior
        self.session = requests.Session()
        self.session.headers.update(self._headers())

    def _headers(self):
        return {
            "User-Agent": self.user_agent,
            "Accept": "*/*",
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Content-Type": "application/json",
            "Origin": "https://app.rainyun.com",
            "Referer": "https://app.rainyun.com/account/reward/earn",
            "sec-ch-ua": '"Chromium";v="154", "Not(A:Brand";v="24", "Google Chrome";v="154"',
            "sec-ch-ua-mobile": "?0",
            "sec-ch-ua-platform": '"Windows"',
            "sec-fetch-dest": "empty",
            "sec-fetch-mode": "cors",
            "sec-fetch-site": "same-site",
        }

    # ---------------------------------------------------------------- public

    def solve(self, timeout=DEFAULT_TIMEOUT, attempts=3):
        """完整走一遍 challenge → 解题 → redeem，返回最终 token 字符串。

        Cap 每次下发的脚本混淆形态/绑定项数量会有变化，偶尔还会遇到
        服务端临时拒绝（challenge 过期、solution 不被认可）。这类失败换一个
        challenge 通常就好了，所以这里整体重试几次 —— 每次都是新 challenge，
        且**必须在同一进程内连续跑完**（challenge 有 TTL）。
        """
        last_error = None
        for attempt in range(1, attempts + 1):
            started = time.time()
            try:
                challenge = self._fetch_challenge(timeout)
                protocols = [c.get("protocol") for c in challenge.get("challenges", [])]
                logger.info(
                    "Cap challenge 就绪(第 %d 次): %s",
                    attempt, ",".join(str(p) for p in protocols),
                )
                solutions = self._solve_challenges(challenge)
                token = self._redeem(challenge["token"], solutions, timeout)
                logger.info("Cap 验证通过，用时 %.1fs", time.time() - started)
                return token
            except CapError as exc:
                last_error = exc
                if attempt >= attempts:
                    break
                logger.warning("Cap 第 %d 次失败(%s)，换一个 challenge 重试", attempt, exc)
                time.sleep(1)
        raise CapError(f"Cap 验证失败（已试 {attempts} 次）: {last_error}")

    # -------------------------------------------------------------- internal

    def _fetch_challenge(self, timeout):
        url = self.base_url + "challenge"
        try:
            resp = self.session.post(url, data="{}", timeout=timeout)
        except requests.RequestException as exc:
            raise CapError(f"challenge 网络异常: {exc}") from exc
        if resp.status_code != 200:
            raise CapError(f"challenge 请求失败: HTTP {resp.status_code} {resp.text[:200]}")
        try:
            return resp.json()
        except ValueError as exc:
            raise CapError(f"challenge 返回非 JSON: {resp.text[:200]}") from exc

    def _solve_challenges(self, challenge):
        solutions = []
        for item in challenge.get("challenges", []):
            proto = item.get("protocol")
            if proto == "hashwx":
                try:
                    nonce = solve_hashwx(item["payload"])
                except Exception as exc:
                    raise CapError(f"PoW 求解失败: {exc}") from exc
                solutions.append({"nonce": nonce})
            elif proto == "instrumentation":
                solutions.append(self._solve_instrumentation(item["payload"]["blob"]))
            elif proto == "sha256-pow":
                solutions.append(self._solve_sha256_pow(item["payload"]))
            else:
                raise CapError(f"不支持的题目类型: {proto}")
        return solutions

    def _solve_instrumentation(self, blob_b64):
        try:
            script = zlib.decompress(base64.b64decode(blob_b64), -zlib.MAX_WBITS).decode(
                "utf-8", "replace"
            )
        except Exception as exc:
            raise CapError(f"instrumentation 脚本解压失败: {exc}") from exc

        probe = build_probe_data(self.user_agent, include_behavior=self.include_behavior)
        try:
            nonce_id, state, serialized = solve_instrumentation(script, probe)
        except Exception as exc:
            # 脚本混淆形态偶有变化（例如 g 绑定项数量不同），换一个 challenge
            # 通常就好了 —— 包成 CapError 让外层重试，而不是让 ValueError 穿透。
            raise CapError(f"instrumentation 解析失败: {exc}") from exc
        return {"instr": {"i": nonce_id, "state": state, "d": serialized}}

    @staticmethod
    def _solve_sha256_pow(payload):
        """备用题型：sha256-pow（当前雨云未启用，留作兼容）。"""
        import hashlib

        target = int(payload["target"], 16) if isinstance(payload["target"], str) else int(payload["target"])
        salt = payload["salt"]
        for nonce in range(0, 5_000_000):
            if int(hashlib.sha256(f"{salt}{nonce}".encode()).hexdigest(), 16) <= target:
                return {"nonce": str(nonce)}
        raise CapError("sha256-pow 求解超限")

    def _redeem(self, challenge_token, solutions, timeout):
        url = self.base_url + "redeem"
        body = json.dumps({"token": challenge_token, "solutions": solutions})
        try:
            resp = self.session.post(url, data=body, timeout=timeout)
        except requests.RequestException as exc:
            raise CapError(f"redeem 网络异常: {exc}") from exc
        try:
            data = resp.json()
        except ValueError as exc:
            raise CapError(f"redeem 返回非 JSON: {resp.text[:200]}") from exc

        if resp.status_code != 200 or not data.get("success"):
            reason = data.get("reason") or data.get("error") or resp.text[:200]
            raise CapError(f"redeem 失败: HTTP {resp.status_code} {reason}")
        token = data.get("token")
        if not token:
            raise CapError("redeem 未返回 token")
        return token


# ------------------------------------------------------------------ 探针数据

def build_probe_data(user_agent, include_behavior=True):
    """构造一份「结构合法」的环境探针数据（d）。

    服务端只用它重算 state（boundValues）并做自动化检测；
    这里给出的是一台普通 Windows + Chrome 桌面机的常见取值。
    """
    brands = "Chromium/154.0.0.0,Google Chrome/154.0.0.0,Not(A:Brand/24.0.0.0"
    gl = (
        "ANGLE (NVIDIA, NVIDIA GeForce GTX 1660 SUPER Direct3D11 vs_5_0 ps_5_0, D3D11)"
    )
    nav = {
        "ua": user_agent,
        "platform": "Win32",
        "languages": "zh-CN,zh,en",
        "hc": 8,
        "brands": brands,
        "tz": "Asia/Shanghai",
        "brave": False,
        "ddg": False,
        "gl": gl,
    }
    font_widths = [1123.09] * 17

    data = {
        "v": 1,
        "el": 1500,
        "vp": [1920, 969],
        "ag": [],
        "ce": 1,
        "ia": [0, 0],
        "bh": _behavior_trace() if include_behavior else None,
        "hp": {
            "nav": {
                "ua": user_agent,
                "platform": "Win32",
                "languages": "zh-CN,zh,en",
                "hc": 8,
                "brands": brands,
                "webdriver": False,
                "ddg": False,
            },
            "doc": False,
            "cdp": False,
            "ha": ["lang", "data-theme"],
        },
        "p": {
            "ua": user_agent,
            "productSub": "20030107",
            "oscpu": "__undefined",
            "uaDataPresent": True,
            "uaData": {
                "brands": [
                    "Chromium/154.0.0.0",
                    "Google Chrome/154.0.0.0",
                    "Not(A:Brand/24.0.0.0",
                ],
                "mobile": False,
            },
            "plugins": {"length": 5},
            "engine": {"hasChrome": True, "hasMozInnerScreenX": False},
            "screen": {"width": 1920, "height": 1080, "dpr": 1},
            "outerWH": [1920, 1040],
            "isExtended": None,
            "fontWidths": font_widths,
            "maxTouchPoints": 0,
            "mainNav": nav,
            "tamper": {
                "fnToString": True,
                "getImageData": True,
                "getParameterWebGL": True,
                "permissionsQuery": True,
                "toDataURL": True,
            },
            "webdriver": False,
            "pdfViewerEnabled": True,
            "lies": [],
            "evalLen": 33,
            "langs": [3, True],
            "gpu": None,
            "voices": [3, 0],
            "workerNav": nav,
            "hev": {
                "ar": "x86",
                "bi": "64",
                "fl": "Chromium,Google Chrome,Not(A:Brand",
                "fv": "154.0.8037.92",
                "pv": "19.0.0",
            },
            "em": [72.469, 74],
            "fm": 481.83,
            "ig": [],
            "glsh": {"r": gl, "t": "hlsl"},
            "activeText": ["rgb(0, 0, 0)", False],
            "cv": [1, 12400],
            "deviceMemory": 8,
            "na": 0,
            "no": [],
            "sd": [],
            "stealth": {"iframe": False, "runtime": False},
            "juggler": None,
        },
    }
    return data


def _behavior_trace():
    """一次真人点击的典型行为轨迹（服务端只校验存在性，不做内容评分）。"""
    return {
        "v": 1,
        "res": 0.03,
        "now": 1500,
        "vis": -1,
        "last": 1350.5,
        "us": -1,
        "env": [1920, 969, 1, 1, 0, 71, 0, 0],
        "n": [0, 0, 0, 0, 37, 0, 2, 0, 0, 0, 0],
        "m": [
            [100, 620.5, 412.25, 1, 0],
            [220, 742.75, 468.5, 1, 0],
            [410, 905.5, 523.75, 1, 0],
            [630, 1061.25, 566.5, 1, 0],
            [880, 1183.75, 589.25, 1, 0],
            [1120, 1246.5, 598.75, 1, 0],
            [1268.5, 1252.75, 600.25, 1, 0],
        ],
        "k": [],
        "a": {
            "k": 0, "tr": 1, "hid": 0, "pt": 0, "t": 1298.5, "u": 1350.5,
            "x": 1252.75, "y": 600.25, "cx": -18.25, "cy": 6.75,
            "w": 228, "h": 42, "sox": 0, "soy": 88, "cw": 1, "ch": 1, "pr": 0.5,
        },
    }
