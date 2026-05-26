#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
=============================================================================
📱 WEALTHORA PRIME OTP - TELEGRAM BOT PLATFORM (v2.0)
=============================================================================
A complete, production-grade Telegram bot for automated OTP SMS provisioning.
Architecture: Fully Asynchronous (asyncio, aiohttp, aiosqlite, python-telegram-bot)

Updates in v2.0 (Python 3.13+ Compatible):
- Persistent aiohttp ClientSession to fix socket/memory leaks.
- SQLite WAL (Write-Ahead Logging) enabled to fix database lock errors.
- Context managers applied to all DB cursors to prevent cursor leaks.
- Replaced deprecated datetime.utcnow() with datetime.now(timezone.utc).
- Advanced connection pooling & graceful shutdown hooks.
          
Author: Otp (Expert Bot Architect)
=============================================================================
"""

import os
import sys
import json
import time
import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional, List, Dict, Tuple, Any

# Third-party asynchronous libraries
import aiohttp
import aiosqlite
from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    BotCommand
)
from telegram.constants import ChatAction
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    ContextTypes,
    filters,
)
from telegram.error import TelegramError, BadRequest, Forbidden

# =============================================================================
# ⚙️ CONFIGURATION 
# =============================================================================

# Telegram Configuration
BOT_TOKEN = "7991876344:AAHyyK_vRDHY-jTuUPL0UmSvfWAFx-EgmaA"
ADMIN_IDS = [8951202322]  # Your Admin Telegram User ID(s)

# API Configuration
API_TOKEN = "MWFG9WNAHZQ"
API_BASE_URL = "https://2oo9.cloud/api/MXS47FLFX0U/project/tetragonexvoltxsms/@public/api"

# System Settings
DB_FILE = "wealthora_platform.sqlite"
POLL_INTERVAL = 5        # Seconds between global API polls for new OTPs
AUTO_CANCEL_MINS = 20    # Minutes before an inactive number is auto-cancelled
ITEMS_PER_PAGE = 10      # Number of services to show per inline keyboard page
RATE_LIMIT_SECONDS = 2   # Prevent users from spamming buttons

# =============================================================================
# 📝 LOGGING SETUP
# =============================================================================
logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO,
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler("bot_system.log", mode='a', encoding='utf-8')
    ]
)
logger = logging.getLogger("WealthoraBot")

# Suppress noisy background HTTP logs to keep console clean
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("aiohttp").setLevel(logging.WARNING)
logging.getLogger("aiosqlite").setLevel(logging.WARNING)


# =============================================================================
# 🗄️ DATABASE MANAGEMENT (aiosqlite ORM)
# =============================================================================
class Database:
    """Advanced Asynchronous SQLite ORM with WAL mode to fix concurrency errors."""
    
    @staticmethod
    async def init_db():
        """Creates the necessary tables and enables WAL mode to prevent locks."""
        async with aiosqlite.connect(DB_FILE) as db:
            # Enable Write-Ahead Logging to fix "database is locked" errors
            await db.execute("PRAGMA journal_mode=WAL;")
            await db.execute("PRAGMA synchronous=NORMAL;")
            
            # Users Table
            await db.execute('''
                CREATE TABLE IF NOT EXISTS users (
                    user_id INTEGER PRIMARY KEY,
                    username TEXT,
                    first_name TEXT,
                    joined_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    is_banned BOOLEAN DEFAULT 0,
                    total_otps INTEGER DEFAULT 0,
                    balance REAL DEFAULT 0.0
                )
            ''')
            # Active Numbers Table
            await db.execute('''
                CREATE TABLE IF NOT EXISTS numbers (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER,
                    phone_number TEXT,
                    country TEXT,
                    operator TEXT,
                    rid TEXT,
                    status TEXT DEFAULT 'active',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            ''')
            # Processed OTPs (Anti-duplicate)
            await db.execute('''
                CREATE TABLE IF NOT EXISTS processed_otps (
                    otp_id TEXT PRIMARY KEY,
                    phone_number TEXT,
                    message TEXT,
                    received_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            ''')
            # System settings/cache
            await db.execute('''
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT
                )
            ''')
            await db.commit()
            logger.info("Database initialized successfully with WAL mode enabled.")

    @staticmethod
    async def get_user(user_id: int) -> Optional[aiosqlite.Row]:
        async with aiosqlite.connect(DB_FILE) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)) as cursor:
                return await cursor.fetchone()

    @staticmethod
    async def register_user(user_id: int, username: str, first_name: str) -> bool:
        """Registers a user if they don't exist. Returns True if newly registered."""
        async with aiosqlite.connect(DB_FILE) as db:
            async with db.execute("SELECT 1 FROM users WHERE user_id = ?", (user_id,)) as cursor:
                if not await cursor.fetchone():
                    await db.execute(
                        "INSERT INTO users (user_id, username, first_name) VALUES (?, ?, ?)",
                        (user_id, username, first_name)
                    )
                    await db.commit()
                    return True
                return False

    @staticmethod
    async def is_banned(user_id: int) -> bool:
        user = await Database.get_user(user_id)
        return bool(user and user['is_banned'])

    @staticmethod
    async def set_ban_status(user_id: int, status: bool):
        async with aiosqlite.connect(DB_FILE) as db:
            await db.execute("UPDATE users SET is_banned = ? WHERE user_id = ?", (int(status), user_id))
            await db.commit()

    @staticmethod
    async def add_number(user_id: int, phone: str, country: str, operator: str, rid: str):
        async with aiosqlite.connect(DB_FILE) as db:
            await db.execute(
                """INSERT INTO numbers (user_id, phone_number, country, operator, rid) 
                   VALUES (?, ?, ?, ?, ?)""",
                (user_id, phone, country, operator, rid)
            )
            await db.commit()

    @staticmethod
    async def cancel_number(phone: str, user_id: Optional[int] = None):
        """Marks a number as cancelled/done."""
        async with aiosqlite.connect(DB_FILE) as db:
            if user_id:
                await db.execute("UPDATE numbers SET status = 'cancelled' WHERE phone_number = ? AND user_id = ?", (phone, user_id))
            else:
                await db.execute("UPDATE numbers SET status = 'cancelled' WHERE phone_number = ?", (phone,))
            await db.commit()

    @staticmethod
    async def get_active_numbers(user_id: Optional[int] = None) -> List[aiosqlite.Row]:
        async with aiosqlite.connect(DB_FILE) as db:
            db.row_factory = aiosqlite.Row
            if user_id:
                async with db.execute("SELECT * FROM numbers WHERE user_id = ? AND status = 'active'", (user_id,)) as cursor:
                    return await cursor.fetchall()
            else:
                async with db.execute("SELECT * FROM numbers WHERE status = 'active'") as cursor:
                    return await cursor.fetchall()

    @staticmethod
    async def is_otp_processed(otp_id: str) -> bool:
        async with aiosqlite.connect(DB_FILE) as db:
            async with db.execute("SELECT 1 FROM processed_otps WHERE otp_id = ?", (otp_id,)) as cursor:
                return bool(await cursor.fetchone())

    @staticmethod
    async def mark_otp_processed(otp_id: str, phone: str, message: str, user_id: int):
        async with aiosqlite.connect(DB_FILE) as db:
            # Add to processed OTPs
            await db.execute(
                "INSERT INTO processed_otps (otp_id, phone_number, message) VALUES (?, ?, ?)",
                (otp_id, phone, message)
            )
            # Increment user's total OTP count
            await db.execute("UPDATE users SET total_otps = total_otps + 1 WHERE user_id = ?", (user_id,))
            await db.commit()

    @staticmethod
    async def get_system_stats() -> Dict[str, Any]:
        """Safely fetch stats using closed cursors and none checks."""
        async with aiosqlite.connect(DB_FILE) as db:
            async with db.execute("SELECT COUNT(*) FROM users") as cursor:
                row = await cursor.fetchone()
                total_users = row[0] if row else 0
            
            async with db.execute("SELECT COUNT(*) FROM numbers WHERE status = 'active'") as cursor:
                row = await cursor.fetchone()
                active_numbers = row[0] if row else 0
            
            async with db.execute("SELECT COUNT(*) FROM processed_otps") as cursor:
                row = await cursor.fetchone()
                total_otps = row[0] if row else 0
            
            return {
                "users": total_users,
                "active_numbers": active_numbers,
                "total_otps": total_otps
            }

    @staticmethod
    async def get_all_users() -> List[int]:
        async with aiosqlite.connect(DB_FILE) as db:
            async with db.execute("SELECT user_id FROM users WHERE is_banned = 0") as cursor:
                return [row[0] for row in await cursor.fetchall()]

    @staticmethod
    async def cleanup_stale_numbers(minutes: int = AUTO_CANCEL_MINS) -> int:
        """Cancels numbers that have been active for too long without an OTP.
        Uses Python 3.12+ safe timezone.utc."""
        async with aiosqlite.connect(DB_FILE) as db:
            cutoff = datetime.now(timezone.utc) - timedelta(minutes=minutes)
            # Format cutoff for SQLite comparison
            cutoff_str = cutoff.strftime('%Y-%m-%d %H:%M:%S')
            
            async with db.execute(
                "UPDATE numbers SET status = 'timeout' WHERE status = 'active' AND created_at <= ?",
                (cutoff_str,)
            ) as cursor:
                await db.commit()
                return cursor.rowcount


