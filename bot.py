import hashlib
import hmac
import html
import json
import logging
import os
import re
import sqlite3
import sys
import threading
import time
import traceback
from collections import defaultdict, deque
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from threading import Lock
from urllib.parse import parse_qsl
from zoneinfo import ZoneInfo

import telebot
from flask import Flask, Response, jsonify, request
from telebot import types
from telebot.apihelper import ApiTelegramException
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix
from widget_renderer import render_widget_png

# --- НАСТРОЙКИ И ОКРУЖЕНИЕ ---
TOKEN = (os.environ.get("BOT_TOKEN") or "").strip()
if not TOKEN:
    raise RuntimeError("Не задана переменная окружения BOT_TOKEN")

_admins_raw = os.environ.get("ADMINS", "")
try:
    ADMINS = [int(x.strip()) for x in _admins_raw.split(",") if x.strip()]
except ValueError:
    raise RuntimeError("Переменная ADMINS должна содержать ID через запятую")

BY_TZ = ZoneInfo("Europe/Minsk")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_FILE = os.environ.get("DB_PATH", os.path.join(BASE_DIR, "bot_webapp_data.db"))
MINIAPP_SHORT_NAME = "ezs"
AUTH_MAX_AGE = 6 * 3600
ADMIN_LINK_TTL = 3600
ALERT_COOLDOWN = 600
SATURDAY_SWITCH_HOUR = 14
SUBJECT_HORIZON_DAYS = 56

_LOG_FMT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"


class RedactingFormatter(logging.Formatter):
    def format(self, record):
        return super().format(record).replace(TOKEN, "***")


logging.basicConfig(level=logging.INFO, format=_LOG_FMT)
for _h in logging.getLogger().handlers:
    _h.setFormatter(RedactingFormatter(_LOG_FMT))
log = logging.getLogger("IgrikWebAppBotRender")

bot = telebot.TeleBot(TOKEN, threaded=True, num_threads=8)

_bot_username_cache = (os.environ.get("BOT_USERNAME") or "").strip() or None
_render_url_cache = (os.environ.get("WEBAPP_URL") or "").strip() or None


def get_bot_username():
    global _bot_username_cache
    if _bot_username_cache:
        return _bot_username_cache
    try:
        _bot_username_cache = bot.get_me().username
    except Exception as e:
        log.warning("Не удалось получить username бота через get_me(): %s", e)
    return _bot_username_cache or ""


def get_webapp_url():
    global _render_url_cache
    if _render_url_cache:
        return _render_url_cache
    external_url = (os.environ.get("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")
    if external_url:
        _render_url_cache = f"{external_url}/webapp"
        return _render_url_cache
    return "https://igrik-bot.onrender.com/webapp"


db_lock = Lock()


# --- УВЕДОМЛЕНИЯ АДМИНИСТРАТОРАМ В ЛС ---
_alert_last_sent = {}
_alert_lock = Lock()
_ALERT_MAX_KEYS = 500


def _can_send_alert(key):
    now = time.time()
    with _alert_lock:
        if now - _alert_last_sent.get(key, 0) < ALERT_COOLDOWN:
            return False
        if len(_alert_last_sent) > _ALERT_MAX_KEYS:
            for k in [k for k, t in _alert_last_sent.items() if now - t > ALERT_COOLDOWN]:
                del _alert_last_sent[k]
        _alert_last_sent[key] = now
    return True


def _send_dm_to_admins(html_text):
    safe_html = str(html_text).replace(html.escape(TOKEN), "***").replace(TOKEN, "***")
    for admin_id in ADMINS:
        try:
            bot.send_message(admin_id, safe_html[:4000], parse_mode="HTML")
        except Exception as e:
            log.warning("Не удалось отправить уведомление админу %s в ЛС: %s", admin_id, e)


def notify_admins(text, key=None):
    raw = str(text).replace(TOKEN, "***")
    alert_key = key or f"msg:{raw[:80]}"
    if not _can_send_alert(alert_key):
        return
    formatted = f"⚠️ <b>Уведомление бота</b>\n\n{html.escape(raw[:3800])}"
    _send_dm_to_admins(formatted)


def notify_admins_crash(context_title, exc_type, exc_value, exc_tb, key=None):
    exc_name = getattr(exc_type, "__name__", str(exc_type))
    alert_key = key or f"crash:{context_title}:{exc_name}"
    if not _can_send_alert(alert_key):
        return
    tb_text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb)) if exc_tb else ""
    tb_tail = tb_text[-1700:] if len(tb_text) > 1700 else tb_text
    report = (
        f"🚨 <b>Падение / ошибка бота: {html.escape(str(context_title))}</b>\n"
        f"<b>Тип:</b> <code>{html.escape(str(exc_name))}</code>\n"
        f"<b>Ошибка:</b> {html.escape(str(exc_value))}"
    )
    if tb_tail.strip():
        report += f"\n\n<pre>{html.escape(tb_tail)}</pre>"
    _send_dm_to_admins(report)


def _on_sys_excepthook(exc_type, exc_value, exc_tb):
    if issubclass(exc_type, KeyboardInterrupt):
        sys.__excepthook__(exc_type, exc_value, exc_tb)
        return
    log.critical("Необработанное исключение в основном потоке", exc_info=(exc_type, exc_value, exc_tb))
    notify_admins_crash("MainThread", exc_type, exc_value, exc_tb, key="main_crash")
    sys.__excepthook__(exc_type, exc_value, exc_tb)


def _on_thread_excepthook(args):
    if issubclass(args.exc_type, SystemExit):
        return
    thread_name = args.thread.name if args.thread else "BackgroundThread"
    log.error(
        "Необработанное исключение в потоке %s",
        thread_name,
        exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
    )
    notify_admins_crash(
        thread_name,
        args.exc_type,
        args.exc_value,
        args.exc_traceback,
        key=f"thread:{thread_name}",
    )


sys.excepthook = _on_sys_excepthook
if hasattr(threading, "excepthook"):
    threading.excepthook = _on_thread_excepthook


@contextmanager
def get_db():
    conn = sqlite3.connect(DB_FILE, timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# --- ПРОВЕРКА ПОДПИСИ TELEGRAM INIT DATA ---
def verify_init_data(init_data):
    if not init_data:
        return None, None, None
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True))
        received_hash = pairs.pop("hash", None)
        if not received_hash:
            return None, None, None

        auth_date_str = pairs.get("auth_date")
        if not auth_date_str or time.time() - int(auth_date_str) > AUTH_MAX_AGE:
            return None, None, None

        check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
        secret = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
        calc = hmac.new(secret, check_string.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calc, received_hash):
            return None, None, None

        user = json.loads(pairs.get("user", "{}"))
        user_id = user.get("id")
        if not isinstance(user_id, int):
            return None, None, None
        return user_id, user.get("first_name") or "Студент", user.get("last_name") or ""
    except Exception as e:
        log.error("Ошибка проверки initData: %s", e)
        return None, None, None


# --- ЛИЧНАЯ АДМИН-ССЫЛКА ---
def _admin_link_key():
    return hashlib.sha256(b"admin-link|" + TOKEN.encode()).digest()


