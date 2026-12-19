"""Playwright 持久化浏览器执行层（登录态检查、自动领券、批量加购与安全边界控制）。

安全与合规边界：
1. 绝不存储账号密码，仅复用本地 `.browser_data` 持久化目录维护登录态；
2. 遇到任何滑块、图形验证码或人机挑战时立即停止自动化操作并返回 `needs_manual_verification`，绝不尝试破解或绕过；
3. 最高写权限严格止步于“加入购物车”，绝不触碰订单提交或支付结算接口。
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import random
import re
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from playwright.async_api import BrowserContext, Page, async_playwright
from playwright.async_api import Error as PlaywrightError

CART_DISPLAY_URL = "https://cart.szlcsc.com/cart/display.html"
COUPON_CENTER_PAGE_URL = "https://www.szlcsc.com/huodong.html"
COUPON_LIST_API_URL = "https://activity.szlcsc.com/activity/coupon"
COUPON_CLAIM_API_PREFIX = "https://activity.szlcsc.com/getCoupon/"
LOGIN_ENTRY_URL = (
    "https://passport.jlc.com/login?appId=LCSC_PC"
    "&redirectUrl=https%3A%2F%2Fwww.szlcsc.com%2Fhuodong.html"
)

_CAPTCHA_SELECTORS: tuple[str, ...] = (
    "#nc_1_wrapper",
    ".nc-container",
    ".geetest_panel_box",
    ".aliyunCaptcha-sliding-slider",
    "iframe[src*='captcha']",
    "iframe[src*='punish']",
)

_CAPTCHA_KEYWORDS: tuple[str, ...] = (
    "拖动下方滑块",
    "滑动完成验证",
    "请完成安全验证",
    "人机验证",
    "安全验证",
)

_XVFB_LOCK = threading.Lock()
_GREETING_NAME_RE = re.compile(r"您好[，,]\s*([^\s\n|｜/]{2,40})")
_CUSTOMER_CODE_RE = re.compile(r"\b(\d{4,10}[A-Z])\b")


def _extract_lcsc_account_name(top_text: str) -> str:
    """从立创商城顶部导航栏文本中提取当前登录账号名或客户编号（仅展示标识，不含敏感凭据）。"""
    snippet = (top_text or "")[:500]
    m_code = _CUSTOMER_CODE_RE.search(snippet)
    if m_code:
        return m_code.group(1)
    m_greet = _GREETING_NAME_RE.search(snippet)
    if m_greet:
        candidate = m_greet.group(1).strip()
        if candidate and not any(bad in candidate for bad in ("请登录", "登录", "免费注册")):
            return candidate[:48]
    return ""


class _VirtualDisplay:
    """在无 DISPLAY 的 Linux 环境下按需托管 Xvfb 虚拟显示器（避免立创 CDN 对 HeadlessChrome 返回 567）。"""

    def __init__(self) -> None:
        self.proc: subprocess.Popen[bytes] | None = None
        self.display: str | None = None

    def start_if_needed(self, headless: bool) -> tuple[dict[str, str], bool]:
        """返回传递给浏览器的环境变量字典，以及当前是否使用了虚拟无头显示。"""
        env = dict(os.environ)
        if headless or not sys.platform.startswith("linux") or env.get("DISPLAY"):
            return env, False

        xvfb_bin = shutil.which("Xvfb")
        if not xvfb_bin:
            return env, False

        for disp_num in range(99, 135):
            with _XVFB_LOCK:
                lock_file = Path(f"/tmp/.X{disp_num}-lock")
                sock_file = Path(f"/tmp/.X11-unix/X{disp_num}")
                if lock_file.exists() or sock_file.exists():
                    continue
                proc = subprocess.Popen(
                    [
                        xvfb_bin,
                        f":{disp_num}",
                        "-screen",
                        "0",
                        "1440x900x24",
                        "-nolisten",
                        "tcp",
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    if proc.poll() is not None:
                        break
                    if sock_file.exists():
                        self.proc = proc
                        self.display = f":{disp_num}"
                        env["DISPLAY"] = self.display
                        return env, True
                    time.sleep(0.05)
                with contextlib.suppress(OSError):
                    proc.terminate()
                    proc.wait(timeout=1.0)

        return env, False

    def stop(self) -> None:
        if self.proc is not None:
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                self.proc.terminate()
                self.proc.wait(timeout=2.0)
            if self.proc.poll() is None:
                with contextlib.suppress(OSError):
                    self.proc.kill()
            self.proc = None
            self.display = None


def _clean_stale_singleton_lock(user_data_dir: Path) -> None:
    """若持久化目录遗留了已退出进程的失效 SingletonLock 符号链接，则安全清理。"""
    lock_path = user_data_dir / "SingletonLock"
    if not lock_path.is_symlink():
        return
    try:
        target = os.readlink(lock_path)
    except OSError:
        return
    # Chromium SingletonLock 目标格式通常为 "hostname-pid"
    if "-" not in target:
        return
    _, pid_str = target.rsplit("-", 1)
    if not pid_str.isdigit():
        return
    pid = int(pid_str)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        with contextlib.suppress(OSError):
            lock_path.unlink()
    except PermissionError:
        # 进程存在但无信号权限，切勿删除锁
        pass


async def detect_captcha_gate(page: Page) -> str | None:
    """检测当前页面是否弹出了验证码或人机验证（仅只读检测，绝不触碰或尝试绕过）。"""
    url_low = page.url.lower()
    if "captcha" in url_low or "punish" in url_low:
        return "页面跳转至安全验证页"

    for sel in _CAPTCHA_SELECTORS:
        try:
            loc = page.locator(sel).first
            if await loc.count() > 0 and await loc.is_visible():
                return f"检测到安全验证组件 ({sel})"
        except PlaywrightError:
            continue

    with contextlib.suppress(PlaywrightError):
        body_snippet = (await page.locator("body").inner_text(timeout=2000))[:1500]
        for kw in _CAPTCHA_KEYWORDS:
            if kw in body_snippet:
                return f"检测到安全验证提示（{kw}）"
    return None


async def _wait_for_sso_ready(ctx: BrowserContext, page: Page) -> None:
    """若持久化目录中存在嘉立创 CAS 通行证 Cookie（如 tgc / customer_info），等待前端 CAS SDK 完成跨子域单点登录水合。"""
    with contextlib.suppress(PlaywrightError):
        cookies = await ctx.cookies()
        cookie_names = {c.get("name") for c in cookies}
        has_sso_cookie = bool(
            cookie_names & {"tgc", "customer_info", "PROD-JLC-CAS-SID", "customer_auto_login_info"}
        )
        if not has_sso_cookie:
            await page.wait_for_timeout(1200)
            return

    with contextlib.suppress(PlaywrightError):
        await page.wait_for_load_state("networkidle", timeout=12000)

    # 最多再轮询 6 秒等待顶部导航栏“免费注册”消失（Next.js SSR 水合完成）
    deadline = time.monotonic() + 6.0
    while time.monotonic() < deadline:
        try:
            top_text = (await page.locator("body").inner_text(timeout=2000))[:400]
            if "免费注册" not in top_text:
                break
        except PlaywrightError:
            pass
        await page.wait_for_timeout(500)


async def inspect_page_login_state(page: Page) -> dict[str, Any]:
    """在已打开的立创商城页面中检测当前持久化上下文是否处于已登录状态。"""
    url_low = page.url.lower()
    if "passport.jlc.com/login" in url_low or "/login.html" in url_low:
        return {"logged_in": False, "reason": "当前位于登录页面"}

    try:
        top_text = (await page.locator("body").inner_text(timeout=3000))[:500]
    except PlaywrightError:
        top_text = ""

    # 未登录时立创顶部导航栏固定包含 "您好，请" + "登录" + "免费注册"
    if "您好，请" in top_text and "免费注册" in top_text:
        return {"logged_in": False, "reason": "顶部导航栏显示未登录（您好，请登录）"}

    # 进一步通过同源轻量接口确认登录态与购物车商品数
    probe = await page.evaluate(
        """async () => {
            try {
                const resp = await fetch("https://activity.szlcsc.com/phone/product/coupon?productId=343460", {
                    method: "GET",
                    credentials: "include",
                    headers: {"Accept": "application/json, text/plain, */*"}
                });
                if (!resp.ok) return {ok: false, status: resp.status};
                const data = await resp.json();
                const loginStatus = data && data.result ? data.result.loginStatus : null;
                return {ok: true, loginStatus};
            } catch (err) {
                return {ok: false, error: String(err)};
            }
        }"""
    )
    account_name = _extract_lcsc_account_name(top_text)

    if isinstance(probe, dict) and probe.get("ok"):
        login_status = probe.get("loginStatus")
        if login_status in ("yes", True, 1, "1"):
            return {"logged_in": True, "reason": "立创会话已登录", "account_name": account_name}
        if login_status in ("no", False, 0, "0"):
            return {"logged_in": False, "reason": "立创接口返回 loginStatus=no", "account_name": ""}

    # 若顶部既没有“免费注册”且包含“退出”或客编特征，视为已登录
    if "退出" in top_text and "免费注册" not in top_text:
        return {
            "logged_in": True,
            "reason": "顶部导航栏检测到已登录账号信息",
            "account_name": account_name,
        }

    return {"logged_in": False, "reason": "未检测到有效立创商城登录 Cookie", "account_name": ""}


class LCSCBrowserExecutor:
    """立创商城 Playwright 持久化上下文管理器与写操作执行器。"""

    def __init__(
        self,
        browser_data_dir: Path,
        headless: bool = False,
        request_delay_sec: float = 1.0,
        account_id: str = "default",
    ) -> None:
        self.browser_data_dir = browser_data_dir
        self.headless = headless
        self.request_delay_sec = max(0.0, request_delay_sec)
        self.account_id = account_id
        self._lock = asyncio.Lock()

    async def _throttled_sleep(self) -> None:
        if self.request_delay_sec <= 0:
            return
        jitter = random.uniform(0.15, 0.55)
        await asyncio.sleep(self.request_delay_sec + jitter)

    @contextlib.asynccontextmanager
    async def _open_context(self) -> AsyncIterator[tuple[BrowserContext, Page, bool]]:
        """串行打开持久化 Chromium 上下文，并在退出时安全刷盘关闭。"""
        async with self._lock:
            self.browser_data_dir.mkdir(parents=True, exist_ok=True)
            _clean_stale_singleton_lock(self.browser_data_dir)
            vdisp = _VirtualDisplay()
            env, used_virtual_display = vdisp.start_if_needed(self.headless)
            try:
                async with async_playwright() as pw:
                    ctx = await pw.chromium.launch_persistent_context(
                        str(self.browser_data_dir),
                        headless=self.headless,
                        viewport={"width": 1440, "height": 900},
                        locale="zh-CN",
                        env=env,
                        args=["--disable-blink-features=AutomationControlled"],
                    )
                    try:
                        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
                        yield ctx, page, used_virtual_display
                    finally:
                        await ctx.close()
            finally:
                vdisp.stop()

    def _login_guidance(self, used_virtual_display: bool) -> str:
        if used_virtual_display or self.headless:
            return (
                f"当前浏览器运行在无桌面/虚拟显示环境（账号：{self.account_id}，目录：{self.browser_data_dir}）。"
                f"可通过 import_account_cookies(account={self.account_id!r}, cookies_json=...) 导入该账号的浏览器 Cookie，"
                "或在桌面环境扫码登录后将对应目录同步至服务器。"
            )
        return (
            f"请调用 check_browser_session(account={self.account_id!r}, open_login_page=True, wait_seconds=120) "
            f"在弹出的浏览器窗口中完成立创商城登录（登录态将自动保存至 {self.browser_data_dir}）。"
        )

    async def import_cookies(
        self,
        cookies: list[dict[str, Any]],
        *,
        verify_login: bool = True,
    ) -> dict[str, Any]:
        """向当前账号的持久化浏览器上下文导入 Cookie，并可选立即验证立创商城登录态。"""
        domains = sorted({str(c.get("domain") or "") for c in cookies if c.get("domain")})
        async with self._open_context() as (ctx, page, used_vdisp):
            await ctx.add_cookies(cookies)  # type: ignore[arg-type]

            if not verify_login:
                return {
                    "status": "imported",
                    "logged_in": None,
                    "imported_count": len(cookies),
                    "domains": domains,
                    "used_virtual_display": used_vdisp,
                    "browser_data_dir": str(self.browser_data_dir),
                    "account_name": "",
                    "message": f"已向账号 {self.account_id} 导入 {len(cookies)} 条 Cookie（未执行在线验证）。",
                }

            await page.goto(
                COUPON_CENTER_PAGE_URL,
                wait_until="domcontentloaded",
                timeout=30000,
            )
            await _wait_for_sso_ready(ctx, page)

            captcha_reason = await detect_captcha_gate(page)
            if captcha_reason:
                return {
                    "status": "needs_manual_verification",
                    "logged_in": False,
                    "imported_count": len(cookies),
                    "domains": domains,
                    "used_virtual_display": used_vdisp,
                    "browser_data_dir": str(self.browser_data_dir),
                    "account_name": "",
                    "message": (
                        f"已导入 {len(cookies)} 条 Cookie，但验证登录态时{captcha_reason}，"
                        "已按安全规范停止自动操作。"
                    ),
                }

            state = await inspect_page_login_state(page)
            logged_in = bool(state.get("logged_in"))
            account_name = str(state.get("account_name") or "")
            return {
                "status": "logged_in" if logged_in else "not_logged_in",
                "logged_in": logged_in,
                "imported_count": len(cookies),
                "domains": domains,
                "used_virtual_display": used_vdisp,
                "browser_data_dir": str(self.browser_data_dir),
                "account_name": account_name,
                "reason": state.get("reason", ""),
                "message": (
                    f"已成功为账号 {self.account_id} 导入 {len(cookies)} 条 Cookie，立创商城登录态验证有效"
                    + (f"（账号标识：{account_name}）" if account_name else "")
                    + "。"
                    if logged_in
                    else (
                        f"已导入 {len(cookies)} 条 Cookie，但立创商城仍显示未登录（{state.get('reason', '')}）。"
                        "请确认同时导出了 szlcsc.com 与 passport.jlc.com / .jlc.com 域名下的有效登录 Cookie。"
                    )
                ),
            }

    async def check_session(
        self,
        *,
        open_login_page: bool = False,
        wait_seconds: int = 0,
    ) -> dict[str, Any]:
        """检查立创商城登录态；可选在桌面有头模式下打开登录页等待用户人工扫码登录。"""
        async with self._open_context() as (ctx, page, used_vdisp):
            await page.goto(
                COUPON_CENTER_PAGE_URL,
                wait_until="domcontentloaded",
                timeout=30000,
            )
            await _wait_for_sso_ready(ctx, page)

            captcha_reason = await detect_captcha_gate(page)
            if captcha_reason:
                return {
                    "status": "needs_manual_verification",
                    "logged_in": False,
                    "used_virtual_display": used_vdisp,
                    "browser_data_dir": str(self.browser_data_dir),
                    "message": f"{captcha_reason}，已停止自动操作，请在有头浏览器窗口人工完成验证。",
                }

            state = await inspect_page_login_state(page)
            if state["logged_in"]:
                return {
                    "status": "logged_in",
                    "logged_in": True,
                    "account_name": str(state.get("account_name") or ""),
                    "used_virtual_display": used_vdisp,
                    "browser_data_dir": str(self.browser_data_dir),
                    "message": "立创商城持久化登录态有效，可直接执行自动领券与批量加购。",
                }

            if open_login_page:
                await page.goto(LOGIN_ENTRY_URL, wait_until="domcontentloaded", timeout=30000)
                max_wait = min(max(0, wait_seconds), 300)
                if max_wait > 0 and not used_vdisp and not self.headless:
                    deadline = time.monotonic() + max_wait
                    while time.monotonic() < deadline:
                        await page.wait_for_timeout(2000)
                        if "szlcsc.com" in page.url and "passport.jlc.com" not in page.url:
                            recheck = await inspect_page_login_state(page)
                            if recheck["logged_in"]:
                                return {
                                    "status": "logged_in",
                                    "logged_in": True,
                                    "account_name": str(recheck.get("account_name") or ""),
                                    "used_virtual_display": used_vdisp,
                                    "browser_data_dir": str(self.browser_data_dir),
                                    "message": "人工登录已完成，登录态已持久化保存。",
                                }

            return {
                "status": "not_logged_in",
                "logged_in": False,
                "used_virtual_display": used_vdisp,
                "browser_data_dir": str(self.browser_data_dir),
                "reason": state.get("reason", ""),
                "message": f"当前未登录立创商城。{self._login_guidance(used_vdisp)}",
            }

    async def claim_coupons(
        self,
        targets: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """在持久化浏览器同源会话中依次领取指定优惠券（targets 含 input_id、coupon_id、coupon_uuid、brand_name、title）。"""
        if not targets:
            return []

        results: list[dict[str, Any]] = []
        async with self._open_context() as (ctx, page, used_vdisp):
            await page.goto(
                COUPON_CENTER_PAGE_URL,
                wait_until="domcontentloaded",
                timeout=30000,
            )
            await _wait_for_sso_ready(ctx, page)

            captcha_reason = await detect_captcha_gate(page)
            if captcha_reason:
                for t in targets:
                    results.append(
                        {
                            "requested": t["input_id"],
                            "coupon_id": t.get("coupon_id", ""),
                            "coupon_uuid": t.get("coupon_uuid", ""),
                            "brand_name": t.get("brand_name", ""),
                            "title": t.get("title", ""),
                            "status": "needs_manual_verification",
                            "message": f"{captcha_reason}，已按安全规范停止自动领券，请人工完成验证后重试。",
                        }
                    )
                return results

            # 在浏览器登录态下读取一次领券中心数据，直接获知当前账号已领状态（isReceive）与抢光状态（isDone）
            live_status_map: dict[str, dict[str, bool]] = await page.evaluate(
                """async (apiUrl) => {
                    try {
                        const resp = await fetch(apiUrl, {
                            method: "GET",
                            credentials: "include",
                            headers: {"Accept": "application/json, text/plain, */*"}
                        });
                        if (!resp.ok) return {};
                        const data = await resp.json();
                        const map = (data && data.result && data.result.couponModelVOListMap) || {};
                        const out = {};
                        for (const list of Object.values(map)) {
                            if (!Array.isArray(list)) continue;
                            for (const c of list) {
                                if (c && c.uuid) {
                                    out[c.uuid] = {
                                        isReceive: Boolean(c.isReceive),
                                        isDone: Boolean(c.isDone || c.isInvalid)
                                    };
                                }
                            }
                        }
                        return out;
                    } catch {
                        return {};
                    }
                }""",
                COUPON_LIST_API_URL,
            )

            for idx, target in enumerate(targets):
                uuid = target.get("coupon_uuid", "")
                base_entry = {
                    "requested": target["input_id"],
                    "coupon_id": target.get("coupon_id", ""),
                    "coupon_uuid": uuid,
                    "brand_name": target.get("brand_name", ""),
                    "title": target.get("title", ""),
                }

                if not uuid:
                    results.append(
                        {
                            **base_entry,
                            "status": "not_found",
                            "message": f"未在当前立创商城公开券池中找到匹配的优惠券：{target['input_id']}",
                        }
                    )
                    continue

                live_info = live_status_map.get(uuid, {})
                if live_info.get("isReceive") or target.get("is_claimed"):
                    results.append(
                        {
                            **base_entry,
                            "status": "already_claimed",
                            "message": "当前账号已领取过该优惠券，可直接下单使用",
                        }
                    )
                    continue

                if live_info.get("isDone") or target.get("is_sold_out"):
                    results.append(
                        {
                            **base_entry,
                            "status": "sold_out",
                            "message": "该优惠券已领完或已结束",
                        }
                    )
                    continue

                if idx > 0:
                    await self._throttled_sleep()

                claim_resp: dict[str, Any] = await page.evaluate(
                    """async (claimUrl) => {
                        try {
                            const resp = await fetch(claimUrl, {
                                method: "GET",
                                credentials: "include",
                                headers: {"Accept": "application/json, text/plain, */*"}
                            });
                            const ct = resp.headers.get("content-type") || "";
                            if (!ct.includes("application/json")) {
                                const text = (await resp.text()).slice(0, 300);
                                return {nonJson: true, status: resp.status, text};
                            }
                            const data = await resp.json();
                            return {ok: resp.ok, status: resp.status, data};
                        } catch (err) {
                            return {error: String(err)};
                        }
                    }""",
                    f"{COUPON_CLAIM_API_PREFIX}{uuid}",
                )

                post_captcha = await detect_captcha_gate(page)
                if post_captcha or claim_resp.get("nonJson"):
                    msg = (
                        f"{post_captcha or '领券接口返回非 JSON 验证响应'}，"
                        "已停止后续自动领券，请在有头浏览器中人工完成安全验证。"
                    )
                    for rem in targets[idx:]:
                        results.append(
                            {
                                "requested": rem["input_id"],
                                "coupon_id": rem.get("coupon_id", ""),
                                "coupon_uuid": rem.get("coupon_uuid", ""),
                                "brand_name": rem.get("brand_name", ""),
                                "title": rem.get("title", ""),
                                "status": "needs_manual_verification",
                                "message": msg,
                            }
                        )
                    break

                if claim_resp.get("error"):
                    results.append(
                        {
                            **base_entry,
                            "status": "failed",
                            "message": f"浏览器请求异常：{claim_resp['error']}",
                        }
                    )
                    continue

                payload = claim_resp.get("data") or {}
                res_flag = str(payload.get("result") or "")
                msg_text = str(payload.get("msg") or "")

                if res_flag == "success":
                    end_date = str(payload.get("useCouponEndDate") or "")
                    results.append(
                        {
                            **base_entry,
                            "status": "claimed",
                            "valid_until": end_date,
                            "message": "优惠券领取成功"
                            + (f"（有效期至 {end_date}）" if end_date else ""),
                        }
                    )
                elif (
                    res_flag == "needLogin"
                    or payload.get("needLogin") is True
                    or "登录" in msg_text
                ):
                    login_msg = f"未登录立创商城，无法领券。{self._login_guidance(used_vdisp)}"
                    for rem in targets[idx:]:
                        results.append(
                            {
                                "requested": rem["input_id"],
                                "coupon_id": rem.get("coupon_id", ""),
                                "coupon_uuid": rem.get("coupon_uuid", ""),
                                "brand_name": rem.get("brand_name", ""),
                                "title": rem.get("title", ""),
                                "status": "not_logged_in",
                                "message": login_msg,
                            }
                        )
                    break
                elif any(k in msg_text for k in ("验证", "滑块", "频繁", "风控")):
                    verify_msg = f"触发立创商城安全校验（{msg_text}），已停止自动操作，请人工处理。"
                    for rem in targets[idx:]:
                        results.append(
                            {
                                "requested": rem["input_id"],
                                "coupon_id": rem.get("coupon_id", ""),
                                "coupon_uuid": rem.get("coupon_uuid", ""),
                                "brand_name": rem.get("brand_name", ""),
                                "title": rem.get("title", ""),
                                "status": "needs_manual_verification",
                                "message": verify_msg,
                            }
                        )
                    break
                elif any(k in msg_text for k in ("已领", "领取过", "上限", "次数")):
                    results.append(
                        {
                            **base_entry,
                            "status": "already_claimed",
                            "message": msg_text or "已领取过该优惠券",
                        }
                    )
                elif any(k in msg_text for k in ("领完", "抢光", "抢完", "结束", "失效")):
                    results.append(
                        {
                            **base_entry,
                            "status": "sold_out",
                            "message": msg_text or "该优惠券已领完",
                        }
                    )
                elif res_flag == "not_plus":
                    results.append(
                        {
                            **base_entry,
                            "status": "ineligible",
                            "message": "此券为 PLUS 会员专享，当前账号非 PLUS 会员",
                        }
                    )
                else:
                    results.append(
                        {
                            **base_entry,
                            "status": "failed",
                            "message": msg_text or f"领取失败（result={res_flag or payload.get('code')}）",
                        }
                    )

        return results

    async def add_to_cart(
        self,
        resolved_items: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """在持久化浏览器中访问各商品详情页、填写对齐后的数量并点击“加入购物车”。

        严格交易边界：仅执行加入购物车操作，绝不触发“立即购买”或任何结算支付流程。
        """
        if not resolved_items:
            return []

        receipts: list[dict[str, Any]] = []
        async with self._open_context() as (ctx, page, used_vdisp):
            for idx, item in enumerate(resolved_items):
                pcode = item["product_code"]
                req_qty = item["requested_qty"]
                aligned_qty = item["aligned_qty"]
                pid = item.get("product_id")
                item_url = item.get("item_url") or (
                    f"https://item.szlcsc.com/{pid}.html" if pid else ""
                )

                base_receipt: dict[str, Any] = {
                    "product_code": pcode,
                    "brand_name": item.get("brand_name", ""),
                    "model": item.get("model", ""),
                    "requested_qty": req_qty,
                    "added_qty": aligned_qty,
                    "item_url": item_url,
                    "cart_url": CART_DISPLAY_URL,
                }

                if item.get("error"):
                    receipts.append(
                        {
                            **base_receipt,
                            "added_qty": 0,
                            "status": "not_found",
                            "message": str(item["error"]),
                        }
                    )
                    continue

                if idx > 0:
                    await self._throttled_sleep()

                await page.goto(item_url, wait_until="domcontentloaded", timeout=30000)
                if idx == 0:
                    await _wait_for_sso_ready(ctx, page)

                captcha_reason = await detect_captcha_gate(page)
                if captcha_reason:
                    msg = f"{captcha_reason}，已按安全规范停止自动加购，请人工完成验证后重试。"
                    for rem in resolved_items[idx:]:
                        receipts.append(
                            {
                                "product_code": rem["product_code"],
                                "brand_name": rem.get("brand_name", ""),
                                "model": rem.get("model", ""),
                                "requested_qty": rem["requested_qty"],
                                "added_qty": 0,
                                "item_url": rem.get("item_url", ""),
                                "cart_url": CART_DISPLAY_URL,
                                "status": "needs_manual_verification",
                                "message": msg,
                            }
                        )
                    break

                gm_section = page.locator('section[data-spm="gm"]')
                add_btn = page.locator("#addCartBtn-product")

                try:
                    await gm_section.wait_for(state="visible", timeout=15000)
                    # 等待购买区骨架屏消失、加购按钮或停售/询价按钮出现
                    await page.wait_for_function(
                        """() => {
                            const btn = document.querySelector("#addCartBtn-product");
                            if (btn) return true;
                            const gm = document.querySelector('section[data-spm="gm"]');
                            if (!gm) return false;
                            const txt = gm.innerText || "";
                            return txt.includes("商品已停售") || txt.includes("我要询价") || txt.includes("我要订货");
                        }""",
                        timeout=15000,
                    )
                except PlaywrightError as exc:
                    receipts.append(
                        {
                            **base_receipt,
                            "added_qty": 0,
                            "status": "failed",
                            "message": f"商品详情页购买区加载超时：{exc}",
                        }
                    )
                    continue

                if await add_btn.count() == 0 or not await add_btn.is_visible():
                    gm_txt = (await gm_section.inner_text()).replace("\n", " ")[:120]
                    receipts.append(
                        {
                            **base_receipt,
                            "added_qty": 0,
                            "status": "unavailable",
                            "message": f"该商品当前不支持直接加入现货购物车（页面状态：{gm_txt}）",
                        }
                    )
                    continue

                # 填写购买数量（以“个/颗”为单位）
                qty_input = gm_section.locator("input[type='text']:visible, input:not([type]):visible").first
                if await qty_input.count() == 0:
                    qty_input = gm_section.locator("input").first

                await qty_input.click()
                await qty_input.fill(str(aligned_qty))
                await qty_input.dispatch_event("blur")
                await page.wait_for_timeout(250)

                # 点击 #addCartBtn-product（仅点击“加入购物车”，绝不点击右侧“立即购买”）并监听加购接口回执
                cart_payload: dict[str, Any] | None = None
                try:
                    async with page.expect_response(
                        lambda r: "/cart/add/" in r.url or "/async/add/overseas/" in r.url,
                        timeout=10000,
                    ) as resp_info:
                        await add_btn.click()
                    resp = await resp_info.value
                    if "application/json" in (resp.headers.get("content-type") or ""):
                        cart_payload = await resp.json()
                except (PlaywrightError, ValueError):
                    # 可能因未登录直接触发前端登录弹窗或跳转，未发出 /cart/add 请求
                    await page.wait_for_timeout(1200)

                post_captcha = await detect_captcha_gate(page)
                if post_captcha:
                    msg = f"{post_captcha}，已停止后续自动加购，请人工完成安全验证。"
                    for rem in resolved_items[idx:]:
                        receipts.append(
                            {
                                "product_code": rem["product_code"],
                                "brand_name": rem.get("brand_name", ""),
                                "model": rem.get("model", ""),
                                "requested_qty": rem["requested_qty"],
                                "added_qty": 0,
                                "item_url": rem.get("item_url", ""),
                                "cart_url": CART_DISPLAY_URL,
                                "status": "needs_manual_verification",
                                "message": msg,
                            }
                        )
                    break

                login_state = await inspect_page_login_state(page)
                msg_str = str((cart_payload or {}).get("msg") or "")
                is_need_login = (
                    not login_state["logged_in"]
                    or (cart_payload or {}).get("needLogin") is True
                    or "needlogin" in msg_str.lower()
                    or "登录" in msg_str
                    or "passport.jlc.com" in page.url
                    or "/login.html" in page.url
                )

                if is_need_login and (cart_payload is None or cart_payload.get("code") != 200):
                    login_msg = f"未登录立创商城，无法加入购物车。{self._login_guidance(used_vdisp)}"
                    for rem in resolved_items[idx:]:
                        receipts.append(
                            {
                                "product_code": rem["product_code"],
                                "brand_name": rem.get("brand_name", ""),
                                "model": rem.get("model", ""),
                                "requested_qty": rem["requested_qty"],
                                "added_qty": 0,
                                "item_url": rem.get("item_url", ""),
                                "cart_url": CART_DISPLAY_URL,
                                "status": "not_logged_in",
                                "message": login_msg,
                            }
                        )
                    break

                if cart_payload and cart_payload.get("code") == 200:
                    cart_count = (cart_payload.get("result") or {}).get("cart_contains_count")
                    align_tip = (
                        f"（已按起订步长从 {req_qty} 对齐至 {aligned_qty}）"
                        if aligned_qty != req_qty
                        else ""
                    )
                    guest_tip = (
                        "（当前尚未登录账号，已存入本地持久化浏览器购物车，在该浏览器登录后将自动合并至账号购物车）"
                        if not login_state["logged_in"]
                        else ""
                    )
                    receipts.append(
                        {
                            **base_receipt,
                            "status": "added",
                            "logged_in": bool(login_state["logged_in"]),
                            "cart_contains_count": cart_count,
                            "message": (
                                f"成功加入购物车 {aligned_qty} 颗{align_tip}{guest_tip}；"
                                f"请前往 {CART_DISPLAY_URL} 核对并手动结算。"
                            ),
                        }
                    )
                else:
                    err_detail = (
                        (cart_payload or {}).get("shifting")
                        or msg_str
                        or "未捕获到加购成功回执"
                    )
                    receipts.append(
                        {
                            **base_receipt,
                            "added_qty": 0,
                            "status": "failed",
                            "message": f"加购失败：{err_detail}",
                        }
                    )

        return receipts