# =============================================================================
# 🌐 API CLIENT (FIXED MEMORY LEAKS)
# =============================================================================
class APIClient:
    """Handles all outbound HTTP requests. Uses a single persistent ClientSession 
    to prevent socket exhaustion/memory leaks."""
    
    def __init__(self):
        self.headers = {
            'mauthapi': API_TOKEN,
            'Content-Type': 'application/json',
            'Accept': 'application/json'
        }
        self.session: Optional[aiohttp.ClientSession] = None

    async def init_session(self):
        """Initializes the persistent aiohttp session."""
        if self.session is None or self.session.closed:
            # Use TCPConnector with keepalive to optimize polling
            connector = aiohttp.TCPConnector(limit_per_host=10, keepalive_timeout=60)
            self.session = aiohttp.ClientSession(headers=self.headers, connector=connector)
            logger.info("API ClientSession initialized.")

    async def close_session(self):
        """Closes the session gracefully on shutdown."""
        if self.session and not self.session.closed:
            await self.session.close()
            logger.info("API ClientSession closed.")

    async def _request(self, endpoint: str, method: str = 'GET', body: dict = None) -> dict:
        """Core request handler using the persistent session."""
        if not self.session or self.session.closed:
            await self.init_session()
            
        url = f"{API_BASE_URL}/{endpoint.lstrip('/')}"
        
        try:
            if method == 'POST':
                async with self.session.post(url, json=body, timeout=10) as resp:
                    data = await resp.json()
            else:
                async with self.session.get(url, timeout=10) as resp:
                    data = await resp.json()
            
            if data.get('meta', {}).get('code') == 200:
                return {"success": True, "data": data.get('data'), "message": data.get('message')}
            else:
                return {"success": False, "error": data.get('message', 'Unknown API Error')}
                
        except asyncio.TimeoutError:
            logger.error(f"API Request Timeout: {url}")
            return {"success": False, "error": "Connection timed out. Please try again."}
        except Exception as e:
            logger.error(f"API Request Error ({endpoint}): {str(e)}")
            return {"success": False, "error": "Internal API Connection Error"}

    async def get_live_access(self):
        return await self._request('liveaccess')

    async def allocate_number(self, rid: str):
        return await self._request('getnum', method='POST', body={'rid': rid})

    async def fetch_success_otps(self):
        return await self._request('success-otp')


