## Tavsif

`omini AI` Telegram boti konfiguratsiyasi `python-dotenv` kutubxonasi orqali `.env` fayldan o'qiladi va barcha sozlamalar faqat atrof-muhit o'zgaruvchilari (environment variables) orqali boshqariladi. Hech qanday JSON/YAML/TOML konfiguratsiya fayli yoki Python-da hard-coded sozlamalar mavjud emas — barcha qiymatlar `botcore.py` da `os.getenv(...)` bilan yuklanadi.

## Asosiy arxitektura

1. **Yuklash tartibi.** `botcore.py` moduli import qilinishi bilan `load_dotenv()` chaqiriladi (`from dotenv import load_dotenv; load_dotenv()`), shundan so'ng barcha `os.getenv(...)` chaqiruvlari ishlaydi. `bot.py` faqat `import botcore as core` orqali bu modulni yuklaydi.
2. **Majburiy sozlamalar.** `BOT_TOKEN` va `GEMINI_API_KEY` yo'q bo'lsa, dastur ishga tushmasdan `ValueError` ko'taradi:
   ```python
   if not BOT_TOKEN or not GEMINI_API_KEY:
       raise ValueError("BOT_TOKEN yoki GEMINI_API_KEY topilmadi! .env faylini tekshiring.")
   ```n3. **Default qiymatlar.** Har bir kalit uchun `os.getenv(key, default)` orqali yechimlar berilgan: `ADMIN_ID=8692018182`, `MODEL_NAME=gemini-3.5-flash-lite`, `DB_PATH=bot_data.db`, `LOG_FILE=bot.log`, `TTS_LANGS=uz,tr`, `RATE_LIMIT_COUNT=6`, `TEMPERATURE=0.8`, `MAX_OUTPUT_TOKENS=4096`, `IMAGE_TIMEOUT=120`, `DAILY_LIMIT=150`, `PROFANITY_MODE=block` va h.k.
4. **Turlarni konvertatsiya.** Sozlamalar turiga qarab avtomatik konvertatsiya qilinadi: `int()`, `float()`, `bool()` (to'g'ridan-to'g'ri `bool()` emas, balki `user.get('search')` kabi ishlash uchun string qiymatlar `bool(user.get('search'))` orqali baholanadi). `MODEL_LIST` va `TTS_LANGS` comma-separated string'dan list ga ajratiladi.
5. **Render deploy konfiguratsiyasi.** `render.yaml` faylida barcha muhit o'zgaruvchilari ro'yxati berilgan. `BOT_TOKEN` va `GEMINI_API_KEY` `sync: false` belgilangan — ular Render dashboard'dagi "Environment Keys" orqali kiritiladi (repositoriyda saqlanmaydi). Boshqa sozlamalar to'g'ridan-to'g'ri `value:` bilan berilgan.

## Asosiy konfiguratsiya kalitlari

| Kalit | Default | Turi | Tavsif |
|---|---|---|---|
| `BOT_TOKEN` | None | str | Telegram bot tokeni (majburiy) |
| `GEMINI_API_KEY` | None | str | Google Gemini API kaliti (majburiy) |
| `ADMIN_ID` | `8692018182` | int | Admin foydalanuvchi IDsi |
| `MODEL_NAME` | `gemini-3.5-flash-lite` | str | Asosiy model nomi |
| `MODEL_LIST` | MODEL_NAME | str | Ruxsat etilgan modellar ro'yxati (virgul bilan) |
| `DB_PATH` | `bot_data.db` | str | SQLite baza joylashuvi |
| `LOG_FILE` | `bot.log` | str | Log fayl manzili |
| `TTS_LANGS` | `uz,tr` | str | Ovozli matn tillari (virgul bilan) |
| `RATE_LIMIT_COUNT` | `6` | int | Vaqt oralig'idagi so'rovlar soni |
| `RATE_LIMIT_WINDOW` | `30` | int | Sekundlarda vaqt oralig'i |
| `MAX_VOICE_CHARS` | `700` | int | Ovozli javob maksimal uzunligi |
| `HISTORY_REPLAY` | `24` | int | Tarixni qayta o'qish miqdori |
| `TEMPERATURE` | `0.8` | float | Gemini temperaturasi |
| `MAX_OUTPUT_TOKENS` | `4096` | int | Maksimum output tokenlar |
| `IMAGE_TIMEOUT` | `120` | int | Rasm generatsiya timeouti |
| `DAILY_LIMIT` | `150` | int | Kunlik so'rov limiti |
| `PROFANITY_MODE` | `block` | str | Moderatsiya rejasi: off/warn/block |
| `PROFANITY_BLOCK_AFTER` | `2` | int | Bloklashdan keyin ogohlantirishlar |
| `PROFANITY_BAN_HOURS` | `0` | int | Doimiy blok (0) yoki soatlar soni |
| `IMAGE_PROVIDER` | `auto` | str | Rasm provider tanlovi |
| `IMAGE_MODEL` / `IMAGE_MODEL_FALLBACK` | gemini-3.x | str | Rasm generatsiya modellari |

## Konventsiyalar va cheklovlar

- **Barcha sozlamalar `botcore.py` da markazlashtirilgan** — hech bir boshqa modul `os.getenv` chaqirmaydi; `bot.py` dan `core.BOT_TOKEN`, `core.ADMIN_ID`, `core.MODEL_NAME` kabi eksport qilingan o'zgaruvchilar orqali kirish amalga oshiriladi.
- **`.env` fayl repositoryga kiritilmaydi** — `.gitignore` da `*.env*` pattern orqali bloklanadi (ko'rinib turibdi).
- **Majburiy kalitlar**: `BOT_TOKEN` va `GEMINI_API_KEY` bo'sh bo'lsa, dastur ishga tushmaydi (`ValueError`).
- **Raqamli sozlamalar** `int()`/`float()` orqali validatsiya qilinadi — noto'g'ri format `ValueError` ko'taradi.
- **Ro'yxatli sozlamalar** (`MODEL_LIST`, `TTS_LANGS`) comma-separated string formatida beriladi, bo'sh elementlar `strip()` va `if m.strip()` orqali filtrlanadi.
- **Moderatsiya sozlamalari** `max(1, ...)` va `max(0, ...)` orqali chegaralangan — masalan, `PROFANITY_BLOCK_AFTER` har doim ≥ 1, `PROFANITY_BAN_HOURS` ≥ 0.
- **Runtime sozlamalar** foydalanuvchi profili (`users` jadvalidagi `persona`, `model`, `voice`, `search`, `prefs` ustunlari) orqali ham boshqariladi — bu `botcore.Store` klassi tomonidan SQLite da saqlanadi va sessiya yaratishda `ensure_session` funksiyasi orqali hisobga olinadi.
- **Persistent storage**: `DB_PATH` Render Persistent Disk `/var/data/bot_data.db` ga sozlangan — bu deploy va restart'lardan keyin ham ma'lumotlar saqlanib qolishi uchun.

## Yordamchi fayllar

- `requirements.txt`: `python-dotenv>=1.2.3` dependentsiyani talab qiladi.
- `render.yaml`: Render deployment uchun barcha environment variable larning manba ro'yxati.
- `start_bot.bat`: Windows uchun ishga tushirish skripti.
- `botcore.py`: Konfiguratsiya yadrosi — barcha `os.getenv` chaqiruvlari shu yerda.