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

COMMON_VIEWPORTS = [
    {"width": 1366, "height": 768},
    {"width": 1440, "height": 900},
    {"width": 1536, "height": 864},
    {"width": 1600, "height": 900},
    {"width": 1920, "height": 1080},
]


def human_pause(min_s: float = 1.2, max_s: float = 3.0):
    time.sleep(random.uniform(min_s, max_s))


def human_type(locator, text: str):
    locator.click()
    human_pause(0.3, 0.7)
    locator.fill("")
    human_pause(0.2, 0.4)
    locator.press_sequentially(text, delay=random.randint(55, 145))


def human_click(page, locator):
    box = locator.bounding_box()
    if box:
        x = box["x"] + box["width"] * random.uniform(0.3, 0.7)
        y = box["y"] + box["height"] * random.uniform(0.3, 0.7)
        page.mouse.move(x, y, steps=random.randint(8, 18))
        human_pause(0.15, 0.45)
        page.mouse.click(x, y)
    else:
        locator.click()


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


def get_account_profile(email: str) -> tuple[str, dict]:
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

    meta_path = os.path.join(profile_dir, "profile_meta.json")
    if os.path.exists(meta_path):
        with open(meta_path, "r", encoding="utf-8") as f:
            meta = json.load(f)
    else:
        meta = {"viewport": random.choice(COMMON_VIEWPORTS)}
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump(meta, f, indent=2)

    return profile_dir, meta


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


def wait_for_turnstile(page, max_wait: int = 42) -> bool:
    print("  [Turnstile] 等待 Cloudflare 验证...")
    start = time.time()
    clicked_times = 0

    while time.time() - start < max_wait:
        token = page.evaluate(
            """() => {
                const el = document.querySelector('input[name="cf-turnstile-response"]');
                return el ? el.value : '';
            }"""
        )
        if token and len(token) > 20:
            print("  [Turnstile] 验证通过。")
            return True

        elapsed = time.time() - start
        if (elapsed > 10 and clicked_times == 0) or (elapsed > 24 and clicked_times == 1):
            try:
                iframe = page.locator("iframe[src*='challenges.cloudflare.com']").first
                if iframe.is_visible(timeout=1000):
                    box = iframe.bounding_box()
                    if box:
                        tx = box["x"] + random.uniform(24, 36)
                        ty = box["y"] + box["height"] * random.uniform(0.42, 0.58)
                        page.mouse.move(tx, ty, steps=random.randint(10, 20))
                        human_pause(0.2, 0.5)
                        page.mouse.click(tx, ty)
                        clicked_times += 1
                        print(f"  [Turnstile] 执行第 {clicked_times} 次模拟点击...")
            except Exception:
                pass
        time.sleep(2)
    return False


def ensure_logged_in(page, email: str, password: str):
    page.goto("https://panel.fps.ms/dashboard", wait_until="domcontentloaded", timeout=60000)
    try:
        page.wait_for_load_state("networkidle", timeout=15000)
    except Exception:
        pass
    human_pause(2.5, 4.5)
    dismiss_cookie_banner(page)

    if "/auth/login" not in page.url:
        print("  [Auth] 复用缓存会话成功，无需重新登录。")
        return

    print("  [Auth] 会话已失效，执行登录...")
    email_input = page.locator(
        "input[placeholder='Email' i], input[type='email'], input[name='email'], input[id='email'], input[name='username']"
    ).first
    pwd_input = page.locator(
        "input[placeholder='Password' i], input[type='password'], input[name='password'], input[id='password']"
    ).first
    email_input.wait_for(state="visible", timeout=20000)

    human_type(email_input, email)
    human_pause(0.6, 1.5)
    human_type(pwd_input, password)
    human_pause(1.0, 2.0)

    if not wait_for_turnstile(page):
        raise RuntimeError("Cloudflare Turnstile 验证超时，请检查节点 IP 纯净度。")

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


def discover_server_ids(page) -> list[str]:
    hrefs = page.evaluate(
        """() => Array.from(document.querySelectorAll('a[href*="/server/"]')).map(a => a.getAttribute('href'))"""
    )
    ids = []
    for href in hrefs:
        m = re.search(r"/server/([a-zA-Z0-9_-]+)", href or "")
        if m and m.group(1) not in ids:
            ids.append(m.group(1))
    return ids


def process_single_server(page, server_id: str, screenshot_path: str) -> str:
    billing_url = f"https://panel.fps.ms/server/{server_id}/billing"
    print(f"  [Renew] 访问服务器 {server_id} 账单页...")
    page.goto(billing_url, wait_until="domcontentloaded", timeout=60000)
    try:
        page.wait_for_load_state("networkidle", timeout=15000)
    except Exception:
        pass
    human_pause(2.5, 4.5)
    dismiss_cookie_banner(page)

    renew_btn = page.locator("button:has-text('Renew Now'), button:has-text('Renew')").first
    if renew_btn.is_visible(timeout=5000) and renew_btn.is_enabled():
        btn_text = renew_btn.inner_text().strip()
        print(f"  [Renew] 点击按钮: {btn_text}")
        human_click(page, renew_btn)
        human_pause(5.0, 7.5)
        try:
            page.wait_for_load_state("networkidle", timeout=15000)
        except Exception:
            pass
        page.screenshot(path=screenshot_path, full_page=False)
        return f"✅ 服务器 <code>{esc(server_id)}</code> 续期成功（<code>{esc(btn_text)}</code>）"

    page.screenshot(path=screenshot_path, full_page=False)
    return f"ℹ️ 服务器 <code>{esc(server_id)}</code> 暂无需续期（未到窗口期）"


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

        profile_dir, meta = get_account_profile(email)
        tz_id = custom_tz or exit_info.get("timezone") or "Europe/Amsterdam"
        safe_tag = re.sub(r"[^a-zA-Z0-9_-]", "_", name)[:24]
        last_screenshot = os.path.join(SHOTS_DIR, f"{safe_tag}.png")

        launch_kwargs = {
            "user_data_dir": profile_dir,
            "channel": "chrome",
            "headless": False,
            "viewport": meta["viewport"],
            "locale": "en-US",
            "timezone_id": tz_id,
            "args": [
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--disable-dev-shm-usage",
                "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
            ],
        }
        if sb:
            launch_kwargs["proxy"] = {"server": sb.socks5_proxy_url}
            launch_kwargs["args"].append("--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1")

        results = []
        with sync_playwright() as p:
            context = p.chromium.launch_persistent_context(**launch_kwargs)
            page = context.pages[0] if context.pages else context.new_page()

            try:
                ensure_logged_in(page, email, password)
                sids = configured_sids if configured_sids else discover_server_ids(page)

                if not sids:
                    page.screenshot(path=last_screenshot, full_page=False)
                    results.append("⚠️ 仪表盘未发现任何服务器")
                else:
                    for idx, sid in enumerate(sids):
                        shot_path = os.path.join(SHOTS_DIR, f"{safe_tag}_{sid}.png")
                        res = process_single_server(page, sid, shot_path)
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
