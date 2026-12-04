"""pin-kod gate'i: siyosat, oqim holati va Postgres arxivi.

Telegram va SQLite bilan ishlaydigan qism bot.py'da qoladi. Bu modul faqat
sof mantiqni (hash, normalize, TTL, qulf) va Postgres so'rovlarini biladi —
shuning uchun ikkalasini ham taqlid obyektlar bilan sinash mumkin.
"""

import hashlib
import hmac
import secrets
import shlex
import threading
import time
import urllib.parse

PIN_LENGTH = 4
PBKDF2_ROUNDS = 200_000
PIN_TTL = 1800.0        # sessiya 30 daqiqadan keyin qayta PIN so'raydi
MAX_ATTEMPTS = 5
LOCK_SECONDS = 900.0    # 5 xatoda 15 daqiqa qulf
FLOW_TTL = 600.0        # yarim qolgan so'rov 10 daqiqadan keyin eskiradi


class PinUnavailable(Exception):
    """Postgres yetib bo'lmadi. Gate bu holatda fail-closed: kirish ochilmaydi."""


def normalize(raw):
    """Xabarni PIN ko'rinishiga keltiradi; yaroqli bo'lmasa None.

    `isdigit()` keng maydonli raqamlarni ("１２３４") ham True deydi — ular
    Postgres'da boshqa hash beradi, shuning uchun ASCII talab qilinadi.
    """
    if not isinstance(raw, str):
        return None
    pin = raw.strip()
    if len(pin) != PIN_LENGTH or not pin.isascii() or not pin.isdigit():
        return None
    return pin


def new_salt():
    return secrets.token_bytes(16)


def hash_pin(pin, salt):
    return hashlib.pbkdf2_hmac("sha256", pin.encode("utf-8"), salt, PBKDF2_ROUNDS)


STAGE_NAMES = {"set_1": "set", "set_2": "repeat", "verify": "verify"}


