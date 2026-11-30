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


class FakeStore:
    """PinStore'ning in-memory taqlidi — get/set_pin/clear bir xil imzo bilan."""

    def __init__(self):
        self.rows = {}
        self.unreachable = False

    def _check(self):
        if self.unreachable:
            raise pingate.PinUnavailable("tarmoq yo'q")

    def get(self, user_id):
        self._check()
        return self.rows.get(user_id)

    def set_pin(self, user_id, salt, pin_hash):
        self._check()
        self.rows[user_id] = {"salt": salt, "pin_hash": pin_hash, "pin_set_at": 1.0}

    def clear(self, user_id):
        self._check()
        self.rows.pop(user_id, None)


class Clock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class Stage(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.store = FakeStore()
        self.gate = pingate.Gate(self.store, clock=self.clock)

    def test_gate_off_without_store(self):
        self.assertIsNone(pingate.Gate(None).stage(1))

    def test_new_user_must_set_a_pin(self):
        self.assertEqual(self.gate.stage(1), "set")

    def test_open_session_does_not_ask(self):
        self.store.set_pin(1, pingate.new_salt(), b"x" * 32)
        self.assertIsNone(self.gate.stage(1, last_auth=self.clock()))

    def test_session_stale_after_ttl_asks_to_verify(self):
        self.store.set_pin(1, pingate.new_salt(), b"x" * 32)
        stale = self.clock() - pingate.PIN_TTL - 1
        self.assertEqual(self.gate.stage(1, last_auth=stale), "verify")

    def test_start_forces_recheck_inside_ttl(self):
        self.store.set_pin(1, pingate.new_salt(), b"x" * 32)
        self.assertEqual(self.gate.stage(1, last_auth=self.clock(), forced=True), "verify")

    def test_locked_wins_over_open_session(self):
        self.store.set_pin(1, pingate.new_salt(), b"x" * 32)
        self.gate._locks[1] = self.clock() + pingate.LOCK_SECONDS
        self.assertEqual(self.gate.stage(1, last_auth=self.clock()), "locked")

    def test_postgres_down_keeps_open_session_usable(self):
        """Tarmoq uzilishi suhbatni bloklamaydi: TTL ichida Postgres so'ralmaydi."""
        self.store.set_pin(1, pingate.new_salt(), b"x" * 32)
        self.gate.stage(1, last_auth=self.clock())
        self.store.unreachable = True
        self.assertIsNone(self.gate.stage(1, last_auth=self.clock()))

    def test_postgres_down_fails_closed_when_stale(self):
        self.store.unreachable = True
        self.assertEqual(self.gate.stage(1, last_auth=self.clock() - 9999), "verify")

    def test_expired_flow_starts_over(self):
        self.assertEqual(self.gate.stage(1), "set")
        self.clock.advance(pingate.FLOW_TTL + 1)
        # bosqich qayta ochiladi — oqim eskirgach `stage` uni yangidan yaratadi
        self.assertEqual(self.gate.stage(1), "set")
        self.assertTrue(self.gate.prompt_pending(1))

    def test_prompt_shown_once_per_stage(self):
        self.gate.stage(1)
        self.assertTrue(self.gate.prompt_pending(1))
        self.gate.mark_prompted(1)
        self.assertFalse(self.gate.prompt_pending(1))

    def test_cancel_drops_flow_but_keeps_lock(self):
        self.gate.stage(1)
        self.gate._locks[1] = self.clock() + 60
        self.gate.cancel(1)
        self.assertEqual(self.gate.lock_left(1), 60.0)
        self.assertEqual(self.gate.stage(1), "locked")
