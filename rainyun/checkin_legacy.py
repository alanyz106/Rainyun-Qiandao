import logging
import os
import random
import time
from datetime import timedelta

import schedule

from rainyun import config as rconfig
from rainyun.account import load_cookies, parse_accounts, save_cookies
from rainyun.browser import (
    generate_fingerprint_script,
    init_selenium,
)
from rainyun.captcha import get_captcha_provider
from rainyun.config import import_selenium_modules, now_local, unload_selenium_modules
from rainyun.config import logger as config_logger
from rainyun.report import generate_html_report, generate_markdown_report, generate_summary_report, save_daily_record, save_screenshot

logger = logging.getLogger(__name__)


def _kill_process_tree(root_pid, log=None):
    """按 PID 树精确终止残留进程（先叶后根），绝不使用 pkill -f 模糊匹配。

    为什么需要按树清理：
      chromedriver -> chrome 主进程 -> renderer/gpu/zygote(--type=...) 孙进程
    只 `pkill -P <chromedriver_pid>` 杀不到孙进程。这些残留会继续持有
    Actions step 的 stdout 管道，runner 因此永远等不到管道关闭，
    表现为「脚本已全部跑完，但 step 仍挂死数十分钟」。

    安全性：仅遍历 root_pid 自己这棵子树的 PID，不接触任何无关进程，
    也绝不会匹配到本进程自身或 runner 的进程链（这正是旧 -f 写法的致命问题）。
    """
    import subprocess as _sp

    if not root_pid or root_pid <= 1:
        return

    def _children_of(pid):
        """返回 pid 的直接子进程 PID 列表。"""
        try:
            out = _sp.run(['pgrep', '-P', str(pid)],
                          capture_output=True, text=True, timeout=5)
            return [int(x) for x in out.stdout.split() if x.strip().isdigit()]
        except Exception:
            return []

    killed = []

    def _kill(pid):
        try:
            _sp.run(['kill', '-9', str(pid)],
                    stdout=_sp.DEVNULL, stderr=_sp.DEVNULL, timeout=5)
            killed.append(pid)
        except Exception:
            pass

    # 必须「递归后序」：先杀完所有子孙，最后才杀当前节点。
    # 不能先收集再逆序 kill —— 一旦父进程被 SIGKILL，其子进程会立刻被 init
    # 接管，pgrep -P 就查不到了，后续遍历会漏杀整棵子树（实测踩过此坑）。
    def _walk(pid, depth=0):
        if depth > 32:  # 防御性上限，避免异常进程链导致深递归
            return
        for kid in _children_of(pid):
            _walk(kid, depth + 1)
            _kill(kid)

    # 1) 先自底向上清掉整棵子树
    _walk(root_pid)

    # 2) 再处理根进程本身。此处不依赖调用方：
    #    driver.quit() 之后 chromedriver 通常已退出（kill 是安全的 no-op），
    #    但若它仍存活并持有管道，必须一并回收，否则 step 依旧卡住。
    _kill(root_pid)

    if killed and log is not None:
        log.debug(f"已清理 {len(killed)} 个残留进程 (root={root_pid}): {killed}")


def _is_ssl_blocked_text(text):
    """检测页面文字是否为 SSL/证书警告页（代理 MITM 或连接不安全）。
    headless Chrome 拒绝 MITM 代理的伪造证书时会显示 "Your connection is not private"。
    """
    if not text:
        return False
    text_lower = text.lower()
    ssl_keywords = (
        "your connection is not private",   # Chrome NET::ERR_CERT_AUTHORITY_INVALID 等
        "your connection is not secure",    # Firefox
        "net::err_cert",                    # Chrome 各类证书错误
        "net::err_ssl",                     # Chrome SSL 协议错误
        "potential security risk ahead",    # Firefox 警告页
        "ssl_error",                        # 通用 SSL 错误
    )
    return any(kw in text_lower for kw in ssl_keywords)


def dismiss_modal_confirm(driver, timeout):
    modules = import_selenium_modules()
    WebDriverWait = modules['WebDriverWait']
    EC = modules['EC']
    By = modules['By']
    TimeoutException = modules['TimeoutException']

    wait = WebDriverWait(driver, min(timeout, 5))
    try:
        confirm = wait.until(
            EC.element_to_be_clickable(
                (By.XPATH, "//footer[contains(@id,'modal') and contains(@id,'footer')]//button[contains(normalize-space(.), '确认')]")
            )
        )
        try:
            driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", confirm)
        except Exception:
            pass
        time.sleep(0.2)
        confirm.click()
        logger.info("已关闭弹窗：确认")
        time.sleep(0.5)
        return True
    except TimeoutException:
        return False
    except Exception:
        try:
            confirm = driver.find_element(By.XPATH, "//button[contains(normalize-space(.), '确认') and contains(@class,'btn')]")
            driver.execute_script("arguments[0].click();", confirm)
            logger.info("已关闭弹窗：确认")
            time.sleep(0.5)
            return True
        except Exception:
            return False


def wait_captcha_or_modal(driver, timeout):
    modules = import_selenium_modules()
    WebDriverWait = modules['WebDriverWait']
    EC = modules['EC']
    By = modules['By']
    TimeoutException = modules['TimeoutException']

    def find_visible_tcaptcha_iframe():
        try:
            iframes = driver.find_elements(By.CSS_SELECTOR, "iframe[id^='tcaptcha_iframe']")
        except Exception:
            return None
        for fr in iframes:
            try:
                if fr.is_displayed() and fr.size.get("width", 0) > 0 and fr.size.get("height", 0) > 0:
                    return fr
            except Exception:
                continue
        return None

    end_time = time.time() + min(timeout, 20)
    while time.time() < end_time:
        if dismiss_modal_confirm(driver, timeout):
            return "modal"
        try:
            iframe = find_visible_tcaptcha_iframe()
            if iframe:
                return "captcha"
        except Exception:
            pass
        time.sleep(0.3)
    return "none"