def make_admin_token(user_id):
    exp = int(time.time()) + ADMIN_LINK_TTL
    payload = f"{user_id}.{exp}"
    sig = hmac.new(_admin_link_key(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def verify_admin_token(token):
    if not token:
        return None
    try:
        uid_s, exp_s, sig = token.split(".")
        payload = f"{uid_s}.{exp_s}"
        calc = hmac.new(_admin_link_key(), payload.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calc, sig):
            return None
        if int(exp_s) < time.time():
            return None
        uid = int(uid_s)
        return uid if uid in ADMINS else None
    except Exception:
        return None


def get_request_user():
    user_id, first_name, last_name = verify_init_data(request.headers.get("X-Telegram-Init-Data", ""))
    if user_id is not None:
        return user_id, first_name, last_name
    uid = verify_admin_token(request.headers.get("X-Auth-Token", ""))
    if uid is not None:
        return uid, "Админ", ""
    return None, "Студент", ""


def safe_author(first_name, last_name):
    name = f"{first_name or ''} {last_name or ''}".strip()
    name = "".join(ch for ch in name if ch.isprintable())
    return name[:64] or "Студент"


# --- ИНТЕРФЕЙС МИНИ-ПРИЛОЖЕНИЯ ---
HTML_TEMPLATE = r"""
<!DOCTYPE html>
<html lang="ru">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover">
    <title>ЭЗС 12-26</title>
    <script src="https://telegram.org/js/telegram-web-app.js"></script>
    <style>
        :root {
            --bg: #0A0807;
            --text: #FFF6EC;
            --text-2: #B7A593;
            --text-3: #7D6D5E;
            --latte: #E9C9A4;
            --caramel-1: #E0A06A;
            --caramel-2: #A8683A;
            --ease: cubic-bezier(0.16, 1, 0.3, 1);
        }

        * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }

        html, body {
            margin: 0;
            background: var(--bg);
            color: var(--text);
            font-family: -apple-system, BlinkMacSystemFont, 'SF Pro Text', 'Segoe UI', Roboto, system-ui, sans-serif;
            -webkit-font-smoothing: antialiased;
            overflow-x: hidden;
        }

        .mesh {
            position: fixed;
            inset: -20%;
            z-index: 0;
            pointer-events: none;
            will-change: transform;
            transition: transform 0.6s var(--ease);
        }
        .blob {
            position: absolute;
            border-radius: 50%;
            filter: blur(90px);
            opacity: 0.3;
            animation: drift 22s ease-in-out infinite alternate;
        }
        .b1 { width: 55vw; height: 55vw; background: #C77B43; top: -6%; left: -10%; }
        .b2 { width: 50vw; height: 50vw; background: #6B3F22; top: 34%; right: -16%; animation-duration: 28s; }
        .b3 { width: 40vw; height: 40vw; background: #E9A86A; bottom: -4%; left: 18%; opacity: 0.16; animation-duration: 25s; }
        @keyframes drift {
            from { transform: translate3d(0, 0, 0) scale(1); }
            to { transform: translate3d(6vw, -4vh, 0) scale(1.12); }
        }

        #app {
            position: relative;
            z-index: 1;
            max-width: 460px;
            margin: 0 auto;
            padding: 14px 16px 120px;
            transform-origin: 50% 0;
            transition: transform 0.55s var(--ease), filter 0.45s var(--ease);
        }
        body.sheet-open #app {
            transform: scale(0.97);
            filter: brightness(0.6);
        }

        .glass {
            position: relative;
            background: linear-gradient(160deg, rgba(44, 33, 26, 0.62), rgba(20, 15, 12, 0.6));
            -webkit-backdrop-filter: blur(16px) saturate(150%);
            backdrop-filter: blur(16px) saturate(150%);
            border-radius: 22px;
            box-shadow:
                inset 0 1px 0 rgba(255, 255, 255, 0.06),
                0 1px 2px rgba(0, 0, 0, 0.45),
                0 18px 40px -22px rgba(0, 0, 0, 0.95);
        }
        .glass::before {
            content: '';
            position: absolute;
            inset: 0;
            border-radius: inherit;
            padding: 1px;
            background: linear-gradient(135deg, rgba(233, 201, 164, 0.38), rgba(233, 201, 164, 0.04) 42%, rgba(224, 160, 106, 0.28));
            -webkit-mask: linear-gradient(#000 0 0) content-box, linear-gradient(#000 0 0);
            -webkit-mask-composite: xor;
            mask-composite: exclude;
            pointer-events: none;
        }

        .hdr {
            display: flex;
            justify-content: space-between;
            align-items: center;
            margin: 6px 4px 4px;
        }
        .brand {
            font-size: 22px;
            font-weight: 800;
            letter-spacing: -0.02em;
        }
        .greet {
            font-size: 14px;
            color: var(--text-2);
            margin: 2px 4px 14px;
        }
        .badge {
            font-size: 11px;
            font-weight: 800;
            letter-spacing: 0.06em;
            padding: 6px 11px;
            border-radius: 999px;
            background: linear-gradient(135deg, var(--caramel-1), var(--caramel-2));
            color: #fff;
            box-shadow: 0 8px 18px -10px rgba(224, 160, 106, 0.9);
        }

        .seg {
            position: relative;
            display: flex;
            padding: 4px;
            border-radius: 18px;
            margin-bottom: 14px;
        }
        .seg-ind {
            position: absolute;
            left: 0;
            top: 4px;
            bottom: 4px;
            width: 0;
            border-radius: 14px;
            background: linear-gradient(135deg, var(--caramel-1), var(--caramel-2));
            box-shadow: 0 10px 24px -10px rgba(224, 160, 106, 0.8);
            transition: transform 0.55s var(--ease), width 0.55s var(--ease);
        }
        .seg button {
            position: relative;
            z-index: 1;
            flex: 1;
            border: 0;
            background: none;
            color: var(--text-2);
            font: inherit;
            font-size: 14px;
            font-weight: 700;
            padding: 11px 8px;
            border-radius: 14px;
            cursor: pointer;
            transition: color 0.35s var(--ease);
        }
        .seg button.on { color: #fff; }
        .seg-sm { padding: 3px; border-radius: 14px; margin-bottom: 16px; }
        .seg-sm .seg-ind { top: 3px; bottom: 3px; border-radius: 11px; }
        .seg-sm button { padding: 9px 6px; font-size: 12.5px; border-radius: 11px; }

        .hidden { display: none !important; }
        .enter { animation: enter 0.6s var(--ease) both; }
        @keyframes enter {
            from { opacity: 0; transform: translateY(12px) scale(0.985); }
            to { opacity: 1; transform: none; }
        }

        .stack { display: flex; flex-direction: column; gap: 14px; }
        .stack-sm { display: flex; flex-direction: column; gap: 12px; }

        .card {
            padding: 18px 18px 16px;
            border-radius: 24px;
            transform-style: preserve-3d;
            transition: transform 0.35s var(--ease), box-shadow 0.35s var(--ease);
            will-change: transform;
        }
        .card.today {
            box-shadow:
                0 0 0 1px rgba(224, 160, 106, 0.55),
                0 0 30px -6px rgba(224, 160, 106, 0.45),
                0 18px 40px -22px rgba(0, 0, 0, 0.95);
        }
        .card.today::before {
            background: linear-gradient(135deg, #F3C48F, rgba(224, 160, 106, 0.55) 45%, rgba(168, 104, 58, 0.5));
        }
        .shine {
            position: absolute;
            inset: 0;
            border-radius: inherit;
            background: radial-gradient(circle at var(--mx, 50%) var(--my, 50%), rgba(255, 240, 220, 0.16), transparent 55%);
            opacity: 0;
            transition: opacity 0.3s;
            pointer-events: none;
        }
        .card.tilt.active .shine { opacity: 1; }

        .dhead {
            display: flex;
            justify-content: space-between;
            align-items: center;
            margin-bottom: 12px;
        }
        .dname { font-size: 17px; font-weight: 800; letter-spacing: -0.01em; }
        .tag {
            font-size: 11px;
            font-weight: 700;
            padding: 5px 10px;
            border-radius: 999px;
            background: rgba(224, 160, 106, 0.14);
            color: var(--latte);
            border: 1px solid rgba(224, 160, 106, 0.35);
            white-space: nowrap;
        }
        .today-tag {
            font-size: 10px;
            font-weight: 800;
            letter-spacing: 0.14em;
            color: #F3C48F;
            margin-right: 8px;
        }

        .lesson-item {
            padding: 6px 0;
            border-bottom: 1px solid rgba(255, 255, 255, 0.03);
        }
        .lesson-item:last-child { border-bottom: none; }
        .lesson-meta {
            display: flex;
            justify-content: space-between;
            font-size: 11px;
            font-weight: 700;
            color: var(--caramel-1);
            text-transform: uppercase;
            letter-spacing: 0.04em;
            margin-bottom: 2px;
        }
        .lesson-sub {
            font-size: 14.5px;
            font-weight: 600;
            color: #EFE3D3;
        }

        .empty { color: var(--text-3); font-style: italic; font-size: 14px; padding: 4px 0; }
        .dact {
            display: flex;
            justify-content: space-between;
            gap: 8px;
            margin-top: 14px;
            padding-top: 12px;
            border-top: 1px solid rgba(255, 255, 255, 0.06);
        }

        .hw-item { padding: 16px 16px 14px; }
        .hw-subj { font-size: 16px; font-weight: 800; letter-spacing: -0.01em; }
        .hw-task { font-size: 14.5px; color: #D9C8B5; white-space: pre-wrap; line-height: 1.5; margin: 8px 0 10px; }
        .hw-author { font-size: 11px; color: var(--text-3); text-align: right; }

        .sec-title { font-size: 15px; font-weight: 800; margin-bottom: 12px; }
        .row2 { display: flex; gap: 8px; }
        .muted { font-size: 13px; color: var(--text-2); }
        .small { font-size: 12px; }
        .acc { color: #F3C48F; font-weight: 700; }
        .label {
            font-size: 11px;
            color: var(--text-3);
            font-weight: 700;
            text-transform: uppercase;
            letter-spacing: 0.08em;
        }

        .btn {
            border: 0;
            cursor: pointer;
            font: inherit;
            font-weight: 700;
            font-size: 14px;
            border-radius: 15px;
            padding: 13px 16px;
            color: #fff;
            background: linear-gradient(135deg, var(--caramel-1), var(--caramel-2));
            box-shadow: 0 12px 26px -14px rgba(224, 160, 106, 0.9);
            transition: transform 0.2s var(--ease), filter 0.2s, opacity 0.2s;
        }
        .btn:hover { filter: brightness(1.06); }
        .btn:active { transform: scale(0.97); }
        .btn:disabled { opacity: 0.5; cursor: not-allowed; }
        .btn-sm { padding: 8px 12px; font-size: 12.5px; border-radius: 12px; }
        .btn-xs { padding: 6px 10px; font-size: 12px; border-radius: 10px; }
        .btn-ghost {
            background: rgba(255, 255, 255, 0.06);
            color: var(--latte);
            border: 1px solid rgba(255, 255, 255, 0.09);
            box-shadow: none;
        }
        .btn-danger {
            background: rgba(120, 30, 30, 0.35);
            color: #F2A09A;
            border: 1px solid rgba(242, 160, 154, 0.22);
            box-shadow: none;
        }
        .btn-block { width: 100%; }

        .sheet-bd {
            position: fixed;
            inset: 0;
            z-index: 55;
            background: rgba(0, 0, 0, 0.45);
            opacity: 0;
            pointer-events: none;
            transition: opacity 0.45s var(--ease);
        }
        .sheet-bd.open { opacity: 1; pointer-events: auto; }
        .sheet {
            position: fixed;
            left: 0;
            right: 0;
            bottom: 0;
            z-index: 60;
            max-height: 88vh;
            overflow-y: auto;
            padding: 10px 18px calc(20px + env(safe-area-inset-bottom, 0px));
            border-radius: 28px 28px 0 0;
            background: linear-gradient(180deg, rgba(44, 34, 27, 0.9), rgba(18, 14, 11, 0.96));
            -webkit-backdrop-filter: blur(22px) saturate(160%);
            backdrop-filter: blur(22px) saturate(160%);
            border: 1px solid rgba(233, 201, 164, 0.14);
            border-bottom: 0;
            box-shadow: 0 -24px 60px -20px rgba(0, 0, 0, 0.9);
            transform: translateY(104%);
            transition: transform 0.55s var(--ease);
            max-width: 460px;
            margin: 0 auto;
        }
        .sheet.open { transform: translateY(0); }
        .handle {
            width: 40px;
            height: 5px;
            border-radius: 9px;
            background: rgba(255, 255, 255, 0.2);
            margin: 0 auto 14px;
        }
        .sh-title {
            display: flex;
            justify-content: space-between;
            align-items: center;
            font-size: 18px;
            font-weight: 800;
            margin-bottom: 14px;
            gap: 8px;
        }
        .sh-left { display: flex; align-items: center; gap: 8px; min-width: 0; }
        .sh-close, .sh-back {
            width: 34px;
            height: 34px;
            border-radius: 50%;
            border: 0;
            background: rgba(255, 255, 255, 0.08);
            color: var(--text-2);
            font-size: 14px;
            cursor: pointer;
            flex-shrink: 0;
        }
        .sh-back { border-radius: 12px; color: var(--latte); }

        .input {
            width: 100%;
            background: rgba(10, 8, 7, 0.6);
            border: 1px solid rgba(255, 255, 255, 0.09);
            border-radius: 14px;
            padding: 12px 14px;
            color: var(--text);
            font: inherit;
            font-size: 15px;
            transition: border-color 0.2s, box-shadow 0.2s;
        }
        .input:focus {
            outline: none;
            border-color: rgba(224, 160, 106, 0.7);
            box-shadow: 0 0 0 4px rgba(224, 160, 106, 0.12);
        }
        textarea.input { resize: vertical; }
        .input-sm { padding: 10px 12px; font-size: 14px; }

        .subj-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; max-height: 52vh; overflow-y: auto; padding-right: 2px; }
        .subj {
            padding: 14px 8px;
            border-radius: 16px;
            border: 1px solid rgba(255, 255, 255, 0.09);
            background: rgba(255, 255, 255, 0.04);
            color: var(--text);
            font: inherit;
            font-size: 14px;
            font-weight: 700;
            cursor: pointer;
            transition: transform 0.2s var(--ease), border-color 0.25s, background 0.25s;
        }
        .subj:active { transform: scale(0.95); }
        .subj:hover, .subj.active { border-color: rgba(224, 160, 106, 0.7); background: rgba(224, 160, 106, 0.14); color: #FFF6EC; }

        .subject-picker-btn {
            width: 100%;
            display: flex;
            align-items: center;
            justify-content: space-between;
            gap: 8px;
            text-align: left;
            padding: 12px 14px;
            border-radius: 14px;
            border: 1px solid rgba(255, 255, 255, 0.09);
            background: rgba(10, 8, 7, 0.6);
            color: var(--text-2);
            font: inherit;
            font-size: 14px;
            font-weight: 600;
            cursor: pointer;
            transition: border-color 0.2s, background 0.2s, color 0.2s;
        }
        .subject-picker-btn.has-value {
            color: var(--text);
            border-color: rgba(224, 160, 106, 0.55);
            background: rgba(224, 160, 106, 0.1);
            font-weight: 700;
        }
        .subject-picker-btn:active { transform: scale(0.99); }
        .subject-picker-btn .chev { color: var(--caramel-1); font-size: 15px; flex-shrink: 0; }

        .cal {
            padding: 14px;
            border-radius: 20px;
            background: rgba(10, 8, 7, 0.5);
            border: 1px solid rgba(255, 255, 255, 0.06);
        }
        .cal-head {
            display: flex;
            align-items: center;
            justify-content: space-between;
            margin-bottom: 12px;
        }
        .cal-month { font-size: 15px; font-weight: 800; }
        .cal-nav {
            width: 34px;
            height: 34px;
            border-radius: 11px;
            border: 1px solid rgba(255, 255, 255, 0.08);
            background: rgba(255, 255, 255, 0.05);
            color: var(--latte);
            font-size: 18px;
            cursor: pointer;
        }
        .cal-nav:disabled { opacity: 0.25; }
        .cal-grid { display: grid; grid-template-columns: repeat(7, 1fr); gap: 4px; }
        .cal-wd {
            text-align: center;
            font-size: 11px;
            color: var(--text-3);
            font-weight: 700;
            padding: 4px 0;
        }
        .cal-day {
            position: relative;
            aspect-ratio: 1 / 1;
            border-radius: 12px;
            border: 1px solid transparent;
            background: transparent;
            color: var(--text);
            font: inherit;
            font-size: 14px;
            font-weight: 600;
            cursor: pointer;
            transition: background 0.2s, transform 0.2s var(--ease);
        }
        .cal-day:active:not(:disabled) { transform: scale(0.88); }
        .cal-day:hover:not(:disabled) { background: rgba(255, 255, 255, 0.06); }
        .cal-past { opacity: 0.25; cursor: default; }
        .cal-today { border-color: rgba(224, 160, 106, 0.75); color: #F3C48F; }
        .cal-selected {
            background: linear-gradient(135deg, var(--caramel-1), var(--caramel-2));
            color: #fff;
            box-shadow: 0 8px 18px -10px rgba(224, 160, 106, 0.95);
        }
        .cal-dot {
            position: absolute;
            bottom: 4px;
            left: 50%;
            transform: translateX(-50%);
            width: 4px;
            height: 4px;
            border-radius: 50%;
            background: var(--latte);
        }

        /* Карточки редактирования дня (iOS-стиль в родной палитре) */
        .edit-card {
            display: flex;
            flex-direction: column;
            gap: 10px;
            padding: 13px 14px;
            border-radius: 18px;
            background: rgba(10, 8, 7, 0.52);
            border: 1px solid rgba(255, 255, 255, 0.07);
            transition: border-color 0.25s var(--ease), background 0.25s var(--ease), opacity 0.25s var(--ease);
        }
        .edit-card.is-changed {
            border-color: rgba(224, 160, 106, 0.55);
            background: rgba(224, 160, 106, 0.08);
        }
        .edit-card.is-canceled {
            border-color: rgba(242, 160, 154, 0.35);
            background: rgba(120, 30, 30, 0.16);
        }
        .edit-card.is-new {
            border-color: rgba(233, 201, 164, 0.55);
            background: rgba(233, 201, 164, 0.08);
        }
        .edit-top {
            display: flex;
            justify-content: space-between;
            align-items: center;
            gap: 8px;
        }
        .edit-slot {
            font-size: 11px;
            font-weight: 800;
            color: var(--caramel-1);
            text-transform: uppercase;
            letter-spacing: 0.06em;
        }
        .edit-pill {
            font-size: 10px;
            font-weight: 800;
            letter-spacing: 0.08em;
            text-transform: uppercase;
            padding: 3px 8px;
            border-radius: 999px;
            background: rgba(224, 160, 106, 0.18);
            color: var(--latte);
            border: 1px solid rgba(224, 160, 106, 0.4);
        }
        .edit-pill.cancel {
            background: rgba(120, 30, 30, 0.4);
            color: #F2A09A;
            border-color: rgba(242, 160, 154, 0.3);
        }
        .edit-subj {
            font-size: 16px;
            font-weight: 800;
            color: var(--text);
            line-height: 1.25;
        }
        .edit-card.is-canceled .edit-subj {
            text-decoration: line-through;
            color: var(--text-3);
        }
        .edit-diff {
            font-size: 12px;
            color: var(--text-2);
            display: flex;
            align-items: center;
            gap: 6px;
            flex-wrap: wrap;
        }
        .edit-diff .old { text-decoration: line-through; color: var(--text-3); }
        .edit-diff .new { color: var(--latte); font-weight: 700; }
        .edit-actions {
            display: flex;
            gap: 6px;
            flex-wrap: wrap;
        }
        .edit-actions .btn { flex: 1; min-width: 82px; }

        .edit-time-box {
            display: flex;
            gap: 6px;
            flex-wrap: wrap;
            margin-top: 2px;
        }
        .edit-time-box .input-sm {
            flex: 1;
            min-width: 115px;
            padding: 8px 10px;
            font-size: 13px;
        }

        .preset-row {
            display: flex;
            gap: 6px;
            flex-wrap: wrap;
        }
        .preset-row .btn { flex: 1; min-width: 120px; }

        .diff-summary {
            padding: 12px 14px;
            border-radius: 16px;
            background: rgba(224, 160, 106, 0.09);
            border: 1px solid rgba(224, 160, 106, 0.28);
            font-size: 12.5px;
            color: var(--text-2);
            line-height: 1.45;
        }
        .diff-summary b { color: var(--latte); }
        .diff-list { margin-top: 6px; display: flex; flex-direction: column; gap: 3px; }

        .lesson-row {
            display: flex;
            align-items: center;
            gap: 10px;
            padding: 10px;
            border-radius: 16px;
            background: rgba(10, 8, 7, 0.5);
            border: 1px solid rgba(255, 255, 255, 0.06);
        }
        .add-toggle {
            width: 100%;
            background: transparent;
            border: 1px dashed rgba(224, 160, 106, 0.45);
            color: var(--latte);
            font: inherit;
            font-size: 14px;
            font-weight: 700;
            padding: 13px;
            border-radius: 15px;
            cursor: pointer;
            transition: background 0.2s, border-color 0.2s;
        }
        .add-toggle:active { transform: scale(0.98); background: rgba(224, 160, 106, 0.08); }
        .add-panel {
            display: none;
            flex-direction: column;
            gap: 12px;
            padding: 14px;
            border-radius: 18px;
            background: rgba(10, 8, 7, 0.55);
            border: 1px solid rgba(255, 255, 255, 0.08);
        }
        .add-panel.open { display: flex; }
        .mini-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
        .slot {
            padding: 11px 6px;
            border-radius: 14px;
            border: 1px solid rgba(255, 255, 255, 0.08);
            background: rgba(255, 255, 255, 0.04);
            color: var(--text-2);
            font: inherit;
            font-size: 13px;
            font-weight: 700;
            line-height: 1.25;
            cursor: pointer;
            transition: all 0.25s var(--ease);
        }
        .slot small { display: block; font-size: 10.5px; font-weight: 600; opacity: 0.8; margin-top: 3px; }
        .slot.on {
            background: linear-gradient(135deg, var(--caramel-1), var(--caramel-2));
            border-color: transparent;
            color: #fff;
            box-shadow: 0 8px 18px -10px rgba(224, 160, 106, 0.9);
        }

        .skel {
            position: relative;
            overflow: hidden;
            height: 150px;
            border-radius: 24px;
            background: rgba(255, 255, 255, 0.035);
            border: 1px solid rgba(255, 255, 255, 0.05);
        }
        .skel::after {
            content: '';
            position: absolute;
            inset: 0;
            background: linear-gradient(100deg, transparent 30%, rgba(255, 240, 220, 0.09) 50%, transparent 70%);
            transform: translateX(-100%);
            animation: shimmer 1.4s infinite;
        }
        @keyframes shimmer { to { transform: translateX(100%); } }

        .toast-empty {
            text-align: center;
            padding: 36px 12px;
            color: var(--text-3);
            font-size: 14px;
        }

        .toast {
            position: fixed;
            left: 50%;
            bottom: calc(22px + env(safe-area-inset-bottom, 0px));
            transform: translate(-50%, 16px);
            z-index: 90;
            max-width: 90vw;
            padding: 11px 16px;
            border-radius: 999px;
            background: rgba(34, 25, 19, 0.96);
            border: 1px solid rgba(233, 201, 164, 0.35);
            color: var(--text);
            font-size: 13px;
            font-weight: 700;
            box-shadow: 0 12px 30px -10px rgba(0, 0, 0, 0.85);
            opacity: 0;
            pointer-events: none;
            transition: opacity 0.28s var(--ease), transform 0.28s var(--ease);
            white-space: nowrap;
        }
        .toast.show { opacity: 1; transform: translate(-50%, 0); }
        .toast.err { border-color: rgba(242, 160, 154, 0.45); color: #FFD6D3; }

        .denied-box {
            padding: 16px;
            border-radius: 18px;
            background: rgba(120, 30, 30, 0.22);
            border: 1px solid rgba(242, 160, 154, 0.28);
            color: #FFD6D3;
            font-size: 14px;
            line-height: 1.45;
        }
    </style>
</head>
<body>
    <div class="mesh" id="mesh">
        <span class="blob b1"></span>
        <span class="blob b2"></span>
        <span class="blob b3"></span>
    </div>

    <div id="app">
        <header class="hdr">
            <div class="brand">🤎 ЭЗС 12-26</div>
            <span id="admin-badge" class="badge hidden">Админ</span>
        </header>
        <div id="greeting" class="greet"></div>

        <div id="seg-main" class="seg glass">
            <span class="seg-ind"></span>
            <button class="on" data-tab="schedule" onclick="switchTab('schedule')">Расписание</button>
            <button data-tab="homework" onclick="switchTab('homework')">Домашка</button>
            <button data-tab="news" onclick="switchTab('news')">Объявления</button>
        </div>

        <section id="tab-schedule">
            <div id="seg-week" class="seg seg-sm glass">
                <span class="seg-ind"></span>
                <button class="on" data-week="current" onclick="setWeek('current')">Эту неделю</button>
                <button data-week="next" onclick="setWeek('next')">Следующую</button>
            </div>
            <div id="schedule-container" class="stack"></div>
        </section>

        <section id="tab-homework" class="hidden">
            <div class="glass card">
                <div class="sec-title">Домашнее задание</div>
                <div class="row2">
                    <button class="btn btn-block" onclick="openHwWizard()">Записать ДЗ</button>
                    <button class="btn btn-danger" id="btn-del-hw" onclick="onDeleteHwButtonClick()">Удалить</button>
                </div>
            </div>
            <div id="homework-container" class="stack" style="margin-top:14px"></div>
        </section>

        <section id="tab-news" class="hidden">
            <div class="glass card">
                <div class="sec-title">Объявления</div>
                <div class="row2">
                    <button id="news-compose-btn" class="btn btn-block" onclick="openNewsComposer()">Написать объявление</button>
                    <button class="btn btn-danger" id="btn-del-news" onclick="onDeleteNewsButtonClick()">Удалить</button>
                </div>
            </div>
            <div id="news-container" class="stack" style="margin-top:14px"></div>
        </section>
    </div>

    <div id="toast" class="toast"></div>
    <div id="bd" class="sheet-bd" onclick="closeAllSheets()"></div>

    <div id="denied-sheet" class="sheet glass">
        <div class="handle"></div>
        <div class="sh-title">
            <span>Отказано в доступе</span>
            <button class="sh-close" onclick="closeDeniedModal()">✕</button>
        </div>
        <div class="denied-box">
            Изменить расписание могут только администраторы.
        </div>
        <button class="btn btn-block" style="margin-top:14px" onclick="closeDeniedModal()">Понятно</button>
    </div>

    <div id="hw-sheet" class="sheet glass">
        <div class="handle"></div>
        <div class="sh-title">
            <div class="sh-left">
                <button id="hw-back" class="sh-back hidden" onclick="showHwStage1()">←</button>
                <span id="hw-title">Выберите предмет</span>
            </div>
            <button class="sh-close" onclick="closeHwWizard()">✕</button>
        </div>
        <div id="hw-stage-subjects">
            <div id="subject-list" class="subj-grid"></div>
        </div>
        <div id="hw-stage-form" class="hidden stack-sm">
            <div class="muted">Предмет: <span id="hw-subject-label" class="acc"></span></div>
            <div class="label">Дата</div>
            <div id="hw-calendar" class="cal"></div>
            <div id="hw-date-hint" class="muted small"></div>
            <textarea id="hw-task" class="input" rows="3" maxlength="2000" placeholder="Что задали..."></textarea>
            <button class="btn btn-block" onclick="submitHomework()">Опубликовать</button>
        </div>
    </div>

    <div id="news-sheet" class="sheet glass">
        <div class="handle"></div>
        <div class="sh-title">
            <span>Новое объявление</span>
            <button class="sh-close" onclick="closeNewsComposer()">✕</button>
        </div>
        <div class="stack-sm">
            <div class="label">Дата события / показа</div>
            <input id="news-date" type="date" class="input input-sm">
            <textarea id="news-text" class="input" rows="4" maxlength="1000" placeholder="Текст объявления..."></textarea>
            <button class="btn btn-block" onclick="publishNews()">Опубликовать</button>
        </div>
    </div>

    <div id="del-sheet" class="sheet glass">
        <div class="handle"></div>
        <div class="sh-title">
            <span>Удалить ДЗ</span>
            <button class="sh-close" onclick="closeDeleteHwModal()">✕</button>
        </div>
        <div id="del-hw-list" class="stack-sm"></div>
    </div>

    <div id="del-news-sheet" class="sheet glass">
        <div class="handle"></div>
        <div class="sh-title">
            <span>Удалить объявление</span>
            <button class="sh-close" onclick="closeDeleteNewsModal()">✕</button>
        </div>
        <div id="del-news-list" class="stack-sm"></div>
    </div>

    <div id="day-sheet" class="sheet glass">
        <div class="handle"></div>
        <div class="sh-title">
            <span id="day-hw-modal-title">Домашнее задание</span>
            <button class="sh-close" onclick="closeDayHwModal()">✕</button>
        </div>
        <div id="day-hw-container" class="stack-sm"></div>
        <button class="btn btn-block" style="margin-top:14px" onclick="closeDayHwModal()">Закрыть</button>
    </div>

    <div id="edit-sheet" class="sheet glass">
        <div class="handle"></div>
        <div class="sh-title">
            <div class="sh-left">
                <button id="edit-back" class="sh-back hidden" onclick="showEditListView()">←</button>
                <span id="modal-title">Редактирование дня</span>
            </div>
            <button class="sh-close" onclick="closeEditModal()">✕</button>
        </div>

        <div id="edit-view-list" class="stack-sm">
            <div class="preset-row">
                <button type="button" id="shift-tab-1" class="btn btn-xs" onclick="setActiveShiftTab(1)">I смена</button>
                <button type="button" id="shift-tab-2" class="btn btn-ghost btn-xs" onclick="setActiveShiftTab(2)">II смена</button>
            </div>
            <div class="row2">
                <button type="button" id="btn-apply-shift" class="btn btn-ghost btn-xs" style="flex:1" onclick="applyActiveShiftGrid()">Заполнить сетку смены</button>
                <span id="shift-count-badge" class="tag" style="align-self:center">0/7 пар</span>
            </div>

            <div id="modal-lessons-container" class="stack-sm"></div>

            <button type="button" id="add-toggle" class="add-toggle" onclick="toggleAddPanel()">+ Добавить пару / урок</button>

            <div id="add-panel" class="add-panel">
                <div class="mini-grid">
                    <button type="button" id="kind-pair" class="slot" onclick="setLessonKind('pair')">Пара</button>
                    <button type="button" id="kind-lesson" class="slot" onclick="setLessonKind('lesson')">Урок</button>
                </div>
                <div id="slot-list" class="mini-grid"></div>
                <div id="custom-lesson" class="hidden stack-sm">
                    <input id="custom-label" type="text" placeholder="Название, например: 4 пара · II смена" class="input input-sm">
                    <input id="custom-time" type="text" placeholder="Время, например: 13.40-14.40" class="input input-sm">
                </div>
                <button type="button" id="new-subject-btn" class="subject-picker-btn" onclick="openSubjectPickerForNew()">
                    <span id="new-subject-label">Выбрать предмет...</span>
                    <span class="chev">›</span>
                </button>
                <input id="new-subject" type="hidden">
                <button type="button" class="btn btn-block btn-sm" onclick="confirmAddLesson()">Добавить в день</button>
            </div>

            <div id="edit-diff-summary" class="diff-summary hidden"></div>

            <div class="row2" style="margin-top:4px">
                <button type="button" id="btn-reset-day" class="btn btn-ghost btn-sm hidden" onclick="resetAllEdits()">Сбросить</button>
                <button type="button" id="btn-save-day" class="btn btn-block" onclick="saveDaySchedule()">Сохранить</button>
            </div>
        </div>

        <div id="edit-view-picker" class="hidden stack-sm">
            <div class="muted small" id="picker-subtitle"></div>
            <input id="picker-search" type="text" class="input input-sm" placeholder="Поиск предмета..." oninput="renderPickerSubjects()">
            <div id="picker-subjects" class="subj-grid"></div>
        </div>
    </div>

    <script>
        const tg = window.Telegram.WebApp;
        tg.ready();
        tg.expand();

        const authToken = new URLSearchParams(window.location.search).get('t') || '';
        if (authToken) history.replaceState(null, '', location.pathname);

        let appData = null;
        let activeTab = 'schedule';
        let activeWeekType = 'current';
        let editingDay = null;
        let originalEditingLessons = [];
        let currentEditingLessons = [];
        let pickerTargetIndex = null;
        let pickerMode = 'replace';
        let isSavingSchedule = false;
        let addState = { kind: 'pair', slot: 0 };
        let hw = { subject: null, date: null, view: null };
        let scrolledToToday = false;
        let lastTilt = null;
        let toastTimer = null;

        const WEEKDAY_PAIR_SLOTS = [
            { label: '1 пара', time: '08.30-10.10' },
            { label: '2 пара', time: '10.20-12.00' },
            { label: '3 пара', time: '12.40-14.30' },
            { label: '4 пара', time: '14.40-16.20' },
            { label: '5 пара', time: '16.30-18.10' },
            { label: '6 пара', time: '18.20-20.00' }
        ];
        const SATURDAY_PAIR_SLOTS = [
            { label: '1 пара', time: '08.30-10.10' },
            { label: '2 пара', time: '10.20-12.00' },
            { label: '3 пара', time: '12.20-14.00' },
            { label: '4 пара', time: '14.10-15.50' },
            { label: '5 пара', time: '16.00-17.40' }
        ];
        const LESSON_SLOTS = [
            { label: '7 урок', time: '14.30-15.15' },
            { label: '8,9 урок', time: '15.25-17.05' },
            { label: 'Своё время / смена', time: '', custom: true }
        ];

        const MAX_SHIFT_PAIRS = 7;
        let activeEditShift = 1;

        const SHIFT_1_SLOTS = [
            { label: '1 пара · I смена', time: '08.30-09.30' },
            { label: '2 пара · I смена', time: '09.40-10.40' },
            { label: '3 пара · I смена', time: '10.50-11.50' },
            { label: '4 пара · I смена', time: '12.00-13.00' },
            { label: '5 пара · I смена', time: '13.10-14.10' },
            { label: '6 пара · I смена', time: '14.20-15.20' },
            { label: '7 пара · I смена', time: '15.30-16.30' }
        ];
        const SHIFT_2_SLOTS = [
            { label: '1 пара · II смена', time: '13.40-14.40' },
            { label: '2 пара · II смена', time: '14.50-15.50' },
            { label: '3 пара · II смена', time: '16.00-17.00' },
            { label: '4 пара · II смена', time: '17.10-18.10' },
            { label: '5 пара · II смена', time: '18.20-19.20' },
            { label: '6 пара · II смена', time: '19.30-20.30' },
            { label: '7 пара · II смена', time: '20.40-21.40' }
        ];

        function pairSlotsForDay(dayName) {
            const base = dayName === 'Суббота' ? SATURDAY_PAIR_SLOTS : WEEKDAY_PAIR_SLOTS;
            const sSlots = shiftSlots(activeEditShift);
            return sSlots.slice(0, MAX_SHIFT_PAIRS).map((s, i) => base[i] ? { label: s.label, time: s.time } : s);
        }

        const MONTHS = ['Январь','Февраль','Март','Апрель','Май','Июнь','Июль','Август','Сентябрь','Октябрь','Ноябрь','Декабрь'];
        const MONTHS_GEN = ['января','февраля','марта','апреля','мая','июня','июля','августа','сентября','октября','ноября','декабря'];
        const WD_SHORT = ['Пн','Вт','Ср','Чт','Пт','Сб','Вс'];
        const WD_FULL = ['Воскресенье','Понедельник','Вторник','Среда','Четверг','Пятница','Суббота'];

        const esc = s => String(s ?? '').replace(/[&<>"']/g,
            c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));

        const pad = n => String(n).padStart(2, '0');
        function parseIso(iso) {
            const [y, m, d] = iso.split('-').map(Number);
            return { y, m: m - 1, d };
        }
        function isoOf(y, m, d) { return `${y}-${pad(m + 1)}-${pad(d)}`; }
        function fmtLong(iso) {
            const p = parseIso(iso);
            const wd = new Date(p.y, p.m, p.d).getDay();
            return `${p.d} ${MONTHS_GEN[p.m]}, ${WD_FULL[wd]}`;
        }
        function fmtShort(iso) {
            const p = parseIso(iso);
            return `${pad(p.d)}.${pad(p.m + 1)}`;
        }
        function subjectLessonDates(subject) {
            return (appData && appData.subject_dates && appData.subject_dates[subject]) || [];
        }

        function showToast(msg, isError) {
            const el = document.getElementById('toast');
            el.textContent = msg;
            el.classList.toggle('err', Boolean(isError));
            el.classList.add('show');
            clearTimeout(toastTimer);
            toastTimer = setTimeout(() => el.classList.remove('show'), 2600);
        }

        function normalizeTime(t) {
            return (t || '').trim().replace(/(\d{1,2}):(\d{2})/g, '$1.$2');
        }

        function parseLesson(s) {
            const m = s.match(/^(.*?)\s*\(([^)]*)\)\s*:\s*(.*)$/);
            if (m) return { label: m[1].trim(), time: normalizeTime(m[2]), subject: m[3].trim() };
            const idx = s.lastIndexOf(':');
            if (idx !== -1) return { label: s.slice(0, idx).trim(), time: '', subject: s.slice(idx + 1).trim() };
            return { label: '', time: '', subject: s.trim() };
        }
        function formatLesson(l) {
            const label = (l.label || 'Урок').trim();
            const time = normalizeTime(l.time);
            return time ? `${label} (${time}): ${l.subject}` : `${label}: ${l.subject}`;
        }
        function startMin(time) {
            const m = normalizeTime(time).match(/(\d{1,2})\.(\d{2})/);
            return m ? Number(m[1]) * 60 + Number(m[2]) : 9999;
        }

        function authHeaders(withJson) {
            const h = {};
            if (withJson) h['Content-Type'] = 'application/json';
            if (tg.initData) h['X-Telegram-Init-Data'] = tg.initData;
            if (authToken) h['X-Auth-Token'] = authToken;
            return h;
        }

        function haptic(kind) {
            try {
                const h = tg.HapticFeedback;
                if (!h) return;
                if (kind === 'success' || kind === 'error' || kind === 'warning') {
                    h.notificationOccurred(kind);
                } else if (kind === 'selection') {
                    h.selectionChanged();
                } else {
                    h.impactOccurred(kind || 'light');
                }
            } catch (e) {}
        }

        function openSheet(id) {
            document.getElementById(id).classList.add('open');
            document.getElementById('bd').classList.add('open');
            document.body.classList.add('sheet-open');
        }
        function closeSheet(id) {
            document.getElementById(id).classList.remove('open');
            if (!document.querySelector('.sheet.open')) {
                document.getElementById('bd').classList.remove('open');
                document.body.classList.remove('sheet-open');
            }
        }
        function closeAllSheets() {
            document.querySelectorAll('.sheet.open').forEach(s => s.classList.remove('open'));
            document.getElementById('bd').classList.remove('open');
            document.body.classList.remove('sheet-open');
            editingDay = null;
            pickerTargetIndex = null;
            pickerMode = 'replace';
        }

        function openDeniedModal() {
            haptic('error');
            openSheet('denied-sheet');
        }
        function closeDeniedModal() {
            closeSheet('denied-sheet');
        }

        function isAdmin() {
            return Boolean(appData && appData.is_admin);
        }

        function moveInd(segId) {
            const seg = document.getElementById(segId);
            if (!seg) return;
            const on = seg.querySelector('button.on');
            const ind = seg.querySelector('.seg-ind');
            if (!on || !ind || !on.offsetWidth) return;
            ind.style.width = on.offsetWidth + 'px';
            ind.style.transform = `translateX(${on.offsetLeft}px)`;
        }

        function setOn(segId, attr, value) {
            document.querySelectorAll(`#${segId} button`).forEach(b => {
                b.classList.toggle('on', b.dataset[attr] === value);
            });
            moveInd(segId);
        }

        function animateIn(el) {
            el.classList.remove('enter');
            void el.offsetWidth;
            el.classList.add('enter');
        }

        function switchTab(tab) {
            if (tab === activeTab) return;
            activeTab = tab;
            setOn('seg-main', 'tab', tab);
            const sections = { schedule: 'tab-schedule', homework: 'tab-homework', news: 'tab-news' };
            Object.entries(sections).forEach(([k, id]) => {
                document.getElementById(id).classList.toggle('hidden', k !== tab);
            });
            animateIn(document.getElementById(sections[tab]));
            if (tab === 'schedule') moveInd('seg-week');
            haptic('light');
        }

        function setWeek(type) {
            if (type === activeWeekType) return;
            activeWeekType = type;
            setOn('seg-week', 'week', type);
            renderSchedule(true);
            haptic('light');
        }

        function initSwipe() {
            const el = document.getElementById('tab-schedule');
            let sx = 0, sy = 0, active = false;
            el.addEventListener('touchstart', e => {
                if (document.querySelector('.sheet.open')) return;
                sx = e.touches[0].clientX;
                sy = e.touches[0].clientY;
                active = true;
            }, { passive: true });
            el.addEventListener('touchend', e => {
                if (!active) return;
                active = false;
                const t = e.changedTouches[0];
                const dx = t.clientX - sx;
                const dy = t.clientY - sy;
                if (Math.abs(dx) > 60 && Math.abs(dx) > Math.abs(dy) * 1.5) {
                    if (dx < 0) setWeek('next');
                    else setWeek('current');
                }
            }, { passive: true });
        }

        function initTilt() {
            const reset = el => {
                if (!el) return;
                el.style.transform = '';
                el.classList.remove('active');
            };
            document.addEventListener('pointermove', e => {
                const el = e.target.closest && e.target.closest('.tilt');
                if (lastTilt && lastTilt !== el) reset(lastTilt);
                if (!el) { lastTilt = null; return; }
                lastTilt = el;
                const r = el.getBoundingClientRect();
                const x = (e.clientX - r.left) / r.width;
                const y = (e.clientY - r.top) / r.height;
                const rx = (0.5 - y) * 7;
                const ry = (x - 0.5) * 9;
                el.style.transform = `perspective(900px) rotateX(${rx}deg) rotateY(${ry}deg) scale(1.01)`;
                el.style.setProperty('--mx', (x * 100) + '%');
                el.style.setProperty('--my', (y * 100) + '%');
                el.classList.add('active');
            }, { passive: true });
            document.addEventListener('pointerleave', e => {
                if (e.target && e.target.classList && e.target.classList.contains('tilt')) reset(e.target);
            }, true);
            document.addEventListener('pointerup', () => { if (lastTilt) { reset(lastTilt); lastTilt = null; } });
            document.addEventListener('pointercancel', () => { if (lastTilt) { reset(lastTilt); lastTilt = null; } });
        }

        function initParallax() {
            const mesh = document.getElementById('mesh');
            let raf = null;
            window.addEventListener('scroll', () => {
                if (raf) return;
                raf = requestAnimationFrame(() => {
                    const y = window.scrollY || 0;
                    mesh.style.transform = `translate3d(0, ${-y * 0.12}px, 0)`;
                    raf = null;
                });
            }, { passive: true });
        }

        function initHaptics() {
            document.addEventListener('click', e => {
                const b = e.target.closest && e.target.closest('button');
                if (b) haptic('light');
            }, true);
        }

        function renderGreeting() {
            const u = (tg.initDataUnsafe && tg.initDataUnsafe.user) || {};
            const name = u.first_name || '';
            const h = new Date().getHours();
            let g = 'Добрый вечер';
            if (h < 5) g = 'Доброй ночи';
            else if (h < 12) g = 'Доброе утро';
            else if (h < 18) g = 'Добрый день';
            document.getElementById('greeting').textContent = name ? `${g}, ${name} 👋` : `${g} 👋`;
        }

        function skeletons(n) {
            return Array.from({ length: n }, () => '<div class="skel"></div>').join('');
        }

        function loadData() {
            if (!appData) {
                document.getElementById('schedule-container').innerHTML = skeletons(3);
                document.getElementById('homework-container').innerHTML = skeletons(2);
            }
            return fetch('/api/data', { headers: authHeaders(false) })
                .then(res => res.json())
                .then(data => {
                    if (data.status === 'error') {
                        document.getElementById('schedule-container').innerHTML =
                            `<div class="toast-empty">${esc(data.message || 'Ошибка загрузки')}</div>`;
                        return;
                    }
                    const first = appData === null;
                    appData = data;
                    if (data.is_admin) {
                        document.getElementById('admin-badge').classList.remove('hidden');
                    } else {
                        document.getElementById('admin-badge').classList.add('hidden');
                    }
                    renderGreeting();
                    renderSchedule(first);
                    renderHomework(first);
                    renderNews(first);
                    if (first) requestAnimationFrame(() => { moveInd('seg-main'); moveInd('seg-week'); });
                })
                .catch(() => {
                    document.getElementById('schedule-container').innerHTML =
                        '<div class="toast-empty">Нет связи с сервером. Закройте и откройте приложение снова.</div>';
                });
        }

        function renderSchedule(animate) {
            if (!appData) return;
            const container = document.getElementById('schedule-container');
            const schedule = activeWeekType === 'current' ? appData.current_week : appData.next_week;

            container.innerHTML = schedule.map((day, i) => {
                const isToday = day.full_date === appData.today_date;
                const delay = animate ? `animation-delay:${i * 45}ms` : '';
                const todayTag = isToday ? '<span class="today-tag">СЕГОДНЯ</span>' : '';

                const lessons = day.lessons.length
                    ? day.lessons.map(l => {
                        const parsed = parseLesson(l);
                        if (parsed.label || parsed.time) {
                            return `
                            <div class="lesson-item">
                                <div class="lesson-meta"><span>${esc(parsed.label)}</span><span>${esc(parsed.time)}</span></div>
                                <div class="lesson-sub">${esc(parsed.subject)}</div>
                            </div>`;
                        }
                        return `<div class="lesson-item"><div class="lesson-sub">${esc(l)}</div></div>`;
                    }).join('')
                    : '<div class="empty">Пар нет</div>';

                return `
                <div class="glass card tilt ${isToday ? 'today' : ''} ${animate ? 'enter' : ''}" style="${delay}">
                    <div class="shine"></div>
                    <div class="dhead">
                        <span class="dname">${esc(day.day)}</span>
                        <span style="display:flex;align-items:center">${todayTag}<span class="tag">${esc(day.date)}</span></span>
                    </div>
                    <div style="display:flex;flex-direction:column;gap:6px">${lessons}</div>
                    <div class="dact">
                        <button class="btn btn-sm" onclick="openDayHwModal('${esc(day.full_date)}', '${esc(day.day)}', '${esc(day.date)}')">Домашка</button>
                        <button class="btn btn-ghost btn-sm" onclick="onEditButtonClick('${esc(day.day)}')">Изменить</button>
                    </div>
                </div>`;
            }).join('');

            if (!scrolledToToday && activeWeekType === 'current' && activeTab === 'schedule') {
                scrolledToToday = true;
                const el = container.querySelector('.card.today');
                if (el) setTimeout(() => el.scrollIntoView({ behavior: 'smooth', block: 'center' }), 500);
            }
        }

        function onEditButtonClick(dayName) {
            if (!isAdmin()) {
                openDeniedModal();
                return;
            }
            openEditModal(dayName);
        }

        function openDayHwModal(fullDateStr, dayName, shortDateStr) {
            document.getElementById('day-hw-modal-title').innerText = `ДЗ · ${dayName} ${shortDateStr}`;
            const list = appData.homework.filter(h => h.date_key === fullDateStr);
            const container = document.getElementById('day-hw-container');
            container.innerHTML = list.length
                ? list.map(h => `
                    <div class="glass hw-item">
                        <div class="dhead" style="margin-bottom:0">
                            <span class="hw-subj">${esc(h.subject)}</span>
                            <span class="muted small">${esc(h.author)}</span>
                        </div>
                        <div class="hw-task">${esc(h.task)}</div>
                    </div>`).join('')
                : '<div class="empty" style="text-align:center;padding:24px 0">На этот день домашних заданий нет ✨</div>';
            openSheet('day-sheet');
        }

        function closeDayHwModal() { closeSheet('day-sheet'); }

        // --- РЕДАКТИРОВАНИЕ ДНЯ ---
        function setNewSubjectValue(val) {
            const input = document.getElementById('new-subject');
            const btn = document.getElementById('new-subject-btn');
            const lbl = document.getElementById('new-subject-label');
            input.value = val || '';
            if (val) {
                lbl.textContent = val;
                btn.classList.add('has-value');
            } else {
                lbl.textContent = 'Выбрать предмет...';
                btn.classList.remove('has-value');
            }
        }

        function openEditModal(dayName) {
            if (!isAdmin()) {
                openDeniedModal();
                return;
            }
            editingDay = dayName;
            const schedule = activeWeekType === 'current' ? appData.current_week : appData.next_week;
            const dayObj = schedule.find(d => d.day === dayName);
            originalEditingLessons = dayObj ? dayObj.lessons.map(parseLesson) : [];
            currentEditingLessons = originalEditingLessons.map(l => ({
                ...l,
                origLabel: l.label,
                origTime: l.time,
                origSubject: l.subject,
                canceled: false,
                isNew: false,
                editingMeta: false
            }));

            const weekLabel = activeWeekType === 'current' ? 'Эта неделя' : 'Следующая';
            document.getElementById('modal-title').innerText = `${dayName} · ${weekLabel}`;

            setNewSubjectValue('');
            showEditListView();
            closeAddPanel();
            renderModalLessons();
            openSheet('edit-sheet');
        }

        function closeEditModal() {
            closeSheet('edit-sheet');
            editingDay = null;
            pickerTargetIndex = null;
            pickerMode = 'replace';
        }

        function showEditListView() {
            pickerTargetIndex = null;
            pickerMode = 'replace';
            document.getElementById('edit-back').classList.add('hidden');
            document.getElementById('edit-view-list').classList.remove('hidden');
            document.getElementById('edit-view-picker').classList.add('hidden');
            const weekLabel = activeWeekType === 'current' ? 'Эта неделя' : 'Следующая';
            document.getElementById('modal-title').innerText = `${editingDay || ''} · ${weekLabel}`;
        }

        function openSubjectPicker(index) {
            pickerMode = 'replace';
            pickerTargetIndex = index;
            const l = currentEditingLessons[index];
            if (!l) return;
            document.getElementById('edit-back').classList.remove('hidden');
            document.getElementById('edit-view-list').classList.add('hidden');
            document.getElementById('edit-view-picker').classList.remove('hidden');
            document.getElementById('modal-title').innerText = 'Заменить предмет';
            document.getElementById('picker-subtitle').textContent =
                `${l.label}${l.time ? ' · ' + l.time : ''} — сейчас: ${l.subject}`;
            const search = document.getElementById('picker-search');
            search.value = '';
            renderPickerSubjects();
            setTimeout(() => search.focus(), 180);
        }

        function openSubjectPickerForNew() {
            pickerMode = 'add';
            pickerTargetIndex = null;
            const slots = addState.kind === 'pair' ? pairSlotsForDay(editingDay) : LESSON_SLOTS;
            const slot = slots[addState.slot];
            let slotTitle = slot ? slot.label : 'Новая пара';
            let slotTime = slot ? (slot.time || '') : '';
            if (slot && slot.custom) {
                slotTitle = document.getElementById('custom-label').value.trim() || 'Своя пара / урок';
                slotTime = normalizeTime(document.getElementById('custom-time').value);
            }
            const cur = document.getElementById('new-subject').value.trim();

            document.getElementById('edit-back').classList.remove('hidden');
            document.getElementById('edit-view-list').classList.add('hidden');
            document.getElementById('edit-view-picker').classList.remove('hidden');
            document.getElementById('modal-title').innerText = 'Выбрать предмет';
            document.getElementById('picker-subtitle').textContent =
                `${slotTitle}${slotTime ? ' · ' + slotTime : ''}${cur ? ' — выбрано: ' + cur : ''}`;
            const search = document.getElementById('picker-search');
            search.value = '';
            renderPickerSubjects();
            setTimeout(() => search.focus(), 180);
        }

        function renderPickerSubjects() {
            const q = (document.getElementById('picker-search').value || '').trim().toLowerCase();
            const current = pickerMode === 'add'
                ? (document.getElementById('new-subject').value || '').trim()
                : (pickerTargetIndex !== null && currentEditingLessons[pickerTargetIndex]
                    ? currentEditingLessons[pickerTargetIndex].subject
                    : '');
            const items = (appData.subjects || []).filter(s => !q || s.toLowerCase().includes(q));
            const box = document.getElementById('picker-subjects');
            if (!items.length) {
                box.innerHTML = '<div class="muted small" style="grid-column:1/-1;text-align:center;padding:18px 0">Ничего не найдено</div>';
                return;
            }
            box.innerHTML = items.map(s => `
                <button type="button" data-pick-subj="${esc(s)}" class="subj ${s === current ? 'active' : ''}">${esc(s)}</button>
            `).join('');
        }

        function applyPickedSubject(subject) {
            if (pickerMode === 'add') {
                setNewSubjectValue(subject);
                haptic('selection');
                showEditListView();
                return;
            }
            if (pickerTargetIndex === null || !currentEditingLessons[pickerTargetIndex]) return;
            const l = currentEditingLessons[pickerTargetIndex];
            l.subject = subject;
            l.canceled = false;
            haptic('selection');
            showEditListView();
            renderModalLessons();
        }

        function toggleInlineTimeEdit(index) {
            const l = currentEditingLessons[index];
            if (!l) return;
            l.editingMeta = !l.editingMeta;
            haptic('selection');
            renderModalLessons();
        }

        function updateInlineMeta(index, field, value) {
            const l = currentEditingLessons[index];
            if (!l) return;
            if (field === 'label') l.label = value.trim() || l.label;
            if (field === 'time') l.time = normalizeTime(value);
            l.canceled = false;
            renderModalLessons();
        }

        function shiftSlots(shiftNum) {
            return shiftNum === 2 ? SHIFT_2_SLOTS : SHIFT_1_SLOTS;
        }

        function updateShiftTabsUI() {
            const t1 = document.getElementById('shift-tab-1');
            const t2 = document.getElementById('shift-tab-2');
            const btn = document.getElementById('btn-apply-shift');
            const badge = document.getElementById('shift-count-badge');
            if (t1 && t2) {
                t1.className = activeEditShift === 1 ? 'btn btn-xs' : 'btn btn-ghost btn-xs';
                t2.className = activeEditShift === 2 ? 'btn btn-xs' : 'btn btn-ghost btn-xs';
            }
            if (btn) {
                btn.textContent = activeEditShift === 1 ? 'Заполнить I смену' : 'Заполнить II смену';
            }
            const activeCount = currentEditingLessons.filter(l => {
                if (l.canceled) return false;
                const isS2 = /II\s*смена/i.test(l.label || '');
                return activeEditShift === 2 ? isS2 : !isS2;
            }).length;
            if (badge) {
                badge.textContent = `${activeCount}/${MAX_SHIFT_PAIRS} пар`;
            }
        }

        function setActiveShiftTab(shiftNum) {
            activeEditShift = shiftNum === 2 ? 2 : 1;
            haptic('selection');
            updateShiftTabsUI();
            if (document.getElementById('add-panel').classList.contains('open')) {
                addState = { kind: 'pair', slot: 0 };
                renderAddPanel();
            }
        }

        function applyActiveShiftGrid() {
            const slots = shiftSlots(activeEditShift);
            const fallbackSubj = (appData && appData.subjects && appData.subjects[0]) || 'Матем';
            const existingKeys = new Set(
                currentEditingLessons
                    .filter(l => !l.canceled)
                    .map(l => `${(l.label || '').toLowerCase()}|${normalizeTime(l.time)}|${(l.subject || '').toLowerCase()}`)
            );
            const activeShiftItems = currentEditingLessons.filter(l => {
                if (l.canceled) return false;
                const isS2 = /II\s*смена/i.test(l.label || '');
                return activeEditShift === 2 ? isS2 : !isS2;
            });
            const targetCount = Math.min(MAX_SHIFT_PAIRS, Math.max(3, activeShiftItems.length || 3));

            slots.slice(0, targetCount).forEach((p, idx) => {
                if (activeEditShift === 1 && currentEditingLessons[idx] && !currentEditingLessons[idx].canceled) {
                    currentEditingLessons[idx].label = p.label;
                    currentEditingLessons[idx].time = p.time;
                } else {
                    const key = `${p.label.toLowerCase()}|${normalizeTime(p.time)}|${fallbackSubj.toLowerCase()}`;
                    if (!existingKeys.has(key)) {
                        existingKeys.add(key);
                        currentEditingLessons.push({
                            label: p.label,
                            time: p.time,
                            subject: fallbackSubj,
                            origLabel: p.label,
                            origTime: p.time,
                            origSubject: fallbackSubj,
                            canceled: false,
                            isNew: true,
                            editingMeta: false
                        });
                    }
                }
            });
            currentEditingLessons.sort((a, b) => startMin(a.time) - startMin(b.time));
            haptic('selection');
            renderModalLessons();
            showToast(`Сетка ${activeEditShift === 2 ? 'II' : 'I'} смены применена`);
        }

        function toggleCancelLesson(index) {
            const l = currentEditingLessons[index];
            if (!l) return;
            if (l.isNew) {
                currentEditingLessons.splice(index, 1);
            } else {
                l.canceled = !l.canceled;
            }
            haptic('light');
            renderModalLessons();
        }

        function revertLesson(index) {
            const l = currentEditingLessons[index];
            if (!l) return;
            if (l.isNew) {
                currentEditingLessons.splice(index, 1);
            } else {
                l.label = l.origLabel;
                l.time = l.origTime;
                l.subject = l.origSubject;
                l.canceled = false;
                l.editingMeta = false;
            }
            haptic('selection');
            renderModalLessons();
        }

        function resetAllEdits() {
            currentEditingLessons = originalEditingLessons.map(l => ({
                ...l,
                origLabel: l.label,
                origTime: l.time,
                origSubject: l.subject,
                canceled: false,
                isNew: false,
                editingMeta: false
            }));
            haptic('warning');
            renderModalLessons();
            showToast('Правки сброшены');
        }

        function getEditChanges() {
            const changes = [];
            currentEditingLessons.forEach(l => {
                if (l.isNew) {
                    changes.push(`+ ${l.label} (${l.time}): ${l.subject}`);
                } else if (l.canceled) {
                    changes.push(`✕ ${l.label}: ${l.origSubject} → отмена`);
                } else if (l.subject !== l.origSubject || l.label !== l.origLabel || l.time !== l.origTime) {
                    changes.push(`↻ ${l.label} ${l.time}: ${l.origSubject} → ${l.subject}`);
                }
            });
            return changes;
        }

        function renderModalLessons() {
            const container = document.getElementById('modal-lessons-container');
            if (currentEditingLessons.length === 0) {
                container.innerHTML = '<div class="empty" style="text-align:center;padding:14px 0">Пар нет</div>';
            } else {
                container.innerHTML = currentEditingLessons.map((l, i) => {
                    const isReplaced = !l.isNew && !l.canceled && (
                        l.subject !== l.origSubject || l.label !== l.origLabel || l.time !== l.origTime
                    );
                    const cls = ['edit-card'];
                    if (l.canceled) cls.push('is-canceled');
                    else if (l.isNew) cls.push('is-new');
                    else if (isReplaced) cls.push('is-changed');

                    let pill = '';
                    if (l.canceled) pill = '<span class="edit-pill cancel">Отменено</span>';
                    else if (l.isNew) pill = '<span class="edit-pill">Новая</span>';
                    else if (isReplaced) pill = '<span class="edit-pill">Изменено</span>';

                    const diff = isReplaced
                        ? `<div class="edit-diff"><span class="old">${esc(l.origLabel)} ${esc(l.origTime)}: ${esc(l.origSubject)}</span><span>→</span><span class="new">${esc(l.subject)}</span></div>`
                        : '';

                    const revertBtn = (isReplaced || l.canceled)
                        ? `<button type="button" class="btn btn-ghost btn-xs" onclick="revertLesson(${i})">Вернуть</button>`
                        : '';

                    const cancelLabel = l.isNew ? 'Убрать' : (l.canceled ? 'Восстановить' : 'Отменить');
                    const cancelBtnClass = l.canceled ? 'btn-ghost' : 'btn-danger';

                    const timeBox = l.editingMeta ? `
                        <div class="edit-time-box">
                            <input type="text" class="input input-sm" value="${esc(l.label)}" placeholder="Метка (напр. 1 пара · II смена)" onchange="updateInlineMeta(${i}, 'label', this.value)">
                            <input type="text" class="input input-sm" value="${esc(l.time)}" placeholder="Время (08.30-09.30)" onchange="updateInlineMeta(${i}, 'time', this.value)">
                        </div>` : '';

                    return `
                    <div class="${cls.join(' ')}">
                        <div class="edit-top">
                            <span class="edit-slot">${esc(l.label)}${l.time ? ' · ' + esc(l.time) : ''}</span>
                            ${pill}
                        </div>
                        <div class="edit-subj">${esc(l.subject)}</div>
                        ${diff}
                        ${timeBox}
                        <div class="edit-actions">
                            <button type="button" class="btn btn-ghost btn-xs" onclick="openSubjectPicker(${i})">Заменить</button>
                            <button type="button" class="btn btn-ghost btn-xs" onclick="toggleInlineTimeEdit(${i})">Время / смена</button>
                            <button type="button" class="btn ${cancelBtnClass} btn-xs" onclick="toggleCancelLesson(${i})">${cancelLabel}</button>
                            ${revertBtn}
                        </div>
                    </div>`;
                }).join('');
            }

            const changes = getEditChanges();
            updateShiftTabsUI();
            const summary = document.getElementById('edit-diff-summary');
            const resetBtn = document.getElementById('btn-reset-day');
            const saveBtn = document.getElementById('btn-save-day');

            if (changes.length > 0) {
                summary.innerHTML = `<b>Изменено: ${changes.length}</b><div class="diff-list">${changes.map(c => `<div>${esc(c)}</div>`).join('')}</div>`;
                summary.classList.remove('hidden');
                resetBtn.classList.remove('hidden');
                saveBtn.textContent = `Сохранить (${changes.length})`;
            } else {
                summary.classList.add('hidden');
                resetBtn.classList.add('hidden');
                saveBtn.textContent = 'Сохранить';
            }
        }

        function suggestNextSlotIndex(slots) {
            const used = new Set(currentEditingLessons.filter(l => !l.canceled).map(l => l.label));
            const idx = slots.findIndex(s => !s.custom && !used.has(s.label));
            return idx >= 0 ? idx : 0;
        }

        function toggleAddPanel() {
            const panel = document.getElementById('add-panel');
            if (!panel.classList.contains('open')) {
                const slots = pairSlotsForDay(editingDay);
                addState = { kind: 'pair', slot: suggestNextSlotIndex(slots) };
                setNewSubjectValue('');
                panel.classList.add('open');
                renderAddPanel();
            } else {
                closeAddPanel();
            }
        }

        function closeAddPanel() {
            document.getElementById('add-panel').classList.remove('open');
        }

        function setLessonKind(kind) {
            const slots = kind === 'pair' ? pairSlotsForDay(editingDay) : LESSON_SLOTS;
            addState = { kind, slot: suggestNextSlotIndex(slots) };
            renderAddPanel();
        }

        function renderAddPanel() {
            document.getElementById('kind-pair').classList.toggle('on', addState.kind === 'pair');
            document.getElementById('kind-lesson').classList.toggle('on', addState.kind === 'lesson');

            const slots = addState.kind === 'pair' ? pairSlotsForDay(editingDay) : LESSON_SLOTS;
            document.getElementById('slot-list').innerHTML = slots.map((s, i) => `
                <button type="button" data-slot="${i}" class="slot ${i === addState.slot ? 'on' : ''}" onclick="pickSlot(${i})">
                    ${esc(s.label)}${s.time ? '<small>' + esc(s.time) + '</small>' : ''}
                </button>
            `).join('');

            const current = slots[addState.slot];
            document.getElementById('custom-lesson').classList.toggle('hidden', !(current && current.custom));
        }

        function pickSlot(i) {
            addState.slot = i;
            renderAddPanel();
        }

        function confirmAddLesson() {
            const slots = addState.kind === 'pair' ? pairSlotsForDay(editingDay) : LESSON_SLOTS;
            const slot = slots[addState.slot];

            let label = slot.label;
            let time = slot.time || '';
            if (slot.custom) {
                label = document.getElementById('custom-label').value.trim();
                time = normalizeTime(document.getElementById('custom-time').value);
                if (!label) {
                    haptic('warning');
                    showToast('Введите название урока/пары', true);
                    return;
                }
            }

            const subject = document.getElementById('new-subject').value.trim();
            if (!subject) {
                haptic('warning');
                showToast('Выберите предмет из списка', true);
                openSubjectPickerForNew();
                return;
            }

            currentEditingLessons.push({
                label, time, subject,
                origLabel: label, origTime: time, origSubject: subject,
                canceled: false, isNew: true, editingMeta: false
            });
            currentEditingLessons.sort((a, b) => startMin(a.time) - startMin(b.time));
            setNewSubjectValue('');
            document.getElementById('custom-label').value = '';
            document.getElementById('custom-time').value = '';
            closeAddPanel();
            renderModalLessons();
            showToast(`Добавлено: ${label}`);
        }

        function saveDaySchedule() {
            if (!editingDay || isSavingSchedule) return;

            const items = currentEditingLessons
                .filter(l => !l.canceled && l.subject && l.subject.trim())
                .map(l => ({ ...l, subject: l.subject.trim(), time: normalizeTime(l.time) }));
            items.sort((a, b) => startMin(a.time) - startMin(b.time));
            const seen = new Set();
            const dedupedItems = items.filter(l => {
                const k = `${(l.label || '').toLowerCase()}|${normalizeTime(l.time)}|${(l.subject || '').toLowerCase()}`;
                if (seen.has(k)) return false;
                seen.add(k);
                return true;
            });
            const formattedLessons = dedupedItems.map(formatLesson);

            const schedule = activeWeekType === 'current' ? appData.current_week : appData.next_week;
            const weekTypeNum = schedule[0].week_type;

            isSavingSchedule = true;
            const saveBtn = document.getElementById('btn-save-day');
            saveBtn.disabled = true;
            saveBtn.textContent = 'Сохраняю...';

            fetch('/api/schedule', {
                method: 'POST',
                headers: authHeaders(true),
                body: JSON.stringify({
                    day: editingDay,
                    week_type: weekTypeNum,
                    lessons: formattedLessons
                })
            }).then(res => res.json()).then(data => {
                if (data.status === 'success') {
                    haptic('success');
                    closeEditModal();
                    showToast('Расписание обновлено');
                    loadData();
                } else {
                    haptic('error');
                    showToast(data.message || 'Не удалось сохранить', true);
                }
            }).catch(() => {
                haptic('error');
                showToast('Ошибка соединения', true);
            }).finally(() => {
                isSavingSchedule = false;
                saveBtn.disabled = false;
            });
        }

        function renderHomework(animate) {
            if (!appData) return;
            const container = document.getElementById('homework-container');
            const today = appData.today_date;

            const upcoming = appData.homework
                .filter(h => h.date_key >= today)
                .sort((a, b) => a.date_key.localeCompare(b.date_key) || a.id - b.id);
            const past = appData.homework
                .filter(h => h.date_key < today)
                .sort((a, b) => b.date_key.localeCompare(a.date_key) || b.id - a.id);
            const list = [...upcoming, ...past];

            if (list.length === 0) {
                container.innerHTML = '<div class="toast-empty">Домашки пока нет ✨</div>';
                return;
            }
            container.innerHTML = list.map((h, i) => `
                <div class="glass card hw-item tilt ${animate ? 'enter' : ''}" style="${animate ? `animation-delay:${i * 40}ms` : ''}">
                    <div class="shine"></div>
                    <div class="dhead" style="margin-bottom:0">
                        <span class="hw-subj">${esc(h.subject)}</span>
                        <span class="tag">${esc(h.date_key)}</span>
                    </div>
                    <div class="hw-task">${esc(h.task)}</div>
                    <div class="hw-author">${esc(h.author)}</div>
                </div>
            `).join('');
        }

        function onDeleteHwButtonClick() {
            if (!isAdmin()) {
                openDeniedModal();
                return;
            }
            openDeleteHwModal();
        }

        function openDeleteHwModal() {
            if (!appData) return;
            const list = document.getElementById('del-hw-list');
            list.innerHTML = appData.homework.length
                ? appData.homework.map(h => `
                    <div class="lesson-row">
                        <div style="flex:1;min-width:0">
                            <div style="font-size:14px;font-weight:700">${esc(h.subject)} <span class="muted small">· ${esc(h.date_key)}</span></div>
                            <div class="muted small" style="white-space:nowrap;overflow:hidden;text-overflow:ellipsis">${esc(h.task)}</div>
                        </div>
                        <button type="button" data-del="${h.id}" class="btn btn-danger btn-sm">Удалить</button>
                    </div>
                `).join('')
                : '<div class="empty" style="text-align:center;padding:20px 0">Домашки пока нет</div>';
            openSheet('del-sheet');
        }

        function closeDeleteHwModal() { closeSheet('del-sheet'); }

        function deleteHomework(id) {
            if (!isAdmin()) {
                openDeniedModal();
                return;
            }
            if (!confirm('Удалить это ДЗ?')) return;
            fetch('/api/homework/delete', {
                method: 'POST',
                headers: authHeaders(true),
                body: JSON.stringify({ id })
            }).then(res => res.json()).then(data => {
                if (data.status === 'success') {
                    haptic('success');
                    showToast('ДЗ удалено');
                    loadData().then(openDeleteHwModal);
                } else {
                    haptic('error');
                    showToast(data.message || 'Не удалось удалить', true);
                }
            });
        }

        function openHwWizard() {
            if (!appData) return;
            hw = { subject: null, date: null, view: null };
            showHwStage1();
            openSheet('hw-sheet');
        }

        function closeHwWizard() { closeSheet('hw-sheet'); }

        function showHwStage1() {
            document.getElementById('hw-title').textContent = 'Выберите предмет';
            document.getElementById('hw-back').classList.add('hidden');
            document.getElementById('hw-stage-subjects').classList.remove('hidden');
            document.getElementById('hw-stage-form').classList.add('hidden');

            const subjects = appData.subjects || [];
            document.getElementById('subject-list').innerHTML = subjects.length
                ? subjects.map(s => `<button type="button" data-subject="${esc(s)}" class="subj">${esc(s)}</button>`).join('')
                : '<div class="muted" style="grid-column:1/-1;text-align:center;padding:20px 0">Предметов пока нет</div>';
        }

        function chooseSubject(name) {
            const dates = subjectLessonDates(name);
            hw.subject = name;
            hw.date = dates[0] || appData.today_date;
            const p = parseIso(hw.date);
            hw.view = { y: p.y, m: p.m };

            document.getElementById('hw-title').textContent = 'Новое ДЗ';
            document.getElementById('hw-back').classList.remove('hidden');
            document.getElementById('hw-stage-subjects').classList.add('hidden');
            document.getElementById('hw-stage-form').classList.remove('hidden');
            document.getElementById('hw-subject-label').textContent = name;
            renderCalendar();
        }

        function shiftMonth(delta) {
            let { y, m } = hw.view;
            m += delta;
            if (m < 0) { m = 11; y--; }
            if (m > 11) { m = 0; y++; }
            hw.view = { y, m };
            renderCalendar();
        }

        function renderCalendar() {
            const todayParts = parseIso(appData.today_date);
            const { y, m } = hw.view;
            const lessonDates = subjectLessonDates(hw.subject);
            const lessonSet = new Set(lessonDates);
            const prevAllowed = (y * 12 + m) > (todayParts.y * 12 + todayParts.m);
            const firstDow = (new Date(y, m, 1).getDay() + 6) % 7;
            const daysInMonth = new Date(y, m + 1, 0).getDate();

            let cells = '';
            for (let i = 0; i < firstDow; i++) cells += '<span></span>';
            for (let d = 1; d <= daysInMonth; d++) {
                const iso = isoOf(y, m, d);
                const past = iso < appData.today_date;
                const cls = ['cal-day'];
                if (past) cls.push('cal-past');
                if (iso === appData.today_date) cls.push('cal-today');
                if (iso === hw.date) cls.push('cal-selected');
                const dot = lessonSet.has(iso) ? '<i class="cal-dot"></i>' : '';
                cells += `<button type="button" data-iso="${iso}" class="${cls.join(' ')}" ${past ? 'disabled' : ''}>${d}${dot}</button>`;
            }

            document.getElementById('hw-calendar').innerHTML = `
                <div class="cal-head">
                    <button type="button" data-nav="-1" class="cal-nav" ${prevAllowed ? '' : 'disabled'}>‹</button>
                    <div class="cal-month">${MONTHS[m]} ${y}</div>
                    <button type="button" data-nav="1" class="cal-nav">›</button>
                </div>
                <div class="cal-grid" style="margin-bottom:4px">${WD_SHORT.map(w => `<span class="cal-wd">${w}</span>`).join('')}</div>
                <div class="cal-grid">${cells}</div>
            `;

            const nearest = lessonDates[0];
            let hint = `Выбрано: ${fmtLong(hw.date)}`;
            if (nearest && hw.date === nearest) {
                hint += ' · ближайшая пара по этому предмету';
            } else if (nearest) {
                hint += ` · ближайшая пара: ${fmtShort(nearest)}`;
            } else {
                hint += ' · пар по этому предмету в расписании не найдено';
            }
            document.getElementById('hw-date-hint').textContent = hint;
        }

        function submitHomework() {
            const task = document.getElementById('hw-task').value.trim();

            if (!hw.subject) {
                haptic('warning');
                showToast('Выберите предмет', true);
                return;
            }
            if (!hw.date || hw.date < appData.today_date) {
                haptic('warning');
                showToast('Нельзя записать ДЗ на прошедший день', true);
                return;
            }
            if (!task) {
                haptic('warning');
                showToast('Напишите, что задали', true);
                return;
            }

            fetch('/api/homework', {
                method: 'POST',
                headers: authHeaders(true),
                body: JSON.stringify({ date_key: hw.date, subject: hw.subject, task })
            }).then(res => res.json()).then(data => {
                if (data.status === 'success') {
                    haptic('success');
                    document.getElementById('hw-task').value = '';
                    closeHwWizard();
                    showToast('ДЗ опубликовано');
                    loadData();
                } else {
                    haptic('error');
                    showToast(data.message || 'Не удалось сохранить', true);
                }
            });
        }

        function renderNews(animate) {
            if (!appData) return;
            const list = appData.announcements || [];
            const container = document.getElementById('news-container');
            if (list.length === 0) {
                container.innerHTML = '<div class="toast-empty">Объявлений пока нет</div>';
                return;
            }
            container.innerHTML = list.map((n, i) => `
                <div class="glass card hw-item tilt ${animate ? 'enter' : ''}" style="${animate ? `animation-delay:${i * 40}ms` : ''}">
                    <div class="shine"></div>
                    <div class="dhead" style="margin-bottom:0">
                        <span class="hw-subj">${esc(n.date_key || n.created_at)}</span>
                        <span class="tag">${esc(n.created_at || n.date_key || '')}</span>
                    </div>
                    <div class="hw-task">${esc(n.text)}</div>
                    <div class="hw-author">${esc(n.author)}</div>
                </div>
            `).join('');
        }

        function openNewsComposer() {
            document.getElementById('news-text').value = '';
            if (appData && appData.today_date) {
                document.getElementById('news-date').value = appData.today_date;
            }
            openSheet('news-sheet');
        }

        function closeNewsComposer() { closeSheet('news-sheet'); }

        function publishNews() {
            const text = document.getElementById('news-text').value.trim();
            const dateKey = document.getElementById('news-date').value;
            if (!dateKey) {
                haptic('warning');
                showToast('Укажите дату объявления', true);
                return;
            }
            if (!text) {
                haptic('warning');
                showToast('Введите текст объявления', true);
                return;
            }
            fetch('/api/announcements', {
                method: 'POST',
                headers: authHeaders(true),
                body: JSON.stringify({ text, date_key: dateKey })
            }).then(res => res.json()).then(data => {
                if (data.status === 'success') {
                    haptic('success');
                    closeNewsComposer();
                    showToast('Объявление опубликовано');
                    loadData();
                } else {
                    haptic('error');
                    showToast(data.message || 'Не удалось опубликовать', true);
                }
            });
        }

        function onDeleteNewsButtonClick() {
            if (!isAdmin()) {
                openDeniedModal();
                return;
            }
            openDeleteNewsModal();
        }

        function openDeleteNewsModal() {
            if (!appData) return;
            const list = document.getElementById('del-news-list');
            const items = appData.announcements || [];
            list.innerHTML = items.length
                ? items.map(n => `
                    <div class="lesson-row">
                        <div style="flex:1;min-width:0">
                            <div style="font-size:14px;font-weight:700">${esc(n.date_key || n.created_at || 'Объявление')} <span class="muted small">· ${esc(n.author || '')}</span></div>
                            <div class="muted small" style="white-space:nowrap;overflow:hidden;text-overflow:ellipsis">${esc(n.text)}</div>
                        </div>
                        <button type="button" data-del-news="${Number(n.id)}" class="btn btn-danger btn-sm">Удалить</button>
                    </div>
                `).join('')
                : '<div class="empty" style="text-align:center;padding:20px 0">Объявлений пока нет</div>';
            openSheet('del-news-sheet');
        }

        function closeDeleteNewsModal() { closeSheet('del-news-sheet'); }

        function deleteNews(id) {
            if (!isAdmin()) {
                openDeniedModal();
                return;
            }
            if (!confirm('Удалить объявление?')) return;
            fetch('/api/announcements/delete', {
                method: 'POST',
                headers: authHeaders(true),
                body: JSON.stringify({ id })
            }).then(res => res.json()).then(data => {
                if (data.status === 'success') {
                    haptic('success');
                    showToast('Объявление удалено');
                    loadData().then(openDeleteNewsModal);
                } else {
                    haptic('error');
                    showToast(data.message || 'Не удалось удалить', true);
                }
            });
        }

        window.addEventListener('DOMContentLoaded', () => {
            document.getElementById('subject-list').addEventListener('click', e => {
                const btn = e.target.closest('button[data-subject]');
                if (btn) chooseSubject(btn.dataset.subject);
            });
            document.getElementById('picker-subjects').addEventListener('click', e => {
                const btn = e.target.closest('button[data-pick-subj]');
                if (btn) applyPickedSubject(btn.dataset.pickSubj);
            });
            document.getElementById('del-hw-list').addEventListener('click', e => {
                const btn = e.target.closest('button[data-del]');
                if (btn) deleteHomework(Number(btn.dataset.del));
            });
            document.getElementById('del-news-list').addEventListener('click', e => {
                const btn = e.target.closest('button[data-del-news]');
                if (btn) deleteNews(Number(btn.dataset.delNews));
            });
            document.getElementById('hw-calendar').addEventListener('click', e => {
                const nav = e.target.closest('[data-nav]');
                if (nav) {
                    if (!nav.disabled) shiftMonth(Number(nav.dataset.nav));
                    return;
                }
                const day = e.target.closest('[data-iso]');
                if (day && !day.disabled) {
                    haptic('selection');
                    hw.date = day.dataset.iso;
                    renderCalendar();
                }
            });

            initSwipe();
            initTilt();
            initParallax();
            initHaptics();
            window.addEventListener('resize', () => {
                moveInd('seg-main');
                moveInd('seg-week');
            });
            loadData();
        });
    </script>
</body>
</html>
"""

# --- FLASK ---
app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 64 * 1024
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1)

_rl_hits = defaultdict(deque)
_rl_lock = Lock()


def rate_limited(key, limit, window):
    now = time.time()
    with _rl_lock:
        q = _rl_hits[key]
        while q and now - q[0] > window:
            q.popleft()
        if len(q) >= limit:
            return True
        q.append(now)
        if len(_rl_hits) > 10000:
            for k in [k for k, v in _rl_hits.items() if not v or now - v[-1] > 3600]:
                del _rl_hits[k]
        return False


@app.before_request
def global_rate_limit():
    if rate_limited(f"ip:{request.remote_addr}", 120, 60):
        return jsonify({"status": "error", "message": "Слишком много запросов"}), 429


@app.after_request
def add_security_headers(resp):
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline' https://telegram.org; "
        "style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; "
        "frame-ancestors https://web.telegram.org https://webk.telegram.org https://webz.telegram.org"
    )
    return resp


