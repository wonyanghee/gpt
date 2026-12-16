"""
한텍 선물 자동매매 (G1) 텔레그램 알림 모듈
"""
import os
import requests


def send_telegram(message: str) -> bool:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        return False
    try:
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        res = requests.post(url, json={"chat_id": chat_id, "text": f"[한텍 자동매매 G1]\n{message}"}, timeout=10)
        return res.status_code == 200
    except Exception:
        return False