# ============================================================
# 「每日签到」状态识别
# ------------------------------------------------------------
# 2026-11 雨云前端改版（实测 2026-11-25）：
#   1. 可点击态徽章文字从「领取奖励」改成了「去签到」；
#   2. card-header 从 <div> 变成了 <button class="card-header daily-check-in-task">；
#   3. 点「去签到」会先弹一个奖励选择框（500 积分 / 抽奖券 × 1），选完才下发验证码。
#
# 旧代码只认「领取奖励」，于是「去签到」被当成"不是可点击态"，
# 直接走「今日已签到」分支，既没点、也没打码 —— 表现为每天都收到
# 「0成功 N已签到 0失败」，而积分一直不涨（2026-11-24/25 实测）。
#
# 因此把「可点击态」和「已完成态」都做成集合，改版再改文案时只改这里即可。
CHECKIN_ACTION_TEXTS = ("领取奖励", "去签到")
CHECKIN_DONE_TEXTS = ("已完成", "已领取", "已签到")

# 徽章定位：CSS 优先（新版 class 稳定），XPath 兜底（兼容旧版结构）
CHECKIN_BADGE_CSS = (
    "button.daily-check-in-task .badge",
    ".daily-check-in-task .badge",
)
CHECKIN_BADGE_XPATHS = (
    '//button[contains(@class, "daily-check-in-task")]//*[contains(@class, "badge")]',
    '//span[contains(text(), "每日签到")]/..//*[contains(@class, "badge")]',
    '//div[contains(@class, "card")]//span[contains(text(), "每日签到")]/../..//*[contains(@class, "badge")]',
    '//span[contains(text(), "每日签到")]/ancestor::*[contains(@class, "card")][1]//*[contains(@class, "badge")]',
    '//span[contains(text(), "每日签到")]/ancestor::div[contains(@class, "card-header")][1]//*[contains(@class, "badge")]',
)

# 奖励选择框里的两个选项（文案见 .daily-check-in__reward）
CHECKIN_REWARD_SELECTOR = "button.daily-check-in__reward"


def read_checkin_badge(driver, wait_seconds=12):
    """定位「每日签到」那一行的状态徽章，返回 (元素, 文字)。

    会轮询到徽章文字非空为止：SPA 首屏 hydration 期间 badge 节点已在 DOM 里
    但文字还是空的，旧代码读到空串就当成"已完成"，属误判（2026-11-24 实测
    cocotea「按钮显示: (空)」）。
    """
    modules = import_selenium_modules()
    By = modules['By']

    deadline = time.time() + max(wait_seconds, 0)
    while True:
        candidates = []
        for css in CHECKIN_BADGE_CSS:
            try:
                candidates.extend(driver.find_elements(By.CSS_SELECTOR, css))
            except Exception:
                pass
        for xpath in CHECKIN_BADGE_XPATHS:
            try:
                candidates.extend(driver.find_elements(By.XPATH, xpath))
            except Exception:
                pass

        for el in candidates:
            try:
                text = (el.text or "").strip()
            except Exception:
                continue
            if text:
                return el, text

        if time.time() >= deadline:
            return (candidates[0] if candidates else None), ""
        time.sleep(0.5)


def select_checkin_reward(driver, logger_adapter, wait_seconds=15):
    """点开「每日签到」后若弹出奖励选择框，选中「积分」那项。

    2026-11 改版新增的一步：点「去签到」先弹 modal，
    在「500 积分」与「抽奖券 × 1」之间二选一，选完才下发验证码。
    默认选积分（可提现/抵扣续费）；设 CHECKIN_REWARD=抽奖券 可改为领券。

    返回选中的奖励文案（如「500 积分」/「抽奖券 × 1」）；没出现选择框返回 None。
    """
    modules = import_selenium_modules()
    By = modules['By']

    prefer = (os.getenv("CHECKIN_REWARD") or "积分").strip()

    deadline = time.time() + max(wait_seconds, 0)
    buttons = []
    while time.time() < deadline:
        try:
            buttons = driver.find_elements(By.CSS_SELECTOR, CHECKIN_REWARD_SELECTOR)
        except Exception:
            buttons = []
        buttons = [b for b in buttons if (b.text or "").strip()]
        if buttons:
            break
        time.sleep(0.5)

    if not buttons:
        return None

    labels = [(b.text or "").replace("\n", " ").strip() for b in buttons]
    logger_adapter.info(f"检测到签到奖励选择框，可选: {labels}")

    picked = None
    for b, label in zip(buttons, labels):
        if prefer in label:
            picked = b
            break
    if picked is None:
        # 兜底：优先「积分」，其次第一项
        for b, label in zip(buttons, labels):
            if "积分" in label:
                picked = b
                break
        if picked is None:
            picked = buttons[0]

    try:
        picked_label = (picked.text or "").replace("\n", " ").strip()
        picked.click()
        logger_adapter.info(f"已选择签到奖励: {picked_label}")
        return picked_label
    except Exception as e:
        logger_adapter.warning(f"点击签到奖励失败: {e}")
        return None


def read_checkin_modal_status(driver):
    """读取签到弹窗里的状态文字（如「今日已领取 500 积分」），没有弹窗返回空串。"""
    modules = import_selenium_modules()
    By = modules['By']
    try:
        els = driver.find_elements(By.CSS_SELECTOR, ".daily-check-in")
    except Exception:
        return ""
    for el in els:
        try:
            if el.is_displayed():
                return (el.text or "").replace("\n", " ").strip()
        except Exception:
            continue
    return ""


