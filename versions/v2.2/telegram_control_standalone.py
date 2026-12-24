#!/usr/bin/env python3
"""Standalone Telegram control for a trading bot (shareable single file).

Send THIS FILE to your friend. It has no secrets and does not import
anything from the original bot project. He uses his OWN Telegram bot
token + his OWN chat id, and wires his own strategy via `hooks`.

Setup for the friend
--------------------
1. Create a bot: Telegram -> @BotFather -> /newbot -> copy the token.
2. Start the bot (send it any message), then get your chat id:
   open https://api.telegram.org/bot<TOKEN>/getUpdates and read
   result[0].message.chat.id
3. Set environment variables (never hardcode/paste the token anywhere):
       export TELEGRAM_BOT_TOKEN="his_token_here"
       export TELEGRAM_CHAT_ID="his_chat_id_here"
4. Wire his strategy (example):

    import os, threading
    from telegram_control_standalone import TelegramControl

    ctl = TelegramControl(
        bot_token=os.environ["TELEGRAM_BOT_TOKEN"],
        chat_id=os.environ["TELEGRAM_CHAT_ID"],
        hooks={
            "status": lambda: f"Pos: {my_position} | NIFTY: {spot}",
            "pnl":    lambda: f"PnL today: {daily_pnl}",
            "adx":    lambda: f"ADX: {adx_value}",        # optional
            "login":  lambda: kite.login_url(),          # optional
            "token":  lambda raw: save_kite_token(raw),  # optional, returns reply str
            "on_panic": square_off_all,                  # optional
            "on_restart": restart_bot,                   # optional
        },
    )
    threading.Thread(target=ctl.start_loop, daemon=True).start()

    # in his main loop:
    #   if ctl.panic_requested(): ...square off...
    #   state = ctl.read_control().get("state")   # "RUNNING" / "STOPPED"

Commands: /start /stop /status /pnl /adx /login /token /restart
          /panic YES /autosuggest /lid (inline Lid Awake ON/OFF buttons)
Stdlib only. Python 3.9+.
"""
import json
import os
import re
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

# --- Lid-awake (BetterDisplay virtual screen) settings -------------------
# Change the screen name if your virtual screen has a different name.
LID_SCREEN = "TailRemoteVirtual"

import logging

_log = logging.getLogger("telegram_control")
if not _log.handlers:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(name)s | %(message)s")


def _bd_cli():
    return shutil.which("betterdisplaycli") or "/opt/homebrew/bin/betterdisplaycli"


def _run_bd(args, timeout=35):
    try:
        r = subprocess.run([_bd_cli()] + list(args), capture_output=True, text=True, timeout=timeout)
        return r.returncode, ((r.stdout or "") + (r.stderr or "")).strip()
    except Exception as e:
        return -1, str(e)


def lid_awake_status(screen=LID_SCREEN):
    """True = virtual screen connected (lid-awake ON), False = off, None = unknown."""
    try:
        if subprocess.run(["pgrep", "-x", "BetterDisplay"], capture_output=True, timeout=5).returncode != 0:
            return False
    except Exception:
        pass
    rc, out = _run_bd(["get", f"-name={screen}", "-connected"], timeout=20)
    if rc != 0 or not out:
        return None
    m = re.findall(r"\b(on|off)\b", out.lower())
    if not m:
        return None
    return m[0] == "on"


def _set_disablesleep(on):
    """Best-effort `pmset -a disablesleep 1|0` via passwordless sudo.

    Works only after a one-time sudoers rule allows exactly these two
    pmset commands; otherwise returns False and the virtual screen
    (AC clamshell) path still applies."""
    try:
        r = subprocess.run(["sudo", "-n", "/usr/bin/pmset", "-a", "disablesleep", "1" if on else "0"],
                           capture_output=True, text=True, timeout=10)
        return r.returncode == 0
    except Exception:
        return False