# Initialize global API Client (Session will be started via Bot Lifecycle hooks)
api = APIClient()


# =============================================================================
# 🛡️ SECURITY & UTILS
# =============================================================================
# Rate Limiting Cache
_user_cooldowns = {}

def check_rate_limit(user_id: int) -> bool:
    """Returns True if the user is allowed to proceed, False if they are rate-limited."""
    now = time.time()
    last_action = _user_cooldowns.get(user_id, 0)
    if now - last_action < RATE_LIMIT_SECONDS:
        return False
    _user_cooldowns[user_id] = now
    return True

def format_html(text: str) -> str:
    """Escape HTML symbols to prevent parse errors."""
    return str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


# =============================================================================
# 🎨 UI BUILDERS (Inline Keyboards)
# =============================================================================
class UI:
    """Class holding all static and dynamic Telegram InlineKeyboardMarkup builders."""
    
    @staticmethod
    def main_menu(is_admin: bool = False) -> InlineKeyboardMarkup:
        kb = [
            [InlineKeyboardButton("🛒 Purchase Number", callback_data="buy_menu")],
            [
                InlineKeyboardButton("📱 My Numbers", callback_data="my_numbers"),
                InlineKeyboardButton("👤 Profile", callback_data="profile")
            ],
            [InlineKeyboardButton("ℹ️ Help & Info", callback_data="help")]
        ]
        if is_admin:
            kb.append([InlineKeyboardButton("⚙️ Administrator Panel", callback_data="admin_panel")])
        return InlineKeyboardMarkup(kb)

    @staticmethod
    def back_to_main() -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back to Main Menu", callback_data="main_menu")]])

    @staticmethod
    def services_menu(services: list, page: int = 1) -> InlineKeyboardMarkup:
        """Paginates the services list to respect Telegram's limits."""
        kb = []
        total_pages = (len(services) + ITEMS_PER_PAGE - 1) // ITEMS_PER_PAGE
        
        start_idx = (page - 1) * ITEMS_PER_PAGE
        end_idx = start_idx + ITEMS_PER_PAGE
        current_services = services[start_idx:end_idx]
        
        # Build service buttons
        for svc in current_services:
            sid = svc.get('sid', 'Unknown')
            ranges_count = len(svc.get('ranges', []))
            # Store sid in callback. Shortened to fit 64 byte limit
            safe_sid = sid[:20] 
            kb.append([InlineKeyboardButton(f"🟢 {sid} ({ranges_count} routes)", callback_data=f"svc_{safe_sid}")])
            
        # Build pagination controls
        nav_row = []
        if page > 1:
            nav_row.append(InlineKeyboardButton("⬅️ Prev", callback_data=f"pg_{page-1}"))
        if page < total_pages:
            nav_row.append(InlineKeyboardButton("Next ➡️", callback_data=f"pg_{page+1}"))
            
        if nav_row:
            kb.append(nav_row)
            
        kb.append([InlineKeyboardButton("🔙 Back to Main Menu", callback_data="main_menu")])
        return InlineKeyboardMarkup(kb)

    @staticmethod
    def ranges_menu(sid: str, ranges: list) -> InlineKeyboardMarkup:
        kb = []
        # Chunk ranges into rows of 2
        for i in range(0, len(ranges), 2):
            row = []
            for rid in ranges[i:i+2]:
                row.append(InlineKeyboardButton(f"Server {rid}", callback_data=f"get_{rid}"))
            kb.append(row)
            
        kb.append([InlineKeyboardButton("🔙 Back to Services", callback_data="buy_menu")])
        return InlineKeyboardMarkup(kb)

    @staticmethod
    def active_number_menu(phone: str) -> InlineKeyboardMarkup:
        kb = [
            [InlineKeyboardButton("❌ Cancel / Finish", callback_data=f"cncl_{phone}")],
            [InlineKeyboardButton("🔙 Main Menu", callback_data="main_menu")]
        ]
        return InlineKeyboardMarkup(kb)

    @staticmethod
    def admin_menu() -> InlineKeyboardMarkup:
        kb = [
            [InlineKeyboardButton("📊 System Statistics", callback_data="adm_stats")],
            [InlineKeyboardButton("📢 Broadcast Message", callback_data="adm_broadcast")],
            [InlineKeyboardButton("🔙 Back to Main", callback_data="main_menu")]
        ]
        return InlineKeyboardMarkup(kb)