class BadInput(Exception):
    pass


@app.errorhandler(BadInput)
def handle_bad_input(e):
    return jsonify({"status": "error", "message": str(e) or "Некорректные данные"}), 400


@app.errorhandler(Exception)
def handle_web_exception(e):
    if isinstance(e, HTTPException):
        return e
    log.exception("Ошибка веб-сервера на %s", request.path)
    exc_type, exc_value, exc_tb = sys.exc_info()
    notify_admins_crash(
        f"Flask {request.path}",
        exc_type or type(e),
        exc_value or e,
        exc_tb,
        key=f"web:{type(e).__name__}:{request.path}",
    )
    return jsonify({"status": "error", "message": "Внутренняя ошибка сервера"}), 500


def json_body():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise BadInput("Ожидался JSON-объект")
    return data


def str_field(data, key, max_len, required=False):
    v = data.get(key)
    if v is None:
        v = ""
    if not isinstance(v, str):
        raise BadInput(f"Поле {key} должно быть строкой")
    v = v.strip()
    if len(v) > max_len:
        raise BadInput(f"Поле {key} слишком длинное")
    if required and not v:
        raise BadInput(f"Поле {key} пустое")
    return v


def int_field(data, key):
    v = data.get(key)
    if not isinstance(v, int) or isinstance(v, bool) or not (0 <= v < 2**53):
        raise BadInput(f"Поле {key} должно быть целым числом")
    return v