def set_lid_awake(on, screen=LID_SCREEN):
    """Toggle the BetterDisplay virtual screen that keeps the Mac awake
    lid-closed (clamshell/travel mode). ON also launches BetterDisplay
    and re-creates the virtual screen if it was discarded."""
    try:
        batt = _set_disablesleep(on)
        if on:
            try:
                running = subprocess.run(["pgrep", "-x", "BetterDisplay"], capture_output=True, timeout=10).returncode == 0
            except Exception:
                running = False
            if not running:
                subprocess.run(["/usr/bin/open", "-a", "BetterDisplay"], capture_output=True, timeout=15)
                time.sleep(3)
            _, ids = _run_bd(["get", "-identifiers"], timeout=20)
            if screen not in ids:
                _run_bd(["create", "-deviceType=virtualScreen", f"-virtualScreenName={screen}",
                         "-aspectWidth=16", "-aspectHeight=9"])
                time.sleep(1)
            _run_bd(["set", f"-name={screen}", "-connected=on"])
        else:
            _run_bd(["set", f"-name={screen}", "-connected=off"])
    except Exception as e:
        _log.warning("set_lid_awake(%s) failed: %s", on, e)
        return f"⚠️ Lid awake {'ON' if on else 'OFF'} failed: {e}"
    st = lid_awake_status(screen)
    if on:
        if st is True:
            msg = ("🟢 Lid Awake ON - virtual screen connected. Mac stays awake "
                   "with lid closed (keep AC plugged in, ventilated).")
            msg += " Battery lid-awake enabled too (disablesleep on)." if batt else \
                " Battery mode not enabled yet - one-time Terminal sudo setup needed."
            return msg
        return "⚠️ Lid Awake ON command sent but status not confirmed on - check BetterDisplay."
    if st is False:
        msg = ("🔴 Lid Awake OFF - virtual screen disconnected. "
               "Mac will sleep normally when the lid closes.")
        if not batt:
            msg += " Note: battery disablesleep may still be on - run `sudo pmset -a disablesleep 0` in Terminal."
        return msg
    return "⚠️ Lid Awake OFF command sent but status unknown - check BetterDisplay."


def lid_keyboard():
    return {"inline_keyboard": [[
        {"text": "🟢 Lid Awake ON", "callback_data": "lid_on"},
        {"text": "🔴 Lid Awake OFF", "callback_data": "lid_off"},
    ]]}