# =============================================================================
# 🚀 COMMAND HANDLERS
# =============================================================================
async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    
    if await Database.is_banned(user.id):
        return
        
    is_new = await Database.register_user(user.id, user.username or "No_Username", user.first_name)
    if is_new:
        logger.info(f"New user registered: {user.id} ({user.first_name})")

    is_admin = user.id in ADMIN_IDS
    welcome_text = (
        f"👋 Welcome to <b>Wealthora OTP Prime</b>, {format_html(user.first_name)}!\n\n"
        f"🌟 <i>The #1 Premium Platform for SMS Verifications.</i>\n\n"
        f"✅ <b>Fast Deliveries</b>\n"
        f"✅ <b>Multiple Countries & Operators</b>\n"
        f"✅ <b>Fully Automated</b>\n\n"
        f"Select an option below to get started:"
    )
    await update.message.reply_text(
        welcome_text,
        parse_mode='HTML',
        reply_markup=UI.main_menu(is_admin)
    )

async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await Database.is_banned(update.effective_user.id): return
    
    help_text = (
        "📚 <b>Wealthora OTP Help Center</b>\n\n"
        "<b>How to buy a number?</b>\n"
        "1. Click 'Purchase Number'\n"
        "2. Select the App/Service (e.g., WhatsApp, Telegram)\n"
        "3. Select a Server Route (Range ID)\n"
        "4. The number will be instantly generated.\n\n"
        "<b>How do I get the SMS?</b>\n"
        "Just wait! Keep the chat open. As soon as the SMS hits our servers, "
        "the bot will automatically send you the code.\n\n"
        "<b>I didn't get the SMS?</b>\n"
        "You can click 'Cancel' anytime. Numbers are automatically cancelled "
        f"after {AUTO_CANCEL_MINS} minutes of inactivity.\n\n"
        "<i>Need further support? Contact Administrator.</i>"
    )
    await update.message.reply_text(help_text, parse_mode='HTML', reply_markup=UI.back_to_main())


