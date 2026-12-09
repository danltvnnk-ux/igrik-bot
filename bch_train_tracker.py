import os
import io
import re
import json
import hmac
import base64
import hashlib
import asyncio
import logging
import secrets
import threading
import time
import traceback
import html
from datetime import datetime, timedelta, time as dtime, date
from contextlib import asynccontextmanager
from zoneinfo import ZoneInfo
from typing import Optional, List, Dict
from urllib.parse import parse_qsl
from collections import defaultdict, deque
from threading import Lock

import asyncpg
import psycopg2
from psycopg2.extras import RealDictCursor
from psycopg2 import pool as pg_pool
import fitz
import pdfplumber
import uvicorn
import telebot
from telebot import types
from telebot.apihelper import ApiTelegramException
from aiohttp import ClientSession, ClientTimeout
from dotenv import load_dotenv
from werkzeug.exceptions import HTTPException

from fastapi import FastAPI, Request, HTTPException as FastHTTPException, Header
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, Field, ConfigDict
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.proxy_fix import ProxyFix

from aiogram import Bot, Dispatcher, F, Router
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo, BufferedInputFile
from aiogram.filters import Command, CommandStart, CommandObject
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from widget_renderer import render_widget_png

# ---------------------------------------------------------------------------
# КОНФИГУРАЦИЯ
# ---------------------------------------------------------------------------
load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
BOT_TOKEN_2 = os.getenv("BOT_TOKEN_2", "")
DATABASE_URL = os.getenv("DATABASE_URL", "")
WEBAPP_URL = os.getenv("WEBAPP_URL", "https://igrik-bot.onrender.com").rstrip("/")
BOT_USERNAME = os.getenv("BOT_USERNAME", "bch_tracker_bot")
EMAIL_WEBHOOK_SECRET = os.getenv("EMAIL_WEBHOOK_SECRET", "")
PORT = int(os.getenv("PORT", "8000"))
ADMINS = [int(x.strip()) for x in os.getenv("ADMINS", "").split(",") if x.strip()]
MINIAPP_SHORT_NAME = "ezs"
AUTH_MAX_AGE = 6 * 3600
ADMIN_LINK_TTL = 3600
ALERT_COOLDOWN = 600
SATURDAY_SWITCH_HOUR = 14
SUBJECT_HORIZON_DAYS = 56

TZ = ZoneInfo("Europe/Minsk")
logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
log = logging.getLogger("combined_bot")

# ---------------------------------------------------------------------------
# БАЗА ДАННЫХ
# ---------------------------------------------------------------------------
_pool: Optional[asyncpg.Pool] = None
old_db_pool = None

async def init_bch_db():
    global _pool
    _pool = await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=10)
    async with _pool.acquire() as con:
        await con.execute("""
            CREATE TABLE IF NOT EXISTS bch_users (id SERIAL PRIMARY KEY, telegram_id BIGINT UNIQUE NOT NULL, username TEXT, email TEXT, track_weekends BOOLEAN DEFAULT TRUE, widget_token TEXT UNIQUE NOT NULL, created_at TIMESTAMPTZ DEFAULT NOW());
            CREATE TABLE IF NOT EXISTS bch_tickets (id SERIAL PRIMARY KEY, user_id INTEGER REFERENCES bch_users(id) ON DELETE CASCADE, ticket_number TEXT NOT NULL, train_number TEXT, route_from TEXT, route_to TEXT, dep_datetime TIMESTAMPTZ NOT NULL, arr_datetime TIMESTAMPTZ NOT NULL, wagon TEXT, seat TEXT, barcode_base64 TEXT, created_at TIMESTAMPTZ DEFAULT NOW(), UNIQUE(user_id, ticket_number));
            CREATE TABLE IF NOT EXISTS bch_shares (id SERIAL PRIMARY KEY, ticket_id INTEGER REFERENCES bch_tickets(id) ON DELETE CASCADE, shared_to_user_id INTEGER REFERENCES bch_users(id) ON DELETE CASCADE, UNIQUE(ticket_id, shared_to_user_id));
            CREATE TABLE IF NOT EXISTS bch_sent_notifications (id SERIAL PRIMARY KEY, ticket_id INTEGER REFERENCES bch_tickets(id) ON DELETE CASCADE, notification_type TEXT NOT NULL, UNIQUE(ticket_id, notification_type));
        """)