def date_field(data, key, max_ahead_days=120):
    raw = data.get(key)
    if not isinstance(raw, str):
        raise BadInput("Укажите дату")
    try:
        d = date.fromisoformat(raw)
    except ValueError:
        raise BadInput("Неверный формат даты")
    today = get_now().date()
    if d < today:
        raise BadInput("Дата уже прошла")
    if d > today + timedelta(days=max_ahead_days):
        raise BadInput("Слишком далёкая дата")
    return d


@app.route("/")
def home():
    return "Игрик WebApp бот запущен на Render!", 200


@app.route("/healthz")
def healthz():
    return "ok", 200


@app.route("/webapp")
def webapp_page():
    return HTML_TEMPLATE, 200, {
        "Content-Type": "text/html; charset=utf-8",
        "Cache-Control": "no-cache, no-store, must-revalidate",
    }


# --- РАСПИСАНИЕ ЭЗС 12-26 ---
SCHEDULE = {
    "Понедельник": [
        [
            "1 пара (08.30-10.10): Химия",
            "2 пара (10.20-12.00): Матем",
            "3 пара (12.40-14.30): Бел яз",
            "7 урок (14.30-15.15): Воспит час",
        ],
        [
            "1 пара (08.30-10.10): Химия",
            "2 пара (10.20-12.00): Матем",
            "3 пара (12.40-14.30): Бел яз",
            "7 урок (14.30-15.15): Воспит час",
        ],
    ],
    "Вторник": [
        [
            "1 пара (08.30-10.10): Биология",
            "2 пара (10.20-12.00): Рус лит",
            "3 пара (12.40-14.30): Физика",
            "4 пара (14.40-16.20): МП",
        ],
        [
            "1 пара (08.30-10.10): Биология",
            "2 пара (10.20-12.00): Рус лит",
            "3 пара (12.40-14.30): Физика",
            "4 пара (14.40-16.20): МП",
        ],
    ],
    "Среда": [
        [
            "1 пара (08.30-10.10): Матем",
            "2 пара (10.20-12.00): Бел лит",
            "3 пара (12.40-14.30): География",
        ],
        [
            "1 пара (08.30-10.10): Матем",
            "2 пара (10.20-12.00): Бел лит",
            "3 пара (12.40-14.30): География",
            "4 пара (14.40-16.20): Информ",
        ],
    ],
    "Четверг": [
        [
            "1 пара (08.30-10.10): Матем",
            "2 пара (10.20-12.00): Биология",
            "3 пара (12.40-14.30): Физра",
            "7 урок (14.30-15.15): Инфочас",
            "8,9 урок (15.25-17.05): ДП",
        ],
        [
            "1 пара (08.30-10.10): Физика",
            "2 пара (10.20-12.00): Ист бел",
            "3 пара (12.40-14.30): Физра",
            "7 урок (14.30-15.15): Инфочас",
            "8,9 урок (15.25-17.05): ДП",
        ],
    ],
    "Пятница": [
        [
            "1 пара (08.30-10.10): Рус яз",
            "2 пара (10.20-12.00): Матем",
            "3 пара (12.40-14.30): Информ",
        ],
        [
            "1 пара (08.30-10.10): Рус яз",
            "2 пара (10.20-12.00): Матем",
            "3 пара (12.40-14.30): Информ",
        ],
    ],
    "Суббота": [
        [
            "1 пара (08.30-10.10): Ист бел",
            "2 пара (10.20-12.00): Химия",
            "3 пара (12.20-14.00): География",
        ],
        [
            "1 пара (08.30-10.10): Ист бел",
            "2 пара (10.20-12.00): Химия",
            "3 пара (12.20-14.00): Физра",
        ],
    ],
    "Воскресенье": [[], []],
}