# =============================================================================
# 🖱️ CALLBACK QUERY HANDLER (The Core Router)
# =============================================================================
async def callback_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user_id = query.from_user.id
    data = query.data
    
    # 1. Anti-Spam Check
    if not check_rate_limit(user_id):
        await query.answer("⚠️ Please don't spam the buttons!", show_alert=True)
        return
        
    # 2. Ban Check
    if await Database.is_banned(user_id):
        await query.answer("❌ You are banned from using this bot.", show_alert=True)
        return

    try:
        await query.answer() # Acknowledge the press immediately
    except BadRequest:
        pass # Message might be too old

    is_admin = user_id in ADMIN_IDS

    # --- MAIN MENU NAVIGATION ---
    if data == "main_menu":
        await query.edit_message_text(
            "🏠 <b>Main Menu</b>\nSelect an option below:", 
            parse_mode='HTML',
            reply_markup=UI.main_menu(is_admin)
        )

    elif data == "help":
        await query.edit_message_text(
            "ℹ️ <b>Help Information</b>\n\nClick 'Purchase Number' to select a service. "
            "Wait for the OTP in real-time. If it doesn't arrive, cancel the number.",
            parse_mode='HTML',
            reply_markup=UI.back_to_main()
        )

    elif data == "profile":
        db_user = await Database.get_user(user_id)
        if not db_user:
            await query.edit_message_text("❌ Profile not found.", reply_markup=UI.back_to_main())
            return
            
        active_count = len(await Database.get_active_numbers(user_id))
        
        prof_text = (
            f"👤 <b>User Profile</b>\n\n"
            f"🆔 <b>ID:</b> <code>{user_id}</code>\n"
            f"📅 <b>Joined:</b> {db_user['joined_at'][:10]}\n"
            f"📈 <b>Total OTPs Received:</b> {db_user['total_otps']}\n"
            f"📱 <b>Currently Active Numbers:</b> {active_count}\n"
        )
        await query.edit_message_text(prof_text, parse_mode='HTML', reply_markup=UI.back_to_main())

    # --- BUY NUMBER FLOW ---
    elif data == "buy_menu" or data.startswith("pg_"):
        page = int(data.split("_")[1]) if data.startswith("pg_") else 1
        
        # Show typing action while fetching
        await context.bot.send_chat_action(chat_id=user_id, action=ChatAction.TYPING)
        
        res = await api.get_live_access()
        if not res['success']:
            await query.edit_message_text(f"❌ API Error: {res['error']}", reply_markup=UI.back_to_main())
            return
            
        services = res['data'].get('services', [])
        
        # Save services context temporarily to prevent re-fetching when selecting ranges
        context.user_data['live_services'] = services
        
        msg = f"🛒 <b>Select a Service</b> (Page {page})\n\nChoose the application you need an OTP for:"
        await query.edit_message_text(msg, parse_mode='HTML', reply_markup=UI.services_menu(services, page))

    elif data.startswith("svc_"):
        target_sid = data.replace("svc_", "")
        services = context.user_data.get('live_services', [])
        
        if not services:
            # If context expired, force user to go back
            await query.edit_message_text("⏳ Session expired. Please fetch services again.", reply_markup=UI.back_to_main())
            return
            
        # Find the ranges for this service
        target_ranges = []
        for svc in services:
            if svc.get('sid', '').startswith(target_sid):
                target_ranges = svc.get('ranges', [])
                break
                
        if not target_ranges:
            await query.edit_message_text("❌ No active server routes for this service.", reply_markup=UI.back_to_main())
            return
            
        msg = f"🟢 <b>Service: {target_sid}</b>\n\nSelect a routing server (Range ID):"
        await query.edit_message_text(msg, parse_mode='HTML', reply_markup=UI.ranges_menu(target_sid, target_ranges))

    elif data.startswith("get_"):
        rid = data.replace("get_", "")
        
        # Check if user already has too many active numbers to prevent DB spam
        active = await Database.get_active_numbers(user_id)
        if len(active) >= 3:
            await query.edit_message_text(
                "⚠️ <b>Limit Reached</b>\nYou can only have 3 active numbers at a time. Please cancel some or wait.",
                parse_mode='HTML', reply_markup=UI.back_to_main()
            )
            return

        await query.edit_message_text(f"⏳ <i>Allocating number on server {rid}... Please wait.</i>", parse_mode='HTML')
        
        res = await api.allocate_number(rid)
        if not res['success']:
            await query.edit_message_text(f"❌ <b>Allocation Failed</b>\n{res['error']}", parse_mode='HTML', reply_markup=UI.back_to_main())
            return
            
        num_data = res['data']
        phone_number = str(num_data.get('full_number', ''))
        country = num_data.get('country', 'Unknown')
        operator = num_data.get('operator', 'Unknown')
        
        # Save to database
        await Database.add_number(user_id, phone_number, country, operator, rid)
        
        msg = (
            f"✅ <b>Number successfully generated!</b>\n\n"
            f"📱 <b>Phone:</b> <code>{phone_number}</code>\n"
            f"🌍 <b>Country:</b> {country}\n"
            f"📡 <b>Network:</b> {operator}\n"
            f"🖧 <b>Server:</b> {rid}\n\n"
            f"🔄 <i>Live monitoring started. The bot will automatically send the code here when it arrives. (Timeout in {AUTO_CANCEL_MINS}m)</i>"
        )
        await query.edit_message_text(msg, parse_mode='HTML', reply_markup=UI.active_number_menu(phone_number))

    # --- NUMBER MANAGEMENT ---
    elif data == "my_numbers":
        numbers = await Database.get_active_numbers(user_id)
        if not numbers:
            await query.edit_message_text("📁 You have no active numbers waiting for SMS.", reply_markup=UI.back_to_main())
            return
            
        msg = "📱 <b>Your Active Monitor Sessions:</b>\n\n"
        kb = []
        for row in numbers:
            phone = row['phone_number']
            msg += f"• <code>{phone}</code> (Range: {row['rid']})\n"
            # Add a cancel button for each
            kb.append([InlineKeyboardButton(f"❌ Cancel {phone}", callback_data=f"cncl_{phone}")])
            
        kb.append([InlineKeyboardButton("🔙 Back to Main Menu", callback_data="main_menu")])
        await query.edit_message_text(msg, parse_mode='HTML', reply_markup=InlineKeyboardMarkup(kb))

    elif data.startswith("cncl_"):
        phone = data.replace("cncl_", "")
        await Database.cancel_number(phone, user_id)
        await query.edit_message_text(
            f"✅ Number <code>{phone}</code> has been cancelled and closed.",
            parse_mode='HTML',
            reply_markup=UI.back_to_main()
        )

    # --- ADMIN CONTROLS ---
    elif data == "admin_panel" and is_admin:
        await query.edit_message_text("⚙️ <b>Administrator Panel</b>", parse_mode='HTML', reply_markup=UI.admin_menu())

    elif data == "adm_stats" and is_admin:
        stats = await Database.get_system_stats()
        msg = (
            "📊 <b>Platform Statistics</b>\n\n"
            f"👥 Total Registered Users: <b>{stats['users']}</b>\n"
            f"📡 Active Number Sessions: <b>{stats['active_numbers']}</b>\n"
            f"✅ Total OTPs Delivered: <b>{stats['total_otps']}</b>"
        )
        await query.edit_message_text(msg, parse_mode='HTML', reply_markup=UI.admin_menu())

    elif data == "adm_broadcast" and is_admin:
        context.user_data['awaiting_broadcast'] = True
        msg = (
            "📢 <b>Broadcast Mode</b>\n\n"
            "Send the message you want to broadcast to all users in chat now.\n"
            "Formatting (HTML) is supported.\n\n"
            "<i>Type /cancel to abort.</i>"
        )
        await query.edit_message_text(msg, parse_mode='HTML')


