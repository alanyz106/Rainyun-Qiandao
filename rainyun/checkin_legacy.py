"""浏览器登录兜底（仅在纯请求登录失败且显式开启时才用）。

历史背景
--------
本项目原本是 Selenium 全自动签到：开浏览器 → 点签到按钮 → 过腾讯 tcaptcha
→ 读积分。2026-11-27 起签到改为纯 HTTP（`rainyun/checkin.py`），登录也改成
纯请求（`rainyun/login.py` 借助 `rainyun/cap` 本地解 CapCaptcha），
旧的那整套页面操作逻辑已经没有调用方，已删除（约 1000 行）。

本模块只保留一个能力：`selenium_login_cookies()` —— 用真浏览器过登录页，
作为纯请求登录的**最后兜底**。触发条件是同时满足：
  1. `rainyun/checkin.py::relogin()` 里纯请求登录抛异常
  2. 环境变量 `LOGIN_ALLOW_BROWSER=1`

为什么兜底还留着：登录页验证码是"软拦截"（账号密码正确时即使不破解，
超时后也会放行跳转），真到纯请求彻底过不去时，用浏览器点一下最省事。
但正常情况**不应该**走到这里——走到这里说明 Cap 求解或接口出了变化。

注意：本机内存只有 1.8G，Chrome 要吃掉 500M+，务必串行，绝不并发开浏览器。
"""

import logging
import time

from rainyun.config import import_selenium_modules

logger = logging.getLogger(__name__)


def dismiss_modal_confirm(driver, timeout=5):
    """关掉雨云那些「确认」弹窗（登录后偶尔会弹）。"""
    modules = import_selenium_modules()
    WebDriverWait = modules["WebDriverWait"]
    EC = modules["EC"]
    By = modules["By"]
    TimeoutException = modules["TimeoutException"]

    wait = WebDriverWait(driver, min(timeout, 5))
    try:
        confirm = wait.until(
            EC.element_to_be_clickable(
                (
                    By.XPATH,
                    "//footer[contains(@id,'modal') and contains(@id,'footer')]"
                    "//button[contains(normalize-space(.), '确认')]",
                )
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
            confirm = driver.find_element(
                By.XPATH,
                "//button[contains(normalize-space(.), '确认') and contains(@class,'btn')]",
            )
            driver.execute_script("arguments[0].click();", confirm)
            logger.info("已关闭弹窗：确认")
            time.sleep(0.5)
            return True
        except Exception:
            return False


def selenium_login_cookies(username, password, user_agent=None, timeout=90):
    """用 Selenium 完成账号密码登录，返回 cookie 列表。

    登录页验证码是软拦截：账号密码正确时，即使不点验证码，
    超时后表单也会提交成功并跳转，因此这里不做验证码破解。

    :raises RuntimeError: 登录失败
    """
    from rainyun.browser import init_selenium

    modules = import_selenium_modules()
    By = modules["By"]
    EC = modules["EC"]
    WebDriverWait = modules["WebDriverWait"]

    masked = username[:3] + "***"
    driver = None
    try:
        logger.info("[%s] 启动浏览器进行登录（兜底路径）...", masked)
        driver = init_selenium(username, proxy=None)
        wait = WebDriverWait(driver, min(timeout, 30))

        driver.get("https://app.rainyun.com/account/reward/earn")
        time.sleep(2)
        if "/auth/login" not in driver.current_url:
            logger.info("浏览器里已是登录态，直接导出 Cookie")
            return driver.get_cookies()

        wait.until(EC.visibility_of_element_located((By.NAME, "login-field")))
        driver.find_element(By.NAME, "login-field").send_keys(username)
        driver.find_element(By.NAME, "login-password").send_keys(password)

        # 取消「7 天免登录」，否则会走简化流程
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
        logger.info("已提交账号密码，等待验证码软放行与跳转...")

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
        logger.info("登录成功，已导出 %d 条 Cookie", len(cookies))
        return cookies
    finally:
        if driver is not None:
            try:
                driver.quit()
            except Exception:
                pass
