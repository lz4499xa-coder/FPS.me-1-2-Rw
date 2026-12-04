import hashlib
import json
import os
import random
import re
import shutil
import time
from datetime import datetime, timedelta, timezone

from dotenv import load_dotenv
from patchright.sync_api import sync_playwright

from singbox_manager import SingBoxManager
from tg_notifier import esc, send_telegram_message, send_telegram_photo

load_dotenv()

ACCOUNTS_FILE = os.getenv("ACCOUNTS_FILE", "./accounts.json")
ACCOUNTS_JSON = os.getenv("ACCOUNTS_JSON", "").strip()
DATA_DIR = os.getenv("DATA_DIR", "./data")
TG_BOT_TOKEN = os.getenv("TG_BOT_TOKEN", "").strip()
TG_CHAT_ID = os.getenv("TG_CHAT_ID", "").strip()
TG_USE_ACCOUNT_PROXY = os.getenv("TG_USE_ACCOUNT_PROXY", "false").lower() == "true"

SKIP_JITTER = os.getenv("SKIP_JITTER", "false").lower() == "true"
JITTER_MAX_SECONDS = int(os.getenv("JITTER_MAX_SECONDS", "600"))
ACCOUNT_COOLDOWN_MIN = int(os.getenv("ACCOUNT_COOLDOWN_MIN", "30"))
ACCOUNT_COOLDOWN_MAX = int(os.getenv("ACCOUNT_COOLDOWN_MAX", "90"))
ALLOW_DIRECT_SINGLE = os.getenv("ALLOW_DIRECT_SINGLE", "false").lower() == "true"

PROFILES_DIR = os.path.join(DATA_DIR, "profiles")
SHOTS_DIR = os.path.join(DATA_DIR, "screenshots")
os.makedirs(PROFILES_DIR, exist_ok=True)
os.makedirs(SHOTS_DIR, exist_ok=True)


def human_pause(min_s: float = 1.2, max_s: float = 3.0):
    time.sleep(random.uniform(min_s, max_s))


def human_move_idle(page):
    """在页面上进行自然鼠标移动，为 Turnstile 提供正常交互遥测"""
    try:
        for _ in range(random.randint(2, 4)):
            x = random.uniform(180, 960)
            y = random.uniform(160, 680)
            page.mouse.move(x, y, steps=random.randint(12, 26))
            time.sleep(random.uniform(0.25, 0.7))
    except Exception:
        pass


def human_click(page, locator):
    box = locator.bounding_box()
    if box:
        x = box["x"] + box["width"] * random.uniform(0.28, 0.72)
        y = box["y"] + box["height"] * random.uniform(0.32, 0.68)
        page.mouse.move(x, y, steps=random.randint(12, 24))
        human_pause(0.18, 0.45)
        page.mouse.click(x, y)
    else:
        locator.click()


def human_type(page, locator, text: str):
    """纯键盘逐字随机间隔输入，不使用合成 fill()"""
    human_click(page, locator)
    human_pause(0.25, 0.55)
    page.keyboard.press("Control+A")
    human_pause(0.08, 0.2)
    page.keyboard.press("Backspace")
    human_pause(0.15, 0.35)
    for ch in text:
        page.keyboard.type(ch)
        time.sleep(random.uniform(0.045, 0.165))


def goto_with_retry(page, url: str, sb: SingBoxManager | None = None, retries: int = 3):
    """页面导航带代理断流自愈重试，并打印 sing-box 诊断日志"""
    net_errors = (
        "ERR_TIMED_OUT",
        "ERR_CONNECTION_RESET",
        "ERR_TUNNEL_CONNECTION_FAILED",
        "ERR_EMPTY_RESPONSE",
        "ERR_PROXY_CONNECTION_FAILED",
        "Timeout",
    )
    last_err = None
    for attempt in range(1, retries + 1):
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=60000)
            return
        except Exception as e:
            last_err = e
            err_str = str(e)
            first_line = err_str.splitlines()[0] if err_str else str(type(e))
            print(f"  [Nav] 第 {attempt}/{retries} 次访问 {url} 失败: {first_line}")
            if sb:
                sb_log = sb.get_recent_log().strip()
                if sb_log:
                    print(f"  [sing-box 诊断日志]\n{sb_log}")

            if attempt < retries and any(k in err_str for k in net_errors):
                if sb:
                    print("  [Nav] 检测到代理链路超时，保持原端口重启 sing-box 重建握手...")
                    sb.restart_same_port()
                human_pause(2.5, 4.5)
            else:
                raise
    raise last_err