class TelegramControl:
    """Telegram command control loop for one bot + one allowed chat.

    hooks (all optional):
      status() -> str        extra lines for /status (lid line is appended)
      pnl() -> str           reply for /pnl
      adx() -> str           reply for /adx
      login() -> str         reply for /login (e.g. broker login URL)
      token(raw: str) -> str reply for /token <value> (save it your way)
      on_start() / on_stop() / on_panic() / on_restart()   side effects
      lid_status() -> True/False/None                     lid state override
      set_lid(on: bool) -> str result message override
    """

    def __init__(self, bot_token, chat_id, hooks=None, control_file=None,
                 panic_file=None, restart_file=None, lid_screen=LID_SCREEN,
                 restart_signal=False):
        self.bot_token = bot_token
        self.chat_id = str(chat_id)
        self.hooks = hooks or {}
        base = Path.home() / ".nifty_bot"
        self.control_file = Path(control_file) if control_file else base / "bot_control.json"
        self.panic_file = Path(panic_file) if panic_file else base / "panic.flag"
        self.restart_file = Path(restart_file) if restart_file else base / "restart_requested"
        self.lid_screen = lid_screen
        self.restart_signal = restart_signal
        self._auto_suggest_enabled = True
        self.control_file.parent.mkdir(parents=True, exist_ok=True)

    # -- low-level Telegram API -------------------------------------------
    def _api(self, method, payload=None, timeout=35):
        if not self.bot_token:
            return None, "NO_TOKEN"
        url = f"https://api.telegram.org/bot{self.bot_token}/{method}"
        try:
            data = json.dumps(payload).encode("utf-8") if payload is not None else None
            headers = {"Content-Type": "application/json"} if data is not None else {}
            req = urllib.request.Request(url, data=data, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode()), None
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read().decode("utf-8", errors="replace")
            except Exception:
                pass
            desc = body
            try:
                desc = json.loads(body).get("description") or body
            except Exception:
                pass
            return None, f"HTTP_{e.code}:{desc}"
        except (TimeoutError, socket.timeout):
            return None, "TIMEOUT"
        except Exception as e:
            return None, str(e)

    def _get_updates(self, offset=None):
        params = {"timeout": 30}
        if offset is not None:
            params["offset"] = offset
        if not self.bot_token:
            return {"ok": False}
        url = f"https://api.telegram.org/bot{self.bot_token}/getUpdates?{urllib.parse.urlencode(params)}"
        try:
            req = urllib.request.Request(url)
            with urllib.request.urlopen(req, timeout=40) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read().decode("utf-8", errors="replace")
            except Exception:
                pass
            desc = body
            try:
                desc = json.loads(body).get("description") or body
            except Exception:
                pass
            _log.warning("getUpdates failed: HTTP %s %s", e.code, desc)
            return {"ok": False, "error_code": e.code, "description": desc}
        except (TimeoutError, socket.timeout):
            return {"ok": False, "timeout": True}
        except Exception as e:
            _log.warning("getUpdates failed: %s", e)
            return {"ok": False}

    def _send_message(self, text, chat_id=None, reply_markup=None):
        if not self.bot_token or not (chat_id or self.chat_id):
            return False
        if text and len(text) > 4096:
            text = text[:4090] + "\n..."
        payload = {"chat_id": chat_id or self.chat_id, "text": text}
        if reply_markup:
            payload["reply_markup"] = reply_markup
        data, err = self._api("sendMessage", payload, timeout=15)
        if err:
            _log.warning("sendMessage failed: %s", err)
            return False
        return bool(data and data.get("ok"))

    # -- control state ------------------------------------------------------
    def write_control(self, state):
        try:
            self.control_file.write_text(json.dumps({"state": state, "updated_at": time.time()}))
        except Exception:
            pass

    def read_control(self):
        if not self.control_file.exists():
            return {"state": "RUNNING"}
        try:
            return json.loads(self.control_file.read_text())
        except Exception:
            return {"state": "RUNNING"}

    def request_panic(self):
        try:
            self.panic_file.write_text(json.dumps({"ts": time.time()}))
        except Exception:
            pass

    def clear_panic(self):
        try:
            if self.panic_file.exists():
                self.panic_file.unlink()
        except Exception:
            pass

    def panic_requested(self):
        return self.panic_file.exists()

    def request_restart(self):
        try:
            self.restart_file.write_text("1")
        except Exception:
            pass
        self._send_message("🔄 Restart requested - shutting down bot now (supervisor will relaunch).")
        hook = self.hooks.get("on_restart")
        if hook is not None:
            try:
                hook()
            except Exception:
                _log.exception("on_restart hook failed")
        if self.restart_signal:
            try:
                import signal as _signal
                time.sleep(1.0)
                os.kill(os.getpid(), _signal.SIGTERM)
            except Exception:
                _log.exception("request_restart: failed to signal self")

    def restart_requested(self):
        return self.restart_file.exists()

    def clear_restart(self):
        try:
            if self.restart_file.exists():
                self.restart_file.unlink()
        except Exception:
            pass

    # -- hooks / lid ----------------------------------------------------------
    def _call_hook(self, name, *args):
        fn = self.hooks.get(name)
        if fn is None:
            return None
        try:
            return fn(*args)
        except Exception:
            _log.exception("hook %s failed", name)
            return None

    def lid_status(self):
        fn = self.hooks.get("lid_status")
        if fn is not None:
            try:
                return fn()
            except Exception:
                _log.exception("lid_status hook failed")
                return None
        return lid_awake_status(self.lid_screen)

    def _lid_label(self):
        st = self.lid_status()
        return "ON" if st is True else ("OFF" if st is False else "unknown")

    def set_lid(self, on):
        fn = self.hooks.get("set_lid")
        if fn is not None:
            try:
                return str(fn(on))
            except Exception as e:
                _log.exception("set_lid hook failed")
                return f"⚠️ Lid awake failed: {e}"
        return set_lid_awake(on, self.lid_screen)

    # -- command registration ----------------------------------------------
    def _set_my_commands(self):
        commands = [
            {"command": "start", "description": "Trading ON"},
            {"command": "stop", "description": "Trading OFF"},
            {"command": "status", "description": "Status"},
            {"command": "pnl", "description": "PnL"},
            {"command": "adx", "description": "ADX Live"},
            {"command": "login", "description": "Broker login link"},
            {"command": "token", "description": "Save daily token"},
            {"command": "restart", "description": "Restart bot"},
            {"command": "panic", "description": "Stop + square-off"},
            {"command": "autosuggest", "description": "Auto [ON/OFF]"},
            {"command": "lid", "description": "Lid awake ON/OFF buttons"},
        ]
        payload = {"commands": commands}
        if self.chat_id:
            payload["scope"] = {"type": "chat", "chat_id": self.chat_id}
        res, err = self._api("setMyCommands", payload, timeout=15)
        if err:
            _log.warning("setMyCommands failed: %s", err)
        else:
            _log.info("setMyCommands registered: %d commands scope=chat %s", len(commands), self.chat_id)
        return res, err

    def register_commands(self):
        res, err = self._set_my_commands()
        if isinstance(res, dict):
            return res.get("ok", False), err
        return bool(res), err

    # -- one update ------------------------------------------------------------
    def handle_update(self, upd):
        cb = upd.get("callback_query")
        if cb:
            cb_chat = str((cb.get("message") or {}).get("chat", {}).get("id") or "")
            cb_data = cb.get("data") or ""
            if cb_chat == self.chat_id and cb_data in ("lid_on", "lid_off"):
                res = self.set_lid(cb_data == "lid_on")
                self._api("answerCallbackQuery",
                          {"callback_query_id": cb.get("id"),
                           "text": "Lid Awake ON" if cb_data == "lid_on" else "Lid Awake OFF"},
                          timeout=10)
                self._send_message(res, chat_id=cb_chat)
            return
        msg = upd.get("message") or upd.get("edited_message")
        if not msg:
            return
        chat_id = str(msg.get("chat", {}).get("id"))
        if chat_id != self.chat_id:
            return
        raw = (msg.get("text") or "").strip()
        text = raw.lower()

        if text in ["/start", "/start_trading", "/resume", "start"]:
            self.clear_panic()
            self.write_control("RUNNING")
            self._call_hook("on_start")
            self._send_message("✅ Trading ENABLED")
        elif text in ["/stop", "/stop_trading", "/pause", "stop"]:
            self.write_control("STOPPED")
            self._call_hook("on_stop")
            self._send_message("⛔ Trading DISABLED - no new trades")
        elif text in ["/status", "status"]:
            st = self.read_control().get("state")
            lid_s = self._lid_label()
            base = self._call_hook("status")
            if base is None:
                base = f"📊 Trading Status: {st}"
            self._send_message(f"{base}\nLid Awake: {lid_s}")
        elif text in ["/pnl", "pnl", "/report"]:
            out = self._call_hook("pnl")
            self._send_message(out if out is not None else "📈 PnL hook not connected in this bot.")
        elif text in ["/adx", "/adxlive", "adx"]:
            out = self._call_hook("adx")
            self._send_message(out if out is not None else "ADX hook not connected in this bot.")
        elif text in ["/login", "login"]:
            out = self._call_hook("login")
            self._send_message(out if out is not None else "Login hook not connected in this bot.")
        elif text.startswith("/token ") or text.startswith("/token@") or text == "/token":
            fn = self.hooks.get("token")
            if fn is None:
                self._send_message("Token saving not configured in this bot (add hooks['token']).")
            else:
                parts = raw.split(None, 1)
                value = parts[1].strip() if len(parts) > 1 else ""
                if not value:
                    self._send_message("Usage: /token <value> (or paste redirect URL)")
                else:
                    try:
                        self._send_message(str(fn(value)))
                    except Exception as e:
                        self._send_message(f"Token error: {e}")
        elif text == "/panic yes":
            self.write_control("STOPPED")
            self.request_panic()
            self._call_hook("on_panic")
            self._send_message("🚨 PANIC: trading STOPPED, square-off requested. Verify positions/orders.")
        elif text.startswith("/panic"):
            self._send_message("⚠️ Confirm with: /panic YES")
        elif text in ["/autosuggest", "/autosuggestion", "/auto_suggestion", "/auto"]:
            self._auto_suggest_enabled = not self._auto_suggest_enabled
            self._send_message(f"Auto suggestions: {'ON' if self._auto_suggest_enabled else 'OFF'}")
        elif text in ["/lid", "/lidawake", "/lidstatus"]:
            st_s = self._lid_label()
            self._send_message(
                f"💻 Mac Lid Awake: {st_s}\n"
                "ON = virtual screen connected, Mac stays awake lid-closed (travel mode, AC plugged).\n"
                "OFF = virtual screen disconnected, normal lid sleep.",
                reply_markup=lid_keyboard())
        elif text in ["/restart", "/restart_bot"]:
            if self.restart_requested():
                self._send_message("🔄 Restart already requested - waiting for supervisor to relaunch.")
            else:
                self.request_restart()

    # -- loop ---------------------------------------------------------------------
    def start_loop(self):
        _log.info("Telegram command listener started. Commands: /start /stop /status /pnl /adx /login /token /panic /restart /autosuggest /lid")
        self.write_control("RUNNING")
        self._set_my_commands()
        self._api("deleteWebhook", {"drop_pending_updates": True}, timeout=15)
        self._send_message(
            "🤖 Bot Control Ready\n"
            "/start - Trading ON\n/stop - Trading OFF\n/status - Status\n/pnl - PnL\n/adx - ADX Live\n"
            "/login - Broker login link\n/token <value> - Save daily token\n/panic YES - Stop + square-off\n"
            "/restart - Restart bot (supervisor relaunches)\n/autosuggest - Auto [ON/OFF]\n"
            "/lid - Lid awake ON/OFF buttons (travel mode)")
        offset = None
        conflict_backoff = 5
        while True:
            try:
                updates = self._get_updates(offset)
                if updates.get("error_code") == 409:
                    _log.warning("Telegram getUpdates 409 conflict (another poller/webhook). Backing off %ss.", conflict_backoff)
                    time.sleep(conflict_backoff)
                    conflict_backoff = min(conflict_backoff * 2, 120)
                    continue
                conflict_backoff = 5
                if updates.get("timeout"):
                    continue
                if updates.get("ok") and updates.get("result"):
                    for upd in updates["result"]:
                        offset = upd["update_id"] + 1
                        self.handle_update(upd)
                time.sleep(2)
            except Exception as e:
                _log.warning("control loop error: %s", e)
                time.sleep(5)


def main():
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat = os.environ.get("TELEGRAM_CHAT_ID", "")
    if not token or not chat:
        raise SystemExit("Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in the environment first (see docstring).")
    TelegramControl(token, chat).start_loop()


if __name__ == "__main__":
    main()

