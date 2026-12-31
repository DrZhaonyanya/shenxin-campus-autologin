#!/usr/bin/env python3
"""Sign in through the university's own Portal and CAS pages."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from dataclasses import dataclass
from enum import IntEnum
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from playwright.async_api import BrowserContext, Frame, Locator, Page, Route


PORTAL_HOST = "10.10.16.56"
PORTAL_HOME = f"http://{PORTAL_HOST}/"
CENTER_PAGE = f"{PORTAL_HOME}pc/center"
CAS_PATH = "/cas-sso/login"
AUTH_PATH = "/portal/entry/pc/authenticate"
PROBE_HOST = "123.123.123.123"
SUCCESS_TEXT = re.compile(r"您已成功连接网络[！!]?")
CHALLENGE_TEXT = re.compile(r"请输入.{0,6}验证码|请完成.{0,6}验证|拖动滑块|短信验证|安全验证|人机验证")
REJECTED_TEXT = re.compile(r"密码错误|密码不正确|用户名或密码.{0,6}错误|账号.{0,6}锁定|认证失败|登录失败|账号不存在")
SERVICE_TEXT = re.compile(r"^(请选择(?:上网)?服务|选择(?:上网)?服务|请选择运营商|运营商选择|服务选择)$")
LOGIN_BUTTON = re.compile(r"^(立即登录|登录|登\s+录)$")
SERVICE_BUTTON = re.compile(r"^(确定|确认|立即登录|登录上网|确认上网|连接网络)$")
USERNAME_FIELDS = (
    'input[name="username"]:visible, input[autocomplete="username"]:visible, '
    'input[placeholder*="用户名"]:visible, input[placeholder*="账号"]:visible, '
    'input[placeholder*="学号"]:visible'
)
CHALLENGE_FIELDS = (
    'input[name="captcha_code"]:visible, input[autocomplete="one-time-code"]:visible, '
    'input[placeholder*="验证码"]:visible, iframe[src*="captcha" i]:visible'
)


class Outcome(IntEnum):
    SUCCESS = 0
    RETRY_LATER = 10
    MANUAL_NEEDED = 20
    CONFIG_ERROR = 64


@dataclass(frozen=True, repr=False)
class Credentials:
    username: str
    password: str
    service: str


def read_credentials(config_path: str) -> Credentials:
    if config_path == "-":
        data = json.loads(sys.stdin.read().lstrip("\ufeff"))
    else:
        path = Path(config_path)
        if os.name == "posix" and path.stat().st_mode & 0o077:
            raise ValueError("credentials file permissions")
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError("credentials object")

    username = data.get("username")
    password = data.get("password")
    service = data.get("service", "联通")
    if not isinstance(username, str) or not username.strip():
        raise ValueError("username")
    if not isinstance(password, str) or not password:
        raise ValueError("password")
    if not isinstance(service, str) or len(service) > 80:
        raise ValueError("service")
    return Credentials(username.strip(), password, service.strip())


def is_school_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
        return (
            parsed.hostname == PORTAL_HOST
            and parsed.username is None
            and parsed.scheme in ("http", "https")
            and parsed.port in (None, 443 if parsed.scheme == "https" else 80)
        )
    except ValueError:
        return False


def campus_path(url: str) -> str:
    return urlsplit(url).path.split(";", 1)[0].rstrip("/")


def is_campus_login_page(url: str) -> bool:
    # Only the known school origin and login paths; the popup provenance is
    # additionally checked by PortalLogin before touching any credentials.
    return is_school_url(url) and campus_path(url) in (AUTH_PATH, CAS_PATH)


def browser_request_allowed(url: str, method: str, resource_type: str) -> bool:
    if is_school_url(url):
        return True
    if method not in ("GET", "HEAD") or resource_type != "document":
        return False
    # The Portal uses this URL to trigger the ordinary captive-network redirect.
    return url in (f"http://{PROBE_HOST}", f"http://{PROBE_HOST}/")


async def limit_browser_requests(route: Route) -> None:
    request = route.request
    if browser_request_allowed(request.url, request.method, request.resource_type):
        await route.continue_()
    else:
        await route.abort()


async def unique_visible(locator: Locator) -> Locator | None:
    visible = [element for element in await locator.all() if await element.is_visible()]
    return visible[0] if len(visible) == 1 else None


async def any_visible(locator: Locator) -> bool:
    for element in await locator.all():
        if await element.is_visible():
            return True
    return False


async def find_button(frame: Frame, name: re.Pattern[str]) -> Locator | None:
    return (
        await unique_visible(frame.get_by_role("button", name=name))
        or await unique_visible(frame.get_by_text(name))
    )


async def find_login_fields(frame: Frame) -> tuple[Locator | None, Locator | None]:
    username = await unique_visible(frame.get_by_role("textbox", name="请输入账号", exact=True))
    if username is None:
        username = await unique_visible(frame.locator(USERNAME_FIELDS))
    password = await unique_visible(frame.get_by_role("textbox", name="请输入密码", exact=True))
    if password is None:
        password = await unique_visible(frame.locator('input[type="password"]:visible'))
    return username, password


class PortalLogin:
    def __init__(self, context: BrowserContext, credentials: Credentials, main_page: Page, debug: bool = False):
        self.context = context
        self.credentials = credentials
        self.main_page = main_page
        self.popup: Page | None = None
        self.entry_opened = False
        self.submitted = False
        self.service_chosen = False
        self.service_confirmed = False
        self.debug = debug
        self.debug_seen: set[tuple] = set()
        self.service_debug_seen: set[tuple] = set()

    def is_auth_popup(self, frame: Frame) -> bool:
        return self.popup is not None and frame.page is self.popup and is_school_url(
            self.popup.url
        ) and is_school_url(frame.url)

    def is_login_frame(self, frame: Frame) -> bool:
        if not self.is_auth_popup(frame):
            return False
        if is_campus_login_page(frame.url):
            return True
        # Real portal: the authenticate popup embeds a /pc/center form.
        # Permit that exact path only in a child frame, never at the
        # top-level self-service center or in an unrelated window.
        return (
            frame.parent_frame is not None
            and self.popup is not None
            and campus_path(self.popup.url) == AUTH_PATH
            and campus_path(frame.url) == "/pc/center"
        )

    async def step(self) -> Outcome | None:
        frames = [
            frame
            for page in reversed(self.context.pages)
            for frame in page.frames
            if is_school_url(frame.url)
        ]
        if self.debug:
            for frame in frames:
                path = campus_path(frame.url)
                trusted = self.is_auth_popup(frame)
                allowed = self.is_login_frame(frame)
                username, password = await find_login_fields(frame)
                button = await find_button(frame, LOGIN_BUTTON)
                state = (path, trusted, allowed, username is not None, password is not None, button is not None)
                if state not in self.debug_seen:
                    self.debug_seen.add(state)
                    print(
                        f"[DEBUG] 路径={path or '/'} 认证弹窗={trusted} 认证页={allowed} "
                        f"账号框={username is not None} 密码框={password is not None} "
                        f"登录按钮={button is not None}",
                        flush=True,
                    )
        for frame in frames:
            if (frame.page is self.main_page or self.is_auth_popup(frame)) and campus_path(
                frame.url
            ) == "/portal/entry/pc/finish" and await any_visible(frame.get_by_text(SUCCESS_TEXT)):
                print("校园网门户显示已成功连接。" if self.submitted else
                      "校园网门户显示已成功连接（本次未提交账号密码）。", flush=True)
                return Outcome.SUCCESS

        # Replicate the recorded user flow: click the exact official center
        # link and capture its particular popup, rather than guessing a URL.
        if not self.entry_opened:
            for frame in frames:
                if frame.page is not self.main_page or not is_school_url(self.main_page.url):
                    continue
                if campus_path(frame.url) not in ("", "/pc/center"):
                    continue
                link = await unique_visible(frame.get_by_text("认证页面", exact=True))
                if link is None:
                    continue
                self.entry_opened = True
                try:
                    async with self.main_page.expect_popup(timeout=10000) as popup_info:
                        await link.click(timeout=4000)
                    self.popup = await popup_info.value
                except Exception:
                    print("点击认证页面后未能捕获新窗口，请手动检查门户。", flush=True)
                    return Outcome.MANUAL_NEEDED
                print("已点击认证页面并捕获新窗口。", flush=True)
                return None
            return None

        # Never autofill the self-service center login or unrelated windows.
        for frame in frames:
            if self.is_login_frame(frame):
                was_submitted = self.submitted
                result = await self.login_form(frame)
                if result is not None or (self.submitted and not was_submitted):
                    return result

        if self.popup is not None:
            for frame in frames:
                path = campus_path(frame.url)
                if self.is_auth_popup(frame) and path.startswith("/portal/") and path != "/portal/entry/pc/finish":
                    result = await self.select_service(frame, path)
                    if result is not None:
                        return result
        return None

    async def login_form(self, frame: Frame) -> Outcome | None:
        if await any_visible(frame.locator(CHALLENGE_FIELDS)) or await any_visible(
            frame.get_by_text(CHALLENGE_TEXT)
        ):
            print("门户要求人工验证，请在浏览器完成。", flush=True)
            return Outcome.MANUAL_NEEDED
        if self.submitted:
            if await any_visible(frame.get_by_text(REJECTED_TEXT)):
                print("门户拒绝了这次登录，请检查账号或登录提示。", flush=True)
                return Outcome.MANUAL_NEEDED
            return None

        if not self.is_login_frame(frame):
            return None
        username, password = await find_login_fields(frame)
        button = await find_button(frame, LOGIN_BUTTON)
        # Some themes require the fields before enabling the submit button.
        if username is None or password is None or button is None:
            return None
        action = await password.evaluate("element => element.form?.action ?? null", timeout=3000)
        if action and not is_school_url(action):
            print("密码表单指向未确认的地址，已暂停登录。", flush=True)
            return Outcome.MANUAL_NEEDED
        await username.fill(self.credentials.username, timeout=3500)
        await username.press("Tab", timeout=3500)
        # A page could navigate after Tab; do not enter the password if the
        # school origin or expected form path is no longer present.
        if not self.is_login_frame(frame):
            return Outcome.MANUAL_NEEDED
        action = await password.evaluate("element => element.form?.action ?? null", timeout=3000)
        if action and not is_school_url(action):
            print("密码表单指向未确认的地址，已暂停登录。", flush=True)
            return Outcome.MANUAL_NEEDED
        await password.fill(self.credentials.password, timeout=3500)
        if self.debug:
            print("[DEBUG] 已填写账号和密码（不记录内容）。", flush=True)
        if await any_visible(frame.locator(CHALLENGE_FIELDS)) or await any_visible(
            frame.get_by_text(CHALLENGE_TEXT)
        ):
            print("Portal 弹出了人工验证，请在浏览器完成。", flush=True)
            return Outcome.MANUAL_NEEDED
        self.submitted = True
        await button.click(timeout=4000)
        print("已通过学校登录表单提交一次认证。", flush=True)
        return None

    async def select_service(self, frame: Frame, path: str) -> Outcome | None:
        from playwright.async_api import Error as BrowserError

        if self.service_confirmed or not self.is_auth_popup(frame):
            return None
        # Use the actual service-selection route, not the earlier login form.
        service_path = re.search(r"(serviceSelection|selectService|chooseService)$", path, re.I)
        if not service_path:
            return None
        service = self.credentials.service
        if not service:
            print("门户要求选择运营商，请在配置中填入套餐显示名称。", flush=True)
            return Outcome.MANUAL_NEEDED

        # The real portal presents clickable cards, not necessarily radios.
        # Prefer the explicitly named button, then the exact on-screen text,
        # then a radio. Never pick a different or ambiguous service.
        locators = [
            ("button", frame.get_by_role("button", name=service, exact=True)),
            ("text", frame.get_by_text(service, exact=True)),
            ("radio", frame.get_by_role("radio", name=service, exact=True)),
        ]
        options = [(kind, await unique_visible(locator)) for kind, locator in locators]
        # Prefer the exact confirmation shown on the recorded portal.
        confirm = await unique_visible(frame.get_by_role("button", name="确定", exact=True))
        if confirm is None:
            confirm = await unique_visible(frame.get_by_text("确定", exact=True))
        if confirm is None:
            confirm = await find_button(frame, SERVICE_BUTTON)
        confirm_ready = confirm is not None and await confirm.is_enabled(timeout=1500)
        state = (self.service_chosen, *(option is not None for _, option in options),
                 confirm is not None, confirm_ready)
        if self.debug and state not in self.service_debug_seen:
            self.service_debug_seen.add(state)
            print(
                f"[DEBUG] 服务选择页：已选择={state[0]} 按钮匹配={state[1]} "
                f"文字匹配={state[2]} 单选框匹配={state[3]} "
                f"确认按钮={state[4]} 可点击={state[5]}",
                flush=True,
            )

        if not self.service_chosen:
            for kind, option in options:
                if option is None:
                    continue
                try:
                    # Trial waits for actionability without actually clicking.
                    await option.click(trial=True, timeout=2500)
                except BrowserError:
                    if self.debug:
                        print(f"[DEBUG] 服务选项定位方式 {kind} 暂不可点击。", flush=True)
                    continue
                if not self.is_auth_popup(frame) or campus_path(frame.url) != path:
                    return None
                try:
                    await option.click(timeout=5000)
                except BrowserError:
                    # We cannot know if the actual click was dispatched.
                    print("服务选项点击结果不确定，请人工检查，未重复点击。", flush=True)
                    return Outcome.MANUAL_NEEDED
                self.service_chosen = True
                print("已点击配置中的运营商选项，等待确认按钮可用。", flush=True)
                return None
            return None

        if confirm is None or not confirm_ready:
            return None
        try:
            await confirm.click(trial=True, timeout=2500)
        except BrowserError:
            return None
        if not self.is_auth_popup(frame) or campus_path(frame.url) != path:
            return None
        try:
            await confirm.click(timeout=5000)
        except BrowserError:
            print("服务确认点击结果不确定，请人工检查，未重复点击。", flush=True)
            return Outcome.MANUAL_NEEDED
        self.service_confirmed = True
        print("已点击“确定”，等待门户确认上线。", flush=True)
        return None


async def run_browser(credentials: Credentials, headed: bool, debug: bool = False) -> Outcome:
    try:
        from playwright.async_api import Error as BrowserError, async_playwright
    except ImportError:
        print("缺少 Playwright。请使用包内镜像或安装对应版本的 Playwright。", flush=True)
        return Outcome.CONFIG_ERROR

    async with async_playwright() as playwright:
        try:
            browser = await playwright.chromium.launch(
                headless=not headed,
                args=["--no-proxy-server"],
                timeout=15000,
            )
        except BrowserError:
            print("Chromium 无法启动。请检查镜像、平台和可用空间。", flush=True)
            return Outcome.CONFIG_ERROR
        try:
            context = await browser.new_context(
                accept_downloads=False, service_workers="block", locale="zh-CN",
            )
            await context.route("**/*", limit_browser_requests)
            page = await context.new_page()
            flow = PortalLogin(context, credentials, page, debug=debug)
            try:
                await page.goto(PORTAL_HOME, wait_until="domcontentloaded", timeout=14000)
            except BrowserError:
                pass

            clock = asyncio.get_running_loop().time
            started = clock()
            fallback_used = False
            while clock() - started < 90:
                try:
                    result = await flow.step()
                    if result is not None:
                        return result
                    if not flow.entry_opened and not flow.submitted and not fallback_used \
                            and clock() - started > 6:
                        fallback_used = True
                        # If the root opened the self-service login instead of
                        # the center, try the observed center path once.
                        await page.goto(CENTER_PAGE, wait_until="domcontentloaded", timeout=10000)
                except BrowserError:
                    # Do not print Playwright traces because they may include form values.
                    pass
                await asyncio.sleep(0.4)

            if flow.submitted:
                print("已提交一次，但未确认上线。请检查是否需要选择服务或人工验证。", flush=True)
                return Outcome.MANUAL_NEEDED
            if not flow.entry_opened:
                print("未找到门户中的“认证页面”入口，未提交账号密码。", flush=True)
            else:
                print("认证弹窗中未找到可用的密码登录表单，未提交账号密码。", flush=True)
            return Outcome.RETRY_LATER
        finally:
            await browser.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="打开深信大校园网的原始登录表单。")
    parser.add_argument("--config", required=True, help="本机 JSON 文件，或用 - 从标准输入读取")
    parser.add_argument("--headed", action="store_true", help="在带图形界面的电脑上显示浏览器")
    parser.add_argument("--debug", action="store_true", help="显示页面路径和控件匹配状态，不输出账号密码或查询参数")
    args = parser.parse_args()
    try:
        credentials = read_credentials(args.config)
    except (OSError, ValueError):
        print("配置不可读、权限过宽，或缺少账号密码。", file=sys.stderr)
        return Outcome.CONFIG_ERROR
    try:
        return asyncio.run(run_browser(credentials, args.headed, debug=args.debug))
    except KeyboardInterrupt:
        print("已手动停止登录测试。", file=sys.stderr)
        return 130
    except Exception:
        print("登录程序意外中止。已暂停自动重试，请检查浏览器运行环境。", file=sys.stderr)
        return Outcome.MANUAL_NEEDED


if __name__ == "__main__":
    sys.exit(main())
