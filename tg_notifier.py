import html
import os
import requests


def esc(text: str) -> str:
    return html.escape(str(text or ""))


def send_telegram_message(bot_token: str, chat_id: str, text: str, proxy_url: str | None = None):
    if not bot_token or not chat_id:
        print("[Telegram] 未配置 TG_BOT_TOKEN 或 TG_CHAT_ID，跳过通知。")
        return

    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    proxies = {"http": proxy_url, "https": proxy_url} if proxy_url else None
    try:
        resp = requests.post(
            url,
            data={"chat_id": chat_id, "text": text[:4000], "parse_mode": "HTML"},
            proxies=proxies,
            timeout=30,
        )
        if not resp.ok:
            print(f"[Telegram] 文本发送失败: {resp.status_code} - {resp.text}")
    except Exception as e:
        print(f"[Telegram] 文本发送异常: {e}")


def send_telegram_photo(
    bot_token: str,
    chat_id: str,
    image_path: str,
    caption: str,
    proxy_url: str | None = None,
):
    if not bot_token or not chat_id:
        print("[Telegram] 未配置 TG_BOT_TOKEN 或 TG_CHAT_ID，跳过通知。")
        return

    if not image_path or not os.path.exists(image_path):
        send_telegram_message(bot_token, chat_id, caption, proxy_url=proxy_url)
        return

    url = f"https://api.telegram.org/bot{bot_token}/sendPhoto"
    proxies = {"http": proxy_url, "https": proxy_url} if proxy_url else None
    safe_caption = caption[:1000]

    try:
        with open(image_path, "rb") as photo:
            resp = requests.post(
                url,
                data={"chat_id": chat_id, "caption": safe_caption, "parse_mode": "HTML"},
                files={"photo": photo},
                proxies=proxies,
                timeout=45,
            )
        if resp.ok:
            print("[Telegram] 截图通知发送成功。")
        else:
            print(f"[Telegram] 截图发送失败: {resp.status_code} - {resp.text}")
            # 回退为纯文本通知，避免漏报
            send_telegram_message(bot_token, chat_id, caption, proxy_url=proxy_url)
    except Exception as e:
        print(f"[Telegram] 截图发送异常: {e}")
