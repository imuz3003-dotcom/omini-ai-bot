## 1. Yondashuv

Loyihada maxsus exception kutubxonasi yo'q; Python standart `Exception` / `ValueError` / `RuntimeError` bilan birga o'zining `ImageQuotaError` sentinel-xatosi ishlatiladi. Xatoliklar asosan `try/except` bloklari orqali ushlanadi, `logging.warning` / `logging.error` yoki `logging.exception` orqali logga yoziladi va foydalanuvchiga Telegram xabari orqali bildiriladi. aiogramning global error handleri (`@dp.error()`) noma'lum xatolarni tutadi.

## 2. Asosiy fayllar

- `botcore.py` — yadro moduli: konfiguratciya validatsiyasi, `ImageQuotaError`, Gemini rasm generatsiya loop-i, TTS wrapper-lari.
- `bot.py` — handlerlar: har bir Telegram API chaqiruvi atrofida `try/except TelegramAPIError`, umumiy `@dp.error()` catch-all handler.
- `render_check.py` — deploy tekshiruv quroli: `urllib.error.HTTPError` va `Exception` ni matn qilib qaytaradi.

## 3. Arxitektura va konventsiyalar

### 3.1 Sentinel exception — `ImageQuotaError`

```python
class ImageQuotaError(Exception):
    pass  # botcore.py ~940 chizig'ida
```

Gemini rasm modeli 429/quota/billing/xato qaytarganda `ImageQuotaError` ko'tariladi va `bot.py` da:

```python
except core.ImageQuotaError as error:
    logging.warning("Gemini rasm modeli o'chirildi: %s", error)
    IMAGE_MODEL = None
```

bu esa rasm modelini vaqtincha o'chiradi. Shu sababli `ImageQuotaError` — kvota tugaganligini aniqlash uchun yaratilgan sentinel xato.

### 3.2 Konfiguratsiya xatolari

Modul yuklanganda `.env` dan `BOT_TOKEN` va `GEMINI_API_KEY` o'qiladi; bo'sh bo'lsa:

```python
raise ValueError("BOT_TOKEN yoki GEMINI_API_KEY topilmadi! .env faylini tekshiring.")
```

Bu dastur ishga tushmasligini ta'minlaydi (startup invariant).

### 3.3 Telegram API xatolari — `TelegramAPIError`

`bot.py` da deyarli har bir Telegram API chaqiruvi (`send_message`, `edit_message_text`, `answer_callback_query`, `send_photo`, `send_voice`, `delete_message`...) `try/except TelegramAPIError` ichida. Agar Telegram javob bermasa yoki bloklangan bo'lsa, operatsiya sokin o'tkazib yuboriladi — bu `safe_edit` helper funksiyasida ham takrorlanadi.

### 3.4 Fallback rejimi

Ko'plab jarayonlarda bir nechta model yoki URL orqali fallback amalga oshiriladi:

- **Web-search**: `web_search_all_models` har bir modelni sinab ko'radi, so'ng `last_error` ni `raise` qiladi.
- **TTS tarjima**: `errors` ro'yxatiga to'planadi, oxirida `RuntimeError("; ".join(errors))` ko'tariladi.
- **Rasm generatsiya**: `IMAGE_MODEL` va `IMAGE_MODEL_FALLBACK` orasida aylanadi; quota xatosi `ImageQuotaError` ga o'giriladi.

### 3.5 Global catch-all handler

`bot.py` da:

```python
@dp.error()
async def on_error(event):
    logging.exception("Noma'lum xato: %s", event.exception)
    update = event.update
    if update is None:
        return True
    query = update.callback_query
    message = (query.message if query else None) or update.message or update.edited_message
    user = (query.from_user if query else None) or (message.from_user if message if message else None)
    if message and user and is_admin(user.id):
        try:
            await notify(message, f"⚠️ Ichki xato: {str(event.exception)[:150]}")
        except TelegramAPIError:
            pass
    return True
```

Bu handler barcha yetmagan exceptionlarni ushlab, faqat admin foydalanuvchiga xabar yuboradi va `return True` bilan event bubbling-ni to'xtatadi.

### 3.6 Sessiya va web-search retry

Sessiya ochishda:

```python
try:
    session = aiohttp.ClientSession(...)
except Exception as error:
    logging.warning("Sessiyada web-search xatosi, o'chirilib qayta uriladi: %s", error)
    session = None
```

Xato `raise` qilinmaydi — sessiya mavjud bo'lmasa web-search funksiyalari sokin o'tkazib yuboriladi.

## 4. Qoidalar va cheklovlar

- **Telegram API chaqiruvlari** har doim `try/except TelegramAPIError` ichida joylashgan; agar Telegram javob bermasa, operatsiya sokin o'tkazib yuboriladi va foydalanuvchiga xabar yuborilmaydi (yoki `safe_edit` orqali sokin edit qilinadi).
- **Konfiguratsion kalitlar** (`BOT_TOKEN`, `GEMINI_API_KEY`) modul import paytida tekshiriladi va bo'sh bo'lsa `ValueError` ko'tariladi — bu startup invariant.
- **Kvota xatolari** Gemini rasm generatsiyasida `ImageQuotaError` sentinel exception ga o'giriladi va handler tomonidan `IMAGE_MODEL = None` qilib vaqtincha o'chiriladi.
- **Umumiy xatolar** `logging.warning` / `logging.error` darajalarida yoziladi; uncaught exception lar `@dp.error()` orqali `logging.exception` bilan stack trace bilan logga yoziladi.
- **Foydalanuvchiga xabar** formatlari konsistent: `f"⚠️ {xato haqida} ({str(error)[:N]})"` — uzunlik cheklangan (120–180 belgigacha).
- **Migratsiya kodida** (`Store._migrate_legacy_users`) eski JSON faylni o'qishda `except Exception` ishlatiladi va xato sokin e'tiborsiz qoldiriladi — bu maqsadli xavfsiz migratsiya strategiyasi.
- **`except Exception` keng catch** ko'p joylarda ishlatilgan (TTS, rasm, hujjat tahlili, AI javob); bu xatoliklarning aniq turini aniqlashni qiyinlashtiradi, ammo hozircha barcha operatsiyalarni botdan tushib ketishdan saqlaydi.

## 5. Xulosa

Xato boshqarish uchun markaziy framework yo'q; loyiha quyidagilarga tayanadi: aiogramning `TelegramAPIError`, Python standart exception lari, o'z `ImageQuotaError` sentineli va `@dp.error()` catch-all middleware. Har bir Telegram API chaqiruvi alohida ushlanadi, kvota xatolari maxsus signal sifatida ishlatiladi, qolgan xatolar logga yozilib, foydalanuvchiga sokin xabar beriladi.