"""omini AI — aqlli Telegram boti (aiogram 3 + Gemini).

Yadro yordamchilari botcore.py da: konfiguratsiya, SQLite, HTML formatlash, AI, TTS, rasm.
"""

import asyncio
import base64
import io
import logging
import os
import secrets
import shlex
import time
import urllib.parse
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from aiogram import Bot, Dispatcher, F, types
from aiogram.enums import ChatAction
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup
from aiohttp import ClientSession, ClientTimeout, web

import botcore as core
import devicehub
import keepalive
import videodl
import pingate
import webhook

bot = Bot(token=core.BOT_TOKEN)
dp = Dispatcher()
ADMIN_ID = core.ADMIN_ID
BOT_ID = 0
BOT_URL = "https://t.me/"

# DEVICE_SECRET sozlanmasa har restart'da yangi kalit yasaladi va pairing buziladi:
# bot ishlashi to'xtamasligi uchun bu ogohlantirish bilan qoyil qo'yiladi.
if not core.DEVICE_SECRET:
    logging.warning("DEVICE_SECRET o'rnatilmagan — qurilma pairingi deploy'dan keyin buziladi.")
HUB = devicehub.DeviceHub(core.DEVICE_SECRET or secrets.token_hex(32))


def build_pin_gate(dsn):
    """`DATABASE_URL` bo'lmasa store None — gate o'chiq, bot eski xulqda yuradi."""
    return pingate.Gate(pingate.PinStore(dsn) if dsn else None)


PIN_GATE = build_pin_gate(core.PIN_DB_URL)
if not core.PIN_DB_URL:
    logging.warning("PIN gate o'chiq: DATABASE_URL sozlanmagan.")


async def pin_bootstrap():
    """`user_pin` jadvalini tayyorlaydi. Postgresga yetib bo'lmasa javob
    False — bot yiqilmasligi kerak (Render protsess chiqsa o'ldiradi)."""
    if PIN_GATE.store is None:
        return False
    try:
        await asyncio.to_thread(PIN_GATE.store.register)
        return True
    except Exception as error:
        logging.getLogger("pin").warning("PIN gate vaqtincha ishlamayapti (Postgres): %s", error)
        return False


pending_action: dict = {}
last_image: dict = {}
pending_dm: dict = {}
panel_search: dict = {}
pending_edit: dict = {}

ACTIONS = {
    "summarize": (
        "📗 Xulosa",
        "Ushbu {typ}ni o'qib chiqing va bo'limlarga ajratib bering: 1) bir jumlali kirish, 2) 5 ta asosiy g'oya, "
        "3) muhim raqamlar/sanalar/ismlar, 4) yakuniy xulosa. O'zbek tilida.",
    ),
    "translate": (
        "🌍 Tarjima",
        "Ushbu {typ}dagi butun matnni to'liq va tabiiy qilib tarjima qiling. Til ko'rsatilmasa, o'zbek tiliga tarjima qiling.",
    ),
}


# ------------------------------------------------------------------ yordamchilar


def is_admin(user_id: int) -> bool:
    return user_id == ADMIN_ID


def on_off(value) -> str:
    return "yoqilgan" if value else "o'chirilgan"


def toggle_done(value) -> str:
    return "yoqildi ✅" if value else "o'chirildi ❌"


TOGGLE_ARGS = {"on": 1, "1": 1, "yok": 1, "yoqilsin": 1, "off": 0, "0": 0, "ochir": 0, "o'chir": 0, "uchir": 0}

# Oqimli javob tormozi: Telegram bir xabarni ~1s'da ko'p edit qilib bo'lmaydi.
STREAM_EDIT_INTERVAL = 1.2
STREAM_EDIT_GROWTH = 120
STREAM_MESSAGE_LIMIT = 3800


def btn(text: str, data: str = None, url: str = None):
    return InlineKeyboardButton(text=text, callback_data=data, url=url)


def command_link(command: str) -> str:
    return f"{BOT_URL}?text={urllib.parse.quote(command)}"


async def send_long(message, text: str, user_id: int, markup=None, sources=None):
    """AI javobini HTML ko'rinishida bo'lib yuboradi; manbalar alohida HTML blok qo'shiladi."""
    chunks = core.html_chunks(text)
    if sources and chunks:
        links = "\n".join(
            f"• <a href=\"{core.escape_html(url)}\">{core.escape_html(title or url)}</a>" for title, url in sources
        )
        block = f"\n\n🔗 <b>Manbalar:</b>\n{links}"
        if len(chunks[-1]) + len(block) <= 4000:
            chunks[-1] += block
        else:
            chunks.append(block.strip())

    # guruhda javobni foydalanuvchiga mahkamlab (reply) yuboramiz
    send = message.reply if message.chat.type != "private" else message.answer
    last = None
    for index, chunk in enumerate(chunks):
        keyboard = markup if index == len(chunks) - 1 else None
        try:
            sent = await send(chunk, reply_markup=keyboard, parse_mode="HTML")
        except TelegramAPIError:
            sent = await send(core.strip_markdown(chunk)[:4000], reply_markup=keyboard)
        core.store.track_msg(user_id, sent.message_id)
        last = sent
    return last


async def notify(message, text: str, markup=None, user_id=None):
    sent = None
    try:
        sent = await message.answer(text, reply_markup=markup, parse_mode="HTML")
    except TelegramAPIError:
        sent = await message.answer(core.strip_markdown(text), reply_markup=markup)
    # `tracked`ga yozmasak, «Suhbatni tozalash» faqat foydalanuvchi xabarini o'chirardi.
    owner = user_id if user_id is not None else (message.from_user.id if message.from_user else None)
    if sent is not None and owner is not None:
        core.store.track_msg(owner, sent.message_id)
    return sent


@asynccontextmanager
async def keep_typing(chat_id: int, action: str = ChatAction.TYPING):
    """AI ishlayotgan davomda 'yozmoqda...' indikatorini ushlab turadi."""

    async def loop():
        while True:
            try:
                await bot.send_chat_action(chat_id=chat_id, action=action)
            except TelegramAPIError:
                return
            await asyncio.sleep(5)

    task = asyncio.create_task(loop())
    try:
        yield
    finally:
        task.cancel()


def model_of(user: dict) -> str:
    return user.get("model") or core.MODEL_NAME


DEVICE_BLOCK = (
    "\n\nQURILMA VOSITALARI: foydalanuvchining kompyuteri yoki telefoni ulangan "
    "bo'lishi mumkin va sizda shu qurilmada ishlaydigan vositalar bor: ls, cd, cat, "
    "find, tree, stat, mkdir, write, mv, cp, rm. Foydalanuvchi fayl yoki papka bilan "
    "bog'liq narsa so'rasa, avval shu vositalardan birini chaqiring — 'huquqim yo'q' "
    "deb javob qaytarmang. Vosita xato qaytarsa (masalan «📴 onlayn emas» yoki "
    "«ruxsat yo'q»), sababini foydalanuvchiga o'zbek tilida tushuntiring va agentni "
    "ishga tushirish yoki /pair buyrug'ini maslahat bering. Guruh chatida vositalar "
    "ishlamaydi — xabar shaxsiy chatda yozilsin. Har bir javobni faqat bitta amaldan "
    "keyin tekshiring va ortiqcha qadamni taklif qilmang."
)


def instruction_for(user: dict, with_devices: bool = False) -> str:
    notes = core.store.notes(user["id"]) if user.get("id") else []
    text = core.persona_instruction(user.get("persona") or "general")
    if notes:
        text += "\n\nFoydalanuvchi haqidagi doimiy eslatmalar (ularni hisobga oling):\n- " + "\n- ".join(notes)
    if with_devices:
        text += DEVICE_BLOCK
    return text


def ensure_session(user_id: int, fresh: bool = False) -> dict:
    """Foydalanuvchi Gemini sessiyasi; sozlamalar o'zgarsa yoki yo'q bo'lsa qayta yaratadi."""
    user = core.store.user(user_id)
    session = core.current_session(user_id)
    has_devices = bool(HUB.devices_of(user_id))
    wanted = {
        "model": model_of(user),
        "persona": user.get("persona") or "general",
        "search": bool(user.get("search")),
        "devices": has_devices,
    }
    if not fresh and session.get("chat") and all(session.get(k) == v for k, v in wanted.items()):
        return session
    chat, search_on = core.create_chat(
        user_id, instruction_for(user, has_devices), wanted["model"], wanted["search"],
        replay=not fresh, with_devices=has_devices
    )
    session = core.remember_session(user_id, chat, search_on)
    session.update(wanted)
    return session


def rebuild_session(user_id: int, use_search: bool = None) -> dict:
    """Sessiyani mavjud tarix bilan qayta ochadi — kalit/alishganda kerak.

    Chat obyekti bitta Gemini kalitiga bog'langan, shuning uchun kalit
    kvotaga urilsa uni bazadagi suhbatdan boshqa kalitda qurish shart.
    """
    user = core.store.user(user_id)
    has_devices = bool(HUB.devices_of(user_id))
    want_search = bool(user.get("search")) if use_search is None else use_search
    chat, search_on = core.create_chat(user_id, instruction_for(user, has_devices), model_of(user),
                                       want_search, replay=True, with_devices=has_devices)
    session = core.remember_session(user_id, chat, search_on)
    session.update({"model": model_of(user), "persona": user.get("persona") or "general",
                    "search": search_on, "devices": has_devices})
    return session


def drop_search(user_id: int) -> dict:
    """Model web-search'ni ko'tara olmasa, qidiruvni o'chirib sessiyani qayta ochadi."""
    return rebuild_session(user_id, use_search=False)


async def stream_reply(message, session, prompt: str, user_id: int, markup=None, dispatch=None):
    """Javobni qism-qism ko'rsatadi: kelgan matn bitta xabarda edit qilinib boradi."""
    send = message.reply if message.chat.type != "private" else message.answer
    msg = None
    shown = ""
    full = ""
    last_edit = 0.0
    try:
        async for piece in core.stream_text(session["chat"], prompt, dispatch):
            full += piece
            grown = len(full) - len(shown)
            if msg is None:
                msg = await send(full)
            elif grown >= STREAM_EDIT_GROWTH and len(full) <= STREAM_MESSAGE_LIMIT \
                    and time.monotonic() - last_edit >= STREAM_EDIT_INTERVAL:
                await msg.edit_text(full)
            else:
                continue
            shown = full
            last_edit = time.monotonic()
    except BaseException:
        if msg is not None:
            try:
                await msg.delete()
            except TelegramAPIError:
                pass
        raise
    if msg is None:
        return None, None
    chunks = core.html_chunks(full)
    if chunks[0] != shown:
        try:
            await msg.edit_text(chunks[0], parse_mode="HTML")
        except TelegramAPIError:
            try:
                await msg.edit_text(core.strip_markdown(chunks[0])[:4000])
            except TelegramAPIError:
                pass
    core.store.track_msg(user_id, msg.message_id)
    last = msg
    for index, chunk in enumerate(chunks[1:], start=1):
        keyboard = markup if index == len(chunks) - 1 else None
        try:
            last = await send(chunk, reply_markup=keyboard, parse_mode="HTML")
        except TelegramAPIError:
            last = await send(core.strip_markdown(chunk)[:4000], reply_markup=keyboard)
        core.store.track_msg(user_id, last.message_id)
    return full, last


async def ask_ai(message, prompt: str, user_id: int, markup=None):
    """Suhbat sessiyasi orqali javob oladi, xotiraga yozadi va yuboradi."""
    async with keep_typing(message.chat.id):
        session = ensure_session(user_id)
        core.store.add_message(user_id, "user", prompt)
        dispatch = tool_dispatch(user_id, message.chat.type == "private")
        answer = None
        sent = None
        if not session.get("search"):
            try:
                answer, sent = await stream_reply(message, session, prompt, user_id, markup,
                                                  dispatch)
            except core.ToolLoopLimit as error:
                logging.warning("Qurilma qadamlari chegarasiga urildi: %s", error)
                answer = core.STOP_NOTE.strip()
                sent = await send_long(message, answer, user_id, markup=markup)
            except Exception as error:
                logging.warning("Oqimli javob yutildi, bitta xabarga qaytamiz: %s", error)
        if answer is None:
            tries = max(2, len(core.pool.clients))
            while True:
                try:
                    text, response = await core.send_text(session["chat"], prompt, dispatch)
                    break
                except Exception as error:
                    tries -= 1
                    if core.should_switch_key(error) and tries:
                        core.cool_user_key(user_id, error)
                        logging.warning("Sessiya kaliti band, boshqa kalitda qayta uriladi: %s", error)
                        session = rebuild_session(user_id)
                        continue
                    if not session.get("search"):
                        raise
                    logging.warning("Sessiyada web-search xatosi, o'chirilib qayta uriladi: %s", error)
                    session = drop_search(user_id)
                    text, response = await core.send_text(session["chat"], prompt, dispatch)
                    break
            answer = (text or "").strip() or core.extract_text(response) or "Kechirasiz, javob shakllanmadi."
            sources = core.extract_sources(response) if session.get("search") else []
            sent = await send_long(message, answer, user_id, markup=markup, sources=sources)
        core.store.add_message(user_id, "model", answer)
        core.store.bump(user_id)
    return sent


async def send_voice(message, text: str):
    """Javobni ovozli xabar sifatida yuboradi (uzun bo'lsa qisqartiriladi)."""
    wait = await message.reply(f"🔊 Ovoz tayyorlanmoqda ({core.MAX_VOICE_CHARS} belgigacha)...")
    try:
        data, _ = await asyncio.to_thread(core.text_to_speech_bytes, text)
        voice = await message.answer_voice(
            voice=BufferedInputFile(data, filename="omini_ai.ogg"),
            caption="🔊 Ovozli javob",
        )
        core.store.track_msg(message.from_user.id, voice.message_id)
    except Exception as error:
        logging.error("TTS xatosi: %s", error)
        await wait.edit_text(f"⚠️ Ovoz yuborib bo'lmadi: {str(error)[:120]}")
        return
    await wait.delete()


async def download_tg_file(file) -> bytes:
    stream = io.BytesIO()
    await bot.download(file, destination=stream)
    return stream.getvalue()


def take_pending(user_id: int):
    entry = pending_action.pop(user_id, None)
    if entry and entry[1] > asyncio.get_running_loop().time():
        return entry[0]
    return None


