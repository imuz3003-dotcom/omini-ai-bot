"""pin-kod gate'i: siyosat, oqim holati va Postgres arxivi.

Telegram va SQLite bilan ishlaydigan qism bot.py'da qoladi. Bu modul faqat
sof mantiqni (hash, normalize, TTL, qulf) va Postgres so'rovlarini biladi —
shuning uchun ikkalasini ham taqlid obyektlar bilan sinash mumkin.
"""

import hashlib
import secrets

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