class Gate:
    """PIN oqimi va qulflar. `store` None bo'lsa gate butunlay o'chiq.

    Oqim holati xotirada (SQLite'da EMAS): u 2-3 daqiqalik o'tuvchi narsa va
    restart'da yo'qolsa PIN so'rov boshidan ketadi — ya'ni xavfsiz tomonga.
    Xato urinishlarning hisobi esa oqimga BOG'LIQ EMAS — u foydalanuvchiga
    tegishli (`self._attempts`) va oqim `FLOW_TTL`dan keyin o'lsa ham yashaydi,
    aks holda 4 xato + jim kutish qulfni aylanib o'tgan bo'lardi.
    """

    def __init__(self, store=None, clock=time.time):
        self.store = store
        self.clock = clock
        self._flows = {}
        self._locks = {}
        self._attempts = {}

    def lock_left(self, user_id):
        return max(0.0, self._locks.get(user_id, 0.0) - self.clock())

    def _wrong_attempts(self, user_id):
        """Sanalgan xato urinishlar; oqim muddati tugashi uni yo'q qilmaydi.

        Tiklanish qoidasi (lazily): qulf faol EMAS va hisobning o'z derazasi
        (`LOCK_SECONDS`, har bir xatoda yangilanadi) o'tib bo'lgan — byudjet
        qayta to'ladi. Qulf davomida hisob saqlanadi, shuning uchun 5-xato
        har doim qulf bilan tugaydi.
        """
        rec = self._attempts.get(user_id)
        if rec is None:
            return 0
        if self.lock_left(user_id) <= 0 and (self.clock() - rec["ts"]) >= LOCK_SECONDS:
            self._attempts.pop(user_id, None)
            return 0
        return rec["n"]

    def _note_wrong_attempt(self, user_id):
        """Bir xato qo'shadi va jami sanalgan urinishlarni qaytaradi."""
        self._wrong_attempts(user_id)  # eskirgan yozuvni tozalaydi
        rec = self._attempts.setdefault(user_id, {"n": 0, "ts": self.clock()})
        rec["n"] += 1
        rec["ts"] = self.clock()
        return rec["n"]

    def _flow(self, user_id):
        flow = self._flows.get(user_id)
        if flow is None:
            return None
        if (self.clock() - flow["ts"]) > FLOW_TTL:
            self._flows.pop(user_id, None)
            return None
        return flow

    def _open_flow(self, user_id):
        """Yangi oqim: PIN bo'lsa `verify`, bo'lmasa `set_1` so'raladi."""
        try:
            has = self.store is not None and self.store.get(user_id) is not None
        except PinUnavailable:
            # Yetmaydi — fail-closed: tekshiruv talab qilinadi (o'qib bo'lmaganda ochilmaydi)
            has = True
        self._flows[user_id] = {
            "stage": "verify" if has else "set_1",
            "pin": None,
            "asked": False,
            "ts": self.clock(),
        }
        return self._flows[user_id]

    def stage(self, user_id, last_auth=None, forced=False):
        """`None` = gate ochiq; aks holda qaysi so'rov ko'rsatilsin."""
        if self.store is None:
            return None
        if self.lock_left(user_id) > 0:
            return "locked"
        flow = self._flow(user_id)
        if flow is None:
            fresh = (last_auth and not forced
                     and (self.clock() - float(last_auth)) < PIN_TTL)
            if fresh:
                return None
            flow = self._open_flow(user_id)
        return STAGE_NAMES[flow["stage"]]

    def prompt_pending(self, user_id):
        flow = self._flow(user_id)
        return bool(flow) and not flow["asked"]

    def mark_prompted(self, user_id):
        flow = self._flow(user_id)
        if flow is not None:
            flow["asked"] = True

    def cancel(self, user_id):
        """/start: yarim qolgan so'rov bekor qilinadi (qulf va urinishlar saqlanadi)."""
        self._flows.pop(user_id, None)

    def attempts_left(self, user_id):
        return max(0, MAX_ATTEMPTS - self._wrong_attempts(user_id))

    def _restart_set(self, user_id):
        """PIN o'chirilgan/mos kelmagan: oqim boshga, lekin so'rov ko'rsatilgan."""
        self._flows[user_id] = {"stage": "set_1", "pin": None,
                                "asked": True, "ts": self.clock()}

    def begin_set(self, user_id):
        """/pin: foydalanuvchi allaqachon ochiq — so'rov yuborilmaydi, darhol kutiladi."""
        self._restart_set(user_id)

    def submit(self, user_id, raw):
        """PIN oqimidagi yozuvni qayta ishlaydi. Matn/handlersiz: natija kaliti qaytadi."""
        if self.store is None:
            # Gate butunlay o'chiq (`stage` ham None): oqim ham, yozuv ham bo'lmaydi.
            return "unavailable"
        if self.lock_left(user_id) > 0:
            return "locked"
        pin = normalize(raw)
        if pin is None:
            return "invalid"
        flow = self._flow(user_id)
        if flow is None:
            flow = self._open_flow(user_id)
        if flow["stage"] == "set_1":
            flow["pin"] = pin
            flow["stage"] = "set_2"
            flow["ts"] = self.clock()
            return "set"
        if flow["stage"] == "set_2":
            if flow["pin"] != pin:
                self._restart_set(user_id)
                return "repeat"
            salt = new_salt()
            try:
                self.store.set_pin(user_id, salt, hash_pin(pin, salt))
            except PinUnavailable:
                return "unavailable"
            self._flows.pop(user_id, None)
            return "saved"
        return self._verify(user_id, flow, pin)

    def reset(self, user_id):
        """Admin: PIN o'chiriladi, qulf va oqim bekor — keyingi kirishda yangi PIN.

        Tartib muhim: avval `store.clear` — Postgres o'lik bo'lsa PinUnavailable
        ko'tariladi va qulf/urinishlar YERIDA QOLADI. Aks holda `/pinreset`
        bazaga yetmay turib qulfni jimina ochib, taxmin byudjetini nollardi
        (fail-open)."""
        if self.store is not None:
            self.store.clear(user_id)
        self._flows.pop(user_id, None)
        self._locks.pop(user_id, None)
        self._attempts.pop(user_id, None)

    def _verify(self, user_id, flow, pin):
        try:
            row = self.store.get(user_id)
        except PinUnavailable:
            return "unavailable"
        if row is None:
            # Admin orada /pinreset qilgan: oqimni tiklashni so'raymiz
            self._restart_set(user_id)
            return "newpin"
        if hmac.compare_digest(hash_pin(pin, bytes(row["salt"])), bytes(row["pin_hash"])):
            self._flows.pop(user_id, None)
            self._attempts.pop(user_id, None)
            return "granted"
        # Hisob foydalanuvchida: oqim `FLOW_TTL`dan keyin o'lsa ham sanaladi,
        # shuning uchun qulf 5-xatodan aniq chaqiriladi.
        attempts = self._note_wrong_attempt(user_id)
        flow["ts"] = self.clock()
        if attempts >= MAX_ATTEMPTS:
            self._locks[user_id] = self.clock() + LOCK_SECONDS
            self._flows.pop(user_id, None)
            return "locked"
        return "wrong"


def _dsn_passwords(dsn):
    """DSN'dagi parol nomzodlari (bo'shlar chiqariladi, takrorlar ketadi).

    Ikkala yozuv shakli: URI (`postgres://user:PW@host/db`) — percent-encoded
    PW uchun ENCODED va DECODED shakl birga qaytariladi, chunki xato matni
    ikkalasini ham qaytishi mumkin; keyword/value (`password='PW'`) — qavslar
    `shlex` bilan ochiladi, aks holda `password='PW'`dan bo'sh satr qoladi va
    parol ro'yxatga umuman kirmaydi (libpq xato matnida uni qavqsiz qaytaradi).
    """
    found = []
    _scheme, sep, rest = dsn.partition("://")
    if sep:
        creds, at, _host = rest.partition("@")
        if at:
            _user, colon, password = creds.partition(":")
            if colon and password:
                found.append(password)
                found.append(urllib.parse.unquote(password))
        return found
    try:
        tokens = shlex.split(dsn)
    except ValueError:  # muvozanatlanmagan qavsh: eskicha, oddiy ajratish
        tokens = dsn.replace("'", " ").split()
    for token in tokens:
        if token.lower().startswith("password="):
            value = token.split("=", 1)[1]
            if value:
                found.append(value)
    return found