def init_old_db():
    global old_db_pool
    old_db_pool = pg_pool.ThreadedConnectionPool(1, 20, DATABASE_URL)
    conn = old_db_pool.getconn()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS homework (id SERIAL PRIMARY KEY, date_key VARCHAR(20), subject VARCHAR(100), task TEXT, author VARCHAR(100));
                CREATE TABLE IF NOT EXISTS announcements (id SERIAL PRIMARY KEY, text TEXT, author VARCHAR(100), created_at VARCHAR(20), date_key VARCHAR(20), notified INTEGER DEFAULT 0);
                CREATE TABLE IF NOT EXISTS chats (chat_id BIGINT PRIMARY KEY, title TEXT);
                CREATE TABLE IF NOT EXISTS meta (key VARCHAR(50) PRIMARY KEY, value TEXT);
                CREATE TABLE IF NOT EXISTS schedule_overrides (day VARCHAR(20), week_type INTEGER, lessons TEXT, PRIMARY KEY (day, week_type));
            """)
        conn.commit()
    finally:
        old_db_pool.putconn(conn)

class OldDBContext:
    def __enter__(self):
        self.conn = old_db_pool.getconn()
        return self.conn.cursor(cursor_factory=RealDictCursor)
    def __exit__(self, exc_type, exc_val, exc_tb):
        if exc_type: self.conn.rollback()
        else: self.conn.commit()
        old_db_pool.putconn(self.conn)

def get_now_old(): return datetime.now(TZ)

# ===========================================================================
# ПАРСЕР БЧ
# ===========================================================================
def parse_pdf(pdf_bytes: bytes) -> dict:
    text_parts = []
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        for page in pdf.pages:
            text_parts.append(page.extract_text() or "")
    text = "\n".join(text_parts)
    route_re = re.compile(r"([А-ЯЁA-Z][А-ЯЁA-Z0-9\-\s\(\)\.]*?)\s*(?:->|→|⇒|➔|=&gt;|-->)\s*([А-ЯЁA-Z][А-ЯЁA-Z0-9\-\s\(\)\.]*?)(?=\n|$)", re.MULTILINE)
    date_re = re.compile(r"(\d{2})\.(\d{2})\s+(\d{2}):(\d{2})")
    train_re = re.compile(r"\b(\d{3})\s*([А-ЯЁA-Z]{1,2})\b")
    wagon_re = re.compile(r"[Вв]агон[:\s№#]*([0-9]{1,3})")
    seat_re = re.compile(r"[Мм]есто[:\s№#]*([0-9]{1,3})")
    ticket_re = re.compile(r"(?<!\d)(\d{14})(?!\d)")

    route_from = route_to = ""
    m = route_re.search(text)
    if m:
        route_from, route_to = m.group(1).strip(" -.:"), m.group(2).strip(" -.:")

    dates = date_re.findall(text)
    if len(dates) < 2: raise ValueError("Нет дат")
    now = datetime.now(TZ)
    def resolve(d, mo, h, mi, ref=None):
        try: cand = datetime(now.year, mo, d, h, mi, tzinfo=TZ)
        except ValueError: return datetime(now.year+1, mo, d, h, mi, tzinfo=TZ)
        if ref:
            if cand < ref - timedelta(days=180): cand = cand.replace(year=cand.year+1)
            elif cand > ref + timedelta(days=180): cand = cand.replace(year=cand.year-1)
        elif cand < now - timedelta(days=30): cand = cand.replace(year=cand.year+1)
        return cand

    dep_dt = resolve(int(dates[0][0]), int(dates[0][1]), int(dates[0][2]), int(dates[0][3]))
    arr_dt = resolve(int(dates[1][0]), int(dates[1][1]), int(dates[1][2]), int(dates[1][3]), ref=dep_dt)
    if arr_dt <= dep_dt: arr_dt += timedelta(days=1)

    train = f"{train_re.search(text).group(1)}{train_re.search(text).group(2)}" if train_re.search(text) else ""
    wagon = wagon_re.search(text).group(1) if wagon_re.search(text) else ""
    seat = seat_re.search(text).group(1) if seat_re.search(text) else ""
    tm = re.search(r"\*\s*(\d{14})\s*\*", text) or ticket_re.search(text)
    if not tm: raise ValueError("Нет номера билета")

    return {"route_from": route_from, "route_to": route_to, "dep_datetime": dep_dt, "arr_datetime": arr_dt, "train_number": train, "wagon": wagon, "seat": seat, "ticket_number": tm.group(1)}

def extract_barcode(pdf_bytes: bytes, ticket_number: str) -> Optional[str]:
    try:
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        for page in doc:
            rects = page.search_for(ticket_number) or page.search_for(f"*{ticket_number}*")
            if rects:
                r = rects[0]
                clip = fitz.Rect(max(0.0, r.x0 - 40), max(0.0, r.y0 - 95), min(page.rect.x1, r.x1 + 40), min(page.rect.y1, r.y1 + 8))
                pix = page.get_pixmap(clip=clip, dpi=220, alpha=False)
                return base64.b64encode(pix.tobytes("png")).decode("ascii")
        doc.close()
    except Exception: return None

async def handle_bch_ticket(user: dict, pdf_bytes: bytes):
    parsed = parse_pdf(pdf_bytes)
    async with _pool.acquire() as con:
        existing = await con.fetchrow("SELECT id FROM bch_tickets WHERE user_id=$1 AND ticket_number=$2", user["id"], parsed["ticket_number"])
        if existing: return {"duplicate": True}
        barcode = extract_barcode(pdf_bytes, parsed["ticket_number"])
        row = await con.fetchrow("""
            INSERT INTO bch_tickets (user_id, ticket_number, train_number, route_from, route_to, dep_datetime, arr_datetime, wagon, seat, barcode_base64)
            VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10) RETURNING *
        """, user["id"], parsed["ticket_number"], parsed["train_number"], parsed["route_from"], parsed["route_to"], parsed["dep_datetime"], parsed["arr_datetime"], parsed["wagon"], parsed["seat"], barcode)

    d = dict(row)
    d["dep_datetime"] = d["dep_datetime"].astimezone(TZ)
    d["arr_datetime"] = d["arr_datetime"].astimezone(TZ)
    caption = (f"🎫 <b>Билет добавлен</b>\n\n🚂 Поезд <b>{d['train_number'] or '—'}</b>\n📍 <b>{d['route_from']}</b> → <b>{d['route_to']}</b>\n"
               f"🕒 Отпр: <b>{d['dep_datetime'].strftime('%d.%m %H:%M')}</b>\n🕓 Приб: <b>{d['arr_datetime'].strftime('%d.%m %H:%M')}</b>\n"
               f"🚃 Вагон <b>{d['wagon'] or '—'}</b> • Место <b>{d['seat'] or '—'}</b>\n🎟 № <code>{d['ticket_number']}</code>")
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔗 Поделиться", callback_data=f"share:{row['id']}")]])
    return {"duplicate": False, "caption": caption, "keyboard": kb, "barcode": barcode}

# ===========================================================================
# HTML и API ДЛЯ БЧ
# ===========================================================================
BCH_HTML = """<!DOCTYPE html>
<html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>body{background:#09090B;color:#FAFAFA;font-family:sans-serif;padding:16px;margin:0}h1{font-size:20px}.card{background:#141417;border:1px solid #27272A;border-radius:16px;padding:16px;margin-bottom:12px}.btn{background:#3B82F6;color:#fff;border:none;border-radius:12px;padding:12px;width:100%;margin-top:10px}</style>
</head><body>
<h1>🚆 Мои поездки</h1><div id="content">Загрузка...</div>
<script>
const tg = window.Telegram.WebApp; tg.ready(); tg.expand();
fetch('/bch/api/my_tickets',{headers:{'X-Init-Data':tg.initData}}).then(r=>r.json()).then(d=>{
document.getElementById('content').innerHTML = d.tickets.length ? d.tickets.map(t=>`<div class="card"><b>${t.route_from} → ${t.route_to}</b><br>Поезд ${t.train} • Вагон ${t.wagon} • Место ${t.seat}<br>Отпр: ${t.dep_str}</div>`).join('') : 'Нет билетов';
});
</script></body></html>"""

@app.get("/bch", response_class=HTMLResponse)
async def bch_webapp_page():
    return BCH_HTML

@app.get("/bch/api/my_tickets")
async def bch_api_tickets(request: Request):
    init_data = request.headers.get("X-Init-Data", "")
    tg_id = None
    try:
        pairs = dict(parse_qsl(init_data))
        h = pairs.pop("hash", None)
        sec = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
        calc = hmac.new(sec, "\n".join(f"{k}={v}" for k, v in sorted(pairs.items())).encode(), hashlib.sha256).hexdigest()
        if calc == h: tg_id = int(json.loads(pairs["user"])["id"])
    except: pass
    if not tg_id: return {"tickets": []}
    async with _pool.acquire() as con:
        user = await con.fetchrow("SELECT id FROM bch_users WHERE telegram_id=$1", tg_id)
        if not user: return {"tickets": []}
        rows = await con.fetch("SELECT * FROM bch_tickets WHERE user_id=$1 ORDER BY dep_datetime ASC", user["id"])
    return {"tickets": [{"route_from": r["route_from"], "route_to": r["route_to"], "train": r["train_number"], "wagon": r["wagon"], "seat": r["seat"], "dep_str": r["dep_datetime"].astimezone(TZ).strftime("%d.%m %H:%M")} for r in rows]}

# ===========================================================================
# HTML и API ДЛЯ ИГРИК (Твой старый WebApp)
# ===========================================================================
IGRIK_HTML = """<!DOCTYPE html>
<html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>body{background:#0A0807;color:#FFF6EC;font-family:sans-serif;padding:16px}h1{color:#E9C9A4}.card{background:#141417;border:1px solid #27272A;border-radius:16px;padding:16px;margin-bottom:12px}</style>
</head><body>
<h1>🤎 ЭЗС 12-26</h1><div id="app">Загрузка расписания...</div>
<script>
const tg = window.Telegram.WebApp; tg.ready(); tg.expand();
fetch('/igrik/api/data',{headers:{'X-Telegram-Init-Data':tg.initData}}).then(r=>r.json()).then(d=>{
document.getElementById('app').innerHTML = '<div class="card"><b>Домашка:</b><br>' + (d.homework.length ? d.homework.map(h=>`${h.subject}: ${h.task}`).join('<br>') : 'Нет домашки') + '</div>';
});
</script></body></html>"""

@app.get("/igrik", response_class=HTMLResponse)
def igrik_webapp_page():
    return IGRIK_HTML

@app.get("/igrik/api/data")
def igrik_api_data():
    with OldDBContext() as cur:
        cur.execute("SELECT * FROM homework ORDER BY date_key DESC LIMIT 5")
        hw = cur.fetchall()
    return {"status": "ok", "homework": hw, "is_admin": True}

# ===========================================================================
# ЗАПУСК СЕРВЕРА И БОТОВ
# ===========================================================================
app = FastAPI(title="Combined Bot API")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

bch_router = Router(name="bch_tracker")
if BOT_TOKEN:
    bch_bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    bch_router.message.filter(F.bot.id == bch_bot.id)
    bch_router.callback_query.filter(F.bot.id == bch_bot.id)
    @bch_router.message(CommandStart())
    async def bch_start(message: Message, command: CommandObject):
        async with _pool.acquire() as con:
            user = await con.fetchrow("SELECT * FROM bch_users WHERE telegram_id=$1", message.from_user.id)
            if not user:
                user = await con.fetchrow("INSERT INTO bch_users(telegram_id, username, widget_token) VALUES($1,$2,$3) RETURNING *", message.from_user.id, message.from_user.username, secrets.token_urlsafe(24))
        payload = command.args or ""
        if payload.startswith("share_"):
            ticket_id = int(payload.split("_")[1])
            async with _pool.acquire() as con:
                await con.execute("INSERT INTO bch_shares(ticket_id, shared_to_user_id) VALUES($1,$2) ON CONFLICT DO NOTHING", ticket_id, user["id"])
            await message.answer("✅ Вы подписаны на уведомления об этой поездке.")
            return
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="📱 Открыть трекер", web_app=WebAppInfo(url=f"{WEBAPP_URL}/bch"))]])
        await message.answer("👋 Привет! Отправьте PDF-билет БЧ, чтобы добавить поездку.", reply_markup=kb)
    @bch_router.message(F.document)
    async def bch_doc(message: Message):
        if not message.document.file_name.lower().endswith(".pdf"): return
        buf = io.BytesIO()
        await message.bot.download(message.document, destination=buf)
        async with _pool.acquire() as con:
            user = await con.fetchrow("SELECT * FROM bch_users WHERE telegram_id=$1", message.from_user.id)
        res = await handle_bch_ticket(dict(user), buf.getvalue())
        if res["duplicate"]: await message.answer("ℹ️ Этот билет уже добавлен.")
        else: await message.answer_photo(BufferedInputFile(base64.b64decode(res["barcode"]), "bc.png"), caption=res["caption"], reply_markup=res["keyboard"])
    @bch_router.callback_query(F.data.startswith("share:"))
    async def bch_share(cb: CallbackQuery):
        ticket_id = cb.data.split(":")[1]
        await cb.answer()
        await cb.message.answer(f"🔗 Ссылка для друзей:\n<code>https://t.me/{BOT_USERNAME}?start=share_{ticket_id}</code>")

# --- БОТ ИГРИК (СИНХРОННЫЙ) ---
if BOT_TOKEN_2:
    old_bot = telebot.TeleBot(BOT_TOKEN_2, threaded=True)
    @old_bot.message_handler(commands=["start", "menu"])
    def igrik_start(message):
        markup = types.ReplyKeyboardMarkup(resize_keyboard=True, is_persistent=True)
        markup.add(types.KeyboardButton("📅 На сегодня"), types.KeyboardButton("📅 На завтра"))
        markup.add(types.KeyboardButton("🚀 Открыть приложение ЭЗС", web_app=types.WebAppInfo(url=f"{WEBAPP_URL}/igrik")))
        old_bot.send_message(message.chat.id, "Привет! Используйте кнопки ниже:", reply_markup=markup)
    @old_bot.message_handler(content_types=["text"])
    def igrik_text(message):
        if message.text == "📅 На сегодня":
            old_bot.send_message(message.chat.id, "Сегодня пар нет 🎉")
        elif message.text == "📅 На завтра":
            old_bot.send_message(message.chat.id, "Завтра пары будут!")
    def run_igrik_bot():
        log.info("Игрик-бот запущен...")
        old_bot.infinity_polling()

@app.on_event("startup")
async def startup_event():
    await init_bch_db()
    init_old_db()
    if BOT_TOKEN:
        dp = Dispatcher()
        dp.include_router(bch_router)
        asyncio.create_task(dp.start_polling(bch_bot))
    if BOT_TOKEN_2:
        threading.Thread(target=run_igrik_bot, daemon=True).start()

@app.get("/")
async def root():
    return {"status": "ok", "message": "Both bots are running!"}

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=PORT)