def load_accounts() -> list[dict]:
    if ACCOUNTS_JSON:
        accounts = json.loads(ACCOUNTS_JSON)
    elif os.path.exists(ACCOUNTS_FILE):
        with open(ACCOUNTS_FILE, "r", encoding="utf-8") as f:
            accounts = json.load(f)
    else:
        raise FileNotFoundError("未配置 ACCOUNTS_JSON 环境变量，且本地不存在 accounts.json。")

    if not isinstance(accounts, list) or not accounts:
        raise ValueError("ACCOUNTS_JSON 必须是非空 JSON 数组。")
    return accounts


def get_account_profile(email: str) -> str:
    acc_hash = hashlib.sha256(email.lower().strip().encode("utf-8")).hexdigest()[:12]
    profile_dir = os.path.join(PROFILES_DIR, acc_hash)
    os.makedirs(profile_dir, exist_ok=True)

    for lock_name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        lock_path = os.path.join(profile_dir, lock_name)
        if os.path.lexists(lock_path):
            try:
                os.remove(lock_path)
            except OSError:
                pass

    return profile_dir


def trim_profile_cache(profile_dir: str):
    """清理大体积临时缓存，保留 Cookie/LocalStorage，避免 GitHub Actions Cache 膨胀"""
    heavy_dirs = [
        os.path.join(profile_dir, "Default", "Cache"),
        os.path.join(profile_dir, "Default", "Code Cache"),
        os.path.join(profile_dir, "Default", "GPUCache"),
        os.path.join(profile_dir, "Default", "Service Worker", "CacheStorage"),
        os.path.join(profile_dir, "GrShaderCache"),
        os.path.join(profile_dir, "ShaderCache"),
    ]
    for d in heavy_dirs:
        if os.path.isdir(d):
            shutil.rmtree(d, ignore_errors=True)


def dismiss_cookie_banner(page):
    try:
        btn = page.locator("button:has-text('Reject optional'), button:has-text('Accept optional')").first
        if btn.is_visible(timeout=2000):
            human_click(page, btn)
            human_pause(0.5, 1.0)
    except Exception:
        pass


def get_turnstile_token(page) -> str:
    """用原生 locator 读取隐藏 token，减少主线程 JS evaluate 干扰"""
    try:
        el = page.locator('input[name="cf-turnstile-response"]').first
        if el.count() > 0:
            val = el.input_value(timeout=1000)
            return val.strip() if val else ""
    except Exception:
        pass
    return ""


def locate_turnstile_box(page):
    selectors = [
        "iframe[src*='challenges.cloudflare.com']",
        "iframe[title*='Cloudflare']",
        ".cf-turnstile",
        "div[data-sitekey]",
    ]
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if loc.is_visible(timeout=800):
                box = loc.bounding_box()
                if box and box["width"] > 40 and box["height"] > 20:
                    return box
        except Exception:
            continue
    return None


def wait_for_turnstile(page, max_wait: int = 36) -> bool:
    print("  [Turnstile] 等待 Cloudflare 验证...")
    start = time.time()
    clicked_times = 0

    while time.time() - start < max_wait:
        token = get_turnstile_token(page)
        if len(token) > 20:
            print("  [Turnstile] 验证通过。")
            return True

        elapsed = time.time() - start
        if (elapsed > 10 and clicked_times == 0) or (elapsed > 22 and clicked_times == 1):
            box = locate_turnstile_box(page)
            if box:
                tx = box["x"] + random.uniform(24, 34)
                ty = box["y"] + box["height"] * random.uniform(0.45, 0.55)
                page.mouse.move(tx, ty, steps=random.randint(15, 28))
                human_pause(0.25, 0.55)
                page.mouse.click(tx, ty)
                clicked_times += 1
                print(f"  [Turnstile] 执行第 {clicked_times} 次模拟点击...")

        time.sleep(2)
    return False