# =============================================================================
# 💬 MESSAGE HANDLER (For Admin Broadcasts & Anti-Spam)
# =============================================================================
async def text_message_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    text = update.message.text

    if await Database.is_banned(user_id):
        return

    # Check if admin is in broadcast mode
    if user_id in ADMIN_IDS and context.user_data.get('awaiting_broadcast'):
        if text.strip() == "/cancel":
            context.user_data['awaiting_broadcast'] = False
            await update.message.reply_text("❌ Broadcast cancelled.", reply_markup=UI.back_to_main())
            return
            
        context.user_data['awaiting_broadcast'] = False
        users = await Database.get_all_users()
        sent, failed = 0, 0
        
        status_msg = await update.message.reply_text(f"⏳ Broadcasting to {len(users)} users...")
        
        for uid in users:
            try:
                await context.bot.send_message(chat_id=uid, text=text, parse_mode='HTML')
                sent += 1
                await asyncio.sleep(0.05) # Prevent Telegram 429 Flood limits
            except Exception:
                failed += 1
                
        await status_msg.edit_text(
            f"✅ <b>Broadcast Complete!</b>\n\n"
            f"📨 Delivered: {sent}\n"
            f"❌ Failed (Blocked bot): {failed}",
            parse_mode='HTML',
            reply_markup=UI.admin_menu()
        )
    else:
        # Generic fallback for random text messages
        if not text.startswith("/"):
            await update.message.reply_text(
                "🤖 Please use the interactive menu buttons to navigate.",
                reply_markup=UI.back_to_main()
            )