def _read_points_text(driver):
    """读取左侧积分卡片上的积分文字。

    旧实现写死了一长串结构 XPath（//*[@id="app"]/div[1]/div[3]/...），
    前端一改版就直接 no such element。这里改为「结构化选择器 + 正则兜底」：
    先尝试 #app 下的积分卡片，失败则从页面文字里抓第一个 "N 分"。
    """
    modules = import_selenium_modules()
    By = modules['By']

    xpaths = (
        '//*[@id="app"]/div[1]/div[3]/div[2]/div/div/div[2]/div[1]/div[1]/div/p/div/h3',
        '//h3[contains(normalize-space(.), "分")]',
        '//*[contains(@class, "card")]//h3[contains(normalize-space(.), "分")]',
    )
    for xpath in xpaths:
        try:
            els = driver.find_elements(By.XPATH, xpath)
        except Exception:
            continue
        for el in els:
            try:
                text = (el.get_attribute("textContent") or "").strip()
            except Exception:
                continue
            if text and any(ch.isdigit() for ch in text):
                return text

    # 最后兜底：从页面可见文字里抓 "32,700 分"
    try:
        import re
        body = driver.find_element(By.TAG_NAME, "body").text or ""
        m = re.search(r'([\d,]{3,})\s*分', body)
        if m:
            return m.group(1)
    except Exception:
        pass
    return ""