DAYS_ORDER = [
    "Понедельник",
    "Вторник",
    "Среда",
    "Четверг",
    "Пятница",
    "Суббота",
    "Воскресенье",
]

# --- КАЛЕНДАРЬ ВЫХОДНЫХ, ПЕРЕНОСОВ И КАНИКУЛ РБ ДЛЯ КОЛЛЕДЖА ---
BY_FIXED_HOLIDAYS_MMDD = {
    (1, 1),
    (1, 2),
    (1, 7),
    (3, 8),
    (5, 1),
    (5, 9),
    (7, 3),
    (11, 7),
    (12, 25),
}

BY_MOVABLE_HOLIDAYS = {
    date(2026, 4, 21),
    date(2026, 4, 20),
    date(2027, 5, 10),
    date(2027, 5, 11),
}

BY_WORKING_OVERRIDES = {
    date(2026, 4, 25),
    date(2027, 5, 8),
}


def is_winter_vacation_window(target_date: date) -> bool:
    start = date(target_date.year, 1, 19)
    end_exclusive = start + timedelta(weeks=2)
    return start <= target_date < end_exclusive


def is_by_college_non_working_day(target_date: date) -> bool:
    if is_winter_vacation_window(target_date):
        return True
    if target_date in BY_WORKING_OVERRIDES:
        return False
    if target_date in BY_MOVABLE_HOLIDAYS:
        return True
    if (target_date.month, target_date.day) in BY_FIXED_HOLIDAYS_MMDD:
        return True
    return False