# =============================================================================
# ⏱️ BACKGROUND TASKS
# =============================================================================
async def monitor_otps_job(context: ContextTypes.DEFAULT_TYPE):
    """
    GLOBAL POLLING SYSTEM:
    Fetches the 'success-otp' endpoint globally every N seconds.
    Cross-references received numbers with our database of active users.
    If a match is found, formats the OTP and delivers it instantly via Telegram.
    """
    try:
        # 1. Fetch all active numbers in DB system-wide
        active_numbers = await Database.get_active_numbers()
        if not active_numbers:
            return # Save API hits if nobody is waiting
            
        # Map: phone_number -> list of user_ids (in case multiple users somehow get same number, highly unlikely but safe)
        active_map = {}
        for row in active_numbers:
            phone = str(row['phone_number'])
            if phone not in active_map:
                active_map[phone] = []
            active_map[phone].append(row['user_id'])
            
        # 2. Fetch recent successful OTPs from the API
        res = await api.fetch_success_otps()
        if not res['success']:
            return
            
        otps = res.get('data', {}).get('otps', [])
        if not otps:
            return
            
        # 3. Process matches
        for otp in otps:
            phone_num = str(otp.get('number', ''))
            time_received = otp.get('time', 0)
            message = otp.get('message', 'No message content')
            
            # Create a unique hash for this OTP to prevent duplicate sending
            otp_id = f"{phone_num}_{time_received}"
            
            if await Database.is_otp_processed(otp_id):
                continue
                
            # If the phone number is currently active in our system
            if phone_num in active_map:
                for user_id in active_map[phone_num]:
                    try:
                        # Format output beautifully
                        dt = datetime.fromtimestamp(time_received / 1000).strftime('%Y-%m-%d %H:%M:%S')
                        
                        alert = (
                            f"🔔 <b>NEW SMS RECEIVED!</b>\n"
                            f"━━━━━━━━━━━━━━━━━━\n"
                            f"📱 <b>Number:</b> <code>{phone_num}</code>\n"
                            f"🕒 <b>Time:</b> {dt}\n\n"
                            f"💬 <b>Message Content:</b>\n"
                            f"<code>{format_html(message)}</code>\n"
                            f"━━━━━━━━━━━━━━━━━━\n"
                            f"<i>Session automatically closed.</i>"
                        )
                        
                        await context.bot.send_message(chat_id=user_id, text=alert, parse_mode='HTML')
                        
                        # Mark as processed in DB
                        await Database.mark_otp_processed(otp_id, phone_num, message, user_id)
                        
                        # Close the session since OTP was delivered
                        await Database.cancel_number(phone_num, user_id)
                        
                        logger.info(f"Delivered OTP for {phone_num} to User {user_id}")
                        
                    except Forbidden:
                        # User blocked the bot
                        logger.warning(f"User {user_id} blocked the bot. Auto-cancelling their numbers.")
                        await Database.cancel_number(phone_num, user_id)
                    except Exception as e:
                        logger.error(f"Failed to deliver OTP to {user_id}: {e}")

    except Exception as e:
        logger.error(f"Critical error in monitor_otps_job: {e}")