def run_checkin(account_user=None, account_pwd=None):
    """执行单个账号的签到任务"""
    modules = import_selenium_modules()
    webdriver = modules['webdriver']
    ActionChains = modules['ActionChains']
    By = modules['By']
    EC = modules['EC']
    WebDriverWait = modules['WebDriverWait']
    TimeoutException = modules['TimeoutException']
    WebDriverException = modules['WebDriverException']
    import subprocess

    current_user = account_user or rconfig.user
    current_pwd = account_pwd or rconfig.pwd
    driver = None
    retry_stats = {'count': 0}

    masked_user = f"{current_user[:3]}***{current_user[-3:] if len(current_user) > 6 else current_user}"

    class PrefixAdapter(logging.LoggerAdapter):
        def process(self, msg, kwargs):
            return '[%s] %s' % (self.extra['prefix'], msg), kwargs

    logger_adapter = PrefixAdapter(logger, {'prefix': masked_user})

    proxy = None
    proxy_failed = False
    try:
        logger_adapter.info(f"开始执行签到任务...")

        # 本机为国内网络环境，直连 app.rainyun.com，无需任何代理。
        # （原 GitHub Actions 的代理获取逻辑已随迁移移除）
        proxy = None

        logger_adapter.info("初始化 Selenium（账号专属配置）")
        driver = init_selenium(current_user, proxy=proxy)
        from rainyun.config import apply_browser_timezone
        apply_browser_timezone(driver)

        with open("stealth.min.js", mode="r") as f:
            js = f.read()
        driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {
            "source": js
        })

        fingerprint_js = generate_fingerprint_script(current_user)
        driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {
            "source": fingerprint_js
        })
        logger_adapter.info("已注入浏览器指纹脚本（账号专属指纹）")

        timeout = rconfig.timeout
        wait = WebDriverWait(driver, timeout)

        # 加载 Cookie 并直接跳转积分页
        # 慢代理或断连会导致 driver.get() 抛 WebDriverException（ERR_PROXY_CONNECTION_FAILED 等），
        # 需要捕获并标记为代理失败，让重试机制换新代理而非复用旧代理。
        proxy_failed = False
        try:
            load_cookies(driver, current_user)
            logger_adapter.info("正在跳转积分页...")
            driver.get("https://app.rainyun.com/account/reward/earn")
            time.sleep(3)
        except WebDriverException as e:
            error_msg = str(e)
            if any(kw in error_msg for kw in (
                "ERR_PROXY", "ERR_INTERNET_DISCONNECTED", "ERR_NAME_NOT_RESOLVED",
                "ERR_TIMED_OUT", "ERR_CONNECTION", "ERR_CERT", "ERR_SSL",
                "Timed out receiving message from renderer"
            )):
                logger_adapter.error(f"代理连接失败，页面无法加载: {error_msg[:200]}")
                screenshot_path = save_screenshot(driver, current_user, status="failure")
                return {
                    'status': False, 'msg': '代理连接失败，页面无法加载', 'points': 0,
                    'username': masked_user,
                    'retries': retry_stats['count'], 'screenshot': screenshot_path,
                    'proxy': proxy, 'proxy_failed': True
                }
            raise

        if "/auth/login" in driver.current_url:
            logger_adapter.info("Cookie 已失效，使用账号密码登录")

            try:
                username = wait.until(EC.visibility_of_element_located((By.NAME, 'login-field')))
                password = wait.until(EC.visibility_of_element_located((By.NAME, 'login-password')))
                login_button = wait.until(EC.visibility_of_element_located((By.XPATH,
                    '//*[@id="app"]/div[1]/div[1]/div/div[2]/fade/div/div/span/form/button')))
                username.send_keys(current_user)
                password.send_keys(current_pwd)

                # 关键：取消勾选 "7天免登录"（默认勾选会触发简化验证流程，导致验证码点选图片不下发）
                try:
                    remember_me = driver.find_element(By.ID, 'remember-me')
                    if remember_me.is_selected():
                        driver.execute_script("arguments[0].click();", remember_me)
                        logger_adapter.info("已取消勾选'7天免登录'，确保验证码图片正常下发")
                except Exception as e:
                    logger_adapter.debug(f"取消免登录勾选失败(忽略): {e}")

                login_button.click()

                # 登录页验证码为"软拦截"：账号密码正确时，即使不破解，
                # 腾讯验证码超时后也会自动放行、表单提交成功并跳转。
                # 在 GH headless 下 #slideBg 不可见，强行破解会让本地 OCR 白等 max(timeout,60)s 超时，
                # 因此这里不再破解登录页验证码，点登录后直接轮询等待跳转到登录成功态。
                logger_adapter.info("已点击登录，等待验证码软放行与页面跳转...")
                logged_in = False
                login_wait_end = time.time() + min(timeout, 30)
                while time.time() < login_wait_end:
                    try:
                        current = driver.current_url
                        if "/dashboard" in current or "/account" in current:
                            logged_in = True
                            break
                    except Exception:
                        pass
                    dismiss_modal_confirm(driver, 5)
                    time.sleep(2)
            except TimeoutException:
                logger_adapter.error("页面加载超时")
                screenshot_path = save_screenshot(driver, current_user, status="failure")
                return {
                    'status': False, 'msg': '页面加载超时', 'points': 0,
                    'username': masked_user,
                    'retries': retry_stats['count'], 'screenshot': screenshot_path,
                    'proxy': proxy, 'proxy_failed': proxy_failed
                }

            time.sleep(2)
            driver.switch_to.default_content()
            dismiss_modal_confirm(driver, timeout)

            if "/dashboard" in driver.current_url or "/account" in driver.current_url:
                logger_adapter.info("登录成功！")
                save_cookies(driver, current_user)
                driver.get("https://app.rainyun.com/account/reward/earn")
                time.sleep(2)
            else:
                logger_adapter.error(f"登录失败，当前页面: {driver.current_url}")
                screenshot_path = save_screenshot(driver, current_user, status="failure")
                return {
                    'status': False, 'msg': '登录失败', 'points': 0,
                    'username': masked_user,
                    'retries': retry_stats['count'], 'screenshot': screenshot_path,
                    'proxy': proxy, 'proxy_failed': proxy_failed
                }
        else:
            logger_adapter.info("Cookie 有效，免密登录成功！🎉")

        if "/account/reward/earn" not in driver.current_url:
            driver.get("https://app.rainyun.com/account/reward/earn")

        driver.implicitly_wait(5)
        time.sleep(1)
        dismiss_modal_confirm(driver, timeout)
        dismiss_modal_confirm(driver, timeout)

        # 徽章定位（新版 CSS 优先 + 旧版 XPath 兜底），并等到文字真正渲染出来。
        # 注意：这里必须容忍「文字暂时为空」，不能像旧代码那样把空串当成"已完成"。
        earn, btn_text = read_checkin_badge(driver, wait_seconds=15)

        # SPA 偶发把 /account/reward/earn 弹回 /dashboard，或 URL 对了但前端还没渲染出
        # 签到卡片（Cookie 刚注入、路由抢跑时实测出现过）。两种情况都重新导航一次再试，
        # 避免误报"签到按钮未找到"。
        for nav_retry in range(2):
            if earn is not None:
                break
            logger_adapter.warning(
                f"未找到签到徽章（当前页: {driver.current_url}），"
                f"重新导航积分页重试 ({nav_retry + 1}/2)..."
            )
            driver.get("https://app.rainyun.com/account/reward/earn")
            time.sleep(3)
            dismiss_modal_confirm(driver, timeout)
            earn, btn_text = read_checkin_badge(driver, wait_seconds=12)

        if earn is not None and not btn_text:
            logger_adapter.warning("每日签到徽章已出现但文字为空，将按可点击态处理")

        if earn is None:
            logger_adapter.error("无法找到每日签到按钮")
            body_text = ""
            try:
                body_text = driver.find_element(By.TAG_NAME, "body").text[:500]
                logger_adapter.error(f"页面可见文字（前500字）: {body_text}")
            except Exception:
                pass
            # 识别代理 SSL 中间人：headless Chrome 拒绝 MITM 证书 → 显示 "Your connection is not private"。
            # 此类失败必须标记 proxy_failed，否则重试会复用同一个坏代理 → 重复失败。
            ssl_blocked = _is_ssl_blocked_text(body_text)
            if ssl_blocked:
                proxy_failed = True
                logger_adapter.error("检测到代理 SSL 拦截（MITM），标记 proxy_failed 以便重试换代理")
            # 代理已配置但页面几乎空白：免费代理时通时断，验证阶段通过不代表浏览器会话可用，
            # 常见表现为 ERR_PROXY_CONNECTION_FAILED 后页面 JS 未渲染、body 无文字。
            # 有代理 + 页面空白 → 判定代理失效，标记 proxy_failed 让重试换新代理。
            if proxy and len(body_text.strip()) < 20:
                proxy_failed = True
                logger_adapter.error(
                    "检测到代理已配置但页面空白（body 无文字），疑似代理失效，标记 proxy_failed 以便重试换代理"
                )
            screenshot_path = save_screenshot(driver, current_user, status="failure")
            return {
                'status': False,
                'msg': '代理 SSL 拦截：页面无法加载' if ssl_blocked else '签到按钮未找到',
                'points': 0,
                'username': masked_user,
                'retries': retry_stats['count'], 'screenshot': screenshot_path,
                'proxy': proxy, 'proxy_failed': ssl_blocked or proxy_failed
            }

        # 签到前先读取积分
        points_before = 0
        try:
            points_raw_before = _read_points_text(driver)
            import re
            points_before = int(''.join(re.findall(r'\d+', points_raw_before))) if points_raw_before else 0
            logger_adapter.info(f"签到前积分: {points_before}")
        except Exception as e:
            logger_adapter.warning(f"读取签到前积分失败: {e}")

        # 是否为「可点击态」：新版文案是「去签到」，旧版是「领取奖励」。
        # 文字为空（渲染未完成）时也按可点击态尝试，宁可多打一次码，
        # 也不能像旧代码那样把空串当成"已签到"而白白跳过。
        is_actionable = (not btn_text) or any(t in btn_text for t in CHECKIN_ACTION_TEXTS)
        is_done = any(t in btn_text for t in CHECKIN_DONE_TEXTS)

        if is_done and not is_actionable:
            logger_adapter.info(f"今日已签到（按钮显示: {btn_text}）")
        elif not is_actionable:
            # 既不是可点击态也不是已完成态 —— 文案又变了，别静默跳过。
            logger_adapter.error(f"无法识别的签到按钮状态: [{btn_text}]，请更新 CHECKIN_ACTION_TEXTS/CHECKIN_DONE_TEXTS")
            screenshot_path = save_screenshot(driver, current_user, status="failure")
            return {
                'status': False, 'msg': f'未知签到按钮状态: {btn_text}', 'points': 0,
                'username': masked_user,
                'retries': retry_stats['count'], 'screenshot': screenshot_path,
                'proxy': proxy, 'proxy_failed': proxy_failed
            }
        else:
            logger_adapter.info(f"开始点击签到（按钮显示: {btn_text or '空'}）...")
            try:
                earn.click()
            except Exception as e:
                logger_adapter.warning(f"常规点击失败，改用 JS 点击: {e}")
                driver.execute_script("arguments[0].click();", earn)

            # 2026-11 改版：点「去签到」先弹奖励选择框，选完才下发验证码。
            # 旧版点「领取奖励」是直接下发验证码，所以这里必须先探测选择框。
            reward_label = select_checkin_reward(driver, logger_adapter, wait_seconds=12)

            captcha_timeout = max(timeout, 20)
            state = wait_captcha_or_modal(driver, captcha_timeout)
            if state == "captcha":
                logger_adapter.info("处理验证码")
                try:
                    captcha_iframe = wait.until(EC.visibility_of_element_located((By.CSS_SELECTOR, "iframe[id^='tcaptcha_iframe']")))
                    driver.switch_to.frame(captcha_iframe)
                    captcha_provider = get_captcha_provider()
                    captcha_provider.solve(driver, timeout, retry_stats, logger_adapter)
                finally:
                    driver.switch_to.default_content()
                driver.implicitly_wait(5)
            elif reward_label:
                # 选了奖励但没等到验证码：可能是免验证直接到账，也可能是选择框还开着。
                logger_adapter.info("已选择奖励但未触发验证码，等待结果...")
            else:
                logger_adapter.info("未触发验证码")

            time.sleep(3)
            retry_check = 0
            checkin_success = False
            btn_after = ""
            while retry_check < 5 and not checkin_success:
                # 主判据：徽章变「已完成」/「已领取」
                badge_after, btn_after = read_checkin_badge(driver, wait_seconds=3)
                if btn_after and any(t in btn_after for t in CHECKIN_DONE_TEXTS):
                    logger_adapter.info(f"签到验证通过，按钮文字变为: [{btn_after}]")
                    checkin_success = True
                    break

                # 兜底 1：签到弹窗自己报成功（新版文案「今日已领取 500 积分」）
                modal_status = read_checkin_modal_status(driver)
                if modal_status and any(k in modal_status for k in ("已领取", "已签到", "领取成功")):
                    logger_adapter.info(f"签到弹窗显示: [{modal_status}]，判定签到成功")
                    checkin_success = True
                    break

                # 兜底 2：徽章仍为空/未更新时，读「每日签到」这一整行文字。
                # 收窄到签到卡片内，避免命中页面上其它任务的「已完成」（2026-09-07 实测误判）。
                if not checkin_success:
                    try:
                        card = driver.find_element(
                            By.CSS_SELECTOR, ".daily-check-in-task"
                        )
                        card_text = (card.text or "").replace("\n", " ").strip()
                        if any(t in card_text for t in CHECKIN_DONE_TEXTS):
                            logger_adapter.info(
                                f"每日签到卡片内检测到已完成，签到验证通过 "
                                f"(卡片文字: [{card_text[:60]}])"
                            )
                            checkin_success = True
                            break
                        logger_adapter.debug(
                            f"每日签到卡片内未出现已完成，当前文字: [{card_text[:60]}]"
                        )
                    except Exception as e:
                        logger_adapter.debug(f"读取每日签到卡片失败: {e}")

                if not checkin_success:
                    logger_adapter.warning(
                        f"签到后状态未变（当前: [{btn_text} → {btn_after or '空'}]），"
                        f"等待重试 ({retry_check+1}/5)"
                    )
                    time.sleep(3)
                    retry_check += 1

            if not checkin_success:
                logger_adapter.error("签到验证失败：点击签到后按钮状态未改变")
                screenshot_path = save_screenshot(driver, current_user, status="failure")
                return {
                    'status': False, 'msg': '签到失败：验证码未正确处理或签到未生效', 'points': 0,
                    'username': masked_user,
                    'retries': retry_stats['count'], 'screenshot': screenshot_path,
                    'proxy': proxy, 'proxy_failed': proxy_failed
                }

        points_raw = _read_points_text(driver)
        import re
        current_points = int(''.join(re.findall(r'\d+', points_raw))) if points_raw else 0
        if not os.getenv('CI'):
            logger_adapter.info(f"当前剩余积分: {current_points} | 约为 {current_points / 2000:.2f} 元")

        # 判断是"今日已签到"还是"本次签到成功"
        # 只要本次真的走了点击+验证码流程，就是"签到成功"；只有进门时
        # 徽章就已经是已完成态、根本没点，才算"今日已签到"。
        if not is_actionable:
            logger_adapter.info("今日已签到，无需重复签到")
            screenshot_path = save_screenshot(driver, current_user, status="success")
            return {
                'status': True,
                'msg': '今日已签到',
                'points': current_points,
                'username': masked_user,
                'retries': retry_stats['count'],
                'screenshot': screenshot_path,
                'proxy': proxy, 'proxy_failed': proxy_failed
            }

        # 签到后积分验证：只有领「积分」时才该涨分。
        # 领「抽奖券」的模式下积分不动是正常的，此时以徽章变「已完成」为准。
        picked_points_reward = ("积分" in (reward_label or "")) or (reward_label is None)
        if picked_points_reward and points_before > 0 and current_points <= points_before:
            logger_adapter.warning(f"签到后积分未增加（签到前: {points_before}, 签到后: {current_points}），签到可能失败")
            screenshot_path = save_screenshot(driver, current_user, status="failure")
            return {
                'status': False,
                'msg': '签到失败：积分未增加',
                'points': current_points,
                'username': masked_user,
                'retries': retry_stats['count'],
                'screenshot': screenshot_path,
                'proxy': proxy, 'proxy_failed': proxy_failed
            }

        if picked_points_reward:
            logger_adapter.info(f"签到成功，积分从 {points_before} 增加到 {current_points}")
        else:
            logger_adapter.info(f"签到成功，已领取 {reward_label}，当前积分: {current_points}")
        screenshot_path = save_screenshot(driver, current_user, status="success")
        return {
            'status': True,
            'msg': '签到成功',
            'points': current_points,
            'username': masked_user,
            'retries': retry_stats['count'],
            'screenshot': screenshot_path,
            'proxy': proxy, 'proxy_failed': proxy_failed
        }

    except Exception as e:
        error_msg = str(e)
        # 判断异常是否由代理引起（ERR_PROXY_CONNECTION_FAILED、renderer 超时等）
        is_proxy_error = any(kw in error_msg for kw in (
            "ERR_PROXY", "ERR_INTERNET_DISCONNECTED", "ERR_NAME_NOT_RESOLVED",
            "ERR_TIMED_OUT", "ERR_CONNECTION", "ERR_CERT", "ERR_SSL",
            "Timed out receiving message from renderer"
        ))
        # 代理环境下，元素找不到通常是代理过慢导致页面 JS 未完整渲染
        if proxy and not is_proxy_error and "no such element" in error_msg.lower():
            is_proxy_error = True
        logger_adapter.error(f"签到任务执行失败: {e}")
        import traceback
        logger_adapter.error(f"详细错误信息: {traceback.format_exc()}")
        screenshot_path = None
        if driver is not None:
            screenshot_path = save_screenshot(driver, current_user, status="failure")
        return {
            'status': False,
            'msg': f'执行异常: {str(e)[:50]}...',
            'points': 0,
            'username': masked_user,
            'retries': retry_stats['count'],
            'screenshot': screenshot_path,
            'proxy': proxy, 'proxy_failed': is_proxy_error
        }
    finally:
        if driver is not None:
            try:
                logger_adapter.info("正在关闭 WebDriver...")

                try:
                    driver.quit()
                    logger_adapter.info("WebDriver 已安全关闭")
                except Exception as e:
                    logger_adapter.error(f"关闭 WebDriver 时出错: {e}")

                time.sleep(1)

                try:
                    if hasattr(driver, 'service') and driver.service.process:
                        process = driver.service.process
                        pid = process.pid

                        if os.name == 'posix' and pid:
                            try:
                                logger_adapter.info(f"正在清理 PID {pid} 的衍生进程...")
                                # 按 PID 树精确清理，绝不使用 -f 模糊匹配：
                                # -f 会误伤命令行含该模式的无关进程甚至自身进程链
                                # （2026-09-08 曾导致 Actions step 挂死 40+ 分钟）。
                                #
                                # 只 pkill -P <chromedriver_pid> 是不够的：那只能杀掉
                                # chrome 主进程，而 renderer/gpu/zygote 等 --type= 子进程
                                # 是 chrome 的孙进程，杀不到。这些残留会继续持有
                                # Actions step 的 stdout 管道，使 runner 永远等不到
                                # 管道关闭 —— 表现就是「脚本已跑完但 step 挂死 50 分钟」。
                                # 因此这里按整个进程树精确回收：先叶后根，逐级 kill。
                                _kill_process_tree(pid, logger_adapter)
                            except Exception:
                                pass

                        if process.poll() is None:
                            process.terminate()
                            try:
                                process.wait(timeout=2)
                            except subprocess.TimeoutExpired:
                                process.kill()
                                process.wait()
                            logger_adapter.info(f"已终止 ChromeDriver 进程 (PID: {pid})")
                except Exception as e:
                    logger_adapter.debug(f"清理 ChromeDriver 进程时出错: {e}")

            except Exception as e:
                logger_adapter.error(f"WebDriver 清理过程出现异常: {e}")

        try:
            unload_selenium_modules()
            logger.debug("已卸载Selenium模块")
        except:
            pass