# --- КАНОНИЧНЫЕ ПРЕДМЕТЫ И СИНОНИМЫ ---
CANONICAL_SUBJECTS = [
    "Химия",
    "Матем",
    "Бел яз",
    "Биология",
    "Рус лит",
    "Физика",
    "МП",
    "Бел лит",
    "География",
    "Информ",
    "Физра",
    "Инфочас",
    "ДП",
    "Ист бел",
    "Воспит час",
    "Воспитательный час",
]

SUBJECT_ALIASES = {
    "химия": "Химия",
    "хим": "Химия",
    "хим.": "Химия",
    "химичка": "Химия",
    "химии": "Химия",
    "по химии": "Химия",
    "матем": "Матем",
    "матем.": "Матем",
    "математика": "Матем",
    "мат": "Матем",
    "мат.": "Матем",
    "матеша": "Матем",
    "алгебра": "Матем",
    "геометрия": "Матем",
    "бел яз": "Бел яз",
    "бел. яз": "Бел яз",
    "бел. яз.": "Бел яз",
    "бел яз.": "Бел яз",
    "беляз": "Бел яз",
    "белорусский": "Бел яз",
    "белорусский язык": "Бел яз",
    "бел мова": "Бел яз",
    "беларуская мова": "Бел яз",
    "биология": "Биология",
    "био": "Биология",
    "био.": "Биология",
    "биол": "Биология",
    "биол.": "Биология",
    "биологичка": "Биология",
    "рус лит": "Рус лит",
    "рус. лит": "Рус лит",
    "рус. лит.": "Рус лит",
    "рус лит.": "Рус лит",
    "руслит": "Рус лит",
    "русская литература": "Рус лит",
    "рус литра": "Рус лит",
    "физика": "Физика",
    "физ": "Физика",
    "физ.": "Физика",
    "физик": "Физика",
    "физичка": "Физика",
    "мп": "МП",
    "медподготовка": "МП",
    "мед подготовка": "МП",
    "мед. подготовка": "МП",
    "медицинская подготовка": "МП",
    "медицина": "МП",
    "бел лит": "Бел лит",
    "бел. лит": "Бел лит",
    "бел. лит.": "Бел лит",
    "бел лит.": "Бел лит",
    "беллит": "Бел лит",
    "белорусская литература": "Бел лит",
    "беларуская литаратура": "Бел лит",
    "бел литра": "Бел лит",
    "география": "География",
    "гео": "География",
    "гео.": "География",
    "геогр": "География",
    "геогр.": "География",
    "географичка": "География",
    "информ": "Информ",
    "информ.": "Информ",
    "информатика": "Информ",
    "инфа": "Информ",
    "инф": "Информ",
    "инф.": "Информ",
    "физра": "Физра",
    "физ-ра": "Физра",
    "физ ра": "Физра",
    "физ. культура": "Физра",
    "физкультура": "Физра",
    "физическая культура": "Физра",
    "инфочас": "Инфочас",
    "инфо час": "Инфочас",
    "инф. час": "Инфочас",
    "инф час": "Инфочас",
    "информационный час": "Инфочас",
    "дп": "ДП",
    "допризывная": "ДП",
    "допризывная подготовка": "ДП",
    "дп подготовка": "ДП",
    "ист бел": "Ист бел",
    "ист.бел": "Ист бел",
    "ист.бел.": "Ист бел",
    "ист. бел": "Ист бел",
    "ист. бел.": "Ист бел",
    "ист бел.": "Ист бел",
    "истбел": "Ист бел",
    "история беларуси": "Ист бел",
    "история": "Ист бел",
    "история рб": "Ист бел",
    "ист": "Ист бел",
    "воспит час": "Воспит час",
    "воспит. час": "Воспит час",
    "воспит час.": "Воспит час",
    "воспит. час.": "Воспит час",
    "воспит.": "Воспит час",
    "воспитательный час": "Воспитательный час",
    "классный час": "Воспит час",
}

LESSON_PREFIX_RE = re.compile(r"^[\w ,.()\-–·:]{1,80}$")
TIME_RANGE_RE = re.compile(r"^\d{1,2}[.:]\d{2}-\d{1,2}[.:]\d{2}$")


def _clean_alias_key(text: str) -> str:
    s = (text or "").strip().lower().replace("ё", "е")
    s = re.sub(r"\s+", " ", s)
    return s


_NORMALIZED_ALIASES = {_clean_alias_key(k): v for k, v in SUBJECT_ALIASES.items()}


def normalize_subject(raw_text: str):
    cleaned = _clean_alias_key(raw_text)
    if not cleaned:
        return None
    if cleaned in _NORMALIZED_ALIASES:
        return _NORMALIZED_ALIASES[cleaned]
    no_dots = re.sub(r"\.+", " ", cleaned)
    no_dots = re.sub(r"\s+", " ", no_dots).strip()
    if no_dots in _NORMALIZED_ALIASES:
        return _NORMALIZED_ALIASES[no_dots]
    return None


def _normalize_lesson_line(lesson_str: str):
    if not isinstance(lesson_str, str) or len(lesson_str) > 220:
        return None
    if ":" in lesson_str:
        prefix, subj_raw = lesson_str.rsplit(":", 1)
        prefix = re.sub(r"(\d{1,2}):(\d{2})", r"\1.\2", prefix.strip())
        norm_subj = normalize_subject(subj_raw)
        if not norm_subj or not LESSON_PREFIX_RE.match(prefix):
            return None
        return f"{prefix}: {norm_subj}"
    return normalize_subject(lesson_str)


# --- ДАННЫЕ ---
def init_db():
    with get_db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS homework (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                date_key TEXT, subject TEXT, task TEXT, author TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS announcements (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                text TEXT NOT NULL,
                author TEXT,
                created_at TEXT
            )
        """)
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(announcements)")]
        if "date_key" not in cols:
            conn.execute("ALTER TABLE announcements ADD COLUMN date_key TEXT")
        if "notified" not in cols:
            conn.execute("ALTER TABLE announcements ADD COLUMN notified INTEGER NOT NULL DEFAULT 0")
        conn.execute("DELETE FROM announcements WHERE date_key IS NULL")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS chats (
                chat_id INTEGER PRIMARY KEY,
                title TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS schedule_overrides (
                day TEXT NOT NULL,
                week_type INTEGER NOT NULL,
                lessons TEXT NOT NULL,
                PRIMARY KEY (day, week_type)
            )
        """)
        with db_lock:
            for day, wt, lessons in conn.execute(
                "SELECT day, week_type, lessons FROM schedule_overrides"
            ):
                if day in SCHEDULE:
                    try:
                        raw_list = json.loads(lessons)
                        if isinstance(raw_list, list):
                            SCHEDULE[day][wt] = [_normalize_lesson_line(x) or x for x in raw_list]
                    except (ValueError, TypeError) as e:
                        log.error("Не удалось загрузить правку расписания %s/%s: %s", day, wt, e)


init_db()


def get_now():
    return datetime.now(BY_TZ)


def get_week_type(target_date):
    week_number = target_date.isocalendar()[1]
    return 1 if week_number % 2 != 0 else 0


def schedule_anchor(now):
    if now.weekday() == 6 or (now.weekday() == 5 and now.hour >= SATURDAY_SWITCH_HOUR):
        return now.date() + timedelta(days=7)
    return now.date()


def purge_old_homework():
    today_iso = get_now().date().isoformat()
    with db_lock, get_db() as conn:
        conn.execute("DELETE FROM homework WHERE date_key < ?", (today_iso,))
        conn.execute("DELETE FROM announcements WHERE date_key < ?", (today_iso,))


SUBJECT_RE = re.compile(r":\s*(.+)$")
PLACEHOLDER_SUBJECT = "Новый предмет"


def parse_subject(lesson):
    m = SUBJECT_RE.search(lesson)
    if not m:
        return None
    name = m.group(1).strip()
    if not name or name == PLACEHOLDER_SUBJECT:
        return None
    return name


def get_subjects():
    names = set(CANONICAL_SUBJECTS)
    with db_lock:
        for weeks in SCHEDULE.values():
            for lessons in weeks:
                for lesson in lessons:
                    name = parse_subject(lesson)
                    if name:
                        names.add(name)
    return sorted(names)


def build_subject_dates(start, days=SUBJECT_HORIZON_DAYS):
    found = {}
    for i in range(days):
        d = start + timedelta(days=i)
        for lesson in get_day_schedule_for_date(d):
            name = parse_subject(lesson)
            if name:
                found.setdefault(name, set()).add(d.isoformat())
    return {name: sorted(dates) for name, dates in found.items()}


def get_week_schedule_data(base_date, shift_weeks=0):
    start_of_week = base_date - timedelta(days=base_date.weekday()) + timedelta(weeks=shift_weeks)
    week_data = []

    for i in range(6):
        day_date = start_of_week + timedelta(days=i)
        day_name = DAYS_ORDER[i]
        w_type = get_week_type(day_date)
        with db_lock:
            lessons = list(SCHEDULE.get(day_name, [[], []])[w_type])
        week_data.append({
            "day": day_name,
            "date": day_date.strftime("%d.%m"),
            "full_date": day_date.isoformat(),
            "lessons": lessons,
            "week_type": w_type,
        })
    return week_data


def get_day_schedule_for_date(target_date):
    if is_by_college_non_working_day(target_date):
        return []
    day_name = DAYS_ORDER[target_date.weekday()]
    with db_lock:
        return list(SCHEDULE.get(day_name, [[], []])[get_week_type(target_date)])


# --- API ---
@app.route("/api/data", methods=["GET"])
def get_api_data():
    user_id, _, _ = get_request_user()
    is_admin = bool(user_id is not None and user_id in ADMINS)

    now = get_now()
    today = now.date()
    anchor = schedule_anchor(now)
    current_week_schedule = get_week_schedule_data(anchor, shift_weeks=0)
    next_week_schedule = get_week_schedule_data(anchor, shift_weeks=1)
    subjects = get_subjects()
    subject_dates = build_subject_dates(today)

    with db_lock, get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM homework ORDER BY date_key DESC, id DESC LIMIT 500")
        homework = [dict(row) for row in cursor.fetchall()]
        cursor.execute("SELECT * FROM announcements ORDER BY date_key ASC, id DESC LIMIT 100")
        announcements = [dict(row) for row in cursor.fetchall()]

    return jsonify({
        "is_admin": is_admin,
        "announcements": announcements,
        "current_week": current_week_schedule,
        "next_week": next_week_schedule,
        "homework": homework,
        "subjects": subjects,
        "subject_dates": subject_dates,
        "today_date": today.isoformat(),
    })


@app.route("/api/schedule", methods=["POST"])
def update_schedule():
    user_id, _, _ = get_request_user()
    if user_id not in ADMINS:
        return jsonify({"status": "error", "message": "Отказано в доступе"}), 403

    data = json_body()
    day = str_field(data, "day", 20)
    week_type = data.get("week_type")
    lessons = data.get("lessons")

    if day not in SCHEDULE:
        raise BadInput("Неверный день")
    if not isinstance(week_type, int) or isinstance(week_type, bool) or week_type not in (0, 1):
        raise BadInput("Неверный тип недели")
    if not isinstance(lessons, list) or len(lessons) > 50:
        raise BadInput("Неверные данные")

    normalized_lessons = []
    for item in lessons:
        norm = _normalize_lesson_line(item)
        if norm is None:
            raise BadInput(f"Недопустимое или нераспознанное название предмета: {item}")
        normalized_lessons.append(norm)

    with db_lock:
        SCHEDULE[day][week_type] = normalized_lessons
        with get_db() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO schedule_overrides (day, week_type, lessons) VALUES (?, ?, ?)",
                (day, week_type, json.dumps(normalized_lessons, ensure_ascii=False)),
            )
    return jsonify({"status": "success"})


@app.route("/api/homework", methods=["POST"])
def add_homework():
    _, first_name, last_name = get_request_user()

    data = json_body()
    parsed_date = date_field(data, "date_key")
    raw_subject = str_field(data, "subject", 100, required=True)
    task = str_field(data, "task", 2000, required=True)

    subject = normalize_subject(raw_subject) or raw_subject
    if subject not in get_subjects():
        raise BadInput("Выберите предмет из списка")

    with db_lock, get_db() as conn:
        if conn.execute("SELECT COUNT(*) FROM homework").fetchone()[0] >= 2000:
            return jsonify({"status": "error", "message": "Лимит записей исчерпан"}), 429
        conn.execute(
            "INSERT INTO homework (date_key, subject, task, author) VALUES (?, ?, ?, ?)",
            (parsed_date.isoformat(), subject, task, safe_author(first_name, last_name)),
        )
    return jsonify({"status": "success"})


@app.route("/api/homework/delete", methods=["POST"])
def delete_homework():
    user_id, _, _ = get_request_user()
    if user_id not in ADMINS:
        return jsonify({"status": "error", "message": "Отказано в доступе"}), 403

    data = json_body()
    hw_id = int_field(data, "id")

    with db_lock, get_db() as conn:
        cur = conn.execute("DELETE FROM homework WHERE id = ?", (hw_id,))
        deleted = cur.rowcount

    if not deleted:
        return jsonify({"status": "error", "message": "ДЗ не найдено"}), 404
    return jsonify({"status": "success"})


@app.route("/api/announcements", methods=["POST"])
def add_announcement():
    _, first_name, last_name = get_request_user()

    data = json_body()
    text = str_field(data, "text", 1000, required=True)
    parsed_date = date_field(data, "date_key")

    author = safe_author(first_name, last_name)
    created = get_now().strftime("%d.%m.%Y %H:%M")
    with db_lock, get_db() as conn:
        conn.execute(
            "INSERT INTO announcements (text, author, created_at, date_key, notified) VALUES (?, ?, ?, ?, 0)",
            (text, author, created, parsed_date.isoformat()),
        )
    return jsonify({"status": "success"})


@app.route("/api/announcements/delete", methods=["POST"])
def delete_announcement():
    user_id, _, _ = get_request_user()
    if user_id not in ADMINS:
        return jsonify({"status": "error", "message": "Отказано в доступе"}), 403

    data = json_body()
    ann_id = int_field(data, "id")

    with db_lock, get_db() as conn:
        cur = conn.execute("DELETE FROM announcements WHERE id = ?", (ann_id,))
        deleted = cur.rowcount

    if not deleted:
        return jsonify({"status": "error", "message": "Объявление не найдено"}), 404
    return jsonify({"status": "success"})


# --- КЛАВИАТУРЫ ---
APP_BUTTON_TEXT = "🚀 Открыть приложение ЭЗС 12-26"


def get_private_keyboard():
    markup = types.ReplyKeyboardMarkup(resize_keyboard=True, is_persistent=True)
    markup.add(types.KeyboardButton("📅 На сегодня"), types.KeyboardButton("📅 На завтра"))
    markup.add(
        types.KeyboardButton(
            APP_BUTTON_TEXT,
            web_app=types.WebAppInfo(url=get_webapp_url()),
        )
    )
    return markup


def get_group_keyboard():
    markup = types.ReplyKeyboardMarkup(resize_keyboard=True, is_persistent=True)
    markup.add(types.KeyboardButton("📅 На сегодня"), types.KeyboardButton("📅 На завтра"))
    markup.add(types.KeyboardButton(APP_BUTTON_TEXT))
    return markup


def get_group_inline():
    kb = types.InlineKeyboardMarkup()
    username = get_bot_username()
    if username:
        kb.add(
            types.InlineKeyboardButton(
                "🚀 Открыть приложение ЭЗС 12-26",
                url=f"https://t.me/{username}/{MINIAPP_SHORT_NAME}",
            )
        )
    return kb


def keyboard_for(message):
    return get_private_keyboard() if message.chat.type == "private" else get_group_keyboard()


BUTTON_ACTIONS = {
    "📅 на сегодня": "today",
    "📅 на завтра": "tomorrow",
    APP_BUTTON_TEXT.lower(): "app",
}


_SHIFT_RE = re.compile(r"\b(I{1,3}|IV|V)\s*смена\b", re.IGNORECASE)
_PAIR_PREFIX_RE = re.compile(r"^(\d+)\s*(пара|урок)(.*)$", re.IGNORECASE)
_SHIFT_LABELS = {
    "I": "I смена",
    "II": "II смена",
    "III": "III смена",
    "IV": "IV смена",
    "V": "V смена",
}


def _format_lessons_for_message(lessons):
    if not lessons:
        return "Пар нет 🎉"

    shift_markers = []
    parsed_items = []
    for raw in lessons:
        m_shift = _SHIFT_RE.search(raw)
        shift_key = m_shift.group(1).upper() if m_shift else None
        if shift_key and shift_key not in shift_markers:
            shift_markers.append(shift_key)

        if ":" in raw:
            prefix, subj = raw.rsplit(":", 1)
            prefix = prefix.strip()
            subj = subj.strip()
        else:
            prefix, subj = raw.strip(), ""

        clean_prefix = re.sub(r"\s*[·•-]\s*(?:I{1,3}|IV|V)\s*смена\b", "", prefix, flags=re.IGNORECASE).strip()
        clean_prefix = re.sub(r"\b(?:I{1,3}|IV|V)\s*смена\s*[·•-]?\s*", "", clean_prefix, flags=re.IGNORECASE).strip()
        parsed_items.append((shift_key, clean_prefix or prefix, subj))

    # Если смен меньше двух — ничего не меняем
    if len(shift_markers) < 2:
        return "\n".join(f"• {html.escape(l)}" for l in lessons)

    lines = []
    prev_shift = None
    seq_num = 0
    for shift_key, prefix, subj in parsed_items:
        if prev_shift is not None and shift_key != prev_shift:
            shift_title = _SHIFT_LABELS.get(shift_key or "", f"{shift_key} смена" if shift_key else "Вторая смена")
            lines.append(f"── {html.escape(shift_title)} ──")
        prev_shift = shift_key

        seq_num += 1
        m_pair = _PAIR_PREFIX_RE.match(prefix)
        if m_pair:
            kind = m_pair.group(2).lower()
            tail = m_pair.group(3)
            new_prefix = f"{seq_num} {kind}{tail}"
        else:
            new_prefix = f"{seq_num} пара ({prefix})" if prefix else f"{seq_num} пара"

        formatted = f"{new_prefix}: {subj}" if subj else new_prefix
        lines.append(f"• {html.escape(formatted)}")

    return "\n".join(lines)


def format_day(day_date, title):
    day_name = DAYS_ORDER[day_date.weekday()]
    lessons = get_day_schedule_for_date(day_date)
    body = _format_lessons_for_message(lessons)
    return f"📅 <b>{title} ({day_name}, {day_date.strftime('%d.%m')})</b>\n\n{body}"


def format_week():
    lines = ["📋 <b>Расписание на неделю</b>", ""]
    now = get_now()
    for d in get_week_schedule_data(schedule_anchor(now), shift_weeks=0):
        lines.append(f"<b>{d['day']} ({d['date']})</b>")
        lines.append(_format_lessons_for_message(d["lessons"]))
        lines.append("")
    return "\n".join(lines)