async def auto_cancel_stale_jobs(context: ContextTypes.DEFAULT_TYPE):
    """Frees up database space by closing numbers that haven't received an OTP in 20 minutes."""
    try:
        cancelled_count = await Database.cleanup_stale_numbers()
        if cancelled_count > 0:
            logger.info(f"Auto-cancelled {cancelled_count} stale number sessions.")
    except Exception as e:
        logger.error(f"Error in auto_cancel_stale_jobs: {e}")


# =============================================================================
# 🛠️ APP LIFECYCLE & EVENT HOOKS
# =============================================================================
async def post_init(application: ApplicationBuilder):
    """Runs after the bot application is initialized, before it starts polling."""
    # 1. Initialize persistent API session to prevent socket exhaustion
    await api.init_session()
    
    # 2. Set Bot UI Commands
    await application.bot.set_my_commands([
        BotCommand("start", "Launch or restart the bot"),
        BotCommand("help", "View instructions on how to use")
    ])
    logger.info("Bot commands mapped and API session started.")

async def post_stop(application: ApplicationBuilder):
    """Runs when the bot is shutting down."""
    # Ensure aiohttp session is closed properly
    await api.close_session()
    logger.info("Bot shutdown processes completed successfully.")


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Log the error and handle Telegram network issues safely."""
    logger.error("Exception while handling an update:", exc_info=context.error)
    
    if isinstance(context.error, BadRequest):
        pass # Ignore message not modified errors
    elif isinstance(context.error, Forbidden):
        logger.info("Bot was blocked by a user.")


# =============================================================================
# 🚀 MAIN APPLICATION ENTRY POINT
# =============================================================================
def main():
    """Initializes the database, configures the bot application, and starts polling."""
    print(f"[*] Starting Wealthora OTP Bot Platform (v2.0)...")
    
    # 1. Initialize Database Event Loop
    asyncio.run(Database.init_db())
    
    # 2. Build Application with Hooks
    app = ApplicationBuilder().token(BOT_TOKEN).post_init(post_init).post_stop(post_stop).build()
    
    # 3. Register Command Handlers
    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler("help", help_command))
    
    # 4. Register Callback Router & Message Handler
    app.add_handler(CallbackQueryHandler(callback_router))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_message_handler))
    
    # 5. Global Error Handler
    app.add_error_handler(error_handler)
    
    # 6. Start Bot
    print("[*] Bot successfully launched! Press Ctrl+C to stop.")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    try:
        # Check platform to apply Windows specific event loop policies for Python 3.12+ compatibility
        if sys.platform == 'win32':
            asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
        main()
    except KeyboardInterrupt:
        print("\n[*] Bot stopped gracefully by user.")
    except Exception as err:
        print(f"\n[!] Fatal runtime error: {err}")