def run_all_accounts():
    """执行所有账号的签到任务"""
    import concurrent.futures

    max_retries = int(os.getenv("CHECKIN_MAX_RETRIES", "2"))
    max_workers = int(os.getenv("MAX_WORKERS", "3"))
    stagger_delay = int(os.getenv("MAX_DELAY", "15"))

    accounts = parse_accounts()
    results = {}

    for i, (username, password) in enumerate(accounts):
        results[username] = {
            'password': password,
            'result': None,
            'retry_count': 0,
            'index': i + 1
        }

    pending_accounts = list(accounts)
    current_attempt = 0

    while pending_accounts and current_attempt <= max_retries:
        if current_attempt == 0:
            logger.info(f"========== 开始执行签到任务（共 {len(pending_accounts)} 个账号，并发数: {max_workers}） ==========")
        else:
            logger.info(f"========== 第 {current_attempt} 次重试（共 {len(pending_accounts)} 个失败账号） ==========")

        failed_accounts = []
        future_to_account = {}

        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
            for i, (username, password) in enumerate(pending_accounts):
                if i > 0 and stagger_delay > 0:
                    lower_bound = 5
                    upper_bound = max(5, stagger_delay)
                    actual_delay = random.randint(lower_bound, upper_bound)
                    logger.info(f"随机等待 {actual_delay} 秒后启动下一个账号任务...")
                    time.sleep(actual_delay)

                account_idx = results[username]['index']
                retry_info = f"（第 {results[username]['retry_count'] + 1} 次尝试）" if results[username]['retry_count'] > 0 else ""
                logger.info(f"========== 启动账号 {account_idx}/{len(accounts)} {retry_info} ==========")

                # 本机直连，无需代理，重试时直接重新执行即可
                future = executor.submit(run_checkin, username, password)
                future_to_account[future] = username

            for future in concurrent.futures.as_completed(future_to_account):
                username = future_to_account[future]
                account_idx = results[username]['index']

                try:
                    result = future.result()
                    results[username]['result'] = result

                    if result['status']:
                        logger.info(f"✅ 账号 {account_idx} 签到成功")
                    else:
                        logger.error(f"❌ 账号 {account_idx} 签到失败: {result['msg']}")
                        results[username]['retry_count'] += 1
                        if results[username]['retry_count'] <= max_retries:
                            failed_accounts.append((username, results[username]['password']))
                except Exception as e:
                    logger.error(f"❌ 账号 {account_idx} 执行异常: {e}")
                    results[username]['retry_count'] += 1
                    if results[username]['retry_count'] <= max_retries:
                        failed_accounts.append((username, results[username]['password']))

        pending_accounts = failed_accounts
        current_attempt += 1

        if pending_accounts:
            retry_wait = 60
            logger.info(f"等待 {retry_wait} 秒后开始重试 {len(pending_accounts)} 个失败账号...")
            time.sleep(retry_wait)

    final_results = [results[username]['result'] for username, _ in accounts]
    success_count = len([r for r in final_results if r and r['status'] and r.get('msg') != '今日已签到'])
    already_checked_in_count = len([r for r in final_results if r and r['status'] and r.get('msg') == '今日已签到'])

    retry_accounts = [(username, results[username]['retry_count']) for username, _ in accounts if results[username]['retry_count'] > 0]
    if retry_accounts:
        logger.info(f"重试统计: {len(retry_accounts)} 个账号进行了重试")
        for username, count in retry_accounts:
            masked_user = f"{username[:3]}***{username[-3:] if len(username) > 6 else username}"
            final_status = "成功" if results[username]['result'] and results[username]['result']['status'] else "失败"
            logger.info(f"  - {masked_user}: 重试 {count} 次, 最终{final_status}")

    if accounts:
        from rainyun.notifications import DingTalkProvider, EmailProvider, NotificationManager, PushPlusProvider, WXPusherProvider

        notification_manager = NotificationManager()

        push_token = os.getenv("PUSHPLUS_TOKEN")
        if push_token:
            logger.info("Configuring PushPlus provider...")
            notification_manager.add_provider(PushPlusProvider(push_token))

        wx_app_token = os.getenv("WXPUSHER_APP_TOKEN")
        wx_uids = os.getenv("WXPUSHER_UIDS")
        wx_topics = os.getenv("WXPUSHER_TOPIC_IDS")
        if wx_app_token and (wx_uids or wx_topics):
            logger.info("Configuring WXPusher provider...")
            notification_manager.add_provider(WXPusherProvider(wx_app_token, wx_uids, wx_topics))

        dingtalk_token = os.getenv("DINGTALK_ACCESS_TOKEN")
        dingtalk_secret = os.getenv("DINGTALK_SECRET")
        if dingtalk_token:
            logger.info("Configuring DingTalk provider...")
            notification_manager.add_provider(DingTalkProvider(dingtalk_token, dingtalk_secret))

        smtp_host = os.getenv("SMTP_HOST")
        smtp_port = os.getenv("SMTP_PORT")
        smtp_user = os.getenv("SMTP_USER")
        smtp_pass = os.getenv("SMTP_PASS")
        smtp_to = os.getenv("SMTP_TO")

        if smtp_host and smtp_port and smtp_user and smtp_pass:
            if not smtp_to and accounts:
                first_account = accounts[0][0]
                if '@' in first_account:
                    smtp_to = first_account
                    logger.info(f"配置提示: 未填写 SMTP_TO，将使用第一个雨云账号 ({smtp_to}) 作为收件人")

            if smtp_to:
                logger.info("Configuring Email provider...")
                notification_manager.add_provider(EmailProvider(smtp_host, smtp_port, smtp_user, smtp_pass, smtp_to))

        if notification_manager.providers:
            logger.info("正在生成详细推送报告...")

            # 先把今日结果写入 stats/，这样月统计能包含今天
            save_daily_record(final_results)

            screenshot_mode = os.getenv("SCREENSHOT_MODE", "failed_only").strip().lower()
            if screenshot_mode not in ('all', 'failed_only', 'none'):
                logger.warning(f"无效的 SCREENSHOT_MODE '{screenshot_mode}'，使用默认值 'failed_only'")
                screenshot_mode = 'failed_only'
            logger.info(f"截图策略: {screenshot_mode}")

            context = {
                'html_email':        generate_html_report(final_results, screenshot_mode='all'),
                'html_full':         generate_html_report(final_results, screenshot_mode=screenshot_mode),
                'html_lite':         generate_html_report(final_results, screenshot_mode='none'),
                'markdown_full':     generate_markdown_report(final_results, compact=False),
                'markdown_lite':     generate_markdown_report(final_results, compact=True),
                'summary_html':      generate_summary_report(final_results, fmt='html'),
                'summary_markdown':  generate_summary_report(final_results, fmt='markdown'),
            }

            for key, content in context.items():
                byte_size = len(content.encode('utf-8'))
                logger.info(f"内容版本 {key}: {byte_size} bytes ({byte_size/1024:.1f} KB)")

            title = f"雨云签到: {success_count}成功 {already_checked_in_count}已签到 {len(accounts)-success_count-already_checked_in_count}失败"
            notification_manager.send_all(title, context)

    logger.info("任务完成，执行最终清理...")
    from rainyun.config import cleanup_zombie_processes
    cleanup_zombie_processes()

    return success_count > 0 or already_checked_in_count > 0


