# Foydalanuvchi PIN-kod gate'i (2026-11-30)

## Muammo

Botda hech qanday shaxsiy himoya yo'q: telefonni olgan istalgan kishi
`@omniai_app_bot` ochib, suhbat tarixini o'qiydi, AI'dan so'rov yuboradi va
(`/device` orqali) ulangan Windows qurilmasiga `/ls`, `/cp`, `/rm` buyruqlarini
ula oladi. Telegram botga «ilovadan chiqildi» degan hodisani xabar qilmaydi,
shuning uchun qayta kirishni aniqlab bo'lmaydi — chegara sifatida **vaqt** va
`/start` qoladi.

## Qarorlar (tanlovlar va ularning narxi)

| Savol | Tanlov |
|---|---|
| PIN hashi qayerda | **Tashqi bepul Postgres** (SQLite emas — u har deployda o'chadi) |
| Postgres'ga nimasi | **Faqat PIN jadvali.** Suhbat/limit/qurilmalar eski SQLite'da qoladi |
| PIN siyosati | **4 raqam, ikki marta tasdiq**, 5 xatoda 15 daqiqa qulf |
| Qayta so'rash | **`/start` + 30 daqiqa idle TTL** |
| Qamrov | **Shaxsiy chat, admin (siz) ham** — guruhlar o'zgarishsiz |
| Unutilgan PIN | **Admin `/pinreset <user_id>`** — o'z-o'zini tiklash yo'q |
| Drayver | **`psycopg[binary]` + `asyncio.to_thread`** |
| `DATABASE_URL` yo'q | Gate **o'chiq** + boot'da bitta `log.warning` |

## Arxitektura

### `pingate.py` (yangi modul — Telegram'dan mustaqil, yagona testlanadigan yadro)

- `hash_pin(pin, salt) -> bytes` — `hashlib.pbkdf2_hmac("sha256", pin.encode(),
  salt, 200_000)`. Faqat standart kutubxona, yangi kriptografik bog'liqlik yo'q.
- `new_salt()` — `secrets.token_bytes(16)`.
- `PinStore` — **sync** usullar (`asyncio.to_thread` ichidan chaqiriladi):
  - `register()` — `CREATE TABLE IF NOT EXISTS user_pin(user_id BIGINT
    PRIMARY KEY, salt BYTEA NOT NULL, pin_hash BYTEA NOT NULL,
    pin_set_at DOUBLE PRECISION NOT NULL)`. Boot paytida bir marta.
  - `get(user_id) -> dict | None`
  - `set_pin(user_id, salt, pin_hash)` — `INSERT ... ON CONFLICT (user_id) DO UPDATE`
  - `clear(user_id)`
  - Ulanish modul ichida saqlanadi; istisnoda yopiladi va keyingi chaqiruvda
    qayta ochiladi (Neon pooler idle'da uzadi). Barcha ulanish xatolari
    `PinUnavailable`ga aylantiriladi — chaqiruvchi Telegram matnini bilsin.
- Oqim holati — xotira (dict), SQLite'da **emas**: `{user_id: {"stage":
  "set_1"|"set_2"|"verify", "pin": ..., "asked": bool, "ts": float}}`.
  Xato urinishlari va qulf oqimda **emas** — ular foydalanuvchiga tegishli
  (`Gate._attempts`, `Gate._locks`; 4-Task): aks holda 4 xatodan keyin
  `FLOW_TTL` (600 s) jim kutib oqimni o'ldirish hisobni ham nolga tushirar,
  taxmin tezligi ikki baravar ortardi.
  Sabab: bu 2–3 daqiqalik o'tuvchi holat. Restart'da yo'qolsa PIN so'rov
  boshidan ketadi, ya'ni xavfsiz tomonga (fail-closed). Qulf shu yerda
  turgani uchun uni aldash qilib bo'lmaydi — hujumchi deploy'ni kuta olmaydi.
- `PIN_TTL = 1800.0`, `MAX_ATTEMPTS = 5`, `LOCK_SECONDS = 900.0`,
  `PIN_LENGTH = 4`.
- `normalize(raw) -> str | None` — `strip()`, faqat 4 ta raqam (ASCII),
  aks holda `None`. Yopishtirilgan matn va uzun yozuv shu yerda qaytariladi.
- Sessiya belgisi (`last_auth`) SQLite `users.prefs`da — `core.store.set_pref`
  va `core.store.prefs` ([botcore.py:322](../../../botcore.py#L322)) orqali.
  Postgres'da **emas**: TTL qisqa va deploy'da yangilanib qolishi
  xavfsiz (fail-closed) xulq.

### `bot.py` — 2 middleware + 3 handler

Gate `@dp.message.outer_middleware()` ko'rinishida, `message_ban_guard`
([bot.py:506](../../../bot.py#L506)) yoniga. **Nega FSM emas:** loyihada
`MemoryStorage`/`StateFilter` yo'q va `F.text` yutuvchi catch-all handler bor
([bot.py:2115](../../../bot.py#L2115)) — middleware handler'lardan oldin ishlaydi,
shuning uchun «1234» raqamlari AI suhbatiga emas, PIN oqimiga tushadi.

- `pin_guard_middleware(handler, event, data)`:
  1. `event.chat.type != "private"` → o'tkazib yuborish (guruhlar tegilmaydi)
  2. `from_user is None` → o'tkazib yuborish
  3. gate o'chiq (`DATABASE_URL` yo'q) → o'tkazib yuborish
  4. `is_admin(user.id)` va buyruq `/pinreset` → darhol handler'ga o'tkazish
     (oqim holatidan va qulfdan mustaqil)
  5. qulf davomida → «⏳ ...» va to'xtatish
  6. PIN oqimi faol (`set_1`/`set_2`/`verify`) → matnni oqimga bering,
     handler'ga **yetkazmay** to'xtatish
  7. `/start` → sessiyani yopib «🔐 PIN-kod» (yoki birinchi marta «PIN tanlang»)
  8. PIN sozlanmagan → `set_1` so'rovi
  9. TTL tugagan → `verify` so'rovi
  10. aks holda → `return await handler(event, data)`
  Muvaffaqiyatli tasdiqda: `last_auth` yangilanadi, «✅ Tasdiqlandi — davom
  eting»; agar to'xtatilgan update `/start` bo'lsa `main_keyboard()` bilan
  xush kelibsiz xabari yuboriladi (bunda `send_welcome` qayta ishga tushmaydi).
  Faol oqim paytida kelgan `/start` joriy so'rovni **bekor qiladi** va boshdan
  so'raydi — foydalanuvchi yarim qolgan holatda tiqilib qolmasligi uchun.
- `pin_guard_callback_middleware` — gate yopiq bo'lsa `callback.answer(
  "🔐 Avval PIN-kod", show_alert=True)` va to'xtatish. Tugmalar preflight'dan
  o'tmasligi sababli (`ban_guard_middleware` shu tufayli mavjud) ularni ham
  shu yerda yopish kerak.
- Handlerlar: `/pin` (almashtirish: `verify` → `set_1` → `set_2`) va `/pinreset
  <user_id>` (faqat `is_admin`).
- **Gate'dan mustaqil yagona buyruq — `/pinreset`.** Admin o'z sessiyasi
  qulflangan paytda ham boshqalarni (va o'zini) ochishi kerak; aks holda PIN'ni
  unutgan admin botga kira olmaydi. Buyruq `is_admin` bilan himoyalangan,
  shuning uchun bu imtiyoz oshirish emas.

### Sozlash

- `requirements.txt` += `psycopg[binary]>=3.1`
- `DATABASE_URL` — Render dashboard → Environment (`.env` gitignore'da,
  qiymat hech qachon chat/log/skrynotda chiqmaydi). Neon `sslmode=require`
  bilan.

## Oqim (holatlar)

| Holat | Bot javobi |
|---|---|
| PIN hali yo'q | «🔐 4 raqamli PIN tanlang» → «Yana bir marta» → mos bo'lsa saqlanadi + menyu |
| PIN bor, ≤30 daqiqa | hech narsa o'zgarmaydi — eski xulq davom etadi |
| PIN bor, TTL tugagan yoki `/start` | «🔐 PIN-kod» → to'g'ri → «✅ Tasdiqlandi» |
| Noto'g'ri PIN | «❌ Noto'g'ri PIN (qolgan 4 ta urinish)» |
| 5-xato | «⛔ 15 daqiqa qulflangan» — bu orada hech narsa ishlamaydi |
| Ikki tasdiq mos kelmadi | «🔁 Raqamlar mos kelmadi, boshdan» — saqlanmaydi |

To'g'ri PIN'dan keyin `persona`, `model`, `voice`, `search`, suhbat tarixi va
`/device` faol qurilmasi **o'zgarishsiz** qoladi — gate faqat o'tishni
kechiktiradi, hech qanday holatni o'chirmaydi.

## Xato boshqaruvi

- **Fail-closed tasdiqda:** Postgres yetmasa tasdiqlash bo'lmaydi → «🔒
  Vaqtinchalik xavfsizlik xatosi. 1 daqiqadan so'ng qayta urinib ko'ring.»
  Sabab: gate maxfiylik uchun qurilgan; «Postgres yiqildi — kirish bepul»
  funksiyani ma'nosiz qoldiradi.
- **Yagona istisno:** sessiya allaqachon ochiq bo'lsa (`last_auth` TTL ichida)
  Postgres umuman so'ralmaydi. Tarmoq uzilishi suhbatni bloklamaydi, faqat
  yangi kirishni to'xtatadi.
- `DATABASE_URL` sozlanmagan → gate o'chiq, bot eski xulqda ishlaydi, boot'da
  bitta `log.warning("PIN gate o'chiq: DATABASE_URL sozlanmagan")`.
- Qulf va urinishlar xotiradagi holatda, shuning uchun ular Postgres
  xatosidan mustaqil.
- PIN matni hech qayerda loglanmaydi va Telegram xabarlariga qaytarilmaydi
  (tasdiq bosqichida ham faqat «Yana bir marta»).
- Media (`photo`, `voice`, `document`) gate yopiq bo'lsa handler'ga yetmaydi —
  «🔐 Avval PIN-kod».
- Postgres qatorini `clear()` qilish `pin_set_at`ni o'chiradi; eski `last_auth`
  TTL ichida bo'lsa ham keyingi safar yangi PIN so'raladi, chunki `get()`
  `None` qaytadi.

## Testlar (TDD — avval RED)

`test_pingate.py` (`FakePinStore` — in-memory dict, Postgres'siz):

1. `hash_pin` — bir xil PIN + salt → bir xil; salt farq qilsa → farq qiladi
2. `set_1 → set_2` mos kelmasa PIN saqlanmaydi, oqim boshga qaytadi
3. `verify` noto'g'rida `attempts` ni oshiradi, 5-tada `lock_until` beradi
4. qulf davomida `verify` hashni umuman tekshirmaydi rad etadi
5. to'g'ri PIN'dan keyin `attempts` 0 ga qaytadi
6. TTL: `last_auth` 29 daqiqa → ochiq; 31 daqiqa → yopiq
7. `normalize`: `"1234"` → `"1234"`; `" 1234 "` → `"1234"`; `"12 34"`, `"12345"`,
   `"abcd"`, `"１２３４"` (arabcha raqamlar), `""` → `None`
8. `DATABASE_URL` bo'lmasa `PinStore` `PinUnavailable` (gate o'chiq)

`test_commands.py` dispatcher darajasida (`feed_update` — handler tartibi
muammosi aynan shu yerda ushlanadi):

9. gate yopiq → «salom» AI handler'iga yetmaydi (`ask_ai` chaqirilmaydi)
10. gate yopiq → `/image`, `/help`, `/ls` ham yopiq
11. raqamli yozuv PIN oqimiga tushadi, suhbatga emas (`add_message` yoq)
12. gate yopiqda tugma → `callback.answer` alert chaqiriladi
13. guruh xabari gate'dan o'tmaydi (eski xulq buzilmaydi)
14. tasdiqdan keyin `persona`/`voice` o'zgarmagan
15. `/pinreset` admin emas → rad; admin → `clear()` chaqiriladi; admin qulf ichida
    yoki oqim o'rtasida bo'lsa ham `/pinreset` ishlaydi
16. `/start` tasdiqdan keyin `main_keyboard()` ko'rsatiladi

Mavjud 314 ta test (`python -m unittest discover -s . -p "test_*.py"`)
buzilmasligi kerak.

## Cheklovlar (qabul qilingan narx)

- Har deploy/restart SQLite bo'shaganidan `last_auth` yo'qoladi → PIN qayta
  **so'raladi** (qayta o'rnatilmaydi — hash Postgres'da). Bu xavfsiz tomonga.
- Render Free'da 30 daqiqadan ko'p vaqt ichida birorta xabar bo'lmasa
  instance uxlaydi va keyingi kirishda sovuq start (~20 s) + PIN so'rovi
  qo'shiladi.
- Neon bepul instansiyasi 15 daqiqadan keyin uxlaydi: birinchi tasdiq ~0.5–2 s
  kechikadi. Suhbat davomida (TTL ichida) bu kechikish yo'q.
- PIN'ni unutgan foydalanuvchi o'zi tiklay olmaydi — admin kerak.
- Gate faqat shaxsiy chatda: guruhda bot oldingidey ochiq.
- Bu himoya **foydalanuvchini o'z qurilmasidan** himoya qiladi, Telegram
  akkauntini bosib olgan kishidan emas — Telegram'ning o'zi qulflangan bo'lishi
  shart.

## Bajarish tartibi

1. `test_pingate.py` RED (1–7), `pingate.py` GREEN.
2. `PinStore` + Postgres integratsiyasi: mahalliy `.env`da `DATABASE_URL`,
   `register()` va 3 ta amaliy so'rov bilan tekshirish.
3. `bot.py` middleware'lari RED→GREEN (9–16), dispatcher testlari bilan.
4. `/pin`, `/pinreset` handlerlari, `USER_COMMANDS`/`HELP_TEXT` yangilanishi.
5. To'liq suite + mutatsiya tekshiruvi (har bir yangi shartni buzib, testning
   yiqilishini ko'rish).
6. `docs/` hujjati, commit. **Push faqat foydalanuvchi roziligi bilan**
   (push = deploy = SQLite bo'shaydi).
7. Jonli tekshiruv: `/start` → PIN so'raladi → to'g'ri → menyu; Postgres'da
   qator bor, hash ko'rinmaydi; `/pinreset` bilan qayta o'rnatish.