class PinStore:
    """`user_pin` jadvali — yagona joy. Ulanish uzilsa keyingi chaqiruvda qayta
    ochiladi (Neon pooler idle'da uzadi), shuning uchun bu yerda pool emas,
    bitta ulanish saqlanadi: PIN amallari sessiyada 1-2 marta bo'ladi.

    Bitta ulanish thread-safe EMAS, bot esa `asyncio.to_thread` orqali
    keladi — shuning uchun har bir so'rov `_lock` ostida ketma-ketlashadi.
    """

    def __init__(self, dsn, connector=None):
        self.dsn = dsn
        self._connector = connector or self._psycopg_connect
        self._conn = None
        self._lock = threading.Lock()
        # Tartib muhim: avval butun DSN, keyin parol shakllari — `_reason`
        # shu tartibda almashtiradi, aks holda qismiy moslash qolishi mumkin.
        self._secrets = list(
            dict.fromkeys(s for s in [dsn] + _dsn_passwords(dsn) if s))

    @staticmethod
    def _psycopg_connect(dsn):
        import psycopg
        # Startup `options` parametri BO'LMAYDI: Neon pooler
        # "-c statement_timeout=..." ni "unsupported startup parameter"
        # bilan rad etadi — chegara _run'da SET LOCAL orqali beriladi.
        return psycopg.connect(dsn, autocommit=True, connect_timeout=8)

    def _connection(self):
        if self._conn is None:
            self._conn = self._connector(self.dsn)
        return self._conn

    def _reason(self, error):
        """PinUnavailable matni: sabab saqlanadi, lekin DSN/parol o'chiriladi."""
        text = "%s: %s" % (type(error).__name__, error)
        for secret in self._secrets:
            text = text.replace(secret, "***")
        return text

    def _run(self, sql, params=(), fetch=None, convert=None):
        with self._lock:
            conn = None
            try:
                conn = self._connection()
                # SET LOCAL + so'rov BITTA tranzaksiyada: pooler
                # (transaction pooling) tranzaksiyani bitta server
                # ulanishiga bog'laydi — chegara so'rovga albatta yetib
                # boradi. Qulf butun tarmoq urinishi ustida cheksiz
                # ushlanib qolmasligi uchun vaqt chegarasi shart.
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute("SET LOCAL statement_timeout = 5000")
                        cur.execute(sql, params)
                        if fetch == "one":
                            row = cur.fetchone()
                            # `convert` himoyali blok ICHIDA chaqiriladi:
                            # NULL/ma'u qatorning TypeError'i ham
                            # PinUnavailable bo'ladi.
                            return row if convert is None else convert(row)
                return None
            except Exception as error:
                self._conn = None
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                # `from None`: zanjir saqlansa (`__cause__`), handler
                # `logging.exception` xom psycopg xatosini (DSN/parol bilan)
                # chiqarib, `_reason` qizil ro'yxatini aylanib o'tardi.
                # `_reason` asl xato turini matnga ko'madi — debuggability qoladi.
                raise PinUnavailable(self._reason(error)) from None

    def register(self):
        self._run(
            """
            CREATE TABLE IF NOT EXISTS user_pin(
                user_id BIGINT PRIMARY KEY,
                salt BYTEA NOT NULL,
                pin_hash BYTEA NOT NULL,
                pin_set_at DOUBLE PRECISION NOT NULL
            )
            """
        )

    @staticmethod
    def _to_row(row):
        if row is None:
            return None
        return {"salt": bytes(row[0]), "pin_hash": bytes(row[1])}

    def get(self, user_id):
        return self._run("SELECT salt, pin_hash FROM user_pin WHERE user_id=%s",
                         (int(user_id),), fetch="one", convert=self._to_row)

    def set_pin(self, user_id, salt, pin_hash):
        self._run(
            """
            INSERT INTO user_pin(user_id, salt, pin_hash, pin_set_at)
            VALUES(%s, %s, %s, %s)
            ON CONFLICT (user_id) DO UPDATE
              SET salt = EXCLUDED.salt, pin_hash = EXCLUDED.pin_hash,
                  pin_set_at = EXCLUDED.pin_set_at
            """,
            (int(user_id), salt, pin_hash, time.time()),
        )

    def clear(self, user_id):
        self._run("DELETE FROM user_pin WHERE user_id=%s", (int(user_id),))
