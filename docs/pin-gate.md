# PIN gate (qurilma himoyasi)

Botga shaxsiy chatda kirishdan oldin 4 raqamli PIN so'raladi. Maqsad —
telefon sizda bo'lmasa ham suhbat, qurilma buyruqlari va rasmlar himoyali
qolsin. Kod: `pingate.py` (siyosat) + `bot.py` (Telegram qismi).

## 1. Nima qiladi

| Vaziyat | Xulq |
| --- | --- |
| Botga birinchi kirish | PIN o'rnatish so'raladi — kodni ikki marta yozasiz (tasdiq) |
| Keyingi xabarlar (`PIN_TTL` = 1800 s, 30 daqiqa ichida) | So'rov yo'q — gate ochiq |
| 30 daqiqa o'tgach | Davom etish uchun PIN qayta so'raladi (`verify`) |
| `/start` | TTL ichida bo'lsa ham qayta so'rov — sessiyani yangilaydi |
| 5 marta xato (`MAX_ATTEMPTS`) | 15 daqiqa qulf (`LOCK_SECONDS` = 900 s), hisob foydalanuvchiga tegishli |
| `DATABASE_URL` sozlanmagan | Gate butunlay o'chiq — bot eski xulqda ishlaydi |

Gate xabarlar **va** tugmalarni to'sadi: yopiq sessiyada hech bir handler,
menyu yoki qurilma buyrig'i ishlamaydi. Guruh chatlari gate'dan tashqari.
PIN — faqat 4 ta ASCII raqam (keng maydonli "１２３４" qabul qilinmaydi).

## 2. Bir marta sozlash (Neon, bepul)

Agent hech qachon bu qiymatni kiritmaydi — quyidagilarni **o'zingiz** qilasiz:

1. [neon.tech](https://neon.tech) → kirish → **New Project** (bepul plan yetadi).
2. Loyiha ochilgach **Connect** panelidagi connection string'ni nusxalang
   (pooler manzilli: `postgresql://...:....@ep-xxxx-pooler.neon.tech/neondb?...`).
3. Render dashboard → `omini-ai-bot` → **Environment** → **Add** →
   kalit: `DATABASE_URL`, qiymat: nusxalangan string → **Save** → deploy.
4. Mahalliy sinov uchun: `.env` fayliga shu qatorni o'zingiz qo'shib
   saqlaysiz (`.env` gitga kirmaydi).

Bot ishga tushganda `user_pin` jadvalini o'zi yaratadi
(`CREATE TABLE IF NOT EXISTS`). Logda
`PIN gate o'chiq: DATABASE_URL sozlanmagan.` qatori bo'lmasa — gate yoniq.

## 3. Buyruqlar

- `/pin` — PIN'ni almashtirish. Faqat gate **ochiq** bo'lganda ishlaydi
  (ya'ni kod hozir tasdiqlangan); eski PIN so'rovsiz o'chiriladi, yangisi
  ikki marta so'raladi.
- `/pinreset <user_id>` — faqat admin. O'sha foydalanuvchining PIN'ini
  Postgres'dan o'chiradi, qulf va urinishlar hisobini tozalaydi; sessiya
  belgisi (`pin_auth_at`) ham nolga tushadi. ID ro'yxati: `/users`.
  Admin qulflangan bo'lsa ham ishlaydi — gate'dan mustaqil.

## 4. Nima uchun Postgres

Render Free'da fayl tizimi qayerda bo'lsa ham SQLite har deployda bo'shaydi.
PIN hashlari shu jadvalda tursa, har push'dan keyin hamma foydalanuvchi
boshidan PIN **o'rnatishiga** to'g'ri kelardi. Shuning uchun `user_pin`
jadvali Neon Postgres'da: hashlar deploylar orasida yashaydi.

Postgres'da faqat 16 baytlik salt va 32 baytlik PBKDF2-SHA256 hashi
(200 000 raund) saqlanadi — PIN'ning o'zi hech qaerga yozilmaydi,
DSN/qiymatlar log va xabalarda chop etilmaydi.

## 5. Xatolar nimani anglatadi

| Xabar | Ma'nosi |
| --- | --- |
| «🔒 Vaqtinchalik xavfsizlik xatosi. 1 daqiqadan so'ng qayta urinib ko'ring.» | Postgres uxlab qoldi yoki yetmaydi (`PinUnavailable`). Gate fail-closed: kirish ochilmaydi, lekin TTL ichidagi ochiq sessiyalar buzilmaydi. |
| «⛔ PIN qulflangan. Yana … kuting.» | 5 marta xato — 15 daqiqa qulf. Hisob oqim eskirgach ham yashaydi, shuning uchun kutib qulfni aylanib o'tib bo'lmaydi. |
| «⛔ PIN 5 marta xato kirildi — … kuting.» | Qulf aynan shu urinishda o'rnatildi (xabar matni farqli). |
| «⚠️ PIN — faqat 4 ta raqamdan iborat.» | Yozuv formati noto'g'ri: uzunlik 4 emas yoki ASCII raqam emas. |
| «❌ Noto'g'ri PIN. Yana N marta urinasiz.» | Format to'g'ri, kod mos kelmadi; qolgan urinishlar soni ko'rsatiladi. |

## 6. Cheklovlar

- Deploydan (push) keyin PIN qayta **so'raladi** — sessiya belgisi SQLite'da
  va u bo'shaydi — lekin qayta **o'rnatilmaydi**: hash Postgres'da qolgani
  uchun foydalanuvchi eski kodini bir marta yozib kiradi.
- Bu himoya Telegram akkauntini emas, **qurilmani** saqlaydi: telefon o'girlansa
  yoki ochiq qoldirilsa bot yopiladi; Telegram'ning o'ziga kirgan odamga emas.
- Yarim qolgan oqim (ikki kirish orasida) faqat xotirada — restart'da yo'loladi
  va so'rov boshdan ketadi (xavfsiz tomonga).
- Gate o'chiq bo'lganda (`DATABASE_URL` yo'q) botning boshqa hech bir himoyasi
  o'zgarmaydi: ban, rate-limit, spam strike'lar ishlayveradi.