def ensure_logged_in(page, email: str, password: str, sb: SingBoxManager | None = None):
    goto_with_retry(page, "https://panel.fps.ms/dashboard", sb=sb, retries=3)
    try:
        page.wait_for_load_state("networkidle", timeout=15000)
    except Exception:
        pass
    human_pause(2.5, 4.5)
    dismiss_cookie_banner(page)

    if "/auth/login" not in page.url:
        print("  [Auth] 复用缓存会话成功，无需重新登录。")
        return

    for attempt in range(1, 3):
        print(f"  [Auth] 会话已失效，执行登录（第 {attempt}/2 次尝试）...")
        if attempt > 1:
            goto_with_retry(page, "https://panel.fps.ms/auth/login", sb=sb, retries=2)
            try:
                page.wait_for_load_state("networkidle", timeout=15000)
            except Exception:
                pass
            human_pause(3.0, 5.0)
            dismiss_cookie_banner(page)

        human_move_idle(page)

        email_input = page.locator(
            "input[placeholder='Email' i], input[type='email'], input[name='email'], input[id='email'], input[name='username']"
        ).first
        pwd_input = page.locator(
            "input[placeholder='Password' i], input[type='password'], input[name='password'], input[id='password']"
        ).first
        email_input.wait_for(state="visible", timeout=20000)

        human_type(page, email_input, email)
        human_pause(0.6, 1.4)
        human_type(page, pwd_input, password)
        human_pause(1.0, 2.0)

        if wait_for_turnstile(page, max_wait=36):
            human_pause(0.8, 1.8)
            sign_in_btn = page.locator("button:has-text('Sign in')").first
            human_click(page, sign_in_btn)

            page.wait_for_url("**/dashboard**", timeout=35000)
            try:
                page.wait_for_load_state("networkidle", timeout=15000)
            except Exception:
                pass
            human_pause(2.5, 4.5)
            dismiss_cookie_banner(page)
            print("  [Auth] 登录成功。")
            return

        print(f"  [Auth] 第 {attempt} 次 Turnstile 未通过，准备刷新重试...")
        human_pause(3.0, 5.0)

    raise RuntimeError("Cloudflare Turnstile 验证失败（已重试 2 次）。")


def discover_server_ids(page) -> list[str]:
    ids = []
    links = page.locator('a[href*="/server/"]')
    count = links.count()
    for i in range(count):
        href = links.nth(i).get_attribute("href") or ""
        m = re.search(r"/server/([a-zA-Z0-9_-]+)", href)
        if m and m.group(1) not in ids:
            ids.append(m.group(1))
    return ids


def find_renew_button(page):
    """兼容过期页 (+ Renew Now) 与在线账单页 (+ Add 24 hours / + Add 7 days) 按钮"""
    pattern = re.compile(
        r"(renew(\s+now)?|\+?\s*add\s+\d+\s*(hour|hr|day|week)s?|extend\s+\d+)",
        re.I,
    )
    candidates = page.locator("button").filter(has_text=pattern)
    count = candidates.count()
    for i in range(count):
        btn = candidates.nth(i)
        try:
            if not btn.is_visible(timeout=1000):
                continue
            txt = " ".join(btn.inner_text(timeout=1000).split())
            low = txt.lower()
            if any(bad in low for bad in ("upgrade", "pro", "delete", "balance", "fund", "credit")):
                continue
            return btn, txt
        except Exception:
            continue
    return None, ""


def extract_expiry_info(page) -> tuple[bool, str]:
    """提取账单页的过期状态、剩余时间徽章与到期日期"""
    try:
        raw_text = page.locator("body").inner_text(timeout=5000)
    except Exception:
        return False, ""

    lines = [" ".join(line.split()) for line in raw_text.splitlines() if line.strip()]
    lower_all = raw_text.lower()
    is_expired = any(
        k in lower_all for k in ("free server expired", "time to renew", "server expired")
    )

    rem_pattern = re.compile(
        r"\b\d+\s*[dhms]\b.*\bremaining\b|\bremaining\b.*\b\d+\s*[dhms]\b",
        re.I,
    )
    exp_start_pattern = re.compile(
        r"^(server\s+expired|server\s+expires|expires\b|time\s+remaining|remaining\s+time|next\s+renewal|valid\s+until|active\s+until)",
        re.I,
    )

    matched = []
    for i, line in enumerate(lines):
        entry = ""
        if rem_pattern.search(line):
            entry = line
        elif exp_start_pattern.match(line):
            if not re.search(r"\d", line) and i + 1 < len(lines):
                entry = f"{line} {lines[i + 1]}"
            else:
                entry = line

        if entry and len(entry) <= 100 and entry not in matched:
            matched.append(entry)

    return is_expired, " | ".join(matched[:2])