async def wipe_messages(chat_id: int, user_id: int, around_message_id: int = None):
    """Faqat bot/eslatilgan xabarlarni o'chiradi; eski versiyadan qolganlarini bir marta tozalaydi."""
    ids = core.store.tracked_msgs(user_id)
    for msg_id in ids:
        try:
            await bot.delete_message(chat_id=chat_id, message_id=msg_id)
        except TelegramAPIError:
            pass
    core.store.untrack_msgs(user_id)

    if around_message_id and core.store.prefs(user_id).get("legacy_swept") is None:
        for offset in range(1, 21):
            try:
                await bot.delete_message(chat_id=chat_id, message_id=around_message_id - offset)
            except TelegramAPIError:
                pass
            await asyncio.sleep(0.02)
        core.store.set_pref(user_id, "legacy_swept", True)


async def alert_admin(text: str, markup=None):
    """Adminga xavotir yuboradi (bot bilan suhbatlasha olmasa, jim o'tkazib yuboradi)."""
    try:
        await bot.send_message(chat_id=ADMIN_ID, text=text[:4000], parse_mode="HTML", reply_markup=markup)
    except TelegramAPIError:
        pass


def moderation_needed(message) -> bool:
    """Haqorat tekshuvi qachon ishlaydi: buyruqlar va tarjimadagi matn tekshirilmaydi."""
    text = message.text or message.caption or ""
    if not text or text.startswith("/"):
        return False
    action = pending_action.get(message.from_user.id, (None,))[0]
    return action not in ("translate", "summarize")


async def purge_banned_in_chat(message, user_id: int, until_date=None):
    """Bloklangan foydalanuvchini guruhdan ham to'sadi — Telegram faqat admin huquqi bilan ruxsat beradi."""
    for action in (
        lambda: bot.delete_message(chat_id=message.chat.id, message_id=message.message_id),
        lambda: bot.ban_chat_member(chat_id=message.chat.id, user_id=user_id, until_date=until_date),
    ):
        try:
            await action()
        except TelegramAPIError:
            pass  # bot admin emas yoki xabar allaqachon o'chirilgan


async def check_profanity(message) -> bool:
    """Birinchi marta ogohlantiradi, takirlansa bloklaydi (PROFANITY_BAN_HOURS=0 — doimiy)."""
    text = message.text or message.caption or ""
    hit, term = core.contains_profanity(text)
    if not hit or core.PROFANITY_MODE == "off":
        return True
    uid = message.from_user.id
    strikes = core.store.record_strike(uid)
    hours = core.PROFANITY_BAN_HOURS
    threat = f"botdan {hours} soatga cheklanasiz" if hours else "botdan doimiy bloklanasiz"
    if core.PROFANITY_MODE == "warn" or strikes < core.PROFANITY_BLOCK_AFTER:
        left = core.PROFANITY_BLOCK_AFTER - strikes
        await notify(
            message,
            "⚠️ Iltimos, e'tiborli bo'ling — haqoratli so'z ishlatdingiz.\n"
            f"Yana {left} marta takirlansa, {threat}.",
        )
        return False
    expires = core.store.ban_user(uid, hours=hours or None)
    core.reset_session(uid)
    if expires:
        until = datetime.fromtimestamp(expires, timezone.utc).astimezone().strftime("%d.%m, %H:%M")
        body = (f"⛔ Haqorat uchun siz <b>{hours} soatga</b> bloklandingiz.\n"
                f"Botdan foydalanish <b>{until}</b> da qaytadi.")
    else:
        body = ("⛔ Haqorat uchun siz <b>doimiy bloklandingiz</b>.\n"
                "Bu botning hech bir chatida — shaxsiy suhbatda ham, guruhlarda ham — endi yozolmaysiz. "
                "Blokni faqat admin ochadi.")
    await notify(message, body)
    if message.chat.type != "private":
        await purge_banned_in_chat(message, uid, until_date=expires)
    who = message.from_user.username or message.from_user.first_name or "?"
    await alert_admin(
        f"🚫 Haqorat uchun {'doimiy' if not expires else f'{hours} soatlik'} blok: <code>{uid}</code> "
        f"(@{core.escape_html(str(who))}) — {strikes} marta.\n"
        f"Topilgan: <code>{core.escape_html(str(term))}</code>\n"
        f"Xabar: {core.escape_html(text[:200])}",
        markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [btn("🔓 Blokdan chiqarish", url=command_link(f"/unban {uid}")),
                 btn("👤 Profil", url=command_link(f"/user {uid}"))]
            ]
        ),
    )
    return False


async def reject_banned(message) -> bool:
    """Bloklangan foydalanuvchini to'sadi: guruhda xabari o'chiriladi (bot admin
    bo'lsa) va chatdan chiqariladi, shaxsiy suhbatda esa bot javob bermaydi.
    True — to'siq qo'yildi degani."""
    user = getattr(message, "from_user", None)
    if user is None or is_admin(user.id) or not core.store.is_banned(user.id):
        return False
    if message.chat.type != "private":
        await purge_banned_in_chat(message, user.id)
        return True
    expires = core.store.ban_expire_at(user.id)
    if expires:
        await notify(
            message,
            f"⛔ Siz vaqtinchalik cheklansiz. Yana <b>{core.human_span(expires - time.time())}</b> kuting.",
        )
    else:
        await notify(message, "⛔ Siz bu botdan doimiy bloklangansiz — hech qaysi chatda yozolmaysiz.")
    return True


async def preflight(message) -> bool:
    """Umumiy tekshiruv: ban, haqorat, guruh filtiri, spam va kunlik limit."""
    user = message.from_user
    if user is None:
        return False
    is_group = message.chat.type != "private"
    if await reject_banned(message):
        return False
    if not is_admin(user.id):
        # Guruh xabarlari ham tekshiriladi: bot xabarni ko'rsa, haqorat qiluvchi shu yerda
        # ogohlantiriladi yoki bloklanadi (Telegram botga guruhni ko'rsatishi uchun
        # BotFather'da /setprivacy Disable bo'lishi kerak).
        if core.PROFANITY_MODE != "off" and moderation_needed(message):
            if not await check_profanity(message):
                return False
    if is_admin(user.id) and not is_group and core.PROFANITY_MODE != "off" and moderation_needed(message):
        # Adminni bloklamaymiz, lekin detektor javobini ko'rsatamiz — shunda "nega
        # bloklamayapti?" degan savol o'z javobini topadi (admin istisno qilingan).
        hit, term = core.contains_profanity(message.text or message.caption or "")
        if hit:
            await notify(
                message,
                f"🔎 Moderatsiya: <code>{core.escape_html(str(term))}</code> topildi. "
                "Siz adminsiz — blok qo'yilmaydi.\n"
                "Boshqa foydalanuvchida: 1-marta ogohlantirish, 2-marta doimiy blok.",
            )
    if is_group and not group_allowed(message):
        return False
    core.store.touch_user(user.id, username=user.username, first_name=user.first_name)
    if not is_admin(user.id):
        allowed, wait = core.limiter.check(user.id)
        if not allowed:
            await notify(message, f"⏳ Juda ko'p so'rov. {core.human_wait(wait)} soniyadan so'ng qayta urinib ko'ring.")
            return False
        if core.DAILY_LIMIT and core.store.today_count(user.id) >= core.DAILY_LIMIT:
            await notify(
                message,
                f"📉 Bugungi limit ({core.DAILY_LIMIT} so'rov) tugadi. Ertaga qayta urinib ko'ring yoki admin bilan bog'laning.",
            )
            return False
    return True


PIN_PROMPTS = {
    "set": ("🔐 <b>PIN-kod o'rnatish</b>\n\n"
            "Botdan foydalanish uchun 4 raqamli PIN tanlang. Uni eslab qoling yoki "
            "yozib qo'ying — keyingi safar shu kod so'raladi."),
    "repeat": "🔁 <b>Tasdiqlang</b>\n\nTanlagan PIN'ingizni yana bir marta yozing.",
    "verify": "🔐 <b>PIN-kod</b>\n\nDavom etish uchun 4 raqamli PIN'ingizni yozing.",
}


async def pin_flow_reply(event, user_id, outcome):
    """`pingate.Gate.submit()` natijasini foydalanuvchi matniga aylantiradi."""
    if outcome == "saved":
        return await notify(event, "✅ PIN o'rnatildi! Xohlagan savolingizni yozing 👇",
                            markup=main_keyboard())
    if outcome == "granted":
        # Xabar gate'da yutilgani uchun menyu shu yerda qayta ko'rsatiladi —
        # aks holda /start oqimidan keyin foydalanuvchi tugmasiz qolardi.
        return await notify(event, "✅ Tasdiqlandi — davom eting 👇",
                            markup=main_keyboard())
    if outcome == "set":
        return await notify(event, PIN_PROMPTS["repeat"])
    if outcome == "repeat":
        return await notify(event, "🔁 Raqamlar mos kelmadi.\n\n" + PIN_PROMPTS["set"])
    if outcome == "newpin":
        return await notify(event, "🔓 PIN o'chirilgan.\n\n" + PIN_PROMPTS["set"])
    if outcome == "invalid":
        return await notify(event, "⚠️ PIN — faqat 4 ta raqamdan iborat.")
    if outcome == "wrong":
        return await notify(event, f"❌ Noto'g'ri PIN. Yana <b>{PIN_GATE.attempts_left(user_id)}</b> "
                                   "marta urinasiz.")
    if outcome == "locked":
        return await notify(event, "⛔ PIN 5 marta xato kirildi — "
                                   f"<b>{core.human_span(PIN_GATE.lock_left(user_id))}</b> kuting.")
    return await notify(event, "🔒 Vaqtinchalik xavfsizlik xatosi. 1 daqiqadan so'ng "
                               "qayta urinib ko'ring.")


@dp.message.outer_middleware()
async def pin_guard_middleware(handler, event, data):
    """PIN gate — shaxsiy chatdagi BARCHA xabarlar uchun old to'siq.
    Middleware tanlandi: `F.text` catch-all handleri keyin qo'shilgan buyruqlarni
    yutadi, shuning uchun raqamli yozuv AI suhbatiga emas, shu yerga tushishi kerak."""
    user = event.from_user
    if event.chat.type != "private" or user is None:
        return await handler(event, data)
    user_id = user.id
    text = event.text or ""
    # So'z chegarasi: `/pinresetX` yoki `/startX` buyruq EMAS — ular chetlashtiril-
    # masligi kerak, aks holda qulflangan admin darvozani aylanib o'tib noma'lum
    # buyruq javobiga chiqadi va gate xulqini sizdiradi.
    command = text.split()[0].split("@")[0] if text.split() else ""
    if is_admin(user_id) and command == "/pinreset":
        return await handler(event, data)   # qulf/oqim admini tiklashdan chetlashtirmasin
    core.store.touch_user(user_id, username=user.username, first_name=user.first_name)
    forced = command == "/start"
    if forced:
        PIN_GATE.cancel(user_id)
        # Gate `send_welcome`ni yutadi — referal atributsiyasi shu yerda,
        # havola bosilgan daqiqada yoziladi (first-touch, takror zararsiz).
        args = text.split()[1:]
        if args and args[0].startswith("ref") and args[0][3:].isdigit():
            referrer_id = int(args[0][3:])
            core.store.touch_user(referrer_id)
            core.store.set_added_by(user_id, referrer_id)
    stage = await asyncio.to_thread(PIN_GATE.stage, user_id,
                                   core.store.prefs(user_id).get("pin_auth_at"), forced)
    if stage is None:
        return await handler(event, data)
    if stage == "locked":
        return await notify(event, "⛔ PIN qulflangan. Yana <b>"
                                   f"{core.human_span(PIN_GATE.lock_left(user_id))}</b> kuting.")
    if PIN_GATE.prompt_pending(user_id):
        PIN_GATE.mark_prompted(user_id)
        return await notify(event, PIN_PROMPTS[stage])
    if not text.strip():
        return await notify(event, PIN_PROMPTS[stage])
    outcome = await asyncio.to_thread(PIN_GATE.submit, user_id, text)
    if outcome in ("saved", "granted"):
        core.store.set_pref(user_id, "pin_auth_at", time.time())
    return await pin_flow_reply(event, user_id, outcome)


@dp.message.outer_middleware()
async def message_ban_guard(handler, event, data):
    """Blok — xabarning BARCHA turlari uchun umumiy to'siq.
    Bu yerda bo'lishi muhim: /start, /new, /stop, /cancel va ba'zi media handlerlari
    preflight'ni chaqirmaydi — blok ularni ham yopishi kerak."""
    if await reject_banned(event):
        return
    return await handler(event, data)


@dp.callback_query.outer_middleware()
async def ban_guard_middleware(handler, event, data):
    """Tugmalar preflight'dan o'tmaydi — bloklangan foydalanuvchiga shu yerda to'siq."""
    user = event.from_user
    if user and not is_admin(user.id) and core.store.is_banned(user.id):
        expires = core.store.ban_expire_at(user.id)
        text = (
            f"⛔ Vaqtinchalik cheklovsiz. Yana {core.human_span(expires - time.time())} kuting."
            if expires else "⛔ Siz bu botdan doimiy bloklangansiz — hech qaysi chatda yozolmaysiz."
        )
        try:
            await event.answer(text, show_alert=True)
        except TelegramAPIError:
            pass
        return
    return await handler(event, data)


@dp.callback_query.outer_middleware()
async def pin_guard_callback_middleware(handler, event, data):
    """Tugmalar ham preflight'dan o'tmaydi — gate yopiq bo'lsa ular ham yopiq."""
    user = event.from_user
    chat_type = getattr(getattr(event, "message", None), "chat", None)
    # Fail-closed: `event.message` yo'q callback shaxsiy chat deb qaraladi va
    # gate'lanadi; o'tkazib yuborish faqat chat aniq mavjud VA private bo'lmaganida.
    # `getattr(..., "type", "private")`: chat modeli maydoni bo'lmasa ham xato
    # emas — shaxsiy hisoblanadi.
    if user is None or (chat_type is not None
                        and getattr(chat_type, "type", "private") != "private"):
        return await handler(event, data)
    stage = await asyncio.to_thread(PIN_GATE.stage, user.id,
                                   core.store.prefs(user.id).get("pin_auth_at"))
    if stage is None:
        return await handler(event, data)
    if stage == "locked":
        text = "⛔ PIN qulflangan — " + core.human_span(PIN_GATE.lock_left(user.id)) + " kuting."
    elif stage in ("set", "repeat"):
        text = "🔐 Avval PIN-kodingizni o'rnating (4 raqamli kod yozing)."
    else:
        text = "🔐 Davom etish uchun PIN'ingizni yozing."
    try:
        await event.answer(text, show_alert=True)
    except TelegramAPIError:
        pass


def group_allowed(message) -> bool:
    """Guruhda bot faqat unga yo'naltirilgan xabarlarga javob beradi."""
    text = message.text or message.caption or ""
    if text.startswith("/"):
        return True
    reply = message.reply_to_message
    if reply and reply.from_user and reply.from_user.id == BOT_ID:
        return True
    return f"@{BOT_URL.split('/')[-1]}" in text or "@bot" in text.lower()


