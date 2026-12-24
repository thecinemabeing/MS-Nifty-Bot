"""
telegram_bridge.py
==================
Standalone Telegram bridge used before main.py can start (main.py runs its
Telegram control loop only after a successful Kite login). Polls Telegram,
answers /start /login /status, exchanges /token request_tokens with Kite
(replies show the exact error on failure), saves today's access token, then
exits so main.py can take over Telegram polling.

Run:
    python3 telegram_bridge.py
"""

from __future__ import annotations

import json
import time
import urllib.parse
import urllib.request
from datetime import date, datetime

from config import CONFIG

TOKEN = CONFIG.alerting.telegram_bot_token
CHAT = str(CONFIG.alerting.telegram_chat_id)
BASE = f"https://api.telegram.org/bot{TOKEN}"


def api(method: str, _timeout: int = 30, **kw) -> dict:
    data = urllib.parse.urlencode(kw).encode() if kw else None
    with urllib.request.urlopen(BASE + "/" + method, data=data, timeout=_timeout) as r:
        return json.load(r)


def send(text: str) -> None:
    try:
        api("sendMessage", chat_id=CHAT, text=text)
        print(f"BRIDGE| replied: {text[:70]}", flush=True)
    except Exception as e:
        print(f"BRIDGE| send failed: {type(e).__name__} {str(e)[:100]}", flush=True)


def save_token(request_token: str) -> dict:
    from kiteconnect import KiteConnect

    kc = KiteConnect(api_key=CONFIG.kite.api_key)
    data = kc.generate_session(request_token, api_secret=CONFIG.kite.api_secret)
    access_token = data["access_token"]
    kc.set_access_token(access_token)
    profile = kc.profile()
    path = CONFIG.kite.tokens_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "access_token": access_token,
        "user_id": profile.get("user_id", ""),
        "login_date": date.today().isoformat(),
        "generated_at": datetime.now().isoformat(),
    }, indent=2))
    path.chmod(0o600)
    return profile


def main() -> None:
    print("BRIDGE| polling started", flush=True)
    try:
        api("deleteWebhook", drop_pending_updates=False)
    except Exception:
        pass
    send("V2 paper bot bridge online. Send /login for the Kite link, complete the browser login, then send /token <request_token> here. Success or the exact error will be shown here.")
    offset = None
    while True:
        try:
            kw = {"timeout": 25, "allowed_updates": '["message"]'}
            if offset:
                kw["offset"] = offset
            updates = api("getUpdates", _timeout=35, **kw)
        except Exception as e:
            print(f"BRIDGE| poll error: {type(e).__name__} {str(e)[:100]}", flush=True)
            time.sleep(3)
            continue

        for upd in updates.get("result", []):
            offset = upd["update_id"] + 1
            msg = upd.get("message") or {}
            if str((msg.get("chat") or {}).get("id", "")) != CHAT:
                continue
            text = (msg.get("text") or "").strip()
            first = text.split()[0] if text.split() else ""
            print(f"BRIDGE| msg: {first} len={len(text)}", flush=True)

            if text.startswith("/start"):
                send("Bridge online. /login gives the Kite link; /token <request_token> saves today's token. Main V2 paper bot starts right after a successful token save.")
            elif text.startswith("/login"):
                send(f"Kite login: https://kite.zerodha.com/connect/login?api_key={CONFIG.kite.api_key}&v=3\nAfter login, copy request_token from the redirect URL and send: /token <request_token>")
            elif text.startswith("/token"):
                parts = text.split(None, 1)
                raw = parts[1].strip() if len(parts) > 1 else ""
                pairs = urllib.parse.parse_qs(urllib.parse.urlparse(raw).query).get("request_token")
                request_token = pairs[0] if pairs else raw
                if not request_token:
                    send("Usage: /token <request_token> (or paste the full redirect URL). No token found in your message.")
                    continue
                try:
                    profile = save_token(request_token)
                    send(f"Kite token saved (user {profile.get('user_id')}). Bridge stopping now — main V2 paper bot will start and take over Telegram.")
                    print("BRIDGE| token saved, exiting", flush=True)
                    return
                except Exception as e:
                    send(f"Kite token exchange FAILED: {type(e).__name__}: {str(e)[:160]}\nRequest tokens are single-use. Do a fresh browser login and send the new /token immediately.")
            elif text.startswith("/status"):
                send("Bridge active. Main V2 paper bot (PAPER, Ladder ON) starts after a successful /token.")
            else:
                send("Bridge mode: use /login, then /token <request_token> after browser login. Full bot commands activate once the main bot starts.")


if __name__ == "__main__":
    main()
