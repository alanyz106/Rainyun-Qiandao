"""验证码提供者基类、组合模式 与 工厂函数。

提供：
- CaptchaProvider 抽象基类
- CompositeCaptchaProvider 组合提供者（主方案 + 备用方案）
- CaptchaFactory 工厂类
- get_captcha_provider() 自动选择入口
"""

import logging
import os

logger = logging.getLogger(__name__)


class CaptchaProvider:
    """验证码提供者基类。"""

    def solve(self, driver, timeout, retry_stats, logger_adapter):
        """尝试解决验证码。

        :param driver: Selenium WebDriver 实例
        :param timeout: 等待超时（秒）
        :param retry_stats: dict，包含 'count' 键用于追踪重试次数
        :param logger_adapter: LoggerAdapter 实例
        :return: None 表示通过，False 表示放弃
        """
        raise NotImplementedError


class CompositeCaptchaProvider(CaptchaProvider):
    """复合验证码方案：先尝试主方案，失败后回退到备用方案。"""

    def __init__(self, primary, fallback):
        self.primary = primary
        self.fallback = fallback

    def solve(self, driver, timeout, retry_stats, logger_adapter):
        result = self.primary.solve(driver, timeout, retry_stats, logger_adapter)

        if result is False:
            logger_adapter.warning(
                "本地方案已耗尽重试次数，切换到 2captcha 备用方案..."
            )
            # 关键：备用方案必须用【独立的重试计数】。
            # 原先直接把主方案的 retry_stats 传下去，而 2captcha 一进门就检查
            # count >= max_retries —— 主方案已把 count 累加到 5，
            # 于是 2captcha 立即判定"已达到最大重试次数 5"并放弃，
            # 从未真正发出过任何请求（2026-09-08 确认）。
            fallback_stats = {
                "count": 0,
                "_fallback": True,
                "_primary_retries_used": retry_stats.get("count", 0),
            }
            logger_adapter.warning(
                f"[2captcha] 主方案已用 {retry_stats.get('count', 0)} 次重试，"
                f"备用方案以独立计数启动"
            )
            self.fallback.solve(driver, timeout, fallback_stats, logger_adapter)


class CaptchaFactory:
    """验证码工厂类。"""

    @classmethod
    def create_provider(cls, captcha_type="tencent"):
        """根据类型创建验证码提供者。

        :param captcha_type: "tencent" | "twocaptcha"
        """
        from rainyun.captcha._tencent import TencentCaptchaProvider

        if captcha_type == "tencent":
            return TencentCaptchaProvider()
        # 2captcha 方案已停用（本机不再需要付费打码服务）
        # from rainyun.captcha._twocaptcha import TwoCaptchaProvider
        # if captcha_type == "twocaptcha":
        #     return TwoCaptchaProvider()
        raise ValueError(f"Unknown captcha type: {captcha_type}")


def get_captcha_provider():
    """返回验证码破解方案（远程 YOLO API 优先，本地 CV 降级）。

    迁移到本机后已停用 2captcha 付费备用方案：本机为国内网络环境，
    直接使用自建打码服务（CAPTCHA_API_URL / CAPTCHA_API_TOKEN），
    未配置或调用失败时由 TencentCaptchaProvider 内部降级到本地 CV。
    """
    from rainyun.captcha._tencent import TencentCaptchaProvider

    return TencentCaptchaProvider(max_retries=5)