def main_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [btn("💬 Yangi suhbat", data="btn_new"), btn("🎨 Rasm chizish", url=command_link("/image"))],
            [btn("🔎 Web-qidiruv", url=command_link("/search on")), btn("📗 Xulosa / Tarjima", url=command_link("/summarize"))],
            [btn("🎬 Video yuklash", url=command_link("/video "))],
            [btn("🧠 Rejim va model", data="btn_modes"), btn("⚙️ Sozlamalar", data="btn_settings")],
            [btn("ℹ️ Yordam", data="btn_help"), btn("🌐 Loyihalar", data="btn_sites"), btn("👨‍💻 Dasturchi", data="btn_creator")],
        ]
    )


def settings_keyboard(user: dict) -> InlineKeyboardMarkup:
    persona_label = core.PERSONAS.get(user.get("persona") or "general", core.PERSONAS["general"])[0]
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [btn(f"{persona_label}", data="btn_modes")],
            [btn(f"🧠 Model: {model_of(user).replace('gemini-', '')}", data="btn_models")],
            [
                btn("🔊 Ovoz: " + ("✅" if user.get("voice") else "❌"), data="tg_voice"),
                btn("🔎 Qidiruv: " + ("✅" if user.get("search") else "❌"), data="tg_search"),
            ],
            [btn("🧹 Suhbatni tozalash", data="btn_new"), btn("📝 Eslatmalarim", data="btn_notes")],
            [btn("⬅️ Asosiy menyu", data="btn_back_main")],
        ]
    )


