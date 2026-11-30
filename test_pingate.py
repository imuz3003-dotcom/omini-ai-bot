"""pingate moduli — Postgres'siz, soxta soat va soxta store bilan.

Nima uchun alohida fayl: gate mantiqi (TTL, qulf, oqim bosqichlari) Telegram
handlerlaridan mustaqil tekshirilishi kerak — aks holda xato qayerda (siyosat
yoki dispatcher) ekani noaniq qoladi.

Ishga tushirish:  python -m unittest test_pingate -v
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

import pingate


class Normalize(unittest.TestCase):
    def test_four_digits_pass(self):
        self.assertEqual(pingate.normalize("1234"), "1234")

    def test_surrounding_whitespace_trimmed(self):
        self.assertEqual(pingate.normalize("  1234\n"), "1234")

    def test_wrong_length_rejected(self):
        for raw in ("123", "12345", "", "1 2 3 4"):
            self.assertIsNone(pingate.normalize(raw), raw)

    def test_non_ascii_digits_rejected(self):
        # "１２３４".isdigit() == True — faqat isdigit() yetmaydi, shuning uchun isascii()
        for raw in ("１２３４", "abcd", "12a4", "١٢٣٤"):
            self.assertIsNone(pingate.normalize(raw), raw)

    def test_non_string_rejected(self):
        for raw in (None, 1234, 12.34):
            self.assertIsNone(pingate.normalize(raw), repr(raw))


class Hashing(unittest.TestCase):
    def test_same_pin_and_salt_are_deterministic(self):
        salt = pingate.new_salt()
        self.assertEqual(pingate.hash_pin("1234", salt), pingate.hash_pin("1234", salt))

    def test_different_salt_changes_hash(self):
        self.assertNotEqual(pingate.hash_pin("1234", pingate.new_salt()),
                            pingate.hash_pin("1234", pingate.new_salt()))

    def test_hash_is_not_the_pin(self):
        digest = pingate.hash_pin("1234", b"0" * 16)
        self.assertEqual(len(digest), 32)
        self.assertNotIn(b"1234", digest)
        self.assertNotEqual(digest, b"1234".ljust(32, b"\0"))