def extract_toast_text(page) -> str:
    """读取页面可见的 Toast/Alert 提示信息"""
    selectors = [
        "[data-sonner-toast]",
        ".Toastify__toast",
        "[role='alert']",
        "[role='status']",
    ]
    messages = []
    for sel in selectors:
        try:
            locs = page.locator(sel)
            count = min(locs.count(), 5)
            for i in range(count):
                item = locs.nth(i)
                if item.is_visible(timeout=500):
                    box = item.bounding_box()
                    if not box or box["width"] < 30 or box["height"] < 14:
                        continue
                    txt = " ".join(item.inner_text(timeout=1000).split())
                    if txt and txt not in messages:
                        messages.append(txt)
        except Exception:
            continue
    return " | ".join(messages)


def _extract_api_message(body_text: str) -> str:
    if not body_text:
        return ""
    try:
        data = json.loads(body_text)
        if isinstance(data, dict):
            for key in ("message", "error", "detail"):
                if data.get(key):
                    return str(data[key])
            errors = data.get("errors")
            if isinstance(errors, list) and errors:
                first = errors[0]
                if isinstance(first, dict):
                    return str(first.get("detail") or first.get("message") or first)
                return str(first)
    except Exception:
        pass
    return body_text[:200]


def process_single_server(page, server_id: str, screenshot_path: str, sb: SingBoxManager | None = None) -> str:
    billing_url = f"https://panel.fps.ms/server/{server_id}/billing"
    print(f"  [Renew] 访问服务器 {server_id} 账单页...")
    goto_with_retry(page, billing_url, sb=sb, retries=3)
    try:
        page.wait_for_load_state("networkidle", timeout=15000)
    except Exception:
        pass
    human_pause(2.5, 4.5)
    dismiss_cookie_banner(page)

    before_expired, before_expiry = extract_expiry_info(page)
    if before_expiry:
        print(f"  [Renew] 当前时间状态: {before_expiry}")

    renew_btn, btn_text = find_renew_button(page)

    if renew_btn is not None and renew_btn.is_enabled():
        print(f"  [Renew] 点击按钮: {btn_text}")

        captured_responses = []

        def on_response(resp):
            try:
                if resp.request.method in ("POST", "PUT", "PATCH") and "panel.fps.ms" in resp.url:
                    captured_responses.append(resp)
            except Exception:
                pass

        page.on("response", on_response)
        try:
            human_click(page, renew_btn)
            human_pause(4.5, 6.5)
            try:
                page.wait_for_load_state("networkidle", timeout=12000)
            except Exception:
                pass
        finally:
            try:
                page.remove_listener("response", on_response)
            except Exception:
                pass

        api_error = ""
        for resp in captured_responses:
            status = resp.status
            body_text = ""
            if status not in (204, 301, 302, 303, 307, 308):
                try:
                    body_text = resp.text().strip()[:400]
                except Exception:
                    pass
            msg = _extract_api_message(body_text)
            print(f"  [Renew API] HTTP {status} {resp.url} -> {msg or '(empty)'}")
            if status >= 400 and not api_error:
                api_error = f"HTTP {status}: {msg}" if msg else f"HTTP {status}"

        toast_text = extract_toast_text(page)
        if toast_text:
            print(f"  [Renew Toast] {toast_text}")

        toast_lower = toast_text.lower()
        toast_is_error_kw = any(
            k in toast_lower
            for k in (
                "error",
                "fail",
                "cannot",
                "can't",
                "unable",
                "limit",
                "wait",
                "too soon",
                "unauthenticated",
                "denied",
                "invalid",
                "already",
                "maximum",
                "max ",
            )
        )
        toast_is_success_kw = any(
            k in toast_lower for k in ("success", "renewed", "extended", "restored", "added")
        )
        toast_is_error = bool(toast_text) and (toast_is_error_kw or not toast_is_success_kw)

        if api_error or toast_is_error:
            page.screenshot(path=screenshot_path, full_page=False)
            reason = toast_text or api_error
            if toast_text and api_error and toast_text not in api_error:
                reason = f"{toast_text} ({api_error})"
            detail = f"\n当前时间：<code>{esc(before_expiry)}</code>" if before_expiry else ""
            return f"❌ 服务器 <code>{esc(server_id)}</code> 续期未生效\n提示：<code>{esc(reason[:300])}</code>{detail}"

        print("  [Renew] 正在刷新账单页校验最新到期时间...")
        goto_with_retry(page, billing_url, sb=sb, retries=2)
        try:
            page.wait_for_load_state("networkidle", timeout=15000)
        except Exception:
            pass
        human_pause(2.5, 4.0)
        dismiss_cookie_banner(page)

        after_expired, after_expiry = extract_expiry_info(page)
        page.screenshot(path=screenshot_path, full_page=False)

        if after_expired and after_expiry == before_expiry:
            return (
                f"⚠️ 服务器 <code>{esc(server_id)}</code> 已点击续期但状态未变化\n"
                f"当前状态：<code>{esc(after_expiry or '仍显示已过期')}</code>"
            )

        time_line = after_expiry or "已刷新（请查看截图）"
        print(f"  [Renew] 续期后状态: {time_line}")
        return (
            f"✅ 服务器 <code>{esc(server_id)}</code> 续期成功（<code>{esc(btn_text)}</code>）\n"
            f"到期/剩余时间：<code>{esc(time_line)}</code>"
        )

    page.screenshot(path=screenshot_path, full_page=False)
    time_line = f"\n到期/剩余时间：<code>{esc(before_expiry)}</code>" if before_expiry else ""
    if renew_btn is not None:
        return f"ℹ️ 服务器 <code>{esc(server_id)}</code> 暂不可续期（按钮置灰：<code>{esc(btn_text)}</code>）{time_line}"
    return f"ℹ️ 服务器 <code>{esc(server_id)}</code> 暂无需续期（未到窗口期）{time_line}"