def modes_keyboard(current: str) -> InlineKeyboardMarkup:
    rows = []
    keys = list(core.PERSONAS)
    for index in range(0, len(keys), 2):
        row = []
        for key in keys[index : index + 2]:
            mark = "✅ " if key == current else ""
            row.append(btn(mark + core.PERSONAS[key][0], data=f"mode_{key}"))
        rows.append(row)
    rows.append([btn("⬅️ Orqaga", data="btn_back_settings")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def models_keyboard(current: str) -> InlineKeyboardMarkup:
    rows = [[btn(("✅ " if model == current else "") + model, data=f"model_{i}") for i, model in enumerate(core.MODEL_LIST)]]
    rows.append([btn("⬅️ Orqaga", data="btn_back_settings")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def settings_text(user: dict) -> str:
    persona_label = core.PERSONAS.get(user.get("persona") or "general", core.PERSONAS["general"])[0]
    return (
        "⚙️ <b>Sozlamalaringiz</b>\n\n"
        f"👤 Rejim: <b>{core.escape_html(persona_label)}</b>\n"
        f"🧠 Model: <code>{core.escape_html(model_of(user))}</code>\n"
        f"🔊 Ovozli javob: <b>{on_off(user.get('voice'))}</b>\n"
        f"🔎 Web-qidiruv: <b>{on_off(user.get('search'))}</b>\n\n"
        "Tugmani bosing — o'zgarish darhol ishlaydi.\n"
        "💡 <code>/remember</code> bilan botga doimiy ma'lumot eslatib qo'yishingiz mumkin."
    )


HELP_TEXT = (
    "ℹ️ <b>omini AI imkoniyatlari</b>\n\n"
    "💬 <b>Suhbat + xotira</b> — savolingizni yozing; bot suhbatni eslaydi va restart'dan keyin ham tiklaydi.\n"
    "🔎 <b>Web-qidiruv</b> — <code>/search on</code>: yangiliklar, narxlar, oxirgi ma'lumotlar manbalar bilan.\n"
    "🎤 <b>Ovoz</b> — voice yuboring, matn + ovozli javob olasiz.\n"
    "🖼️ <b>Vision</b> — rasm yuboring, tahlil qilib beraman.\n"
    "📄 <b>Hujjat</b> — PDF, TXT, kod fayllarini o'qiyman.\n"
    "🎨 <b>Rasm chizish</b> — <code>/image mashina --ar 16:9</code> (variantlar: 1:1, 16:9, 9:16, 4:3, 3:2).\n"
    "🪄 <b>Rasm tahrirlash</b> — rasmga javob qilib <code>/edit fonni tog'ga o'zgartir</code> (Gemini rasm modeli bilan).\n"
    "📗 <b>Xulosa</b> — <code>/summarize</code> keyin fayl yoki matn yuboring.\n"
    "🌍 <b>Tarjima</b> — <code>/translate</code> bilan ishlaydi.\n"
    "🧠 <b>Rejimlar</b> — <code>/mode</code>: tarjimon, o'qituvchi, dasturchi, yozuvchi, matematikachi.\n"
    "📝 <b>Eslatmalar</b> — <code>/remember Ismim Muslimbek</code>, <code>/notes</code>, <code>/forget</code>.\n"
    "👥 <b>Odam qo'shish</b> — <code>/add</code> deb yozing, keyin kontakt yuboring (yoki <code>/add 123456789</code>).\n"
    "💻 <b>Qurilma fayllari</b> — kompyuter yoki telefoningizni <code>/pair 483920</code> bilan ulang "
    "(kodni qurilmadagi agent ko'rsatadi). Keyin: <code>/ls</code> · <code>/cd Documents</code> · "
    "<code>/cat fayl.txt</code> · <code>/qidir *.pdf</code> · <code>/tree</code> · <code>/disk</code> · "
    "<code>/mk</code> · <code>/write</code> · <code>/mv</code> · <code>/cp</code> · <code>/rm</code> · "
    "<code>/get</code> · <code>/put</code>. Bot faqat siz ruxsat bergan kataloglar ichida ishlaydi, "
    "katalog o'chirilmaydi. <code>/device</code> — qurilmalar, <code>/unpair nom</code> — olib tashlash.\n"
    "🛑 <b>Bekor qilish</b> — <code>/stop</code> joriy javobni to'xtatadi.\n"
    "🔐 <b>Xavfsizlik</b> — bot har 30 daqiqada yoki <code>/start</code> bilan "
    "4 raqamli PIN'ingizni so'raydi. Almashtirish: <code>/pin</code>.\n"
    "⚠️ <b>Intizom</b> — haqoratli so'z birinchi marta ogohlantiradi, ikkinchi marta botdan <b>doimiy</b> bloklaydi: "
    "hech qaysi chatda (guruhlarda ham) yozolmaysiz, blokdani faqat admin ochadi.\n\n"
    "Boshqa buyruqlar: <code>/new</code> · <code>/settings</code> · <code>/model</code> · <code>/voice</code> · <code>/sites</code>"
)


async def require_group_admin(message: types.Message) -> bool:
    if message.chat.type not in ("group", "supergroup"):
        await notify(message, "Bu buyruq faqat guruh ichida ishlaydi.")
        return False
    if message.sender_chat or not message.from_user or message.from_user.is_bot:
        await notify(message, "Sozlamani o'zgartirish uchun shaxsiy akkauntingiz nomidan yozing.")
        return False
    try:
        member = await bot.get_chat_member(message.chat.id, message.from_user.id)
    except TelegramAPIError as error:
        logging.warning("Guruh adminini tekshirishda xato (%s): %s", message.chat.id, error)
        await notify(message, "Admin huquqini tekshirib bo'lmadi. Botni guruhga admin qilib, qayta urinib ko'ring.")
        return False
    if member.status not in ("creator", "administrator"):
        await notify(message, "Bu buyruq faqat shu guruh adminlari uchun.")
        return False
    return True


@dp.message(Command("rules"))
async def cmd_rules(message: types.Message):
    if message.chat.type not in ("group", "supergroup"):
        await notify(message, "Bu buyruq faqat guruh ichida ishlaydi.")
        return
    rules = core.store.group_settings(message.chat.id)["rules"]
    if not rules:
        await notify(message, "Guruh qoidalari hali belgilanmagan. Guruh admini /setrules matn orqali belgilaydi.")
        return
    await message.answer(f"Guruh qoidalari:\n\n{rules}", parse_mode=None)


@dp.message(Command("setrules"))
async def cmd_setrules(message: types.Message, command: CommandObject):
    if not await require_group_admin(message):
        return
    rules = (command.args or "").strip()
    if not rules:
        await notify(message, "Namuna: /setrules Bir-biringizni hurmat qiling. Reklama yubormang.")
        return
    if len(rules.encode("utf-16-le")) // 2 > 3500:
        await notify(message, "Qoidalar 3500 belgidan oshmasin; ayrim belgilar ikkita o'rin egallaydi.")
        return
    core.store.set_group_rules(message.chat.id, rules)
    await notify(message, "Guruh qoidalari saqlandi. Ko'rish: /rules")


@dp.message(Command("welcome"))
async def cmd_welcome(message: types.Message, command: CommandObject):
    if not await require_group_admin(message):
        return
    option = (command.args or "").strip().lower()
    if not option:
        enabled = core.store.group_settings(message.chat.id)["welcome_enabled"]
        await notify(message, f"Xush kelibsiz xabari {on_off(enabled)}. Sozlash: /welcome on yoki /welcome off")
        return
    if option not in ("on", "off"):
        await notify(message, "Namuna: /welcome on yoki /welcome off")
        return
    enabled = option == "on"
    core.store.set_group_welcome(message.chat.id, enabled)
    await notify(message, f"Xush kelibsiz xabari {on_off(enabled)}.")


@dp.message(F.chat.type.in_({"group", "supergroup"}), F.new_chat_members)
async def welcome_group_members(message: types.Message):
    if not core.store.group_settings(message.chat.id)["welcome_enabled"]:
        return
    members = [
        member for member in message.new_chat_members
        if not member.is_bot and (is_admin(member.id) or not core.store.is_banned(member.id))
    ]
    if not members:
        return
    names = ", ".join(member.full_name for member in members[:10])
    if len(members) > 10:
        names += f" va yana {len(members) - 10} ta a'zo"
    await message.answer(
        f"Xush kelibsiz, {names}!\n\n{message.chat.title} guruhiga qo'shildingiz.\nGuruh qoidalari: /rules",
        parse_mode=None,
    )


# ------------------------------------------------------------------------ start


@dp.message(CommandStart())
async def send_welcome(message: types.Message, command: CommandObject = None):
    user_id = message.from_user.id
    core.store.touch_user(user_id, username=message.from_user.username, first_name=message.from_user.first_name)
    core.reset_session(user_id)
    ensure_session(user_id, fresh=True)
    invited_by = ""
    args = (command.args or "").strip() if command else ""
    if args.startswith("ref") and args[3:].isdigit():
        referrer_id = int(args[3:])
        core.store.touch_user(referrer_id)
        core.store.set_added_by(user_id, referrer_id)
        invited_by = f"👥 Sizni <b>{core.escape_html(display_name(core.store.user(referrer_id)))}</b> taklif qildi.\n\n"
    name = core.escape_html(message.from_user.first_name or "foydalanuvchi")
    welcome = (
        f"Assalomu alaykum, <b>{name}</b> 👋\n\n"
        + invited_by
        + "Men <b>omini AI</b> — universal aqlli yordamchiman. Muslimbek tomonidan yaratilgan. 🚀\n\n"
        "<b>Nima qila olaman:</b>\n"
        "• 💬 Xotirali suhbat va 🔎 real vaqt web-qidiruv\n"
        "• 🖼️ Rasm tahlili, 📄 PDF/TXT hujjat o'qish\n"
        "• 🎤 Ovozli xabarni tushunib, 🔊 ovoz bilan javob berish\n"
        "• 🎨 AI rasm chizish: <code>/image kosmodagi kema --ar 16:9</code>\n\n"
        "Xohlagan savolingizni yozing yoki quyidagi menyudan foydalaning 👇"
    )
    await notify(message, welcome, markup=main_keyboard())


@dp.callback_query(F.data == "btn_help")
async def cb_help(callback: types.CallbackQuery):
    await notify(callback.message, HELP_TEXT)
    await callback.answer()


@dp.message(Command("help"))
async def cmd_help(message: types.Message):
    if not await preflight(message):
        return
    await notify(message, HELP_TEXT, markup=main_keyboard())


@dp.callback_query(F.data == "btn_back_main")
async def cb_back_main(callback: types.CallbackQuery):
    await notify(callback.message, "🏠 <b>Asosiy menyu</b>", markup=main_keyboard())
    await callback.answer()


@dp.callback_query(F.data == "btn_creator")
async def cb_creator(callback: types.CallbackQuery):
    await notify(
        callback.message,
        "👨‍💻 <b>Yaratuvchi</b>\n\nBu bot <b>Muslimbek</b> tomonidan Gemini AI, "
        "aiogram 3 va Flux rasm modeli asosida yaratilgan. 🚀\n\n"
        f"🌐 Loyihalar: <a href=\"https://github.com/imuz3003-dotcom\">github.com/imuz3003-dotcom</a>",
    )
    await callback.answer()


# ------------------------------------------------------------------- suhbat boshqaruvi


async def restart_chat(target_message, user_id: int, chat_id: int, note: str = "🔄 Yangi suhbat boshlandi!"):
    await wipe_messages(chat_id, user_id, around_message_id=target_message.message_id)
    core.store.drop_history(user_id)
    core.reset_session(user_id)
    ensure_session(user_id, fresh=True)
    await notify(target_message, note, markup=main_keyboard(), user_id=user_id)


@dp.message(Command("new"))
async def reset_chat(message: types.Message):
    core.store.touch_user(message.from_user.id, username=message.from_user.username, first_name=message.from_user.first_name)
    core.store.track_msg(message.from_user.id, message.message_id)
    await restart_chat(message, message.from_user.id, message.chat.id)


@dp.callback_query(F.data == "btn_new")
async def cb_new(callback: types.CallbackQuery):
    await restart_chat(callback.message, callback.from_user.id, callback.message.chat.id)
    await callback.answer("Suhbat tozalandi")


@dp.message(Command("stop"))
async def stop_generation(message: types.Message):
    task = core.inflight.pop(message.from_user.id, None)
    if task and not task.done():
        task.cancel()
        await notify(message, "🛑 Joriy javob bekor qilindi.")
    else:
        await notify(message, "ℹ️ Hozir ishlayotgan so'rov yo'q.")


# ------------------------------------------------------------------ sozlamalar


@dp.message(Command("settings"))
async def cmd_settings(message: types.Message):
    if not await preflight(message):
        return
    await notify(message, settings_text(core.store.user(message.from_user.id)), markup=settings_keyboard(core.store.user(message.from_user.id)))


@dp.callback_query(F.data == "btn_settings")
async def cb_settings(callback: types.CallbackQuery):
    user = core.store.user(callback.from_user.id)
    try:
        await callback.message.edit_text(settings_text(user), reply_markup=settings_keyboard(user), parse_mode="HTML")
    except TelegramAPIError:
        await notify(callback.message, settings_text(user), markup=settings_keyboard(user))
    await callback.answer()


@dp.callback_query(F.data == "btn_back_settings")
async def cb_back_settings(callback: types.CallbackQuery):
    user = core.store.user(callback.from_user.id)
    try:
        await callback.message.edit_text(settings_text(user), reply_markup=settings_keyboard(user), parse_mode="HTML")
    except TelegramAPIError:
        await notify(callback.message, settings_text(user), markup=settings_keyboard(user))
    await callback.answer()


@dp.callback_query(F.data == "tg_voice")
async def tg_voice(callback: types.CallbackQuery):
    user = core.store.user(callback.from_user.id)
    new_value = 0 if user.get("voice") else 1
    core.store.set_flag(callback.from_user.id, "voice", new_value)
    await refresh_settings(callback, f"🔊 Ovozli javob: {on_off(new_value)}")


@dp.callback_query(F.data == "tg_search")
async def tg_search(callback: types.CallbackQuery):
    user = core.store.user(callback.from_user.id)
    new_value = 0 if user.get("search") else 1
    core.store.set_flag(callback.from_user.id, "search", new_value)
    core.reset_session(callback.from_user.id)
    await refresh_settings(callback, f"🔎 Web-qidiruv: {on_off(new_value)}")


async def refresh_settings(callback: types.CallbackQuery, toast: str):
    user = core.store.user(callback.from_user.id)
    try:
        await callback.message.edit_text(settings_text(user), reply_markup=settings_keyboard(user), parse_mode="HTML")
    except TelegramAPIError:
        await notify(callback.message, settings_text(user), markup=settings_keyboard(user))
    await callback.answer(toast[:180] if toast else None)


@dp.message(Command("mode"))
async def cmd_mode(message: types.Message):
    if not await preflight(message):
        return
    user = core.store.user(message.from_user.id)
    await notify(message, "🧠 <b>Javob rejimi</b> — o'zingizga mosini tanlang:", markup=modes_keyboard(user.get("persona") or "general"))


@dp.callback_query(F.data == "btn_modes")
async def cb_modes(callback: types.CallbackQuery):
    user = core.store.user(callback.from_user.id)
    try:
        await callback.message.edit_text(
            "🧠 <b>Javob rejimi</b> — o'zingizga mosini tanlang:",
            reply_markup=modes_keyboard(user.get("persona") or "general"),
            parse_mode="HTML",
        )
    except TelegramAPIError:
        await notify(callback.message, "🧠 <b>Javob rejimi</b>:", markup=modes_keyboard(user.get("persona") or "general"))
    await callback.answer()


@dp.callback_query(F.data.startswith("mode_"))
async def cb_mode(callback: types.CallbackQuery):
    key = callback.data.split("_", 1)[1]
    if key not in core.PERSONAS:
        await callback.answer("Noma'lum rejim")
        return
    core.store.set_flag(callback.from_user.id, "persona", key)
    core.reset_session(callback.from_user.id)
    ensure_session(callback.from_user.id, fresh=True)
    user = core.store.user(callback.from_user.id)
    try:
        await callback.message.edit_text(settings_text(user), reply_markup=settings_keyboard(user), parse_mode="HTML")
    except TelegramAPIError:
        pass
    await callback.answer(f"Rejim: {core.PERSONAS[key][0]}")


@dp.message(Command("model"))
async def cmd_model(message: types.Message):
    if not await preflight(message):
        return
    user = core.store.user(message.from_user.id)
    await notify(
        message,
        "🧠 <b>Model</b> — tanlang. Ro'yxatni o'zgartirish uchun <code>MODEL_LIST</code> env ishlating.\n"
        "Agar model kalitingizda bo'lmasa, xato chiqadi.",
        markup=models_keyboard(model_of(user)),
    )


@dp.callback_query(F.data == "btn_models")
async def cb_models(callback: types.CallbackQuery):
    user = core.store.user(callback.from_user.id)
    try:
        await callback.message.edit_text("🧠 <b>Model</b> — tanlang:", reply_markup=models_keyboard(model_of(user)), parse_mode="HTML")
    except TelegramAPIError:
        await notify(callback.message, "🧠 <b>Model</b>:", markup=models_keyboard(model_of(user)))
    await callback.answer()


@dp.callback_query(F.data.startswith("model_"))
async def cb_model(callback: types.CallbackQuery):
    index = callback.data.split("_", 1)[1]
    if not index.isdigit() or int(index) >= len(core.MODEL_LIST):
        await callback.answer("Noma'lum model")
        return
    model = core.MODEL_LIST[int(index)]
    core.store.set_flag(callback.from_user.id, "model", model)
    core.reset_session(callback.from_user.id)
    try:
        ensure_session(callback.from_user.id, fresh=True)
    except Exception as error:
        logging.error("Model tanlashda xato: %s", error)
        await callback.answer(f"❌ {model} ishlamaydi: {str(error)[:60]}", show_alert=True)
        return
    user = core.store.user(callback.from_user.id)
    try:
        await callback.message.edit_text(settings_text(user), reply_markup=settings_keyboard(user), parse_mode="HTML")
    except TelegramAPIError:
        pass
    await callback.answer(f"Model: {model}")


@dp.message(Command("search"))
async def cmd_search(message: types.Message, command: CommandObject):
    if not await preflight(message):
        return
    user = core.store.user(message.from_user.id)
    arg = (command.args or "").strip().lower()
    value = TOGGLE_ARGS.get(arg)
    if value is None:
        await notify(
            message,
            f"🔎 Web-qidiruv hozir: <b>{on_off(user.get('search'))}</b>\n"
            "O'zgartirish: <code>/search on</code> yoki <code>/search off</code>",
        )
        return
    core.store.set_flag(message.from_user.id, "search", value)
    core.reset_session(message.from_user.id)
    await notify(message, f"🔎 Web-qidiruv {toggle_done(value)}")


@dp.message(Command("voice"))
async def cmd_voice(message: types.Message, command: CommandObject):
    if not await preflight(message):
        return
    user = core.store.user(message.from_user.id)
    arg = (command.args or "").strip().lower()
    value = TOGGLE_ARGS.get(arg)
    if value is None:
        await notify(
            message,
            f"🔊 Ovozli javob hozir: <b>{on_off(user.get('voice'))}</b>\n"
            "O'zgartirish: <code>/voice on</code> yoki <code>/voice off</code>",
        )
        return
    core.store.set_flag(message.from_user.id, "voice", value)
    await notify(message, f"🔊 Ovozli javob {toggle_done(value)}")


# ---------------------------------------------------------------------- eslatmalar


@dp.message(Command("remember"))
async def cmd_remember(message: types.Message, command: CommandObject):
    if not await preflight(message):
        return
    if not command.args:
        await notify(message, "📝 Namuna: <code>/remember Mening ismim Muslimbek, talabaman</code>")
        return
    notes = core.store.add_note(message.from_user.id, command.args)
    core.reset_session(message.from_user.id)
    await notify(message, f"📌 Saqlandi ({len(notes)} ta eslatma). <code>/notes</code> bilan ko'ring.")


@dp.message(Command("notes"))
async def cmd_notes(message: types.Message):
    if not await preflight(message):
        return
    notes = core.store.notes(message.from_user.id)
    if not notes:
        await notify(message, "📝 Hozircha eslatmalar yo'q. Qo'shish: <code>/remember Matn</code>")
        return
    lines = "\n".join(f"{i}. {core.escape_html(n)}" for i, n in enumerate(notes, 1))
    await notify(message, f"📝 <b>Eslatmalaringiz:</b>\n{lines}\n\nTozalash: <code>/forget</code>")


@dp.message(Command("forget"))
async def cmd_forget(message: types.Message):
    if not await preflight(message):
        return
    core.store.set_pref(message.from_user.id, "notes", [])
    core.reset_session(message.from_user.id)
    await notify(message, "🗑️ Barcha eslatmalar o'chirildi.")


@dp.callback_query(F.data == "btn_notes")
async def cb_notes(callback: types.CallbackQuery):
    notes = core.store.notes(callback.from_user.id)
    text = (
        "📝 <b>Eslatmalaringiz:</b>\n" + "\n".join(f"{i}. {core.escape_html(n)}" for i, n in enumerate(notes, 1))
        if notes
        else "📝 Eslatmalar yo'q. <code>/remember Matn</code> bilan qo'shing."
    )
    await notify(callback.message, text)
    await callback.answer()


# ------------------------------------------------------------------- rasm generatsiyasi


@dp.message(Command("image"))
async def generate_ai_image(message: types.Message, command: CommandObject):
    if not await preflight(message):
        return
    prompt_text = (command.args or "").strip()
    if not prompt_text:
        await notify(
            message,
            "🎨 Rasm tavsifini yozing!\n\n"
            "Misollar:\n"
            "<code>/image kosmosda uchayotgan sport avtomobili</code>\n"
            "<code>/image tog'lar bag'ridagi uy --ar 16:9</code>\n"
            "<code>/image neon robot --model turbo --seed 7</code>\n\n"
            "Bayroqlar: <code>--ar 1:1|16:9|9:16|4:3|3:4|3:2|2:3</code>, <code>--model flux|turbo</code>, <code>--seed &lt;son&gt;</code>\n"
            "Rasm avval <b>Gemini</b> rasm modelida chiziladi (sifat yuqori); mavjud bo'lmasa bepul "
            "<b>pollinations</b>ga o'tadi — <code>--model</code> va <code>--seed</code> o'shanda ishlaydi.",
        )
        return
    core.inflight[message.from_user.id] = asyncio.current_task()
    prompt, options = core.parse_image_request(prompt_text)
    last_image[message.from_user.id] = {"prompt": prompt_text, "options": options}
    async with keep_typing(message.chat.id, ChatAction.UPLOAD_PHOTO):
        wait = await message.reply("🎨 Rasm chizilmoqda (20-60 soniya)...")
        try:
            await draw_image(message, wait, prompt, options)
        except Exception as error:
            logging.error("Rasm yaratishda xato: %s", error)
            await safe_edit(wait, f"⚠️ Rasm bo'lmadi: {str(error)[:150]}")
        finally:
            core.inflight.pop(message.from_user.id, None)


async def make_image(uid: int, prompt: str, options: dict, refs: list = None) -> tuple:
    """Avval Gemini rasm modelini urinadi, bo'lmasa bepul pollinations'ga o'tadi."""
    if core.image_gemini_ready():
        try:
            return await asyncio.to_thread(core.generate_image_gemini, prompt, options.get("aspect"), refs)
        except core.ImageQuotaError as error:
            core.block_gemini_images()
            logging.warning("Gemini rasm modeli o'chirildi: %s", error)
            if refs:
                raise RuntimeError(
                    "Rasmni tahrirlash faqat Gemini'da ishlaydi, lekin kalitingizda rasm kvotasi yo'q. "
                    "Gemini billing'ini yoqsangiz — /edit darhol ishlaydi."
                )
        except Exception as error:
            logging.warning("Gemini rasm xatosi: %s", error)
            if refs:
                raise RuntimeError(f"Rasmni tahrirlab bo'lmadi: {str(error)[:140]}")
    if refs:
        raise RuntimeError("Rasm tahrirlash uchun Gemini rasm modeli kerak (hozircha mavjud emas).")
    user = core.store.user(uid)
    english = await asyncio.to_thread(core.translate_prompt_to_english, prompt, model_of(user))
    data = await core.download_image(core.pollinations_url(english, options))
    return data, "image/png", f"pollinations · {options.get('model', 'flux')}"


async def draw_image(message, wait, prompt, options, refs: list = None, label: str = "✨"):
    uid = message.from_user.id
    data, mime, provider = await make_image(uid, prompt, options, refs)
    filename = "omini_ai." + ("jpg" if "jpeg" in mime else "png")
    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[[btn("🔁 Boshqa variant", data="btn_regen"), btn("⬅️ Menyu", data="btn_back_main")]]
    )
    caption = (
        f"{label} {core.escape_html(prompt)}\n"
        f"🤖 {core.escape_html(provider)}"
        + (f" · 📐 {options['aspect']}" if options.get("aspect") else "")
        + (f" · seed {options['seed']}" if options.get("seed") and "pollinations" in provider else "")
        + "\n👤 Muslimbek"
    )
    if message.chat.type == "private":
        await message.answer_photo(photo=BufferedInputFile(data, filename=filename), caption=caption, reply_markup=keyboard, parse_mode="HTML")
        await wait.delete()
    else:
        sent = await message.reply_photo(
            photo=BufferedInputFile(data, filename=filename), caption=caption, reply_markup=keyboard, parse_mode="HTML"
        )
        core.store.track_msg(uid, sent.message_id)
        await safe_edit(wait, "✅ Rasm tayyor!")
    core.store.bump(uid, "img")


@dp.callback_query(F.data == "btn_regen")
async def cb_regen(callback: types.CallbackQuery):
    entry = last_image.get(callback.from_user.id)
    if not entry:
        await callback.answer("Avval /image buyrug'i bilan rasm so'rang", show_alert=True)
        return
    refs = entry.get("refs")
    if refs:
        prompt, options = entry["prompt"], dict(entry["options"])
    else:
        prompt, options = core.parse_image_request(entry["prompt"])
        options["seed"] = None
    await callback.answer("🎨 Yangi variant chizilmoqda...")
    core.inflight[callback.from_user.id] = asyncio.current_task()
    async with keep_typing(callback.message.chat.id, ChatAction.UPLOAD_PHOTO):
        wait = await callback.message.reply("🎨 Qayta chizilmoqda...")
        try:
            await draw_image(callback.message, wait, prompt, options, refs=refs, label="🪄" if refs else "✨")
        except Exception as error:
            logging.error("Rasm qayta yaratishda xato: %s", error)
            await safe_edit(wait, f"⚠️ {str(error)[:150]}")
        finally:
            core.inflight.pop(callback.from_user.id, None)


async def pick_photo(message: types.Message):
    """Xabarding o'zidagi yoki javob berilgan xabardagi rasm baytlarini oladi."""
    photo = message.photo[-1] if message.photo else None
    replied = message.reply_to_message
    if photo is None and replied is not None and getattr(replied, "photo", None):
        photo = replied.photo[-1]
    if photo is None:
        return None
    return await download_tg_file(photo)


async def run_edit(message, instruction: str, data: bytes):
    """Berilgan rasmni matn bo'yicha tahrirlab yuboradi."""
    uid = message.from_user.id
    options = {"aspect": None, "model": "gemini", "seed": None}
    core.inflight[uid] = asyncio.current_task()
    async with keep_typing(message.chat.id, ChatAction.UPLOAD_PHOTO):
        wait = await message.reply("🪄 Rasm tahrirlanmoqda (20-60 soniya)...")
        try:
            await draw_image(message, wait, instruction, options, refs=[(data, "image/jpeg")], label="🪄")
            last_image[uid] = {"prompt": instruction, "options": options, "refs": [(data, "image/jpeg")]}
        except Exception as error:
            logging.error("Rasm tahririda xato: %s", error)
            await safe_edit(wait, f"⚠️ {str(error)[:180]}")
        finally:
            core.inflight.pop(uid, None)


@dp.message(Command("edit"))
async def cmd_edit(message: types.Message, command: CommandObject):
    if not await preflight(message):
        return
    uid = message.from_user.id
    instruction = (command.args or message.caption or "").strip()
    if not instruction:
        await notify(
            message,
            "🪄 Rasmni qanday o'zgartirishni yozing.\n\n"
            "Misollar:\n"
            "<code>/edit fonni quyoshli plyajga o'zgartir</code>\n"
            "<code>/edit ustiga shapka qo'y, uslubini akvarel qil</code>\n\n"
            "Bot rasmi yoki o'z rasmingizga javob qilib yozing, yoki <code>/edit</code> deb yozib, "
            "keyin rasm yuboring.",
        )
        return
    core.store.track_msg(uid, message.message_id)
    try:
        data = await pick_photo(message)
    except Exception as error:
        await notify(message, f"⚠️ Rasmni yuklab bo'lmadi: {str(error)[:120]}")
        return
    if data is None:
        pending_action[uid] = ("edit_image", asyncio.get_running_loop().time() + 600)
        pending_edit[uid] = instruction
        await notify(message, f"📎 Endi <b>rasm</b> yuboring — <i>{core.escape_html(instruction[:120])}</i> bo'yicha tahrirlayman.\n\nBekor qilish: <code>/cancel</code>")
        return
    await run_edit(message, instruction, data)


async def safe_edit(message_to_edit, text: str):
    try:
        await message_to_edit.edit_text(text)
    except TelegramAPIError:
        pass


# ------------------------------------------------------------ xulosa / tarjima


@dp.message(Command("summarize"))
async def cmd_summarize(message: types.Message, command: CommandObject):
    await run_action(message, "summarize", command)


@dp.message(Command("translate"))
async def cmd_translate(message: types.Message, command: CommandObject):
    await run_action(message, "translate", command)


async def run_action(message, kind: str, command: CommandObject):
    if not await preflight(message):
        return
    label, template = ACTIONS[kind]
    args = (command.args or "").strip()
    if args:
        prompt = f"{template.format(typ='matn')}\n\nMatn:\n{args[:12000]}"
        core.inflight[message.from_user.id] = asyncio.current_task()
        try:
            await ask_ai(message, prompt, message.from_user.id)
        except Exception as error:
            logging.error("%s amaliyotida xato: %s", kind, error)
            await notify(message, f"⚠️ Xatolik: {str(error)[:150]}")
        finally:
            core.inflight.pop(message.from_user.id, None)
        return
    pending_action[message.from_user.id] = (kind, asyncio.get_running_loop().time() + 600)
    await notify(
        message,
        f"{label} rejimi yoqildi (10 daqiqa).\nEndi <b>fayl, rasm yoki ovoz</b> yuboring — shu amalni bajaraman.",
    )


# ------------------------------------------------------ qurilma (companion) buyruqlari
#
# Bu blok `hujjatlar` handleridan OLDIN kelishi shart: /put hujjat caption'i bilan
# keladi va aiogram birinchi mos handler'ni oladi.


async def device_gate(message) -> bool:
    """Buyruq qurilmaga yo'naltirilsa True. Faqat shaxsiy chat: guruhdagi boshqa
    odam sizning faylingizni so'ramasin, ban va limit ham shu yerda."""
    if not await preflight(message):
        return False
    if message.chat.type != "private":
        await notify(message, "📱 Qurilma buyruqlari faqat shaxsiy chatda ishlaydi.")
        return False
    return True


async def device_send(message, op, timeout=None, **args):
    """Buyruqni foydalanuvchining qurilmasiga yuboradi; xatoni o'zi ko'rsatadi."""
    try:
        return await HUB.run(message.from_user.id, op, timeout=timeout, **args)
    except devicehub.DeviceError as error:
        await show_device_error(message, error)
        return None


async def show_device_error(message, error) -> None:
    await notify(message, f"<code>{core.escape_html(str(error))}</code>")


DEVICE_TOOL_NAMES = frozenset(name for name, _, _ in core.DEVICE_TOOLS)


async def dispatch_tool(user_id, name, args) -> dict:
    """Model so'ragan amalni foydalanuvchining qurilmasida bajaradi.

    Xato hech qachon o'sib chiqmaydi: javob doim dict bo'ladi, chunka
    javoblanmagan function_call Gemini tarixini buzadi.
    """
    if name not in DEVICE_TOOL_NAMES:
        return {"error": f"Bunday amal ruxsat etilmagan: {name}"}
    params = core.device_tool_params()[name]
    clean = {key: value for key, value in (args or {}).items()
             if key in params and value not in (None, "")}
    if name == "cd":
        target = clean.get("path")
        if not target:
            return {"error": "cd uchun papka yo'li kerak"}
        try:
            return {"cwd": await HUB.change_dir(user_id, target)}
        except devicehub.DeviceError as error:
            return {"error": str(error)}
    try:
        return await HUB.run(user_id, name, **clean)
    except devicehub.DeviceError as error:
        return {"error": str(error)}


def tool_dispatch(user_id, private: bool):
    """stream_text uchun vosita bajaruvchisi; guruh chatida faqat rad javobi."""
    if not private:
        async def refuse(name, args):
            return {"error": "Guruh chatida qurilma amallari bajarilmaydi."}
        return refuse

    async def run(name, args):
        return await dispatch_tool(user_id, name, args)
    return run


def human_size(num) -> str:
    value = float(num or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(value) < 1024.0 or unit == "TB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024.0


def fit_lines(lines, limit: int = core.CHUNK_LIMIT):
    """Telegram 4096 belgili xabariga sig'adigan qismi + sig'maganlar soni."""
    kept, used = [], 0
    for line in lines:
        used += len(line) + 1
        if used > limit:
            return kept, len(lines) - len(kept)
        kept.append(line)
    return kept, 0


def path_args(raw: str) -> list:
    """/mv "eski nom.txt" Arxiv/ — bo'sh joyli yo'llar qo'shtirnoq bilan ajraladi."""
    try:
        parts = shlex.split((raw or "").strip(), posix=False)
    except ValueError:
        parts = (raw or "").split()
    return [part.strip('"') for part in parts if part.strip('"')]


def base_name(path: str) -> str:
    normalized = str(path).replace("\\", "/").rstrip("/")
    return normalized.split("/")[-1] or "fayl"


@dp.message(Command("pair"))
async def cmd_pair(message: types.Message, command: CommandObject):
    if not await device_gate(message):
        return
    code = (command.args or "").strip()
    if not code:
        await notify(message, "Namuna: <code>/pair 483920</code>\n"
                              "6 xonali kodni qurilmadagi agent o'zi ko'rsatadi.")
        return
    try:
        record = HUB.pair(message.from_user.id, code)
    except devicehub.DeviceError as error:
        await show_device_error(message, error)
        return
    warning = ""
    if not record["online"]:
        warning = ("\n\n📴 Lekin qurilma kanali topilmadi — agent endi onlayn emas. "
                   "Ishga tushiring va ko'rsatilgan yangi kod bilan qayta /pair yozing.")
    await notify(
        message,
        f"✅ <b>{core.escape_html(record['name'])}</b> qurilmangiz bo'lib ulandi.\n"
        f"Ruxsat etilgan katalog: <code>{core.escape_html(record['root'])}</code>"
        f"{warning}\n\n"
        "Davomi: <code>/ls</code> · <code>/cd Documents</code> · <code>/cat fayl.txt</code>",
    )


@dp.message(Command("device"))
async def cmd_device(message: types.Message, command: CommandObject):
    if not await device_gate(message):
        return
    user_id = message.from_user.id
    ref = (command.args or "").strip()
    if ref:
        try:
            chosen = HUB.select(user_id, ref)
        except devicehub.DeviceError as error:
            await show_device_error(message, error)
            return
        await notify(message, f"🎯 Tanlandi: <b>{core.escape_html(chosen['name'])}</b> "
                              f"(joriy katalog <code>{core.escape_html(chosen['cwd'])}</code>)")
        return
    devices = HUB.devices_of(user_id)
    if not devices:
        await notify(message, "📱 Sizda ulangan qurilma yo'q.\n"
                              "1) Qurilmada agentni ishga tushiring;\n"
                              "2) u ko'rsatgan kodni <code>/pair 483920</code> deb yuboring.")
        return
    lines = []
    for item in devices:
        mark = "🎯 " if item["active"] else "   "
        state = "🟢 onlayn" if item["online"] else "⚪ oflayn"
        short = item["agent_id"][:devicehub.SHORT_ID]
        lines.append(f"{mark}<b>{core.escape_html(item['name'])}</b> — {state} "
                     f"<code>{core.escape_html(short)}</code>\n"
                     f"      <code>{core.escape_html(item['cwd'])}</code>")
    await notify(message, "📱 Qurilmalaringiz:\n" + "\n".join(lines)
                 + "\n\nAlmashtirish: <code>/device nom</code> · Olib tashlash: <code>/unpair nom</code>"
                 + " (nom takrorlansa <code>/unpair id</code>)")


@dp.message(Command("unpair"))
async def cmd_unpair(message: types.Message, command: CommandObject):
    if not await device_gate(message):
        return
    ref = (command.args or "").strip()
    if not ref:
        await notify(message, "Namuna: <code>/unpair desk-pc</code> yoki <code>/unpair a3f9c1</code> "
                              "(ro'yxat: <code>/device</code>)")
        return
    try:
        record = HUB.unpair(message.from_user.id, ref)
    except devicehub.DeviceError as error:
        await show_device_error(message, error)
        return
    await notify(
        message,
        f"🗑 <b>{core.escape_html(record['name'])}</b> ro'yxatdan olib tashlandi.\n"
        "Qayta ulash uchun qurilmada agentni <code>--pair</code> bilan ishga tushiring — "
        "u yangi kod beradi.",
    )


@dp.message(Command("pin"))
async def cmd_pin(message: types.Message):
    """PIN'ni almashtirish. Gate ochiq bo'lishi shart — demak foydalanuvchi
    PIN'ini allaqachon tasdiqlagan; tasdiqsiz almashtirish mumkin emas."""
    if message.chat.type != "private":
        return await notify(message, "🔐 PIN faqat shaxsiy chatda boshqariladi.")
    if PIN_GATE.store is None:
        return await notify(message, "🔓 PIN gate hozir o'chiq — almashtiriladigan kod yo'q.")
    user_id = message.from_user.id
    try:
        # Postgres so'rovi async handler'ni bloklamasligi uchun thread'da.
        await asyncio.to_thread(PIN_GATE.reset, user_id)
    except pingate.PinUnavailable:
        return await notify(message, "🔒 Vaqtinchalik xavfsizlik xatosi. 1 daqiqadan so'ng "
                                     "qayta urinib ko'ring.")
    PIN_GATE.begin_set(user_id)
    core.store.set_pref(user_id, "pin_auth_at", 0)
    await notify(message, "🔓 Eski PIN o'chirildi. Endi <b>yangi</b> 4 raqamli PIN yozing.")


@dp.message(Command("pinreset"))
async def cmd_pinreset(message: types.Message, command: CommandObject = None):
    """Admin: unutgan PIN'ni o'chiradi. Gate'dan mustaqil — aks holda qulflangan
    admin hech kimni (yoki o'zini) chiqola olmay qoladi."""
    if not is_admin(message.from_user.id):
        return await notify(message, "⛔ Bu buyruq faqat admin uchun.")
    if PIN_GATE.store is None:
        return await notify(message, "🔓 PIN gate o'chiq — hech narsa tiklanmaydi.")
    arg = (command.args or "").strip() if command else ""
    # `isascii()` shart: "１２３".isdigit() True va int() uni 123'ga aylantiradi —
    # keng maydonli raqamlar boshqa foydalanuvchining PIN'ini tiklashi mumkin.
    if not (arg.isascii() and arg.isdigit()):
        return await notify(message, "Ko'rinishi: <code>/pinreset 123456789</code> "
                                     "(ID ro'yxati: <code>/users</code>)")
    target = int(arg)
    try:
        await asyncio.to_thread(PIN_GATE.reset, target)
    except pingate.PinUnavailable:
        # O'chirish bajarilmadi — `pin_auth_at`ga tegmaymiz, aks holda qismiy
        # muvaffaqiyat foydalanuvchini PIN'siz ochiq qoldirardi.
        return await notify(message, "🔒 Vaqtinchalik xavfsizlik xatosi. 1 daqiqadan so'ng "
                                     "qayta urinib ko'ring.")
    core.store.set_pref(target, "pin_auth_at", 0)
    await notify(message, f"🔓 <code>{target}</code> uchun PIN o'chirildi — "
                         "u endi yangi kod tanlaydi.")


@dp.message(Command("video"))
async def cmd_video(message: types.Message, command: CommandObject = None):
    """YouTube/Instagram/TikTok havolasini video fayl bo'lib qaytaradi (yt-dlp orqali)."""
    arg = (command.args or "").strip() if command else ""
    url = arg if arg.startswith("http") else f"https://{arg}" if arg else ""
    if not videodl.video_id(url):
        return await notify(message, "Ko'rinishi: <code>/video &lt;havola&gt;</code> — "
                                     "YouTube, Instagram reel yoki TikTok videosi.")
    wait_msg = await notify(message, "⏳ Video yuklanmoqda... Bu 15–60 sekund vaqt olishi mumkin.")
    res = await videodl.download(url)
    try:
        if res["ok"]:
            await message.answer_video(
                video=types.FSInputFile(res["file"]),
                caption=os.path.basename(res["file"])[:120])
            try:
                await wait_msg.delete()
            except TelegramAPIError:
                pass  # o'chirish muvaffaqiyatsizligi yuklashni bekor qilmaydi
        else:
            text = videodl.FAILURE_MESSAGES[res["error"]]
            if res["error"] == "generic":
                text += "\n<code>%s</code>" % res["log"][-400:]
            await notify(message, text)
    except TelegramAPIError as error:
        await notify(message, "⚠ Telegram yuborish xatosi: <code>%s</code>" % str(error)[:200])
    finally:
        videodl.cleanup(res)


@dp.message(Command("cd"))
async def cmd_cd(message: types.Message, command: CommandObject):
    if not await device_gate(message):
        return
    user_id = message.from_user.id
    target = (command.args or "").strip()
    if not target:
        try:
            current = HUB.cwd_of(user_id)
        except devicehub.DeviceError as error:
            await show_device_error(message, error)
            return
        await notify(message, f"📍 Joriy katalog: <code>{core.escape_html(current)}</code>\n\n"
                              "Kirish: <code>/cd Documents</code> · Yuqoriga: <code>/cd ..</code>")
        return
    try:
        current = await HUB.change_dir(user_id, target)
    except devicehub.DeviceError as error:
        await show_device_error(message, error)
        return
    await notify(message, f"📍 Endi: <code>{core.escape_html(current)}</code>")


@dp.message(Command("ls"))
async def cmd_ls(message: types.Message, command: CommandObject):
    if not await device_gate(message):
        return
    data = await device_send(message, "ls", path=(command.args or "").strip() or None)
    if data is None:
        return
    entries = [
        f"📁 {core.escape_html(e['name'])}/" if e["dir"]
        else f"📄 {core.escape_html(e['name'])} — {human_size(e['size'])}"
        for e in data["entries"]
    ]
    body = "\n".join(entries) if entries else "(bo'sh katalog)"
    tail = "\n⚠️ Ro'yxat 60 tasida to'xtadi — <code>/cd</code> bilan kirib boring." if data["truncated"] else ""
    await notify(message, f"📂 <code>{core.escape_html(data['cwd'])}</code>\n\n{body}{tail}")


@dp.message(Command("cat"))
async def cmd_cat(message: types.Message, command: CommandObject):
    if not await device_gate(message):
        return
    raw = (command.args or "").strip()
    if not raw:
        await notify(message, "Namuna: <code>/cat notes.txt</code> · davomi: <code>/cat notes.txt 3800</code>")
        return
    parts = raw.rsplit(maxsplit=1)
    path, offset = raw, 0
    if len(parts) == 2 and parts[1].isdigit():
        path, offset = parts[0], int(parts[1])
    data = await device_send(message, "cat", path=path, offset=offset)
    if data is None:
        return
    if data["binary"]:
        await notify(message, f"📦 Binar fayl ({human_size(data['size'])}). "
                              f"Olish uchun: <code>/get {core.escape_html(path)}</code>")
        return
    footer = (f"\n\n⏭ Davomi: <code>/cat {core.escape_html(path)} {data['next']}</code>"
              if data["truncated"] else "")
    body = data["text"] or "(bo'sh fayl)"
    await notify(
        message,
        f"📄 <code>{core.escape_html(path)}</code> ({human_size(data['size'])}):\n\n"
        f"<pre>{core.escape_html(body)}</pre>{footer}",
    )


@dp.message(Command("qidir"))
async def cmd_qidir(message: types.Message, command: CommandObject):
    if not await device_gate(message):
        return
    parts = path_args(command.args or "")
    if not parts:
        await notify(message, "Namuna: <code>/qidir *.pdf</code> · <code>/qidir *.log Documents</code>")
        return
    pattern = parts[0]
    data = await device_send(message, "find", pattern=pattern, path=parts[1] if len(parts) > 1 else None,
                             timeout=devicehub.SLOW_TIMEOUT)
    if data is None:
        return
    if not data["matches"]:
        await notify(message, f"🔎 <code>{core.escape_html(pattern)}</code> bo'yicha hech narsa topilmadi.")
        return
    shown, hidden = fit_lines([f"<code>{core.escape_html(m)}</code>" for m in data["matches"]])
    header = f"🔎 <b>{data['count']}</b> ta mos fayl" + (" (200 dan ko'plari)" if data["truncated"] else "")
    tail = f"\n⚠️ Yana {hidden} ta ko'rsatilmadi — katalogni toraytiring." if hidden else ""
    await notify(message, header + "\n\n" + "\n".join(shown) + tail)


@dp.message(Command("tree"))
async def cmd_tree(message: types.Message, command: CommandObject):
    if not await device_gate(message):
        return
    data = await device_send(message, "tree", path=(command.args or "").strip() or None,
                             timeout=devicehub.SLOW_TIMEOUT)
    if data is None:
        return
    plain, hidden = fit_lines(data["lines"], limit=3000)
    body = "\n".join(plain)
    tail = f"\n⚠️ Yana {hidden} qator sig'madi." if hidden else (
        "\n⚠️ 200 qatorda to'xtadi, chuqurlik 3." if data["truncated"] else "")
    await notify(message, f"🌳\n<pre>{core.escape_html(body)}</pre>{tail}")


@dp.message(Command("disk"))
async def cmd_disk(message: types.Message):
    if not await device_gate(message):
        return
    data = await device_send(message, "disk")
    if data is None:
        return
    lines = []
    for volume in data["volumes"]:
        used = round(100 * volume["used"] / volume["total"]) if volume["total"] else 0
        lines.append(f"<code>{core.escape_html(volume['root'])}</code> — {human_size(volume['free'])} bo'sh"
                     f" / {human_size(volume['total'])} ({used}% band)")
    await notify(message, "💾 <b>Disk holati</b>\n\n" + "\n".join(lines))


@dp.message(Command("stat"))
async def cmd_stat(message: types.Message, command: CommandObject):
    if not await device_gate(message):
        return
    path = (command.args or "").strip()
    if not path:
        await notify(message, "Namuna: <code>/stat hisobot.xlsx</code>")
        return
    data = await device_send(message, "stat", path=path)
    if data is None:
        return
    when = datetime.fromtimestamp(data["mtime"]).strftime("%Y-%m-%d %H:%M")
    await notify(
        message,
        f"ℹ️ <code>{core.escape_html(data['path'])}</code>\n"
        f"• Tur: {'katalog' if data['dir'] else 'fayl'}\n"
        f"• Hajm: {human_size(data['size'])}\n"
        f"• O'zgarish: {when}\n"
        f"• Rejim: {data['mode']}",
    )


@dp.message(Command("mk"))
async def cmd_mk(message: types.Message, command: CommandObject):
    if not await device_gate(message):
        return
    path = (command.args or "").strip()
    if not path:
        await notify(message, "Namuna: <code>/mk Hisobot/2026-11</code>")
        return
    data = await device_send(message, "mkdir", path=path)
    if data is None:
        return
    await notify(message, f"📁 Yaratildi: <code>{core.escape_html(data['path'])}</code>")


@dp.message(Command("write"))
async def cmd_write(message: types.Message, command: CommandObject):
    if not await device_gate(message):
        return
    path, newline, body = (command.args or "").partition("\n")
    path = path.strip()
    if not path or not newline:
        await notify(message, "Namuna:\n<code>/write eslatmalar.txt</code>\n"
                              "Ikkinchi qatordan boshlab fayl matnini yozing.")
        return
    data = await device_send(message, "write", path=path, text=body, timeout=devicehub.SLOW_TIMEOUT)
    if data is None:
        return
    await notify(message, f"✅ Yozildi: <code>{core.escape_html(data['path'])}</code> "
                          f"({human_size(data['bytes'])})")


async def move_like(message, command, kind):
    parts = path_args(command.args or "")
    if len(parts) < 2:
        await notify(message, f"Namuna: <code>/{kind} eski.txt Arxiv/eski.txt</code>")
        return
    data = await device_send(message, kind, source=parts[0], destination=parts[1],
                             timeout=devicehub.SLOW_TIMEOUT)
    if data is None:
        return
    icon = "🔀 Ko'chirildi" if kind == "mv" else "📋 Nusxa olindi"
    await notify(message, f"{icon}: <code>{core.escape_html(data['src'])}</code> → "
                          f"<code>{core.escape_html(data['dst'])}</code>"
                          + (f" ({human_size(data['bytes'])})" if "bytes" in data else ""))


@dp.message(Command("mv"))
async def cmd_mv(message: types.Message, command: CommandObject):
    if not await device_gate(message):
        return
    await move_like(message, command, "mv")


@dp.message(Command("cp"))
async def cmd_cp(message: types.Message, command: CommandObject):
    if not await device_gate(message):
        return
    await move_like(message, command, "cp")


@dp.message(Command("rm"))
async def cmd_rm(message: types.Message, command: CommandObject):
    if not await device_gate(message):
        return
    path = (command.args or "").strip()
    if not path:
        await notify(message, "Namuna: <code>/rm vaqtinchalik.txt</code>\n"
                              "⚠️ Faqat bitta FAYL o'chadi — katalog va * belgisi rad etiladi.")
        return
    data = await device_send(message, "rm", path=path)
    if data is None:
        return
    await notify(message, f"🗑 O'chirildi: <code>{core.escape_html(data['removed'])}</code> "
                          f"({human_size(data['size'])})")


@dp.message(Command("get"))
async def cmd_get(message: types.Message, command: CommandObject):
    if not await device_gate(message):
        return
    path = (command.args or "").strip()
    if not path:
        await notify(message, f"Namuna: <code>/get Hisobot.xlsx</code> "
                              f"(maksimal {human_size(devicehub.MAX_UPLOAD_BYTES)})")
        return
    data = await device_send(message, "get", path=path, timeout=devicehub.SLOW_TIMEOUT)
    if data is None:
        return
    try:
        sent = await message.answer_document(
            BufferedInputFile(base64.b64decode(data["b64"]), filename=base_name(data["path"])),
            caption=f"📥 {core.escape_html(data['path'])} ({human_size(data['size'])})",
        )
        core.store.track_msg(message.from_user.id, sent.message_id)
    except TelegramAPIError as error:
        await notify(message, f"⚠️ Fayl yuborilmadi: {str(error)[:150]}")


@dp.message(F.document, F.caption.regexp(r"(?i)^/put(\s|$)"))
async def cmd_put(message: types.Message):
    if not await device_gate(message):
        return
    parts = path_args(message.caption or "")
    if len(parts) < 2:
        await notify(message, "Faylni caption bilan yuboring: <code>/put Hisobot/aprel.pdf</code>")
        return
    if message.document.file_size and message.document.file_size > devicehub.MAX_UPLOAD_BYTES:
        await notify(message, f"⚠️ Fayl juda katta ({human_size(message.document.file_size)}), "
                              f"maksimal {human_size(devicehub.MAX_UPLOAD_BYTES)}.")
        return
    payload = await download_tg_file(message.document)
    data = await device_send(message, "put", path=parts[1],
                             b64=base64.b64encode(payload).decode("ascii"),
                             timeout=devicehub.SLOW_TIMEOUT)
    if data is None:
        return
    await notify(message, f"💾 Saqlandi: <code>{core.escape_html(data['path'])}</code> "
                          f"({human_size(data['bytes'])})")


# ------------------------------------------------------------------------ hujjatlar


@dp.message(F.document)
async def handle_document(message: types.Message):
    if not await preflight(message):
        return
    uid = message.from_user.id
    core.store.track_msg(uid, message.message_id)
    doc = message.document
    file_name = doc.file_name or "hujjat"
    mime_type = doc.mime_type or "application/octet-stream"

    if doc.file_size and doc.file_size > 20 * 1024 * 1024:
        await notify(message, "⚠️ Fayl hajmi juda katta (maksimal 20 MB).")
        return

    kind = take_pending(uid)
    label, template = ACTIONS.get(kind, ("📄 Hujjat tahlili", "Faylni o'qiing va asosiy mazmunini xulosa qilib bering."))
    instruction = message.caption or template.format(typ=f"hujjat ({file_name})")

    async with keep_typing(message.chat.id):
        wait = await message.reply(f"{label}: <b>{core.escape_html(file_name)}</b> o'rganilmoqda, kuting...")
        core.inflight[uid] = asyncio.current_task()
        try:
            data = await download_tg_file(doc)
            user = core.store.user(uid)
            if mime_type.startswith("text/") or file_name.lower().endswith((".txt", ".py", ".js", ".ts", ".html", ".css", ".json", ".md", ".csv")):
                try:
                    text_content = data.decode("utf-8")
                except UnicodeDecodeError:
                    text_content = data.decode("latin-1", errors="ignore")
                contents = f"Topshiriq: {instruction}\n\nFayl: {file_name}\n\n{text_content[:30000]}"
            else:
                api_mime = "application/pdf" if file_name.lower().endswith(".pdf") else mime_type
                contents = [
                    core.genai_types.Part.from_bytes(data=data, mime_type=api_mime),
                    f"Topshiriq: {instruction}\n\nFayl: {file_name}",
                ]
            answer, sources = await asyncio.to_thread(
                core.ask_once, model_of(user), contents, bool(user.get("search")), instruction_for(user)
            )
            answer = answer or "Hujjatdan ma'lumot topilmadi."
            core.store.add_message(uid, "user", f"[hujjat: {file_name}] {instruction}")
            core.store.add_message(uid, "model", answer)
            core.store.bump(uid, "doc")
            await wait.delete()
            await send_long(message, answer, uid, sources=sources)
        except Exception as error:
            logging.error("Hujjat tahlilida xatolik: %s", error)
            await safe_edit(wait, f"⚠️ Hujjatni o'qib bo'lmadi: {str(error)[:150]}")
        finally:
            core.inflight.pop(uid, None)


# --------------------------------------------------------------------------- ovoz


@dp.message(F.voice | F.audio)
async def handle_voice(message: types.Message):
    if not await preflight(message):
        return
    uid = message.from_user.id
    core.store.track_msg(uid, message.message_id)
    kind = take_pending(uid)
    _, template = ACTIONS.get(kind, ("🎤 Ovoz", "Foydalanuvchi ovozli xabar yubordi. Matnni tushuning va aniq, lo'nda javob bering."))
    instruction = message.caption or template.format(typ="ovozli xabar")

    async with keep_typing(message.chat.id, ChatAction.RECORD_VOICE):
        try:
            data = await download_tg_file(message.voice or message.audio)
        except Exception as error:
            logging.error("Ovoz yuklashda xato: %s", error)
            await notify(message, f"⚠️ Ovozni yuklab bo'lmadi: {str(error)[:120]}")
            return
        mime_type = "audio/ogg" if message.voice else (message.audio.mime_type or "audio/mpeg")
        user = core.store.user(uid)
        contents = [
            core.genai_types.Part.from_bytes(data=data, mime_type=mime_type),
            f"Topshiriq: {instruction}",
        ]
        core.inflight[uid] = asyncio.current_task()
        answer = None
        try:
            answer, sources = await asyncio.to_thread(
                core.ask_once, model_of(user), contents, bool(user.get("search")), instruction_for(user)
            )
            answer = answer or "Ovozli xabaringizni tushuna olmadim."
            core.store.add_message(uid, "user", f"[ovozli xabar] {instruction}")
            core.store.add_message(uid, "model", answer)
            core.store.bump(uid, "voice")
            await send_long(message, answer, uid, sources=sources)
        except Exception as error:
            logging.error("Ovozli xabarda xatolik: %s", error)
            await notify(message, f"⚠️ Ovozni tahlil qilib bo'lmadi: {str(error)[:150]}")
        finally:
            core.inflight.pop(uid, None)

    if answer and user.get("voice"):
        await send_voice(message, answer)


# --------------------------------------------------------------------------- rasm


@dp.message(F.photo)
async def handle_photo(message: types.Message):
    if not await preflight(message):
        return
    uid = message.from_user.id
    core.store.track_msg(uid, message.message_id)
    kind = take_pending(uid)
    if kind == "edit_image":
        instruction = pending_edit.pop(uid, None) or (message.caption or "").strip()
        if not instruction:
            await notify(message, "🪄 Bu rasmni qanday o'zgartirishni ham yozing: <code>/edit fonni almashtir</code>")
            return
        try:
            data = await download_tg_file(message.photo[-1])
        except Exception as error:
            await notify(message, f"⚠️ Rasmni yuklab bo'lmadi: {str(error)[:120]}")
            return
        await run_edit(message, instruction, data)
        return
    label, template = ACTIONS.get(kind, ("🖼️ Rasm tahlili", "Ushbu rasmda nima tasvirlangan? Batafsil va aniq tushuntiring."))
    instruction = message.caption or template.format(typ="rasm")

    async with keep_typing(message.chat.id):
        wait = await message.reply(f"{label} — kuting...")
        try:
            data = await download_tg_file(message.photo[-1])
        except Exception as error:
            logging.error("Rasm yuklashda xato: %s", error)
            await safe_edit(wait, f"⚠️ Rasmni yuklab bo'lmadi: {str(error)[:120]}")
            return
        user = core.store.user(uid)
        contents = [
            core.genai_types.Part.from_bytes(data=data, mime_type="image/jpeg"),
            instruction,
        ]
        core.inflight[uid] = asyncio.current_task()
        try:
            answer, sources = await asyncio.to_thread(
                core.ask_once, model_of(user), contents, bool(user.get("search")), instruction_for(user)
            )
            answer = answer or "Rasm bo'yicha ma'lumot topilmadi."
            core.store.add_message(uid, "user", f"[rasm] {instruction}")
            core.store.add_message(uid, "model", answer)
            core.store.bump(uid, "photo")
            await wait.delete()
            await send_long(message, answer, uid, sources=sources)
        except Exception as error:
            logging.error("Rasm tahlilida xatolik: %s", error)
            await safe_edit(wait, f"⚠️ Rasmni tahlil qilib bo'lmadi: {str(error)[:150]}")
        finally:
            core.inflight.pop(uid, None)


# ----------------------------------------------------- kontakt va foydalanuvchilar paneli


def ago(timestamp) -> str:
    if not timestamp:
        return "—"
    delta = max(0, time.time() - timestamp)
    if delta < 90:
        return "hozir"
    if delta < 3600:
        return f"{int(delta // 60)} daqiqa oldin"
    if delta < 86400:
        return f"{int(delta // 3600)} soat oldin"
    return f"{int(delta // 86400)} kun oldin"


def display_name(user: dict) -> str:
    return user.get("first_name") or (f"@{user['username']}" if user.get("username") else f"foydalanuvchi {user['id']}")


def ban_label(user: dict) -> str:
    """Ban holatini matn ko'rinishida qaytaradi: doimiy yoki qancha vaqt qolgani."""
    if not user.get("banned"):
        return "yo'q"
    expires = user.get("ban_expires")
    if not expires:
        return "doimiy"
    return f"vaqtinchalik · {core.human_span(max(0, expires - time.time()))} qoldi"


def invite_link(referrer_id: int) -> str:
    return f"{BOT_URL}?start=ref{referrer_id}"


async def deliver(target_id: int, text: str) -> bool:
    """Matnni (markdown→HTML) foydalanuvchining shaxsiy chatiga yuboradi."""
    chunks = core.html_chunks(text)
    try:
        for chunk in chunks:
            await bot.send_message(chat_id=target_id, text=chunk, parse_mode="HTML")
        return True
    except TelegramAPIError:
        pass
    try:
        for chunk in chunks:
            await bot.send_message(chat_id=target_id, text=core.strip_markdown(chunk)[:4000])
        return True
    except TelegramAPIError:
        return False


async def add_person(origin, target_id: int, referrer_id: int):
    """Kontakt orqali qo'shilgan odamni bazaga yozadi va unga xush kelibsiz yuboradi."""
    core.store.touch_user(target_id)
    core.store.set_added_by(target_id, referrer_id)
    referrer = core.store.user(referrer_id)
    ref_name = display_name(referrer)
    hello = (
        f"Salom! 👋 Sizni **{ref_name}** ushbu botga taklif qildi.\n\n"
        "Men **omini AI** — aqlli yordamchi. Savolingizni yozing, rasm/PDF/ovoz yuboring yoki "
        "`/image` bilan rasm chizdiring.\n\n**/start** deb yozib, menyuni oching 👉"
    )
    delivered = await deliver(target_id, hello)
    if delivered:
        await notify(
            origin,
            f"✅ <code>{target_id}</code> ro'yxatga qo'shildi va unga xush kelibsiz xabari yuborildi.",
        )
    else:
        await notify(
            origin,
            f"👤 <code>{target_id}</code> ro'yxatga qo'shildi, lekin u hali bot bilan suhbatlashmagan — "
            f"xabar yetkazib bo'lmadi.\nUnga shu havolani yuboring: <a href=\"{invite_link(referrer_id)}\">Botni ochish</a>",
        )


@dp.message(Command("add"))
async def cmd_add(message: types.Message, command: CommandObject):
    if not await preflight(message):
        return
    arg = (command.args or "").strip().lstrip("@")
    if arg.isdigit():
        await add_person(message, int(arg), message.from_user.id)
        return
    pending_action[message.from_user.id] = ("add_contact", asyncio.get_running_loop().time() + 600)
    await notify(
        message,
        "👤 Endi <b>kontakt</b> yuboring (xabar yozish maydonida 📎 → \"Kontakt\") — uni ro'yxatga qo'shaman.\n\n"
        "Yoki to'g'ridan-to'g'ri ID bilan: <code>/add 123456789</code>",
    )


@dp.message(F.contact)
async def handle_contact(message: types.Message):
    if not await preflight(message):
        return
    uid = message.from_user.id
    core.store.track_msg(uid, message.message_id)
    contact = message.contact
    name = " ".join(part for part in [contact.first_name, contact.last_name] if part) or "Noma'lum"
    lines = [
        "📇 <b>Yuborilgan kontakt</b>\n",
        f"👤 Ism: <b>{core.escape_html(name)}</b>",
        f"📞 Telefon: <code>{core.escape_html(contact.phone_number or '—')}</code>",
    ]
    if contact.user_id:
        lines.append(f"🆔 Telegram ID: <code>{contact.user_id}</code>")
        known = core.store.user(contact.user_id)
        if known.get("username"):
            lines.append(f"💬 Username: @{core.escape_html(known['username'])}")
    else:
        lines.append("🆔 Bu raqam Telegram'da ro'yxatdan o'tmagan (ID yo'q).")

    kind = take_pending(uid)
    if kind == "add_contact" and contact.user_id:
        await notify(message, "\n".join(lines))
        await add_person(message, contact.user_id, uid)
        return
    if kind == "add_contact":
        await notify(message, "\n".join(lines) + "\n\n⚠️ ID yo'qligi uchun qo'shib bo'lmadi.")
        return
    await notify(message, "\n".join(lines) + "\n\nQo'shish uchun avval <code>/add</code> deb yozing, keyin kontakt yuboring.")


def users_keyboard(rows: list, total: int, page: int) -> InlineKeyboardMarkup:
    rows_kb = [[btn(f"✉️ {display_name(row)[:28]}", data=f"dm:{row['id']}")] for row in rows]
    nav = []
    if page > 0:
        nav.append(btn("◀️ Oldingi", data=f"users:{page - 1}"))
    if (page + 1) * 8 < total:
        nav.append(btn("Keyingi ▶️", data=f"users:{page + 1}"))
    if nav:
        rows_kb.append(nav)
    rows_kb.append([btn("🔎 Qidiruv", url=command_link("/find ")), btn("⬅️ Menyu", data="btn_back_main")])
    return InlineKeyboardMarkup(inline_keyboard=rows_kb)


def users_panel_text(rows: list, total: int, page: int, search: str) -> str:
    header = f"👥 <b>Foydalanuvchilar: {total} ta</b>" + (f" · qidiruv: <code>{core.escape_html(search)}</code>" if search else "")
    header += f" · sahifa {page + 1}\n\n"
    if not rows:
        return header + "Hech kim topilmadi."
    lines = []
    for index, row in enumerate(rows, start=page * 8 + 1):
        flags = []
        if row.get("banned"):
            flags.append(f"⛔ {ban_label(row)}")
        if row.get("strikes"):
            flags.append(f"⚠️ {row['strikes']} ogohlantirish")
        if row.get("added_by"):
            flags.append("👥 taklif")
        lines.append(
            f"{index}. 👤 <b>{core.escape_html(display_name(row))}</b>"
            + (f" @{core.escape_html(row['username'])}" if row.get("username") else "")
            + f" · <code>{row['id']}</code>\n"
            f"    🧠 {row.get('requests', 0)} so'rov · 🕒 {ago(row.get('last_seen'))}"
            + (f" · {' '.join(flags)}" if flags else "")
        )
    return header + "\n".join(lines) + "\n\n✉️ tugmasi — o'sha odamga xabar yozish."


async def show_users_panel(target, page: int = 0, search: str = None):
    total, rows = core.store.users_page(offset=page * 8, limit=8, search=search)
    uid = target.from_user.id
    if search is not None:
        panel_search[uid] = search
    text = users_panel_text(rows, total, page, panel_search.get(uid))
    keyboard = users_keyboard(rows, total, page)
    return await notify(target, text, markup=keyboard, user_id=uid)


@dp.message(Command("users"))
@dp.message(Command("contacts"))
async def cmd_users(message: types.Message):
    if not is_admin(message.from_user.id):
        await notify(message, "🔒 Bu panel faqat admin uchun.")
        return
    await show_users_panel(message)


@dp.message(Command("find"))
async def cmd_find(message: types.Message, command: CommandObject):
    if not is_admin(message.from_user.id):
        await notify(message, "🔒 Qidiruv faqat admin uchun.")
        return
    term = (command.args or "").strip()
    if not term:
        await notify(message, "🔎 Namuna: <code>/find Ali</code> yoki <code>/find 869201818</code>")
        return
    await show_users_panel(message, 0, term)


@dp.callback_query(F.data.startswith("users:"))
async def cb_users_page(callback: types.CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Faqat admin", show_alert=True)
        return
    page = callback.data.split(":", 1)[1]
    await show_users_panel(callback.message, int(page or 0))
    await callback.answer()


@dp.callback_query(F.data.startswith("dm:"))
async def cb_dm(callback: types.CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Faqat admin", show_alert=True)
        return
    target = callback.data.split(":", 1)[1]
    if not target.lstrip("-").isdigit():
        await callback.answer("Noto'g'ri ID")
        return
    target_id = int(target)
    pending_dm[callback.from_user.id] = target_id
    core.store.touch_user(target_id)
    name = display_name(core.store.user(target_id))
    await callback.answer(f"✉️ {name}ga yozish: endi matn yuboring")
    await notify(
        callback.message,
        f"✉️ <b>{core.escape_html(name)}</b> (<code>{target_id}</code>) ga xabar yozish rejimi.\n"
        "Oddiy matn yuboring — jo'nataman. Bekor qilish: <code>/cancel</code>",
    )


@dp.message(Command("dm"))
async def cmd_dm_direct(message: types.Message, command: CommandObject):
    if not is_admin(message.from_user.id):
        await notify(message, "🔒 Faqat admin.")
        return
    parts = (command.args or "").split(maxsplit=1)
    if len(parts) < 2 or not parts[0].lstrip("-").isdigit():
        await notify(message, "Namuna: <code>/dm 123456789 Salom, yangi funksiya chiqdi!</code>")
        return
    target_id, text = int(parts[0]), parts[1]
    ok = await deliver(target_id, text)
    await notify(message, f"✅ Yetkazildi (<code>{target_id}</code>)" if ok else f"❌ <code>{target_id}</code> ga yuborib bo'lmadi — botni boshlamagan.")


@dp.message(Command("cancel"))
async def cmd_cancel(message: types.Message):
    uid = message.from_user.id
    cleared = pending_dm.pop(uid, None) is not None
    pending_action.pop(uid, None)
    pending_edit.pop(uid, None)
    core.store.track_msg(uid, message.message_id)
    await notify(message, "🚫 Bekor qilindi. Oddiy suhbat rejimi." if cleared else "ℹ️ Bekor qilinadigan holat yo'q edi.")


# ---------------------------------------------------------------------- matn suhbati


@dp.message(F.sticker | F.video | F.video_note | F.animation | F.location)
async def handle_unsupported_media(message: types.Message):
    if not await preflight(message):
        return
    await notify(
        message,
        "🤖 Bu turdagi xabar hozircha qo'llab-quvvatlanmaydi.\n\n"
        "Yuborish mumkin: 🖼️ rasm, 📄 PDF/TXT/kod fayli, 🎤 ovozli xabar yoki oddiy 💬 matn.",
    )


@dp.message(F.text, ~F.text.startswith("/"))
async def ai_chat(message: types.Message):
    admin_target = pending_dm.get(message.from_user.id)
    if admin_target and is_admin(message.from_user.id):
        pending_dm.pop(message.from_user.id, None)
        delivered = await deliver(admin_target, message.text)
        target = core.store.user(admin_target)
        status = "✅ Yetkazildi" if delivered else "❌ Yetkazib bo'lmadi (odam botni boshlamagan)"
        await notify(
            message,
            f"{status}: <b>{core.escape_html(display_name(target))}</b> (<code>{admin_target}</code>)\n\n"
            f"Yuborilgan xabar:\n<i>{core.escape_html(message.text[:300])}</i>",
        )
        return
    if not await preflight(message):
        return
    uid = message.from_user.id
    core.store.track_msg(uid, message.message_id)

    kind = take_pending(uid)
    prompt = message.text
    if kind:
        _, template = ACTIONS[kind]
        prompt = f"{template.format(typ='matn')}\n\nMatn:\n{message.text[:12000]}"

    if core.lock_for(uid).locked():
        await notify(message, "⏳ Oldingi so'rov hali ishlayapti. Kuting yoki <code>/stop</code> deb yuboring.")
        return

    async with core.lock_for(uid):
        core.inflight[uid] = asyncio.current_task()
        try:
            await ask_ai(message, prompt, uid)
        except asyncio.CancelledError:
            logging.info("Foydalanuvchi javobni bekor qildi: %s", uid)
            return
        except Exception as error:
            logging.error("AI javobida xatolik: %s", error)
            await notify(message, f"⚠️ Xatolik: {str(error)[:180]}")
        finally:
            core.inflight.pop(uid, None)


# ------------------------------------------------------------------------ loyihalar


@dp.message(Command("sites"))
async def cmd_sites(message: types.Message):
    if not await preflight(message):
        return
    await send_sites(message.answer)


@dp.callback_query(F.data == "btn_sites")
async def cb_sites(callback: types.CallbackQuery):
    await send_sites(callback.message.answer)
    await callback.answer()


async def send_sites(sender):
    text = (
        "🌐 <b>Muslimbekning loyihalari</b>\n\n"
        "• 🤖 <b>omini AI Bot</b> — aynan shu Telegram AI yordamchisi\n"
        "• 🏦 <b>Digital Bank</b> — zamonaviy landing page\n"
        "• 🎮 <b>Cyberdrift</b> — veb o'yin\n"
        "• 🏠 <b>3D House</b> — interaktiv 3D arxitektura\n"
        "• ⚡ <b>Chrome & Web Apps</b> — foydali veb-ilovalar\n\n"
        "Barchasi GitHub'da 👇"
    )
    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [btn("🔗 GitHub profil", url="https://github.com/imuz3003-dotcom")],
            [btn("🏦 Digital Bank", url="https://github.com/imuz3003-dotcom/digitalbank-landing-page-master"), btn("🎮 Cyberdrift", url="https://github.com/imuz3003-dotcom")],
            [btn("⬅️ Menyu", data="btn_back_main")],
        ]
    )
    await sender(text, reply_markup=keyboard, parse_mode="HTML", link_preview_options=types.LinkPreviewOptions(is_disabled=True))


# ------------------------------------------------------------------------ admin


@dp.message(Command("stats"))
async def admin_stats(message: types.Message):
    if not is_admin(message.from_user.id):
        await notify(message, "🔒 Bu buyruq faqat admin uchun.")
        return
    data = core.store.stats()
    uptime = round((datetime.now(timezone.utc) - BOOT_TIME).total_seconds() / 3600, 1)
    top = "\n".join(f"{i}. <code>{uid}</code> — {count}" for i, (uid, count) in enumerate(data["top"], 1)) or "—"
    text = (
        "📊 <b>Bot statistikasi</b>\n\n"
        f"👥 Jami foydalanuvchi: <b>{data['users']}</b>\n"
        f"🟢 Bugungi faol: <b>{data['active_today']}</b>\n"
        f"🧠 Bugungi so'rovlar: <b>{data['requests_today']}</b>\n"
        f"💾 Saqlangan xabar: <b>{data['stored_messages']}</b>\n"
        f"⏱️ Up-time: <b>{uptime} soat</b>\n"
        f"⚙️ Model: <code>{core.escape_html(model_of(core.store.user(ADMIN_ID)))}</code>\n\n"
        f"🏆 Eng ko'p so'rov yuborganlar:\n{top}"
    )
    await notify(message, text)


@dp.message(Command("broadcast"))
async def admin_broadcast(message: types.Message, command: CommandObject):
    if not is_admin(message.from_user.id):
        await notify(message, "🔒 Bu buyruq faqat admin uchun.")
        return
    text = (command.args or message.text.partition(" ")[2] or "").strip()
    if not text:
        await notify(message, "⚠️ Matn kerak: <code>/broadcast Yangi funksiya qo'shildi!</code>")
        return
    targets = core.store.all_users()
    info = await message.reply(f"📢 {len(targets)} ta foydalanuvchiga yuborilmoqda...")
    sent, failed = 0, 0
    html = core.md_to_html(text)
    for uid in targets:
        try:
            try:
                await bot.send_message(chat_id=uid, text=html, parse_mode="HTML")
            except TelegramAPIError:
                await bot.send_message(chat_id=uid, text=core.strip_markdown(text))
            sent += 1
        except TelegramAPIError:
            failed += 1
        await asyncio.sleep(0.05)
    await safe_edit(info, f"✅ Yuborildi: <b>{sent}</b> · ❌ Yetmadi: <b>{failed}</b>")


@dp.message(Command("ban"))
async def admin_ban(message: types.Message, command: CommandObject):
    if not is_admin(message.from_user.id):
        return
    args = (command.args or "").split()
    if not args or not args[0].lstrip("-").isdigit():
        await notify(message, "Namuna: <code>/ban 123456789</code> yoki <code>/ban 123456789 24</code>")
        return
    uid = int(args[0])
    hours = None
    if len(args) > 1 and args[1].isdigit():
        hours = float(args[1])
    core.store.ban_user(uid, hours=hours)
    core.reset_session(uid)
    if hours:
        await notify(message, f"⛔ <code>{uid}</code> {core.human_span(hours * 3600)}ga bloklandi (avtomatik ochiladi).")
    else:
        await notify(message, f"⛔ <code>{uid}</code> doimiy bloklandi.")


@dp.message(Command("unban"))
async def admin_unban(message: types.Message, command: CommandObject):
    if not is_admin(message.from_user.id):
        return
    uid = (command.args or "").strip()
    if not uid.lstrip("-").isdigit():
        await notify(message, "Namuna: <code>/unban 123456789</code>")
        return
    core.store.unban(int(uid))
    await notify(message, f"✅ <code>{uid}</code> blokdan chiqarildi, ogohlantirishlar ham tozalandi.")


@dp.message(Command("user"))
async def admin_user(message: types.Message, command: CommandObject):
    if not is_admin(message.from_user.id):
        return
    uid = (command.args or "").strip()
    if not uid.lstrip("-").isdigit():
        await notify(message, "Namuna: <code>/user 123456789</code>")
        return
    uid = int(uid)
    user = core.store.user(uid)
    text = (
        f"👤 <code>{uid}</code>\n"
        f"Username: @{core.escape_html(user.get('username') or '—')}\n"
        f"Ism: {core.escape_html(user.get('first_name') or '—')}\n"
        f"Rejim: {user.get('persona')} · Model: {model_of(user)}\n"
        f"Ovoz: {user.get('voice')} · Qidiruv: {user.get('search')} · Ban: {ban_label(user)}\n"
        f"Haqorat zarbalari: {core.store.strikes(uid)}\n"
        f"Keldi: {ago(user.get('created_at'))} · Oxirgi: {ago(user.get('last_seen'))}\n"
        + (f"Taklif qildi: <code>{user.get('added_by')}</code>\n" if user.get("added_by") else "")
        + f"Bugungi so'rov: {core.store.today_count(uid)} · Jami: {core.store.total_requests(uid)}\n"
        f"Suhbatda saqlangan xabar: {len(core.store.history(uid, 200))}"
    )
    await notify(message, text)


# Noma'lum buyruq — ENGIN (oxirida) qo'yiladi. aiogram handlerlarni ro'yxatga
# olingan tartibida tekshiradi: shu sababli oddiy matn handleri (ai_chat) endi
# "/" bilan boshlanadigan xabarlarni olmaydi, bu yer esa faqat yuqoridagi
# Command(...) larning hech biriga tushmagan buyruqlarni ushlaydi.
@dp.message(F.text.startswith("/"))
async def cmd_unknown(message: types.Message):
    await notify(message, "🤔 Bunday buyruq yo'q. <code>/help</code> bilan ro'yxatni ko'ring.")


@dp.error()
async def on_error(event):
    logging.exception("Noma'lum xato: %s", event.exception)
    update = event.update
    if update is None:
        return True
    query = update.callback_query
    message = (query.message if query else None) or update.message or update.edited_message
    user = (query.from_user if query else None) or (message.from_user if message else None)
    if message and user and is_admin(user.id):
        try:
            await notify(message, f"⚠️ Ichki xato: {str(event.exception)[:150]}")
        except TelegramAPIError:
            pass
    return True


# --------------------------------------------------------------------- ishga tushirish


BOOT_TIME = datetime.now(timezone.utc)
WEBHOOK_SECRET = (os.getenv("WEBHOOK_SECRET") or "").strip()
PUBLIC_URL = (os.getenv("RENDER_EXTERNAL_URL") or os.getenv("PUBLIC_URL")
              or "https://omini-ai-bot.onrender.com").rstrip("/")
USER_COMMANDS = [
    ("start", "Botni boshlash va menyuni ko'rsatish"),
    ("help", "Barcha imkoniyatlar va buyruqlar"),
    ("new", "Suhbatni va xabarlarni tozalash"),
    ("image", "AI rasm chizish: /image matn --ar 16:9"),
    ("edit", "Rasmni matn bilan tahrirlash: /edit fonni almashtir"),
    ("summarize", "Fayl yoki matnning xulossasi"),
    ("translate", "Fayl, rasm yoki matnni tarjima qilish"),
    ("mode", "Javob rejimini tanlash"),
    ("model", "AI modelni tanlash"),
    ("search", "Web-qidiruvni yoqish/o'chirish"),
    ("voice", "Ovozli javobni yoqish/o'chirish"),
    ("settings", "Sozlamalar paneli"),
    ("remember", "Botga doimiy ma'lumot eslatish"),
    ("notes", "Eslatmalarimni ko'rish"),
    ("add", "Kontakt yoki ID bilan odam qo'shish"),
    ("pair", "Qurilmani ulash: /pair 483920"),
    ("device", "Qurilmalarim va joriy katalog"),
    ("ls", "Qurilmadagi papkani ko'rish"),
    ("cd", "Qurilmada katalogni almashtirish"),
    ("cat", "Fayl matnini o'qish"),
    ("get", "Faylni Telegramga yuborish"),
    ("put", "Faylni qurilmaga saqlash (caption: /put yo'l)"),
    ("rm", "Bitta faylni o'chirish"),
    ("cancel", "Joriy rejimni bekor qilish"),
    ("stop", "Joriy javobni bekor qilish"),
    ("pin", "PIN-kodni almashtirish"),
    ("sites", "Dasturchi loyihalari"),
]


async def setup_menus():
    global BOT_ID, BOT_URL
    me = await bot.get_me()
    BOT_ID = me.id
    BOT_URL = f"https://t.me/{me.username}" if me.username else "https://t.me"
    await bot.set_my_commands([types.BotCommand(command=c, description=d) for c, d in USER_COMMANDS])
    await bot.set_my_commands(
        [
            types.BotCommand(command="stats", description="Bot statistikasi"),
            types.BotCommand(command="broadcast", description="Barchaga xabar yuborish"),
            types.BotCommand(command="ban", description="Foydalanuvchini bloklash"),
            types.BotCommand(command="unban", description="Blokdan chiqarish"),
            types.BotCommand(command="user", description="Bitta foydalanuvchini ko'rish"),
            types.BotCommand(command="users", description="Foydalanuvchilar paneli (ism bilan)"),
            types.BotCommand(command="find", description="Ism/username/ID bo'yicha qidirish"),
            types.BotCommand(command="dm", description="Muayyan odamga xabar yuborish"),
            types.BotCommand(command="pinreset", description="Foydalanuvchi PIN'ini o'chirish"),
        ],
        scope=types.BotCommandScopeChat(chat_id=ADMIN_ID),
    )


async def handle_ping(request):
    return web.Response(text="omini AI bot is running 24/7")


async def handle_health(request):
    data = core.store.stats()
    data.update(model=core.MODEL_NAME, uptime_s=round((datetime.now(timezone.utc) - BOOT_TIME).total_seconds()), status="ok")
    return web.json_response(data)


_BACKGROUND_TASKS = []


async def keepalive_loop():
    """Render instaniyasini uxlatmaslik uchun o'z /health'imizni shurillaymiz.

    Tashqi manzil (RENDER_EXTERNAL_URL) router orqali o'tadi — Render
    faollikni shu kiruvchi so'rovlar bilan o'lchaydi.
    """
    base = PUBLIC_URL or f"http://127.0.0.1:{os.environ.get('PORT', '8080')}"

    async def fetch(url):
        async with ClientSession(timeout=ClientTimeout(total=30)) as session:
            async with session.get(url) as resp:
                await resp.read()

    await keepalive.ping_loop(base.rstrip("/") + "/health", asyncio.sleep, fetch)


async def start_web_server():
    app = web.Application()
    app["hub"] = HUB
    app.router.add_get("/", handle_ping)
    app.router.add_get("/health", handle_health)
    app.router.add_get("/device/register", devicehub.handle_register)
    app.router.add_get("/device/ws", devicehub.handle_ws)
    if WEBHOOK_SECRET:
        receiver = webhook.Receiver(WEBHOOK_SECRET, feed_webhook_update)
        app["webhook"] = receiver
        app.router.add_post("/telegram/webhook", receiver.handle)
    port = int(os.environ.get("PORT", "8080"))
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", port).start()
    print(f">> Web server {port} da ishga tushdi (/health, /device/register, /device/ws mavjud).")


async def feed_webhook_update(payload):
    """Webhook'da kelgan update JSON'ini polling'dagiga bir xil yetkazadi."""
    await dp.feed_update(bot, types.Update.model_validate(payload, context={"bot": bot}))


async def start_updates(bot_obj=None, dispatcher=None, secret=None, base_url=None):
    """`WEBHOOK_SECRET` bo'lsa webhook, bo'lmasa polling — ikkalasi birga emas."""
    target_bot = bot_obj or bot
    target_dp = dispatcher or dp
    secret = WEBHOOK_SECRET if secret is None else secret
    base = (PUBLIC_URL if base_url is None else base_url).rstrip("/")
    if secret:
        await target_bot.set_webhook(url=f"{base}/telegram/webhook", secret_token=secret,
                                     drop_pending_updates=False)
        print(f">> Webhook rejimi: {base}/telegram/webhook (polling yoqilmaydi).")
        # `start_polling`ning o'rnini bosadigan to'sin: bu bo'lmasa `main()` tugab,
        # protsess chiqib ketadi va Render «Application exited early» beradi.
        await asyncio.Event().wait()
    else:
        await target_bot.delete_webhook()
        print(">> Webhook kaliti yo'q — polling rejimida.")
        await target_dp.start_polling(target_bot)


async def main():
    core.setup_logging()
    try:
        await setup_menus()
    except TelegramAPIError as error:
        logging.warning("Menyu buyruqlari o'rnatilmadi: %s", error)
    if not await pin_bootstrap():
        logging.warning("PIN gate holati tekshirilmadi yoki o'chiq.")
    print(">> omini AI bot ishga tushdi!")
    await start_web_server()
    _BACKGROUND_TASKS.append(asyncio.create_task(keepalive_loop()))
    await start_updates()


if __name__ == "__main__":
    asyncio.run(main())