def send_safe(chat_id, text, markup=None):
    try:
        bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=markup)
        return True
    except Exception as e:
        log.error("Не удалось отправить сообщение в чат %s: %s", chat_id, e, exc_info=True)
        return False


# --- РАССЫЛКИ И ОПОВЕЩЕНИЯ ---
def register_chat(chat_id, title):
    with db_lock, get_db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO chats (chat_id, title) VALUES (?, ?)",
            (chat_id, title or ""),
        )


def unregister_chat(chat_id):
    with db_lock, get_db() as conn:
        conn.execute("DELETE FROM chats WHERE chat_id = ?", (chat_id,))


def get_chats():
    with db_lock, get_db() as conn:
        return [row["chat_id"] for row in conn.execute("SELECT chat_id FROM chats")]


def get_meta(key):
    with db_lock, get_db() as conn:
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None


def set_meta(key, value):
    with db_lock, get_db() as conn:
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, value))


def _deliver(chat_id, text, markup=None):
    for _ in range(3):
        try:
            bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=markup)
            return True
        except ApiTelegramException as e:
            if e.error_code == 429:
                params = (getattr(e, "result_json", None) or {}).get("parameters", {})
                time.sleep(int(params.get("retry_after", 3)) + 1)
                continue
            desc = (getattr(e, "description", "") or "").lower()
            if e.error_code == 403 or (e.error_code == 400 and ("chat not found" in desc or "kicked" in desc)):
                unregister_chat(chat_id)
            else:
                log.error("Ошибка отправки в %s: %s", chat_id, e)
            return False
        except Exception as e:
            log.error("Ошибка отправки в %s: %s", chat_id, e)
            return False
    return False


def send_schedule_to_groups(target_date=None, only_if_has_lessons=True):
    today = target_date or get_now().date()
    lessons = get_day_schedule_for_date(today)
    if only_if_has_lessons and not lessons:
        log.info("На %s пар нет / выходной / каникулы — утренняя рассылка в группы пропущена", today.isoformat())
        return False
    text = format_day(today, "Сегодня")
    for chat_id in get_chats():
        _deliver(chat_id, text, get_group_keyboard())
        time.sleep(0.05)
    return True


def send_announcement_to_groups(text, date_key):
    shown = date.fromisoformat(date_key).strftime("%d.%m")
    msg = f"📢 <b>Объявление на {shown}</b>\n\n{html.escape(text[:3000])}"
    for chat_id in get_chats():
        _deliver(chat_id, msg)
        time.sleep(0.05)


def notify_due_announcements():
    now = get_now()
    tomorrow_iso = (now.date() + timedelta(days=1)).isoformat()
    with db_lock, get_db() as conn:
        rows = conn.execute(
            "SELECT id, text, date_key FROM announcements WHERE notified = 0 AND date_key <= ?",
            (tomorrow_iso,),
        ).fetchall()
    for row in rows:
        send_announcement_to_groups(row["text"], row["date_key"])
        with db_lock, get_db() as conn:
            conn.execute("UPDATE announcements SET notified = 1 WHERE id = ?", (row["id"],))


def homework_cleaner():
    while True:
        time.sleep(1800)
        try:
            purge_old_homework()
        except Exception as e:
            log.error("Ошибка очистки старых ДЗ: %s", e, exc_info=True)
            exc_type, exc_value, exc_tb = sys.exc_info()
            notify_admins_crash("homework_cleaner", exc_type or type(e), exc_value or e, exc_tb, key="cleaner_err")


def daily_scheduler():
    while True:
        try:
            now = get_now()
            today = now.date()
            today_iso = today.isoformat()

            if now.hour == 7 and 30 <= now.minute <= 35:
                if get_meta("daily_sent") != today_iso:
                    if get_day_schedule_for_date(today):
                        log.info("Отправка утреннего расписания в группы в %s", now.strftime("%Y-%m-%d %H:%M:%S"))
                        send_schedule_to_groups(today, only_if_has_lessons=True)
                    else:
                        log.info("Сегодня (%s) пар нет / выходной / каникулы — утренняя рассылка пропущена", today_iso)
                    set_meta("daily_sent", today_iso)

            if now.hour in (12, 18) and now.minute < 30:
                slot = f"{today_iso}_{now.hour}"
                if get_meta("ann_notified_slot") != slot:
                    log.info("Отправка плановых объявлений в %s", now.strftime("%Y-%m-%d %H:%M:%S"))
                    notify_due_announcements()
                    set_meta("ann_notified_slot", slot)
        except Exception as e:
            log.error("Ошибка в планировщике: %s", e, exc_info=True)
            exc_type, exc_value, exc_tb = sys.exc_info()
            notify_admins_crash("daily_scheduler", exc_type or type(e), exc_value or e, exc_tb, key="scheduler_err")
        time.sleep(60)


# --- ОБРАБОТЧИКИ БОТА ---
@bot.message_handler(commands=["start", "menu"])
def cmd_start(message):
    if message.chat.type == "private":
        send_safe(message.chat.id, "Привет! Используйте кнопки ниже:", get_private_keyboard())
        return
    register_chat(message.chat.id, message.chat.title)
    send_safe(message.chat.id, "Привет! Кнопки ниже:", get_group_keyboard())
    send_safe(message.chat.id, "Мини-приложение группы:", get_group_inline())


@bot.my_chat_member_handler()
def on_my_chat_member(update):
    chat = update.chat
    if chat.type not in ("group", "supergroup"):
        return
    status = update.new_chat_member.status
    if status in ("member", "administrator"):
        register_chat(chat.id, chat.title)
    elif status in ("left", "kicked"):
        unregister_chat(chat.id)


@bot.message_handler(commands=["sendtoday"])
def cmd_sendtoday(message):
    if message.from_user.id not in ADMINS:
        send_safe(message.chat.id, "У вас нет прав администратора.")
        return
    send_schedule_to_groups(only_if_has_lessons=False)
    send_safe(message.chat.id, "Расписание отправлено в группы.")


@bot.message_handler(commands=["admin"])
def cmd_admin(message):
    if message.chat.type != "private":
        send_safe(message.chat.id, "Команда /admin работает только в личке с ботом.")
        return
    if message.from_user.id not in ADMINS:
        send_safe(message.chat.id, "У вас нет прав администратора.")
        return
    token = make_admin_token(message.from_user.id)
    kb = types.InlineKeyboardMarkup()
    kb.add(
        types.InlineKeyboardButton(
            "🛠 Открыть как админ",
            web_app=types.WebAppInfo(url=f"{get_webapp_url()}?t={token}"),
        )
    )
    send_safe(message.chat.id, f"Личная ссылка администратора, действует {ADMIN_LINK_TTL // 3600} ч. Не пересылайте её:", kb)


@bot.message_handler(commands=["myid"])
def cmd_myid(message):
    uid = message.from_user.id
    status = "да" if uid in ADMINS else "нет"
    send_safe(message.chat.id, f"Ваш ID: <code>{uid}</code>\nАдмин: {status}")


@bot.message_handler(commands=["week"])
def cmd_week(message):
    send_safe(message.chat.id, format_week(), keyboard_for(message))


@bot.message_handler(content_types=["text"])
def on_text(message):
    text = (message.text or "").strip().lower()
    action = BUTTON_ACTIONS.get(text)

    if action is None:
        if message.chat.type == "private" and text in ("меню", "приложение"):
            send_safe(message.chat.id, "Используйте кнопки меню ниже:", get_private_keyboard())
        return

    try:
        markup = keyboard_for(message)
        today = get_now().date()
        if action == "today":
            send_safe(message.chat.id, format_day(today, "Сегодня"), markup)
        elif action == "tomorrow":
            send_safe(message.chat.id, format_day(today + timedelta(days=1), "Завтра"), markup)
        elif action == "app":
            send_safe(message.chat.id, "Мини-приложение группы:", get_group_inline())
    except Exception as e:
        log.error("Ошибка обработки кнопки: %s", e, exc_info=True)
        exc_type, exc_value, exc_tb = sys.exc_info()
        notify_admins_crash("on_text", exc_type or type(e), exc_value or e, exc_tb, key="on_text_err")


# --- ИНТЕГРАЦИЯ С МОБИЛЬНЫМ ВИДЖЕТОМ / PWA ---
WIDGET_TOKEN = (os.environ.get("WIDGET_TOKEN") or "").strip() or hashlib.sha256(
    b"widget-sync|" + TOKEN.encode()
).hexdigest()[:32]

WEEKDAY_BELL_SLOTS = [
    (1, "1 пара", (8, 30), (10, 10), [((9, 15), (9, 25), "Перемена")]),
    (2, "2 пара", (10, 20), (12, 0), [((11, 5), (11, 15), "Перемена")]),
    (3, "3 пара", (12, 40), (14, 30), [((13, 25), (13, 45), "Перерыв на обед")]),
    (4, "4 пара", (14, 40), (16, 20), [((15, 25), (15, 35), "Перемена")]),
    (5, "5 пара", (16, 30), (18, 10), [((17, 15), (17, 25), "Перемена")]),
    (6, "6 пара", (18, 20), (20, 0), [((19, 5), (19, 15), "Перемена")]),
]

SATURDAY_BELL_SLOTS = [
    (1, "1 пара", (8, 30), (10, 10), [((9, 15), (9, 25), "Перемена")]),
    (2, "2 пара", (10, 20), (12, 0), [((11, 5), (11, 15), "Перемена")]),
    (3, "3 пара", (12, 20), (14, 0), [((13, 5), (13, 15), "Перемена")]),
    (4, "4 пара", (14, 10), (15, 50), [((14, 55), (15, 5), "Перемена")]),
    (5, "5 пара", (16, 0), (17, 40), [((16, 45), (16, 55), "Перемена")]),
]


def _hm_to_min(hm):
    return hm[0] * 60 + hm[1]


def _fmt_min(mins):
    return f"{mins // 60:02d}:{mins % 60:02d}"


def _extract_pair_num(lesson_str):
    m = re.match(r"^\s*(\d+)\s*пара", lesson_str, flags=re.IGNORECASE)
    if m:
        return int(m.group(1))
    m2 = re.match(r"^\s*(\d+)\s*урок", lesson_str, flags=re.IGNORECASE)
    if m2:
        return int(m2.group(1))
    return None


def _extract_time_range(lesson_str):
    m = re.search(r"\((\d{1,2})[.:](\d{2})\s*[-–]\s*(\d{1,2})[.:](\d{2})\)", lesson_str)
    if not m:
        return None
    start_m = int(m.group(1)) * 60 + int(m.group(2))
    end_m = int(m.group(3)) * 60 + int(m.group(4))
    return start_m, end_m


def _get_day_slots_with_lessons(target_date):
    if is_by_college_non_working_day(target_date):
        return []
    wd = target_date.weekday()
    if wd == 6:
        return []
    bell_table = SATURDAY_BELL_SLOTS if wd == 5 else WEEKDAY_BELL_SLOTS
    bell_by_num = {num: (lbl, st, en, pauses) for num, lbl, st, en, pauses in bell_table}

    lessons = get_day_schedule_for_date(target_date)
    parsed = []
    for idx, raw in enumerate(lessons):
        p_num = _extract_pair_num(raw)
        explicit_range = _extract_time_range(raw)
        if explicit_range:
            start_m, end_m = explicit_range
            lbl = raw.split("(")[0].strip() if "(" in raw else (raw.split(":")[0].strip() if ":" in raw else f"Позиция {idx + 1}")
            norm_pauses = bell_by_num[p_num][3] if p_num in bell_by_num else []
            norm_pauses = [(_hm_to_min(ps), _hm_to_min(pe), p_kind) for ps, pe, p_kind in norm_pauses]
        elif p_num in bell_by_num:
            lbl, st, en, pauses = bell_by_num[p_num]
            start_m = _hm_to_min(st)
            end_m = _hm_to_min(en)
            norm_pauses = [(_hm_to_min(ps), _hm_to_min(pe), p_kind) for ps, pe, p_kind in pauses]
        else:
            start_m = 8 * 60 + 30 + idx * 100
            end_m = start_m + 45
            lbl = raw.split(":")[0].strip() if ":" in raw else f"Позиция {idx + 1}"
            norm_pauses = []

        subj = parse_subject(raw) or raw.strip()
        parsed.append({
            "index": idx,
            "raw": raw,
            "label": lbl,
            "subject": subj,
            "start_m": start_m,
            "end_m": end_m,
            "pauses": norm_pauses,
        })
    parsed.sort(key=lambda x: x["start_m"])
    return parsed


def _find_next_school_day(start_after_date, max_days=21):
    for offset in range(1, max_days + 1):
        cand = start_after_date + timedelta(days=offset)
        slots = _get_day_slots_with_lessons(cand)
        if slots:
            return cand, slots
    return None, []


def build_widget_payload(now=None):
    if now is None:
        now = get_now()
    today = now.date()
    now_m = now.hour * 60 + now.minute
    wd = today.weekday()

    lunch_start_m = 12 * 60
    lunch_end_m = (12 * 60 + 20) if wd == 5 else (12 * 60 + 40)

    today_slots = _get_day_slots_with_lessons(today)
    day_name = DAYS_ORDER[wd]

    status = "Пары окончены"
    current = "Окно / Перемена"
    next_str = "Далее: пар больше нет"
    schedule_lines = []
    active_date = today
    active_day_name = day_name
    is_next_day = False

    if today_slots:
        active_slot = None
        pause_info = None

        for s in today_slots:
            if s["start_m"] <= now_m <= s["end_m"]:
                active_slot = s
                for ps_m, pe_m, p_kind in s["pauses"]:
                    if ps_m <= now_m < pe_m:
                        pause_info = (ps_m, pe_m, p_kind)
                        break
                break

        upcoming_slots = [s for s in today_slots if s["start_m"] > now_m]
        next_slot = upcoming_slots[0] if upcoming_slots else None

        if active_slot and pause_info:
            _, pe_m, p_kind = pause_info
            status = f"{p_kind} ({active_slot['label']}) • до {_fmt_min(pe_m)}"
            current = "Окно / Перемена"
            next_str = f"Далее: {active_slot['subject']} в {_fmt_min(pe_m)}"
            schedule_lines = [
                f"{_fmt_min(s['start_m'])} — {s['subject']} ({s['label']})"
                for s in upcoming_slots
            ]
        elif active_slot:
            status = f"Идёт {active_slot['label']} • до {_fmt_min(active_slot['end_m'])}"
            current = f"{active_slot['subject']} ({active_slot['label']})"
            next_pause = next(
                ((ps_m, pe_m, p_kind) for ps_m, pe_m, p_kind in active_slot["pauses"] if ps_m > now_m),
                None,
            )
            if next_pause:
                ps_m, _, p_kind = next_pause
                next_str = f"Далее: {p_kind.lower()} в {_fmt_min(ps_m)}"
            elif next_slot:
                next_str = f"Далее: {next_slot['subject']} в {_fmt_min(next_slot['start_m'])}"
            else:
                next_str = "Далее: пар больше нет"
            schedule_lines = [
                f"{_fmt_min(s['start_m'])} — {s['subject']} ({s['label']})"
                for s in upcoming_slots
            ]
        elif lunch_start_m <= now_m < lunch_end_m:
            status = f"Обед • до {_fmt_min(lunch_end_m)}"
            current = "Окно / Перемена"
            if next_slot:
                next_str = f"Далее: {next_slot['subject']} в {_fmt_min(next_slot['start_m'])}"
            schedule_lines = [
                f"{_fmt_min(s['start_m'])} — {s['subject']} ({s['label']})"
                for s in upcoming_slots
            ]
        elif upcoming_slots:
            status = f"Перемена • до {_fmt_min(next_slot['start_m'])}"
            current = "Окно / Перемена"
            next_str = f"Далее: {next_slot['subject']} в {_fmt_min(next_slot['start_m'])}"
            schedule_lines = [
                f"{_fmt_min(s['start_m'])} — {s['subject']} ({s['label']})"
                for s in upcoming_slots
            ]
        else:
            is_next_day = True
    else:
        is_next_day = True

    if is_next_day:
        status = "Пары окончены"
        current = "Окно / Перемена"
        nxt_date, nxt_slots = _find_next_school_day(today)
        if nxt_date and nxt_slots:
            active_date = nxt_date
            active_day_name = DAYS_ORDER[nxt_date.weekday()]
            first_s = nxt_slots[0]
            rel = "завтра" if nxt_date == today + timedelta(days=1) else f"{active_day_name}, {nxt_date.strftime('%d.%m')}"
            next_str = f"Далее ({rel}): {first_s['subject']} в {_fmt_min(first_s['start_m'])}"
            schedule_lines = [
                f"{_fmt_min(s['start_m'])} — {s['subject']} ({s['label']})"
                for s in nxt_slots
            ]
        else:
            next_str = "Далее: пар больше нет"
            schedule_lines = []

    slots_for_ui = [
        {
            "index": s["index"],
            "raw": s["raw"],
            "label": s["label"],
            "subject": s["subject"],
            "start": _fmt_min(s["start_m"]),
            "end": _fmt_min(s["end_m"]),
        }
        for s in (_get_day_slots_with_lessons(active_date))
    ]

    return {
        "status": status,
        "current": current,
        "next": next_str,
        "schedule_list": "\n".join(schedule_lines) if schedule_lines else "Пар нет",
        "meta": {
            "timezone": "Europe/Minsk",
            "now": now.strftime("%Y-%m-%d %H:%M"),
            "date": active_date.isoformat(),
            "day": active_day_name,
            "week_type": get_week_type(active_date),
            "is_next_day": is_next_day,
            "lessons": slots_for_ui,
            "subjects": get_subjects(),
        },
    }


def _authorized_widget_write():
    user_id, _, _ = get_request_user()
    if user_id in ADMINS:
        return True
    token = (request.headers.get("X-Widget-Token") or "").strip()
    return bool(token) and hmac.compare_digest(token.encode(), WIDGET_TOKEN.encode())