def scheduled_checkin():
    """定时任务包装器"""
    logger.info(f"定时任务触发 - {now_local().strftime('%Y-%m-%d %H:%M:%S')}")
    success = run_all_accounts()

    if success:
        logger.info("定时签到任务执行成功！")
    else:
        logger.error("定时签到任务执行失败！")

    logger.info("定时任务完成，查看下次执行安排...")
    time.sleep(1)

    schedule_time = os.getenv("SCHEDULE_TIME", "08:00")
    current_time = now_local()
    next_run = current_time.replace(
        hour=int(schedule_time.split(':')[0]),
        minute=int(schedule_time.split(':')[1]),
        second=0,
        microsecond=0
    )

    if next_run <= current_time:
        next_run += timedelta(days=1)

    logger.info(f"✅ 程序继续运行，下次执行时间: {next_run.strftime('%Y-%m-%d %H:%M:%S')}")
    time_diff = next_run - current_time
    hours, remainder = divmod(time_diff.total_seconds(), 3600)
    minutes, _ = divmod(remainder, 60)
    logger.info(f"距离下次执行还有: {int(hours)}小时{int(minutes)}分钟")

    return success


# ---------------------------------------------------------------------------
# 纯请求版（rainyun/checkin.py）的登录兜底：只做登录并导出 cookie，不签到。
#
# 为什么保留浏览器：雨云登录页有腾讯 tcaptcha，且是「软拦截」——账号密码
# 正确时即使不破解验证码，超时后也会放行。纯请求要稳定过这个验证码成本很高，
# 而登录一天最多发生一次，用浏览器最划算。
# ---------------------------------------------------------------------------

