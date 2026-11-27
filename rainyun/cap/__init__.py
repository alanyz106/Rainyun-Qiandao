"""CapCaptcha（https://github.com/tiagozip/cap）纯请求求解器。

雨云「每日签到」用的就是自建 Cap：4 道 hashwx 工作量证明 + 1 道
instrumentation 环境探针。本包把两步都在本地算出来，再用普通 HTTP
请求换取 token，全程不需要浏览器。

- :func:`solve_cap_token` —— 一步拿到 token
- :class:`CapSolver`       —— 需要复用连接/自定义时用这个
"""

from rainyun.cap.client import CapError, CapSolver

__all__ = ["CapError", "CapSolver", "solve_cap_token"]


def solve_cap_token(site_key, user_agent=None, endpoint=None, timeout=25):
    """便捷入口：换一个签到用的 Cap token。"""
    return CapSolver(
        site_key, endpoint=endpoint, user_agent=user_agent
    ).solve(timeout=timeout)