@app.route("/widget", methods=["GET"])
def widget_json():
    payload = build_widget_payload()
    return app.response_class(
        response=json.dumps(payload, ensure_ascii=False),
        status=200,
        mimetype="application/json; charset=utf-8",
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


_png_cache = {"key": None, "data": None}
_png_lock = Lock()


@app.route("/widget.png", methods=["GET"])
def widget_png():
    if rate_limited(f"png:{request.remote_addr}", 20, 60):
        return Response("Too many requests", status=429)
    key = get_now().strftime("%Y%m%d%H%M")
    with _png_lock:
        if _png_cache["key"] != key:
            _png_cache["data"] = render_widget_png(build_widget_payload())
            _png_cache["key"] = key
        png_bytes = _png_cache["data"]
    return Response(
        png_bytes,
        status=200,
        mimetype="image/png",
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


@app.route("/widget/update", methods=["POST"])
def widget_update():
    if not _authorized_widget_write():
        return jsonify({"status": "error", "message": "Отказано в доступе"}), 403
    if rate_limited(f"wu:{request.remote_addr}", 30, 60):
        return jsonify({"status": "error", "message": "Слишком много запросов"}), 429

    data = json_body()
    action = str_field(data, "action", 30)
    now = get_now()

    target_date_str = data.get("date")
    if target_date_str:
        target_date = date_field(data, "date")
    else:
        target_date = date.fromisoformat(build_widget_payload(now)["meta"]["date"])

    day_name = DAYS_ORDER[target_date.weekday()]
    week_type = get_week_type(target_date)

    if action == "replace_lesson":
        idx = int_field(data, "index")
        norm_subj = normalize_subject(str_field(data, "subject", 100))
        if not norm_subj:
            raise BadInput("Укажите допустимое название предмета")
        with db_lock:
            lessons = list(SCHEDULE.get(day_name, [[], []])[week_type])
            if idx < 0 or idx >= len(lessons):
                return jsonify({"status": "error", "message": "Пара не найдена"}), 404
            raw = lessons[idx]
            if ":" in raw:
                prefix = raw.rsplit(":", 1)[0].strip()
                lessons[idx] = f"{prefix}: {norm_subj}"
            else:
                lessons[idx] = norm_subj
            SCHEDULE[day_name][week_type] = lessons
            with get_db() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO schedule_overrides (day, week_type, lessons) VALUES (?, ?, ?)",
                    (day_name, week_type, json.dumps(lessons, ensure_ascii=False)),
                )
        return jsonify({"status": "success", "widget": build_widget_payload()})

    if action == "cancel_lesson":
        idx = int_field(data, "index")
        with db_lock:
            lessons = list(SCHEDULE.get(day_name, [[], []])[week_type])
            if idx < 0 or idx >= len(lessons):
                return jsonify({"status": "error", "message": "Пара не найдена"}), 404
            lessons.pop(idx)
            SCHEDULE[day_name][week_type] = lessons
            with get_db() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO schedule_overrides (day, week_type, lessons) VALUES (?, ?, ?)",
                    (day_name, week_type, json.dumps(lessons, ensure_ascii=False)),
                )
        return jsonify({"status": "success", "widget": build_widget_payload()})

    if action == "add_lesson":
        label = str_field(data, "label", 60) or "1 пара"
        default_time = "12.20-14.00" if day_name == "Суббота" else "08.30-10.10"
        time_rng = str_field(data, "time", 20) or default_time
        if not LESSON_PREFIX_RE.match(label) or not TIME_RANGE_RE.match(time_rng):
            raise BadInput("Недопустимая метка или время")
        norm_subj = normalize_subject(str_field(data, "subject", 100))
        if not norm_subj:
            raise BadInput("Укажите допустимое название предмета")
        entry = f"{label} ({time_rng}): {norm_subj}"
        with db_lock:
            lessons = list(SCHEDULE.get(day_name, [[], []])[week_type])
            lessons.append(entry)
            SCHEDULE[day_name][week_type] = lessons
            with get_db() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO schedule_overrides (day, week_type, lessons) VALUES (?, ?, ?)",
                    (day_name, week_type, json.dumps(lessons, ensure_ascii=False)),
                )
        return jsonify({"status": "success", "widget": build_widget_payload()})

    if action == "add_homework":
        raw_subj = str_field(data, "subject", 100, required=True)
        subj = normalize_subject(raw_subj) or raw_subj
        if subj not in get_subjects():
            raise BadInput("Выберите предмет из списка")
        task = str_field(data, "task", 2000, required=True)
        with db_lock, get_db() as conn:
            conn.execute(
                "INSERT INTO homework (date_key, subject, task, author) VALUES (?, ?, ?, ?)",
                (target_date.isoformat(), subj, task, "Виджет"),
            )
        return jsonify({"status": "success", "widget": build_widget_payload()})

    if action == "add_announcement":
        text = str_field(data, "text", 1000, required=True)
        created = now.strftime("%d.%m.%Y %H:%M")
        with db_lock, get_db() as conn:
            conn.execute(
                "INSERT INTO announcements (text, author, created_at, date_key, notified) VALUES (?, ?, ?, ?, 0)",
                (text, "Виджет", created, target_date.isoformat()),
            )
        return jsonify({"status": "success", "widget": build_widget_payload()})

    raise BadInput("Неизвестное действие")


WIDGET_PWA_HTML = r"""<!DOCTYPE html>
<html lang="ru">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover" />
  <meta name="theme-color" content="#0A0807" />
  <title>ЭЗС 12-26 • Виджет</title>
  <style>
    :root {
      --bg: #0A0807;
      --card: rgba(34, 25, 20, 0.85);
      --border: rgba(233, 201, 164, 0.22);
      --text: #FFF6EC;
      --muted: #B7A593;
      --accent: #E0A06A;
      --accent-2: #A8683A;
      --danger: #e06c6c;
      --ease: cubic-bezier(0.16, 1, 0.3, 1);
    }
    * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
    body {
      margin: 0;
      background: radial-gradient(circle at top left, rgba(199,123,67,0.22), transparent 55%), var(--bg);
      color: var(--text);
      font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
      padding: 16px 14px 48px;
      max-width: 480px;
      margin-inline: auto;
    }
    .top { display: flex; justify-content: space-between; align-items: center; margin-bottom: 12px; gap: 8px; }
    .title { font-size: 18px; font-weight: 800; }
    .sub { font-size: 12px; color: var(--muted); }
    .btn {
      border: 0; border-radius: 12px; padding: 9px 13px; font: inherit; font-size: 13px; font-weight: 700;
      color: #fff; background: linear-gradient(135deg, var(--accent), var(--accent-2)); cursor: pointer;
    }
    .btn-ghost {
      background: rgba(255,255,255,0.07); color: var(--text); border: 1px solid var(--border);
    }
    .btn-danger {
      background: rgba(160, 45, 45, 0.35); color: #ffb3b3; border: 1px solid rgba(224,108,108,0.35);
    }
    .card {
      background: var(--card); border: 1px solid var(--border); border-radius: 20px;
      padding: 16px; margin-bottom: 12px;
    }
    .status-pill {
      display: inline-block; font-size: 12px; font-weight: 700; color: #F3C48F;
      background: rgba(224,160,106,0.14); border: 1px solid rgba(224,160,106,0.35);
      padding: 5px 10px; border-radius: 999px; margin-bottom: 10px;
    }
    .current { font-size: 20px; font-weight: 800; margin-bottom: 6px; }
    .next { font-size: 13.5px; color: var(--muted); margin-bottom: 12px; }
    .list-box {
      white-space: pre-line; font-size: 13.5px; line-height: 1.5; color: #EFE3D3;
      background: rgba(0,0,0,0.28); padding: 12px; border-radius: 14px;
    }
    .row { display: flex; align-items: center; justify-content: space-between; gap: 8px; padding: 10px 0; border-bottom: 1px solid rgba(255,255,255,0.06); }
    .row:last-child { border-bottom: 0; }
    .row-info { min-width: 0; flex: 1; }
    .row-t { font-size: 12px; color: var(--accent); font-weight: 700; }
    .row-s { font-size: 14px; font-weight: 700; }
    .row-act { display: flex; gap: 6px; }
    .inp {
      width: 100%; padding: 10px 12px; border-radius: 12px; border: 1px solid var(--border);
      background: rgba(0,0,0,0.35); color: var(--text); font: inherit; font-size: 14px; margin-bottom: 8px;
    }
    .msg { font-size: 12.5px; color: #F3C48F; min-height: 18px; margin-top: 6px; }
    .bd {
      position: fixed; inset: 0; background: rgba(0,0,0,0.5); opacity: 0; pointer-events: none;
      transition: opacity 0.25s var(--ease); z-index: 40;
    }
    .bd.open { opacity: 1; pointer-events: auto; }
    .sheet {
      position: fixed; left: 0; right: 0; bottom: 0; z-index: 50; max-width: 480px; margin: 0 auto;
      background: rgba(28, 21, 17, 0.98); border: 1px solid var(--border); border-bottom: 0;
      border-radius: 24px 24px 0 0; padding: 14px 16px calc(20px + env(safe-area-inset-bottom, 0px));
      transform: translateY(104%); transition: transform 0.35s var(--ease); max-height: 80vh; overflow-y: auto;
    }
    .sheet.open { transform: translateY(0); }
    .handle { width: 38px; height: 4px; border-radius: 9px; background: rgba(255,255,255,0.2); margin: 0 auto 12px; }
    .sh-head { display: flex; justify-content: space-between; align-items: center; font-weight: 800; margin-bottom: 10px; }
    .grid { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
    .chip {
      padding: 12px 8px; border-radius: 13px; border: 1px solid var(--border);
      background: rgba(255,255,255,0.05); color: var(--text); font: inherit; font-size: 13.5px; font-weight: 700; cursor: pointer;
    }
    .chip.on { background: linear-gradient(135deg, var(--accent), var(--accent-2)); border-color: transparent; }
  </style>
</head>
<body>
  <div class="top">
    <div>
      <div class="title">🤎 ЭЗС 12-26 • Виджет</div>
      <div id="meta-line" class="sub">Загрузка...</div>
    </div>
    <div style="display:flex;gap:6px">
      <button class="btn btn-ghost" onclick="loadWidget()">Обновить</button>
      <a class="btn" href="/webapp" style="text-decoration:none">App</a>
    </div>
  </div>

  <div class="card">
    <div id="w-status" class="status-pill">—</div>
    <div id="w-current" class="current">—</div>
    <div id="w-next" class="next">—</div>
    <div id="w-list" class="list-box">—</div>
  </div>

  <div class="card">
    <div style="font-weight:800;margin-bottom:8px">Быстрое редактирование дня</div>
    <div id="lessons-editor"></div>
    <button class="btn" style="width:100%;margin-top:12px" onclick="openAddSheet()">+ Добавить пару в этот день</button>
    <div id="sync-msg" class="msg"></div>
  </div>

  <div id="bd" class="bd" onclick="closeSheets()"></div>

  <div id="replace-sheet" class="sheet">
    <div class="handle"></div>
    <div class="sh-head"><span id="rep-title">Заменить пару</span><button class="btn btn-ghost" onclick="closeSheets()">✕</button></div>
    <input id="rep-search" class="inp" placeholder="Поиск предмета..." oninput="renderRepSubjects()" />
    <div id="rep-grid" class="grid"></div>
  </div>

  <div id="add-sheet" class="sheet">
    <div class="handle"></div>
    <div class="sh-head"><span>Добавить пару</span><button class="btn btn-ghost" onclick="closeSheets()">✕</button></div>
    <div id="add-slots" class="grid" style="margin-bottom:10px"></div>
    <input id="add-subj" class="inp" list="w-subjects" placeholder="Предмет (например: Матем, МП)" />
    <datalist id="w-subjects"></datalist>
    <button class="btn" style="width:100%" onclick="submitAddLesson()">Добавить</button>
  </div>

  <script>
    const params = new URLSearchParams(location.search);
    const token = params.get('token') || localStorage.getItem('widget_token') || '';
    if (params.get('token')) {
      localStorage.setItem('widget_token', params.get('token'));
      history.replaceState(null, '', location.pathname);
    }

    const WK_SLOTS = [
      { label: '1 пара', time: '08.30-10.10' },
      { label: '2 пара', time: '10.20-12.00' },
      { label: '3 пара', time: '12.40-14.30' },
      { label: '4 пара', time: '14.40-16.20' },
      { label: '5 пара', time: '16.30-18.10' },
      { label: '6 пара', time: '18.20-20.00' }
    ];
    const SAT_SLOTS = [
      { label: '1 пара', time: '08.30-10.10' },
      { label: '2 пара', time: '10.20-12.00' },
      { label: '3 пара', time: '12.20-14.00' },
      { label: '4 пара', time: '14.10-15.50' },
      { label: '5 пара', time: '16.00-17.40' }
    ];

    const esc = s => String(s ?? '').replace(/[&<>"']/g,
      c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));

    let currentMeta = null;
    let repIndex = null;
    let addSlotIdx = 0;

    function setMsg(t) {
      document.getElementById('sync-msg').textContent = t || '';
    }

    function openSheet(id) {
      document.getElementById('bd').classList.add('open');
      document.getElementById(id).classList.add('open');
    }
    function closeSheets() {
      document.getElementById('bd').classList.remove('open');
      document.querySelectorAll('.sheet.open').forEach(s => s.classList.remove('open'));
      repIndex = null;
    }

    async function loadWidget() {
      const r = await fetch('/widget', { cache: 'no-store' });
      const d = await r.json();
      currentMeta = d.meta;
      document.getElementById('w-status').textContent = d.status;
      document.getElementById('w-current').textContent = d.current;
      document.getElementById('w-next').textContent = d.next;
      document.getElementById('w-list').textContent = d.schedule_list;
      document.getElementById('meta-line').textContent = `${d.meta.day} (${d.meta.date}) • ${d.meta.now}`;
      document.getElementById('w-subjects').innerHTML = (d.meta.subjects || []).map(s => `<option value="${esc(s)}"></option>`).join('');
      renderEditor(d.meta.lessons || []);
    }

    function renderEditor(lessons) {
      const box = document.getElementById('lessons-editor');
      if (!lessons.length) {
        box.innerHTML = '<div class="sub">Пар на выбранный день нет</div>';
        return;
      }
      box.innerHTML = lessons.map((l, i) => `
        <div class="row">
          <div class="row-info">
            <div class="row-t">${esc(l.label)} • ${esc(l.start)}–${esc(l.end)}</div>
            <div class="row-s">${esc(l.subject)}</div>
          </div>
          <div class="row-act">
            <button class="btn btn-ghost" data-act="replace" data-i="${i}">Замена</button>
            <button class="btn btn-danger" data-act="cancel" data-i="${i}">✕</button>
          </div>
        </div>
      `).join('');
      box.querySelectorAll('button[data-act]').forEach(b => {
        const i = Number(b.dataset.i);
        b.onclick = () => b.dataset.act === 'replace'
          ? openReplaceSheet(i, lessons[i])
          : cancelLesson(i);
      });
    }

    function openReplaceSheet(index, lesson) {
      repIndex = index;
      document.getElementById('rep-title').textContent = `${lesson.label} · ${lesson.subject}`;
      document.getElementById('rep-search').value = '';
      renderRepSubjects();
      openSheet('replace-sheet');
    }

    function renderRepSubjects() {
      const q = (document.getElementById('rep-search').value || '').trim().toLowerCase();
      const subjects = (currentMeta?.subjects || []).filter(s => !q || s.toLowerCase().includes(q));
      const grid = document.getElementById('rep-grid');
      grid.innerHTML = subjects.map(s => `<button class="chip" data-s="${esc(s)}">${esc(s)}</button>`).join('');
      grid.querySelectorAll('button[data-s]').forEach(b => {
        b.onclick = () => {
          const idx = repIndex;
          closeSheets();
          sendAction({ action: 'replace_lesson', index: idx, subject: b.dataset.s });
        };
      });
    }

    function openAddSheet() {
      const slots = currentMeta?.day === 'Суббота' ? SAT_SLOTS : WK_SLOTS;
      const used = new Set((currentMeta?.lessons || []).map(l => l.label));
      const free = slots.findIndex(s => !used.has(s.label));
      addSlotIdx = free >= 0 ? free : 0;
      renderAddSlots();
      document.getElementById('add-subj').value = '';
      openSheet('add-sheet');
    }

    function renderAddSlots() {
      const slots = currentMeta?.day === 'Суббота' ? SAT_SLOTS : WK_SLOTS;
      const box = document.getElementById('add-slots');
      box.innerHTML = slots.map((s, i) => `
        <button class="chip ${i === addSlotIdx ? 'on' : ''}" data-slot="${i}">${esc(s.label)}<div style="font-size:11px;opacity:0.8">${esc(s.time)}</div></button>
      `).join('');
      box.querySelectorAll('button[data-slot]').forEach(b => {
        b.onclick = () => { addSlotIdx = Number(b.dataset.slot); renderAddSlots(); };
      });
    }

    function submitAddLesson() {
      const slots = currentMeta?.day === 'Суббота' ? SAT_SLOTS : WK_SLOTS;
      const slot = slots[addSlotIdx] || slots[0];
      const subject = document.getElementById('add-subj').value.trim();
      if (!subject) return setMsg('Введите название предмета');
      closeSheets();
      sendAction({ action: 'add_lesson', label: slot.label, time: slot.time, subject });
    }

    async function sendAction(payload) {
      setMsg('Синхронизация с ботом...');
      const headers = { 'Content-Type': 'application/json' };
      if (token) headers['X-Widget-Token'] = token;
      const r = await fetch('/widget/update', {
        method: 'POST',
        headers,
        body: JSON.stringify({ ...payload, date: currentMeta?.date })
      });
      const res = await r.json();
      if (res.status === 'success') {
        setMsg('Сохранено и синхронизировано с ботом ✓');
        await loadWidget();
      } else {
        setMsg('Ошибка: ' + (res.message || r.status));
      }
    }

    function cancelLesson(index) {
      if (confirm('Удалить/отменить эту пару?')) sendAction({ action: 'cancel_lesson', index });
    }

    loadWidget();
    setInterval(loadWidget, 30000);
  </script>
</body>
</html>
"""


@app.route("/app")
def widget_pwa_page():
    return WIDGET_PWA_HTML, 200, {
        "Content-Type": "text/html; charset=utf-8",
        "Cache-Control": "no-cache, no-store, must-revalidate",
    }


def run_flask():
    port = int(os.environ.get("PORT", 10000))
    log.info("Запуск Flask-сервера на порту %s...", port)
    app.run(host="0.0.0.0", port=port, debug=False, use_reloader=False)


def run_polling_loop():
    bot.remove_webhook()
    time.sleep(1)
    log.info("Запуск infinity_polling...")
    while True:
        try:
            bot.infinity_polling(
                timeout=30,
                long_polling_timeout=25,
            )
        except Exception as e:
            log.error("Ошибка infinity_polling: %s", e, exc_info=True)
            exc_type, exc_value, exc_tb = sys.exc_info()
            notify_admins_crash("polling_loop", exc_type or type(e), exc_value or e, exc_tb, key="polling_err")
            time.sleep(5)


_bg_started = False
_bg_lock = Lock()


def start_background_workers():
    global _bg_started
    with _bg_lock:
        if _bg_started:
            return
        _bg_started = True
    threading.Thread(target=run_flask, name="FlaskThread", daemon=True).start()
    threading.Thread(target=homework_cleaner, name="HomeworkCleanerThread", daemon=True).start()
    threading.Thread(target=daily_scheduler, name="DailySchedulerThread", daemon=True).start()


if __name__ == "__main__":
    try:
        start_background_workers()
        run_polling_loop()
    except Exception as e:
        exc_type, exc_value, exc_tb = sys.exc_info()
        log.critical("Критическое падение бота: %s", e, exc_info=True)
        notify_admins_crash("MainEntrypoint", exc_type or type(e), exc_value or e, exc_tb, key="entrypoint_crash")
        raise
