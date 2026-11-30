"""pin-kod gate'i: siyosat, oqim holati va Postgres arxivi.

Telegram va SQLite bilan ishlaydigan qism bot.py'da qoladi. Bu modul faqat
sof mantiqni (hash, normalize, TTL, qulf) va Postgres so'rovlarini biladi —
shuning uchun ikkalasini ham taqlid obyektlar bilan sinash mumkin.
"""

import hashlib
import secrets
import time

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
    """

    def __init__(self, store=None, clock=time.time):
        self.store = store
        self.clock = clock
        self._flows = {}
        self._locks = {}

    def lock_left(self, user_id):
        return max(0.0, self._locks.get(user_id, 0.0) - self.clock())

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
            "attempts": 0,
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
        """Hozirgi bosqich so'rovi hali ko'rsatilmaganmi; oqim eskirgan bo'lsa qayta ochiladi."""
        if self.store is None:
            return False
        flow = self._flow(user_id) or self._open_flow(user_id)
        return not flow["asked"]

    def mark_prompted(self, user_id):
        flow = self._flow(user_id)
        if flow is not None:
            flow["asked"] = True

    def cancel(self, user_id):
        """/start: yarim qolgan so'rov bekor qilinadi (qulf esa saqlanadi)."""
        self._flows.pop(user_id, None)
