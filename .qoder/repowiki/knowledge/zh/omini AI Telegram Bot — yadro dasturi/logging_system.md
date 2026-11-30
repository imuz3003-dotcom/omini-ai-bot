## Qisqacha

Repozitoriyada log tizimi Pythonning standart `logging` moduliga asoslangan. Hech qanday uchinchi tomon logging framework'i (structlog, loguru, gunicorn access logger va h.k.) ishlatilmaydi.

## Asosiy fayllar

- `botcore.py` — `setup_logging()` funksiyasi va `LOG_FILE` konfiguratsiya o'zgaruvchisi shu yerda aniqlangan.
- `bot.py` — `import logging` orqali global darajadagi `logging.warning(...)` chaqiruvlarini amalga oshiradi.

## Arxitektura va konvensiyalar

### 1. Boshlang'ich sozlash (`setup_logging`)

`botcore.py:1043-1053` dagi `setup_logging()` funksiyasi quyidagilarni qiladi:

- **Sinklar:**
  - Har doim `logging.StreamHandler()` (standart chiqish / stdout) qo'shiladi.
  - Agar `LOG_FILE` muhit o'zgaruvchisi (`os.getenv("LOG_FILE", "bot.log")`) mavjud bo'lsa, `logging.handlers.RotatingFileHandler` yordamida aylana-davriy fayl sinki qo'shiladi.
- **Aylama cheklovlar:** `maxBytes=2_000_000`, `backupCount=3`, `encoding="utf-8"`.
- **Fallback:** Faylni ochib bo'lmasa `OSError` ushlanadi va faqat konsol sinki qoladi.
- **Daraja:** `level=logging.INFO` — DEBUG loglar odatda ko'rinmaydi.
- **Format:** `"%(asctime)s %(levelname)s %(name)s: %(message)s"` — an'anaviy matn formati; JSON yoki boshqa tuzilgan format yo'q.

### 2. Log yozish uslubi

Barcha log chaqiruvlari global `logging` modul orqali amalga oshiriladi, masalan:

- `bot.py:740` — `logging.warning("Web-search modeli qo'llab-quvvatlamadi (%s): %s", model, error)`
- `bot.py:793` — `logging.warning("Web-search bilan so'rov yutildi: %s", error)`
- `bot.py:809` — `logging.warning("Prompt tarjimasi yutildi: %s", error)`
- `bot.py:920` — `logging.warning("Gemini rasm modeli %s soatga o'chirildi (pollinations ishlatiladi).", hours)`

**Kuzatilgan xulosa:**
- Faqat `logging.warning` ishlatiladi; `logging.error`, `logging.info`, `logging.debug` kabi boshqa darajalar kodda uchramaydi.
- Daraja nomi format satrida paydo bo'ladi (`%(levelname)s`), ammo `name` maydoni har bir modul o'zi `logging.getLogger(__name__)` yaratmaganligi sababli default `root` bo'ladi.
- Tuzilgan (structured) log maydonlari (JSON, key=value) yo'q — hammasi `%s` formatli oddiy matn.

### 3. Konfiguratsiya

| O'zgaruvchi | Joyi | Default | Tavsif |
|---|---|---|---|
| `LOG_FILE` | `botcore.py:35` | `"bot.log"` | Aylanma fayl manzili; bo'sh bo'lsa fayl sinki o'tkazib yuboriladi. |

### 4. Izohlar

- `setup_logging()` hali hech joyda chaqirilmagan (top-level function sifatida e'lon qilingan, lekin import qilinmagan); ya'ni hozirgi holatda bot global `logging` darajasidan foydalanadi va `basicConfig` avtomatik ravishda dastlabki sozlamalarni qo'yadi.
- `RotatingFileHandler` import `try/except OSError` ichida bajariladi — bu import xatosi emas, balki faylni ochishda yuzaga kelishi mumkin bo'lgan xatolikni nazarda tutadi.

## Konvensiyalar va cheklovlar

- **Framework:** Python standard `logging` moduli. Uchinchi tomon kutubxonalar yo'q.
- **Sinklar:** Konsol (`StreamHandler`) + ixtiyoriy aylama fayl (`RotatingFileHandler`).
- **Fayl rotatsiyasi:** 2 MB hajmdan oshganda, eng ko'pi 3 ta zaxira fayl saqlanadi.
- **Daraja:** Ilova darajasi `INFO`; kodda faqat `warning` ishlatiladi.
- **Format:** Tekst formati `%(asctime)s %(levelname)s %(name)s: %(message)s`. Tuzilgan log (JSON) yo'q.
- **Global logger:** Modul darajasida `logging.getLogger(__name__)` yaratilmagan; loglar global `logging` moduli orqali yoziladi.
- **Xavfsizlik:** Log fayli UTF-8 kodirovkada yoziladi.