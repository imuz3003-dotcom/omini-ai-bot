## Qisqacha
Bu repozitoriyada an'anaviy Makefile / Dockerfile / CI pipeline mavjud emas. O'rniga loyiha **Render** platformasiga to'g'ridan-to'g'ri `render.yaml` Blueprint orqali deploy qilinadi — bu ham build, ham deployment konfiguratsiyasi hisoblanadi.

## Asboblar va yondashuv
- **Python paketlari**: `requirements.txt` (aiogram>=3.31.0, google-genai>=2.31.0, python-dotenv>=1.2.3, aiohttp>=3.9.0, gTTS>=2.5.1).
- **Deploy platformasi**: Render.com — `render.yaml` faylida Blueprint sifatida ta'riflangan.
- **Mahalliy ishga tushirish**: Windows uchun `start_bot.bat` skripti (`python bot.py`).
- **Testlar**: `pytest` kabi framework o'rnatilmagan; `test_commands.py`, `test_profanity.py`, `test_render_check.py` — oddiy Python modullar sifatida joylashgan.
- **Dastlabki tekshiruv**: `render_check.py` — Render deploy holatini API key bilan tekshiradigan vosita.

## Asosiy fayllar
- `render.yaml` — barcha build/deploy/operatsion sozlamalar markazi.
- `requirements.txt` — dependentsiyalar.
- `bot.py` — asosiy entry point.
- `start_bot.bat` — Windows dev start.
- `render_check.py` — deploy health check utility.

## `render.yaml` arxitekturasi
```yaml
services:
  - type: web
    name: omini-ai-bot
    runtime: python
    plan: starter          # $7/oy — Persistent Disk talab qilinadi
    region: frankfurt
    buildCommand: pip install -r requirements.txt
    startCommand: python bot.py
    healthCheckPath: /health
    autoDeploy: true
    disks:
      - name: omini-data
        mountPath: /var/data
        size: 1            # SQLite DB shu diskda saqlanadi
```

Muhim qarorlar:
- **Persistent Disk** (`/var/data`) — SQLite DB (`DB_PATH=/var/data/bot_data.db`) restart/deploy'dan keyin ham saqlanib qolishi uchun.
- **Plan starter** — free rejada disk yo'q, shuning uchun deploy rad etiladi; billing usuli kirtilmagan bo'lsa yangilanish bloklanadi.
- **Environment Keys**: `BOT_TOKEN`, `GEMINI_API_KEY` — `sync: false` bilan ta'riflangan, ya'ni ular dashboard'dan kiritiladi va repo'da saqlanmaydi.
- Boshqa sozlamalar (MODEL_NAME, MODEL_LIST, DAILY_LIMIT, RATE_LIMIT_COUNT/WINDOW, PROFANITY_MODE/BLOCK_AFTER/BAN_HOURS, TTS_LANGS, IMAGE_PROVIDER/MODEL/FALLBACK, LOG_FILE) ham `envVars` ichida berilgan.

## Build jarayoni
Build juda oddiy: `pip install -r requirements.txt`. Hech qanday pre-build step, transpilyatsiya, bundling yoki cross-compile mavjud emas.

## Deploy jarayoni
1. Repo Render Blueprint sifatida bog'lanadi.
2. Har bir push da `autoDeploy: true` tufayli avtomatik build + deploy ishga tushadi.
3. Birinchi deploy'da eski `bot_data.db` ni `/var/data/` ga ko'chirish kerak: `cp -n bot_data.db /var/data/` (fayl hujjatda ko'rsatilgan).
4. `healthCheckPath: /health` orqali Render processning tirikligini tekshiradi.

## Mahalliy development
- Windows: `start_bot.bat` — `cd /d D:\omini_ai_bot` va `python bot.py`.
- Linux/macOS: `python bot.py` (`.env` yoki environment variables orqali TOKEN kalitlarini o'tkazish kerak).

## Cheklovlar va konventsiyalar
- **Hech qanday Makefile/Dockerfile/CI mavjud emas** — build va deploy faqat Render Blueprint orqali amalga oshiriladi.
- **Dependentsiyalar** faqat `requirements.txt` da e'lon qilinadi; no-pin version constraint lar (`>=`) ishlatiladi.
- **Secrets** hech qachon kodda yoki `requirements.txt` da emas — faqat Render Environment Keys orqali.
- **Persistent storage** `DB_PATH=/var/data/bot_data.db` ga mahkam bog'langan; buni o'zgartirish disk mount path bilan muvofiqlashtirilishi kerak.
- **Health endpoint** `/health` API route mavjud bo'lishi shart (build/yuklash jarayonida tekshiriladi).
- Test fayllari (`test_*.py`) loyiha root'da joylashgan va alohida test runner konfiguratsiyasiz.

## Xulosa
Build & artifact management tizimi minimal: `requirements.txt` + `render.yaml` Blueprint. Bu yondashuv monorepo/komplex CI kerak bo'lmagan kichik Telegram bot uchun yetarli, lekin reproducibility (pin versions), offline build va multi-platform testing imkoniyatlarini cheklaydi.