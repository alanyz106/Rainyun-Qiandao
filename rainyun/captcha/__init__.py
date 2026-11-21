"""验证码模块 — 公共 API。

提供：
- get_captcha_provider() — 自动选择验证码方案
- CaptchaFactory              — 工厂类
- TencentCaptchaProvider      — 本地 CV + 远程 YOLO 方案
- CaptchaProvider             — 抽象基类
- save_captcha_archive_bundle — 样本归档工具

注意：迁移到本机后已停用 2captcha 付费备用方案。
``_twocaptcha.py`` 保留但不再被接入（见文件内注释）。
"""

from rainyun.captcha._archive import save_captcha_archive_bundle
from rainyun.captcha._base import (
    CaptchaFactory,
    CaptchaProvider,
    CompositeCaptchaProvider,
    get_captcha_provider,
)
from rainyun.captcha._tencent import TencentCaptchaProvider

# 2captcha 方案已停用（本机不再需要付费打码服务）
# from rainyun.captcha._twocaptcha import TwoCaptchaProvider

__all__ = [
    "get_captcha_provider",
    "CaptchaFactory",
    "TencentCaptchaProvider",
    # "TwoCaptchaProvider",
    "CaptchaProvider",
    "CompositeCaptchaProvider",
    "save_captcha_archive_bundle",
]