def run_account(account: dict, used_ips: dict[str, str], total_accounts: int):
    name = account.get("name") or account.get("email", "Unknown")
    email = account.get("email", "").strip()
    password = account.get("password", "")
    proxy_uri = account.get("proxy_uri", "").strip()
    configured_sids = account.get("server_ids") or []
    custom_tz = account.get("timezone", "").strip()

    now_str = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S GMT+8")
    print(f"\n========== 开始处理账号: {name} ==========")

    if not email or not password:
        raise ValueError(f"账号 [{name}] 缺少 email 或 password。")

    use_proxy = bool(proxy_uri)
    if not use_proxy and not (ALLOW_DIRECT_SINGLE and total_accounts == 1):
        raise ValueError(f"账号 [{name}] 未配置独立代理节点，多账号模式下已拒绝直连以防封号。")

    sb = None
    proxy_for_tg = None
    exit_info = {"ip": "Direct", "country": "Local", "timezone": ""}
    profile_dir = None

    try:
        if use_proxy:
            sb = SingBoxManager(proxy_uri=proxy_uri, tag_name=name)
            sb.start()
            exit_info = sb.verify_exit_ip()
            exit_ip = exit_info["ip"]
            print(f"  [IP 校验] 出口 IP: {exit_ip} ({exit_info['country']}, TZ: {exit_info['timezone'] or 'N/A'})")

            if exit_ip in used_ips:
                conflict_acc = used_ips[exit_ip]
                msg = (
                    f"⚠️ <b>[FPS.ms 风控拦截]</b>\n"
                    f"账号：<code>{esc(name)}</code>\n"
                    f"原因：出口 IP <code>{esc(exit_ip)}</code> 与账号 <code>{esc(conflict_acc)}</code> 重复！\n"
                    f"已自动跳过执行以防关联封号。"
                )
                print(f"  [风控拦截] IP 碰撞: {exit_ip} 已被 {conflict_acc} 使用！")
                send_telegram_message(TG_BOT_TOKEN, TG_CHAT_ID, msg, proxy_url=sb.http_proxy_url if TG_USE_ACCOUNT_PROXY else None)
                return

            used_ips[exit_ip] = name
            proxy_for_tg = sb.http_proxy_url if TG_USE_ACCOUNT_PROXY else None

        profile_dir = get_account_profile(email)
        tz_id = custom_tz or exit_info.get("timezone") or "Europe/Amsterdam"
        safe_tag = re.sub(r"[^a-zA-Z0-9_-]", "_", name)[:24]
        last_screenshot = os.path.join(SHOTS_DIR, f"{safe_tag}.png")

        browser_env = os.environ.copy()
        browser_env["TZ"] = tz_id
        browser_env["LANG"] = "en_US.UTF-8"

        chrome_args = [
            "--window-size=1920,1080",
            "--window-position=0,0",
            "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
        ]
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            chrome_args.append("--no-sandbox")

        launch_kwargs = {
            "user_data_dir": profile_dir,
            "channel": "chrome",
            "headless": False,
            "no_viewport": True,
            "env": browser_env,
            "args": chrome_args,
        }
        if sb:
            launch_kwargs["proxy"] = {"server": sb.http_proxy_url}

        results = []
        with sync_playwright() as p:
            context = p.chromium.launch_persistent_context(**launch_kwargs)
            page = context.pages[0] if context.pages else context.new_page()

            try:
                ensure_logged_in(page, email, password, sb=sb)
                sids = configured_sids if configured_sids else discover_server_ids(page)

                if not sids:
                    page.screenshot(path=last_screenshot, full_page=False)
                    results.append("⚠️ 仪表盘未发现任何服务器")
                else:
                    for idx, sid in enumerate(sids):
                        shot_path = os.path.join(SHOTS_DIR, f"{safe_tag}_{sid}.png")
                        res = process_single_server(page, sid, shot_path, sb=sb)
                        results.append(res)
                        last_screenshot = shot_path
                        if idx < len(sids) - 1:
                            human_pause(3.0, 6.0)
            except Exception as e:
                try:
                    page.screenshot(path=last_screenshot, full_page=False)
                except Exception:
                    pass
                results.append(f"❌ 执行失败：<code>{esc(str(e)[:300])}</code>")
                print(f"  [Error] {e}")
            finally:
                context.close()

        caption = (
            f"<b>[FPS.ms 多账号保活报告]</b>\n"
            f"账号：<code>{esc(name)}</code>\n"
            f"时间：<code>{now_str}</code>\n"
            f"节点：<code>{esc(exit_info['ip'])} ({esc(exit_info['country'])})</code>\n"
            + "\n".join(results)
        )
        send_telegram_photo(TG_BOT_TOKEN, TG_CHAT_ID, last_screenshot, caption, proxy_url=proxy_for_tg)

    except Exception as e:
        err_msg = (
            f"❌ <b>[FPS.ms 账号初始化失败]</b>\n"
            f"账号：<code>{esc(name)}</code>\n"
            f"时间：<code>{now_str}</code>\n"
            f"原因：<code>{esc(str(e)[:500])}</code>"
        )
        print(f"  [Fatal] {e}")
        send_telegram_message(TG_BOT_TOKEN, TG_CHAT_ID, err_msg, proxy_url=proxy_for_tg)
    finally:
        if profile_dir:
            trim_profile_cache(profile_dir)
        if sb:
            sb.stop()


def main():
    accounts = load_accounts()
    print(f"[Init] 共加载 {len(accounts)} 个 FPS.ms 账号。")

    if not SKIP_JITTER and JITTER_MAX_SECONDS > 0:
        jitter = random.randint(10, JITTER_MAX_SECONDS)
        print(f"[Jitter] 随机延迟 {jitter} 秒后启动...")
        time.sleep(jitter)

    random.shuffle(accounts)
    used_ips: dict[str, str] = {}

    for idx, acc in enumerate(accounts):
        run_account(acc, used_ips, total_accounts=len(accounts))
        if idx < len(accounts) - 1:
            cooldown = random.randint(ACCOUNT_COOLDOWN_MIN, ACCOUNT_COOLDOWN_MAX)
            print(f"[Cooldown] 账号切换冷却 {cooldown} 秒...")
            time.sleep(cooldown)

    print("\n[Done] 本轮所有账号保活任务执行完毕。")


if __name__ == "__main__":
    main()
