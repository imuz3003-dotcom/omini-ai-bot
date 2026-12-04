"""pingate moduli — Postgres'siz, soxta soat va soxta store bilan.

Nima uchun alohida fayl: gate mantiqi (TTL, qulf, oqim bosqichlari) Telegram
handlerlaridan mustaqil tekshirilishi kerak — aks holda xato qayerda (siyosat
yoki dispatcher) ekani noaniq qoladi.

Ishga tushirish:  python -m unittest test_pingate -v
"""

import contextlib
import inspect
import os
import sys
import threading
import time
import traceback
import unittest
from concurrent.futures import ThreadPoolExecutor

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
        self.gate.mark_prompted(1)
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


class SetFlow(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.store = FakeStore()
        self.gate = pingate.Gate(self.store, clock=self.clock)

    def test_first_pin_is_accepted_then_asks_confirmation(self):
        self.gate.stage(1)
        self.assertEqual(self.gate.submit(1, "4913"), "set")
        self.assertEqual(len(self.store.rows), 0, "tasdiqdan oldin saqlanmasligi kerak")
        self.assertEqual(self.gate.stage(1), "repeat")

    def test_mismatched_confirmation_is_not_saved_and_starts_over(self):
        self.gate.stage(1)
        self.gate.submit(1, "4913")
        self.assertEqual(self.gate.submit(1, "7777"), "repeat")
        self.assertEqual(len(self.store.rows), 0)
        self.assertEqual(self.gate.stage(1), "set")
        self.assertFalse(self.gate.prompt_pending(1), "foydalanuvchi yangi kod yozishi mumkin")

    def test_matching_confirmation_is_saved(self):
        self.gate.stage(1)
        self.gate.submit(1, "4913")
        self.assertEqual(self.gate.submit(1, "4913"), "saved")
        row = self.store.rows[1]
        self.assertEqual(len(row["salt"]), 16)
        self.assertEqual(row["pin_hash"], pingate.hash_pin("4913", row["salt"]))
        # Xato xabarida hash chiqmasligi uchun `in` natijasi tekshiriladi
        self.assertFalse(b"4913" in row["pin_hash"], "hash PIN raqamlarini saqlamaydi")

    def test_saved_flow_leaves_the_gate_open(self):
        self.gate.stage(1)
        self.gate.submit(1, "4913")
        self.gate.submit(1, "4913")
        self.assertIsNone(self.gate.stage(1, last_auth=self.clock()))

    def test_invalid_text_does_not_touch_the_store(self):
        self.gate.stage(1)
        self.assertEqual(self.gate.submit(1, "abcd"), "invalid")
        self.assertEqual(self.gate.submit(1, "12"), "invalid")
        self.assertEqual(len(self.store.rows), 0)
        self.assertEqual(self.gate.stage(1), "set")

    def test_postgres_down_while_saving_reports_unavailable(self):
        self.gate.stage(1)
        self.gate.submit(1, "4913")
        self.store.unreachable = True
        self.assertEqual(self.gate.submit(1, "4913"), "unavailable")
        # Qayta urinish holati: oqim joyida, yarim yozuv yo'q — foydalanuvchi
        # shu tasdiqni qayta yozib olaadi (ikki kirishni boshdan emas).
        self.assertEqual(self.gate.stage(1), "repeat")
        # Faqat uzunlik tekshiriladi: qatorlar chop etilsa salt/hash oshib ketardi
        self.assertEqual(len(self.store.rows), 0, "unavailable bo'lganda yozuv qolmaydi")

    def test_begin_set_starts_the_flow_already_asked(self):
        self.gate.begin_set(2)
        self.assertEqual(self.gate.stage(2, last_auth=self.clock()), "set")
        self.assertFalse(self.gate.prompt_pending(2))

    def test_reset_removes_pin_lock_and_flow(self):
        self.gate.stage(1)
        self.gate.submit(1, "4913")
        self.gate.submit(1, "4913")
        self.gate._locks[1] = self.clock() + 100
        self.gate.reset(1)
        self.assertEqual(len(self.store.rows), 0)
        self.assertEqual(self.gate.lock_left(1), 0.0)
        self.assertEqual(self.gate.attempts_left(1), pingate.MAX_ATTEMPTS)

    def test_gate_off_without_store_submit_is_unavailable(self):
        """`DATABASE_URL` yo'q: gate o'chiq — `submit` ham `unavailable`, oqim ochilmaydi.

        Ikkala yozuv birga: /pin (Task 9) yo'li — foydalanuvchi kodni ikki marta yozadi.
        """
        gate = pingate.Gate(None, clock=self.clock)
        first = gate.submit(1, "4913")
        second = gate.submit(1, "4913")
        self.assertEqual(first, "unavailable")
        self.assertEqual(second, "unavailable")
        # Uzunlik taqqoslanadi: oqimning o'zini solishtirish xato xabarida PIN chiqarardi.
        self.assertEqual(len(gate._flows), 0, "o'chiq gate oqim yaratmaydi")

    def test_locked_submit_writes_nothing_and_opens_no_flow(self):
        """Qulf: `submit` faqat `locked` qaytaradi — oqim ochilmaydi, yozuv o'zgarmaydi."""
        salt = pingate.new_salt()
        pin_hash = pingate.hash_pin("4913", salt)
        self.store.set_pin(1, salt, pin_hash)
        self.gate._locks[1] = self.clock() + pingate.LOCK_SECONDS
        self.assertEqual(self.gate.submit(1, "4913"), "locked")
        self.assertEqual(len(self.gate._flows), 0, "qulf holatida oqim yaratilmaydi")
        # Qayta yozilganda `submit` yangi salt/hash yaratadi, shuning uchun identiklik
        # store'ga umuman tegilmaganini bildiradi (xato xabarida hash chiqmasligi uchun
        # butun qator emas, uzunlik va identiklik tekshiriladi).
        self.assertEqual(len(self.store.rows), 1)
        self.assertTrue(self.store.rows[1]["salt"] is salt, "qulf holatida salt o'zgarmaydi")
        self.assertTrue(self.store.rows[1]["pin_hash"] is pin_hash,
                        "qulf holatida hash o'zgarmaydi")


class Verify(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.store = FakeStore()
        self.gate = pingate.Gate(self.store, clock=self.clock)
        self.store.set_pin(1, pingate.new_salt(), pingate.hash_pin("4913", b"s" * 16))
        # salt har xil bo'lmasin: qayta yozamiz
        self.store.rows[1] = {"salt": b"s" * 16,
                              "pin_hash": pingate.hash_pin("4913", b"s" * 16),
                              "pin_set_at": 1.0}
        self.stale = self.clock() - pingate.PIN_TTL - 1

    def test_correct_pin_grants_and_clears_flow(self):
        self.assertEqual(self.gate.stage(1, last_auth=self.stale), "verify")
        self.assertEqual(self.gate.submit(1, "4913"), "granted")
        self.assertIsNone(self.gate.stage(1, last_auth=self.clock()))

    def test_wrong_pin_counts_attempts_and_keeps_gate_closed(self):
        self.gate.stage(1, last_auth=self.stale)
        self.assertEqual(self.gate.submit(1, "0000"), "wrong")
        self.assertEqual(self.gate.attempts_left(1), pingate.MAX_ATTEMPTS - 1)
        self.assertEqual(self.gate.stage(1, last_auth=self.stale), "verify")

    def test_fifth_wrong_pin_locks_for_fifteen_minutes(self):
        self.gate.stage(1, last_auth=self.stale)
        # Chegara aniq 5-xatoda: 4-xatoda hamon `wrong` va qulf yo'q. Shart
        # `>= MAX_ATTEMPTS - 1` ga o'zgartirilsa, 4-submit darhol `locked`
        # qaytarar edi; keyingi 5-submit esa `submit`ning qulf guardi orqali
        # ham `locked` bo'lardi va statik soatda `lock_left` baribir
        # LOCK_SECONDS qolardi — ya'ni eski test xato kodda ham yashil qolar edi.
        for _ in range(pingate.MAX_ATTEMPTS - 1):
            self.assertEqual(self.gate.submit(1, "0000"), "wrong")
        self.assertEqual(self.gate.lock_left(1), 0.0, "4 xatoda qulf bo'lmaydi")
        self.assertEqual(self.gate.submit(1, "0000"), "locked")
        self.assertEqual(self.gate.lock_left(1), pingate.LOCK_SECONDS)
        self.assertEqual(self.gate.stage(1, last_auth=self.stale), "locked")

    def test_locked_gate_never_reads_the_hash(self):
        self.gate._locks[1] = self.clock() + 60
        seen = []
        real = self.store.get
        self.store.get = lambda uid: seen.append(uid) or real(uid)
        self.assertEqual(self.gate.submit(1, "4913"), "locked")
        self.assertEqual(seen, [], "qulf davomida tekshiruv bo'lmasligi kerak")

    def test_attempts_reset_after_success(self):
        self.gate.stage(1, last_auth=self.stale)
        self.gate.submit(1, "0000")
        self.gate.submit(1, "4913")
        self.assertEqual(self.gate.attempts_left(1), pingate.MAX_ATTEMPTS)

    def test_pin_vanished_midway_asks_for_a_new_one(self):
        self.gate.stage(1, last_auth=self.stale)
        self.store.rows.clear()
        self.assertEqual(self.gate.submit(1, "4913"), "newpin")
        self.assertEqual(self.gate.stage(1, last_auth=self.stale), "set")

    def test_postgres_down_during_verify_is_unavailable(self):
        self.gate.stage(1, last_auth=self.stale)
        self.store.unreachable = True
        self.assertEqual(self.gate.submit(1, "4913"), "unavailable")

    def test_expired_flow_does_not_launder_attempts(self):
        """Kontroller hukmi: urinishlar foydalanuvchiga tegishli, oqimga emas.

        Hujum: 4 ta xato, `FLOW_TTL` (600s) jim o'tirish — oqim o'ladi va uni
        qayta ochganda hisob ham nolga tushadi. `LOCK_SECONDS` (900s) `FLOW_TTL`dan
        uzun bo'lgani uchun qulf hech qachon 5-xatoga yetmaydi va taxmin tezligi
        ikki baravar ortadi. Hisob oqim eskirgach ham yashashi kerak.
        """
        self.gate.stage(1, last_auth=self.stale)
        for _ in range(pingate.MAX_ATTEMPTS - 1):
            self.assertEqual(self.gate.submit(1, "0000"), "wrong")
        self.clock.advance(pingate.FLOW_TTL + 1)
        # Oqim eskirdi — `stage` uni qayta ochadi, lekin hisob qolgan joyidan
        self.assertEqual(self.gate.stage(1, last_auth=self.stale), "verify")
        self.assertEqual(self.gate.attempts_left(1), 1,
                         "oqim eskirgach ham xato urinishlar sanaladi")
        self.assertEqual(self.gate.submit(1, "0000"), "locked")
        self.assertEqual(self.gate.lock_left(1), pingate.LOCK_SECONDS)

    def test_lock_drops_the_flow(self):
        """`locked` shoxi oqimni ham yopadi.

        Oqim qolganda qulf tugagan zahoti foydalanuvchi eski `verify` oqimiga
        (unutilgan `asked` bayrog'i bilan) qaytardi — so'rov yangilanmas edi.
        Faqat uzunlik solishtiriladi: oqimning o'zini taqqoslash xato xabarida
        foydalanuvchi yozgan ochiq PIN'ni chop etardi.
        """
        self.gate.stage(1, last_auth=self.stale)
        self.assertEqual(len(self.gate._flows), 1, "tekshiruv oqimi ochiq")
        for _ in range(pingate.MAX_ATTEMPTS):
            self.gate.submit(1, "0000")
        self.assertEqual(len(self.gate._flows), 0, "qulf o'rnatilgach oqim yopiladi")

    def test_admin_reset_clears_the_attempt_counter(self):
        """`/pinreset` qulfni olib tashlaydi — hisob ham tozalanadi.

        Aks holda admin qulfni ochgach ham 5-xato yozuvi qolardi va yangi
        PIN'ning birinchi xatosi darhol yangi qulf o'rnatardi.
        """
        self.gate.stage(1, last_auth=self.stale)
        for _ in range(pingate.MAX_ATTEMPTS - 1):
            self.gate.submit(1, "0000")
        self.assertEqual(self.gate.attempts_left(1), 1)
        self.gate.reset(1)
        self.assertEqual(self.gate.attempts_left(1), pingate.MAX_ATTEMPTS)
        # Admin yangi PIN'ni qayta o'rnatgach ham birinchi xato qulf emas
        self.store.set_pin(1, b"s" * 16, pingate.hash_pin("4913", b"s" * 16))
        self.assertEqual(self.gate.stage(1, last_auth=self.stale), "verify")
        self.assertEqual(self.gate.submit(1, "0000"), "wrong")
        self.assertEqual(self.gate.lock_left(1), 0.0)

    def test_reset_failure_keeps_lock_and_attempts(self):
        """A1 (deferred fix): `store.clear` ishlamasa qulf va hisob qolishi shart.

        Eski tartibda `reset` avval `_locks`/`_attempts`ni pop qilardi — Postgres
        o'lik paytdagi `/pinreset` qatorni o'chira olmasligiicha qulfni jimina
        ko'tarib, PIN taxmin byudjetini ham nollardi (fail-open).
        """
        self.gate.stage(1, last_auth=self.stale)
        for _ in range(pingate.MAX_ATTEMPTS):
            self.gate.submit(1, "0000")
        self.assertEqual(self.gate.lock_left(1), pingate.LOCK_SECONDS)
        self.store.unreachable = True
        with self.assertRaises(pingate.PinUnavailable):
            self.gate.reset(1)
        self.assertGreater(self.gate.lock_left(1), 0.0, "clear o'lsa qulf qoladi")
        self.assertEqual(self.gate.stage(1, last_auth=self.stale), "locked")
        self.assertEqual(self.gate.attempts_left(1), 0, "hisob ham o'chmaydi")

    def test_verify_uses_a_constant_time_comparison(self):
        """Spec talabi: `hmac.compare_digest`.

        Mutatsiya (`==`) xatti-harakatni o'zgartirmaydi — uni shu yol bilan
        ushlash mumkin emas, qolgan yagona himoya manbani tekshirish.

        `assertTrue(... in ...)` ishlatiladi, `assertIn` emas: ikkinchisi yiqilganda
        butun metod manbasini `%r not found in %r` ko'rinishida chop etadi. Manbada
        hozircha PIN/hash yo'q, ammo xato xabarini minimal ushlash — bu suite'dagi
        boshqa o'rinlarning qoidasi ham. To'liq nom tekshiriladi, shuning uchun
        mahalliy `compare_digest = lambda a, b: a == b` almashtiruvi ham ushlanadi.
        """
        src = inspect.getsource(pingate.Gate._verify)
        self.assertTrue("hmac.compare_digest" in src,
                        "hash solishtirish vaqtga bog'liq bo'lmasin")


class AttemptLedger(unittest.TestCase):
    """Urinishlar hisobi — foydalanuvchiga tegishli, oqim holatidan mustaqil."""

    def setUp(self):
        self.clock = Clock()
        self.store = FakeStore()
        self.gate = pingate.Gate(self.store, clock=self.clock)
        self.store.set_pin(1, b"s" * 16, pingate.hash_pin("4913", b"s" * 16))
        self.stale = self.clock() - pingate.PIN_TTL - 1

    def test_counter_window_equals_the_lock_window(self):
        """Qoida: hisob `LOCK_SECONDS` davomida yashaydi va o'sha deraza o'tgach
        (qulf bo'lmasa) noldan qayta boshlanadi. `FLOW_TTL` undan qisqa."""
        self.gate.stage(1, last_auth=self.stale)
        for _ in range(pingate.MAX_ATTEMPTS - 1):
            self.assertEqual(self.gate.submit(1, "0000"), "wrong")
        self.assertEqual(self.gate.attempts_left(1), 1)
        # Oqim eskirgach ham hisob joyida (bu — asosiy hujum)
        self.clock.advance(pingate.FLOW_TTL + 1)
        self.assertEqual(self.gate.attempts_left(1), 1)
        self.assertEqual(self.gate.stage(1, last_auth=self.stale), "verify")
        self.assertEqual(self.gate.submit(1, "0000"), "locked")
        # Hisob derazasi o'tgach qulf ham tugaydi: byudjet to'liq qaytadi
        self.clock.advance(pingate.LOCK_SECONDS)
        self.assertEqual(self.gate.lock_left(1), 0.0)
        self.assertEqual(self.gate.attempts_left(1), pingate.MAX_ATTEMPTS)
        self.assertEqual(self.gate.submit(1, "0000"), "wrong")

    def test_correct_pin_refills_the_budget(self):
        self.gate.stage(1, last_auth=self.stale)
        self.gate.submit(1, "0000")
        self.assertEqual(self.gate.attempts_left(1), pingate.MAX_ATTEMPTS - 1)
        self.assertEqual(self.gate.submit(1, "4913"), "granted")
        self.assertEqual(self.gate.attempts_left(1), pingate.MAX_ATTEMPTS)

    def test_new_flow_after_wrong_guesses_keeps_the_debt(self):
        """`/start` (cancel) yoki `newpin` qayta ochilgan oqim hisobni yumaydi."""
        self.gate.stage(1, last_auth=self.stale)
        for _ in range(pingate.MAX_ATTEMPTS - 2):
            self.gate.submit(1, "0000")
        self.assertEqual(self.gate.attempts_left(1), 2)
        self.gate.cancel(1)                       # /start: oqim o'chdi, hisob qoldi
        self.assertEqual(self.gate.attempts_left(1), 2)
        self.assertEqual(self.gate.stage(1, last_auth=self.stale), "verify")
        self.gate.submit(1, "0000")
        self.assertEqual(self.gate.attempts_left(1), 1)
        self.store.rows.clear()                   # admin PIN'ni o'chirdi: newpin yo'li
        self.assertEqual(self.gate.submit(1, "0000"), "newpin")
        self.assertEqual(self.gate.attempts_left(1), 1, "qayta o'rnatish hisobni yumaydi")

    def test_lock_lives_across_a_second_flow(self):
        self.gate.stage(1, last_auth=self.stale)
        for _ in range(pingate.MAX_ATTEMPTS):
            self.gate.submit(1, "0000")
        self.clock.advance(pingate.LOCK_SECONDS - 1)
        self.assertEqual(self.gate.stage(1, last_auth=self.stale), "locked")
        self.assertGreater(self.gate.lock_left(1), 0.0)
        self.assertEqual(self.gate.submit(1, "4913"), "locked")


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=()):
        self.conn.executed.append((" ".join(sql.split()), params))

    def fetchone(self):
        return self.conn.row

    def fetchall(self):
        return self.conn.rows or []


class FakeConnection:
    def __init__(self, row=None, rows=None, broken=False):
        self.executed = []
        self.row = row
        self.rows = rows
        self.closed = 0
        if broken:
            raise ConnectionError("Postgres ulanmadi")

    def cursor(self):
        return FakeCursor(self)

    @contextlib.contextmanager
    def transaction(self):
        yield

    def close(self):
        self.closed += 1


class PinStore(unittest.TestCase):
    def test_register_creates_the_table_once(self):
        conn = FakeConnection()
        store = pingate.PinStore("postgresql://x/y", connector=lambda dsn: conn)
        store.register()
        sql = next(s for s, _ in conn.executed if "CREATE" in s)
        self.assertIn("CREATE TABLE IF NOT EXISTS user_pin", sql)
        self.assertIn("salt BYTEA", sql)

    def test_get_returns_bytes(self):
        conn = FakeConnection(row=(memoryview(b"s" * 16), memoryview(b"h" * 32)))
        store = pingate.PinStore("dsn", connector=lambda dsn: conn)
        row = store.get(42)
        self.assertEqual(row["salt"], b"s" * 16)
        self.assertEqual(row["pin_hash"], b"h" * 32)
        sql, params = next((s, p) for s, p in conn.executed if "SELECT" in s)
        self.assertIn("FROM user_pin WHERE user_id=%s", sql)
        self.assertEqual(params, (42,))

    def test_get_none_when_absent(self):
        store = pingate.PinStore("dsn", connector=lambda dsn: FakeConnection(row=None))
        self.assertIsNone(store.get(42))

    def test_set_pin_upserts_four_params(self):
        conn = FakeConnection()
        store = pingate.PinStore("dsn", connector=lambda dsn: conn)
        store.set_pin(42, b"s" * 16, b"h" * 32)
        sql, params = next((s, p) for s, p in conn.executed if "user_pin" in s)
        self.assertIn("ON CONFLICT (user_id) DO UPDATE", sql)
        self.assertEqual(params[:3], (42, b"s" * 16, b"h" * 32))
        self.assertIsInstance(params[3], float)

    def test_clear_deletes(self):
        conn = FakeConnection()
        store = pingate.PinStore("dsn", connector=lambda dsn: conn)
        store.clear(42)
        delete = next(s for s, _ in conn.executed if "DELETE" in s)
        self.assertIn("DELETE FROM user_pin WHERE user_id=%s", delete)

    def test_broken_connection_raises_pin_unavailable(self):
        def connector(dsn):
            return FakeConnection(broken=True)
        store = pingate.PinStore("dsn", connector=connector)
        with self.assertRaises(pingate.PinUnavailable):
            store.get(42)

    def test_cached_connection_is_dropped_after_failure(self):
        calls = []

        def connector(dsn):
            calls.append(dsn)
            return FakeConnection(broken=(len(calls) == 1)) if len(calls) == 1 else FakeConnection()

        store = pingate.PinStore("dsn", connector=connector)
        with self.assertRaises(pingate.PinUnavailable):
            store.get(42)
        store.get(42)  # ikkinchi urinish yangi ulanish ochadi
        self.assertEqual(len(calls), 2)

    def test_a_dead_connection_is_dropped_not_reused(self):
        # Neon pooler idle'da uzadi: ulanish OCHILGAN, keyin so'rov o'ldi.
        # Kesh'dagi o'lik ulanish qolsa gate abadiy `unavailable` bo'lib qoladi.
        made = []

        def connector(dsn):
            made.append(DeadConnection() if not made else FakeConnection(row=None))
            return made[-1]

        store = pingate.PinStore("dsn", connector=connector)
        with self.assertRaises(pingate.PinUnavailable):
            store.get(42)
        self.assertIsNone(store.get(42), "ikkinchi urinish yangi ulanishda o'qiydi")
        self.assertEqual(len(made), 2)
        self.assertEqual(made[0].closed, 1, "o'lik ulanish yopilgan bo'lishi kerak")

    def test_text_user_id_is_cast_to_bigint_param(self):
        # callback va `/pinreset` ID'ni matn beradi: `int` ularni bitta qatorga
        # yig'adi, son bo'lmaganini esa dardagi joyda bildiradi (baza holati
        # emas — shuning uchun PinUnavailable EMAS).
        conn = FakeConnection()
        store = pingate.PinStore("dsn", connector=lambda dsn: conn)
        store.set_pin("42", b"s" * 16, b"h" * 32)
        params = next(p for s, p in conn.executed if "user_pin" in s)
        self.assertEqual(params[:1], (42,))
        with self.assertRaises(ValueError):
            store.clear("abc")

    def test_get_row_is_real_bytes_not_a_memoryview(self):
        # driver BYTEA'ni memoryview qaytarsa ham `bytes` bo'lishi shart —
        # Gate `hmac.compare_digest`ga bayt ko'rinishini oladi.
        conn = FakeConnection(row=(memoryview(b"s" * 16), memoryview(b"h" * 32)))
        store = pingate.PinStore("dsn", connector=lambda dsn: conn)
        row = store.get(42)
        self.assertIsInstance(row["salt"], bytes)
        self.assertIsInstance(row["pin_hash"], bytes)

    def test_failure_text_never_leaks_the_dsn_or_password(self):
        # subTest yorligi doimiy bo'ladi: DSN'ning o'zini yozilsa unittest
        # butun conninfo'ni (parol bilan) subTest nomidan chop etardi.
        for form, dsn in (
            ("uri", "postgresql://pinbot:SuperSecret@ep-x.pooler.neon.tech/db"),
            ("kv", "host=ep-x dbname=d user=pinbot password=SuperSecret"),
        ):
            with self.subTest(form=form):
                conn = LeakConnection("connection to ep-x failed: " + dsn)
                store = pingate.PinStore(dsn, connector=lambda dsn: conn)
                with self.assertRaises(pingate.PinUnavailable) as caught:
                    store.get(42)
                text = str(caught.exception)
                self.assertNotIn("SuperSecret", text)
                self.assertNotIn(dsn, text)
                self.assertIn("connection to ep-x failed", text, "asl sabab saqlanadi")

    def test_quoted_conninfo_password_never_leaks(self):
        # libpq xato matnida conninfo'ni QAVQSIZ qaytaradi: eski ajratgich
        # (`replace("'", " ")` + `split("=")`) `password='...'`dan bo'sh satr
        # olar, parol `_secrets`ga umuman kirmasdi.
        dsn = "host=ep-x.pooler.neon.tech dbname=d user=pinbot password='FakePw123'"
        conn = LeakConnection("connection failed: user=pinbot password=FakePw123")
        store = pingate.PinStore(dsn, connector=lambda dsn: conn)
        with self.assertRaises(pingate.PinUnavailable) as caught:
            store.get(42)
        text = str(caught.exception)
        self.assertNotIn("FakePw123", text)
        self.assertIn("connection failed", text, "sabab saqlanadi")

    def test_percent_encoded_uri_password_redacted_in_both_forms(self):
        # Parol URI'da kodlangan (`Fake%40Pw123`), xato matni uni decoded
        # (`Fake@Pw123`) shaklda ham qaytarganida himoyalanishi kerak.
        dsn = "postgresql://pinbot:Fake%40Pw123@ep-x.pooler.neon.tech/db"
        conn = LeakConnection("auth failed for Fake@Pw123 / Fake%40Pw123")
        store = pingate.PinStore(dsn, connector=lambda dsn: conn)
        with self.assertRaises(pingate.PinUnavailable) as caught:
            store.get(42)
        text = str(caught.exception)
        self.assertNotIn("Fake@Pw123", text)
        self.assertNotIn("Fake%40Pw123", text)
        self.assertIn("auth failed for", text, "sabab saqlanadi")

    def test_raised_error_carries_no_exception_chain(self):
        # Matn tozalandi-yu, lekin `from error` xom psycopg xatosini
        # `__cause__`da saqlaydi: `logging.exception` / `exc_info=True`
        # zanjirni chiqarib, `_reason` qizil ro'yxatini aylanib o'tadi.
        for kind, prefix in (("cursor", "RuntimeError:"),
                             ("connector", "ConnectionError:")):
            with self.subTest(stage=kind):
                if kind == "cursor":
                    conn = LeakConnection("raw failure: password=FakePw123")
                    store = pingate.PinStore(
                        "host=ep-x dbname=d user=pinbot password='FakePw123'",
                        connector=lambda dsn: conn)
                else:
                    store = pingate.PinStore(
                        "dsn", connector=lambda dsn: FakeConnection(broken=True))
                with self.assertRaises(pingate.PinUnavailable) as caught:
                    store.get(42)
                error = caught.exception
                self.assertIsNone(error.__cause__)
                self.assertTrue(error.__suppress_context__)
                rendered = "".join(traceback.format_exception(
                    type(error), error, error.__traceback__))
                # Zanjir rendering'da ikkinchi bo'lim bo'lmasligi kerak:
                # yagona Traceback sarlavhasi — PinUnavailable'ning o'zi,
                # parol esa hech bir qismda uchramaydi.
                self.assertLessEqual(
                    rendered.count("Traceback (most recent call last):"), 1)
                self.assertNotIn("During handling", rendered)
                self.assertNotIn("FakePw123", rendered)
                # Debuggability: matn asl xato turini saqlaydi (zanjirsiz).
                self.assertTrue(str(error).startswith(prefix), kind)

    def test_garbage_row_becomes_pin_unavailable(self):
        # `bytes(row[0])` `_run` himoyasidan tashqarida bo'lsa, NULL/ma'u
        # qator `Gate`ning `except PinUnavailable`iga kirmaydigan TypeError
        # bo'lib chiqadi — "har qanday saqlash xatosi PinUnavailable"
        # kontrakty buziladi.
        for tag, row in (("null", (None, None)), ("text", ("junk", None)),
                         ("opaque", object())):
            with self.subTest(row=tag):
                conn = FakeConnection(row=row)
                store = pingate.PinStore("dsn", connector=lambda dsn: conn)
                with self.assertRaises(pingate.PinUnavailable):
                    store.get(42)

    def test_psycopg_connect_bounds_statements_and_keeps_timeouts(self):
        # Neon pooler `options="-c ..."` startup parametrini RAD ETADI
        # ("unsupported startup parameter in options" — jonli sinovda
        # ko'rildi). Chegara endi har tranzaksiyada SET LOCAL bilan
        # (test_statements_run_inside_a_local_timeout_transaction).
        src = inspect.getsource(pingate.PinStore._psycopg_connect)
        self.assertNotIn("options=", src,
                         "pooler startup options'ni qabilmaydi")
        self.assertTrue("connect_timeout=8" in src)
        self.assertTrue("autocommit=True" in src)

    def test_statements_run_inside_a_local_timeout_transaction(self):
        # Teshik socket/PIN so'rovi qulfni cheksiz ushlamasligi uchun
        # statement_timeout MAVJO bo'lishi shart — lekin pooler uchun
        # tranzaksiya ichida, SET LOCAL ko'rinishida.
        conn = FakeConnection(row=(memoryview(b"s" * 16), memoryview(b"h" * 32)))
        store = pingate.PinStore("dsn", connector=lambda dsn: conn)
        store.get(42)
        sqls = [s for s, _ in conn.executed]
        self.assertEqual(sqls[0], "SET LOCAL statement_timeout = 5000")
        self.assertIn("SELECT salt, pin_hash", sqls[1])

    def test_one_cached_connection_is_shared_serially_by_threads(self):
        # Task 7 `asyncio.to_thread` orqali chaqiradi: bitta ulanish ikki
        # thread'da bir vaqtda ishlamasligi kerak — psycopg buni o'zi himoya
        # qilmaydi, shuning uchun PinStore o'q bilan ketma-ketlashtiradi.
        conn = StrictConnection()
        store = pingate.PinStore("dsn", connector=lambda dsn: conn)
        with ThreadPoolExecutor(max_workers=8) as pool:
            granted = list(pool.map(lambda _: store.get(42) is not None, range(8)))
        self.assertTrue(all(granted), granted)
        self.assertEqual(conn.overlaps, 0, "ulanish ikki thread'da bir vaqtda")


class DeadConnection:
    """Ulanib bo'lgandan keyin o'lgan holat: `cursor()` da u qaytarilmaydi."""

    def __init__(self):
        self.closed = 0

    def cursor(self):
        raise ConnectionError("server closed the connection unexpectedly")

    @contextlib.contextmanager
    def transaction(self):
        raise ConnectionError("server closed the connection unexpectedly")
        yield

    def close(self):
        self.closed += 1


class LeakConnection:
    def __init__(self, message):
        self.message = message
        self.closed = 0

    def cursor(self):
        raise RuntimeError(self.message)

    @contextlib.contextmanager
    def transaction(self):
        raise RuntimeError(self.message)
        yield

    def close(self):
        self.closed += 1


class StrictCursor:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        self.conn.active += 1
        if self.conn.active > 1:
            self.conn.overlaps += 1
            raise RuntimeError("connection busy")
        return self

    def __exit__(self, *exc):
        self.conn.active -= 1
        return False

    def execute(self, sql, params=()):
        time.sleep(0.02)

    def fetchone(self):
        return (b"s" * 16, b"h" * 32)


class StrictConnection:
    def __init__(self):
        self.active = 0
        self.overlaps = 0

    def cursor(self):
        return StrictCursor(self)

    @contextlib.contextmanager
    def transaction(self):
        yield

    def close(self):
        pass

