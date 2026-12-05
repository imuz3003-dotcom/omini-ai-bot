"""Instaniya uxlamasligi uchun o'z-o'zini ping qilish sikli.

Render Free ~15 daqiqadan kiruvchi so'rovsiz bo'lsa instansiyani
uyquga yotqizadi; keyingi birinchi xabar 40–60 sekundlik sovuq start
bo'ladi. Bu sikl har `INTERVAL_S`da o'z `/health` manziliga so'rov
yuborib, instaniyani tirik ushlab turadi.

`sleep`/`fetch` inject qilinadi — siklni tarmoqsiz sinash uchun.
"""
import logging

INTERVAL_S = 8 * 60


async def ping_loop(url, sleep, fetch):
    """Cheksiz sikl: uyqu -> fetch(url). fetch xatosi faqat logga yoziladi,
    sikl o'lmaydi. Bekor qilish (CancelledError) bilan to'xtaydi."""
    while True:
        await sleep(INTERVAL_S)
        try:
            await fetch(url)
        except Exception as error:
            logging.warning("Keepalive ping o'tmadi: %s", error)