def selenium_login_cookies(username, password, user_agent=None, timeout=90):
    """用 Selenium 完成账号密码登录，返回 cookie 列表（供纯请求客户端使用）。

    :raises RuntimeError: 登录失败
    """
    import logging as _logging

    log = _logging.getLogger(__name__)
    from rainyun.browser import init_selenium
    from rainyun.config import import_selenium_modules

    modules = import_selenium_modules()
    By = modules["By"]
    EC = modules["EC"]
    WebDriverWait = modules["WebDriverWait"]
    TimeoutException = modules["TimeoutException"]

    # 复用旧版对"代理/网络类异常"的判断，避免坏网络被误判为登录失败
    driver = None
    try:
        log.info("[%s] 启动浏览器进行登录...", username[:3] + "***")
        driver = init_selenium(username, proxy=None)
        wait = WebDriverWait(driver, min(timeout, 30))

        driver.get("https://app.rainyun.com/account/reward/earn")
        time.sleep(2)
        if "/auth/login" not in driver.current_url:
            # 已经有登录态（cookie 仍在 driver 里），直接导出
            log.info("浏览器里已是登录态，直接导出 Cookie")
            return driver.get_cookies()

        wait.until(EC.visibility_of_element_located((By.NAME, "login-field")))
        user_el = driver.find_element(By.NAME, "login-field")
        pwd_el = driver.find_element(By.NAME, "login-password")
        user_el.send_keys(username)
        pwd_el.send_keys(password)

        # 取消「7 天免登录」，否则会走简化流程导致验证码不下发
        try:
            remember = driver.find_element(By.ID, "remember-me")
            if remember.is_selected():
                driver.execute_script("arguments[0].click();", remember)
        except Exception:
            pass

        login_button = wait.until(
            EC.element_to_be_clickable(
                (
                    By.XPATH,
                    '//*[@id="app"]/div[1]/div[1]/div/div[2]/fade/div/div/span/form/button',
                )
            )
        )
        login_button.click()
        log.info("已提交账号密码，等待验证码软放行与跳转...")

        deadline = time.time() + min(timeout, 45)
        ok = False
        while time.time() < deadline:
            url = driver.current_url
            if "/dashboard" in url or "/account" in url:
                ok = True
                break
            try:
                dismiss_modal_confirm(driver, 5)
            except Exception:
                pass
            time.sleep(2)

        if not ok:
            raise RuntimeError(f"登录失败，当前页面: {driver.current_url}")

        time.sleep(2)
        cookies = driver.get_cookies()
        if not cookies:
            raise RuntimeError("登录成功但未取到 Cookie")
        log.info("登录成功，已导出 %d 条 Cookie", len(cookies))
        return cookies
    finally:
        if driver is not None:
            try:
                driver.quit()
            except Exception:
                pass
