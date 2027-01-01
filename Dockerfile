import os
from urllib.parse import urljoin
from telegram.ext import Application

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
WEBHOOK_URL = os.getenv("WEBHOOK_URL", "").strip().rstrip("/")
WEBHOOK_PATH = os.getenv("WEBHOOK_PATH", "webhook").strip("/")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()
PORT = int(os.getenv("PORT", "10000"))


def build_webhook_endpoint() -> str:
    if not WEBHOOK_URL:
        return ""
    if WEBHOOK_URL.endswith(f"/{WEBHOOK_PATH}"):
        return WEBHOOK_URL
    return urljoin(f"{WEBHOOK_URL}/", WEBHOOK_PATH)


async def post_init(app: Application) -> None:
    endpoint = build_webhook_endpoint()
    if endpoint:
        kwargs = {
            "url": endpoint,
            "drop_pending_updates": True,
        }
        if WEBHOOK_SECRET:
            kwargs["secret_token"] = WEBHOOK_SECRET
        await app.bot.set_webhook(**kwargs)


def run_bot(app: Application) -> None:
    endpoint = build_webhook_endpoint()
    if endpoint:
        kwargs = {
            "listen": "0.0.0.0",
            "port": PORT,
            "url_path": WEBHOOK_PATH,
            "webhook_url": endpoint,
            "drop_pending_updates": True,
        }
        if WEBHOOK_SECRET:
            kwargs["secret_token"] = WEBHOOK_SECRET
        app.run_webhook(**kwargs)
    else:
        app.run_polling(drop_pending_updates=True)
