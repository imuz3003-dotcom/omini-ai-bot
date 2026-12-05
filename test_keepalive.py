"""keepalive moduli — instaniya uxlamasligi uchun o'z-o'zini ping qilish.

Alohida modul: sikl mantiqi (oraliq, xatoga chidam) sof async-test bilan
tekshiriladi; HTTP va bot.py ulanishi glue — jonli sinovda ko'riladi.

Ishga tushirish:  python -m unittest test_keepalive -v
"""

import asyncio
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

import keepalive


class Interval(unittest.TestCase):
    def test_interval_shorter_than_render_sleep(self):
        # Render ~15 daqiqa harakatsizlikdan keyin uxlatadi; sig'im kerak.
        self.assertLess(keepalive.INTERVAL_S, 14 * 60)

    def test_interval_fits_free_hours(self):
        # Uxlashga qo'yib yubormaslik uchun juda ham tezkor bo'lmasin:
        # ping arzon, lekin log shovqini ortmasligi uchun >= 5 min.
        self.assertGreaterEqual(keepalive.INTERVAL_S, 5 * 60)


class PingLoop(unittest.TestCase):
    def test_pings_url_after_each_interval(self):
        calls = []

        async def scenario():
            sleeps = []

            async def fake_sleep(sec):
                sleeps.append(sec)
                if len(sleeps) >= 3:
                    await asyncio.Event().wait()  # siklni shu yerda to'xtat

            async def fake_fetch(url):
                calls.append(url)

            task = asyncio.create_task(
                keepalive.ping_loop("http://x/health", fake_sleep, fake_fetch))
            await asyncio.sleep(0.05)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            return sleeps

        sleeps = asyncio.run(scenario())
        self.assertEqual(calls, ["http://x/health", "http://x/health"])
        self.assertEqual(sleeps, [keepalive.INTERVAL_S] * 3)

    def test_fetch_error_does_not_kill_loop(self):
        async def scenario():
            sleeps = []

            async def fake_sleep(sec):
                sleeps.append(sec)
                if len(sleeps) >= 3:
                    await asyncio.Event().wait()

            async def boom(url):
                raise OSError("network down")

            task = asyncio.create_task(keepalive.ping_loop("u", fake_sleep, boom))
            await asyncio.sleep(0.05)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            return sleeps

        sleeps = asyncio.run(scenario())
        self.assertEqual(len(sleeps), 3)  # ikki marta 'fetch' churq etdi, lekin yashaydi


if __name__ == "__main__":
    unittest.main()
