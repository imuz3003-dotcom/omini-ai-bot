"""videodl moduli — YouTube havoladan yuklab olishning sof mantiqi.

Nima uchun alohida: yt-dlp subprocess'ini unit-testda ishga tushirib bo'lmaydi,
lekin URL tasnifi, qator qurish va xato tasnifi — funksiyaning eng ko'p
sinadigan qismlari — Telegram'siz tekshiriladi.

Ishga tushirish:  python -m unittest test_videodl -v
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

import videodl


class YoutubeVideoId(unittest.TestCase):
    def test_watch_url_returns_id(self):
        self.assertEqual(
            videodl.video_id("https://www.youtube.com/watch?v=dQw4w9WgXcQ"),
            "dQw4w9WgXcQ")

    def test_short_url_returns_id(self):
        self.assertEqual(
            videodl.video_id("https://youtu.be/dQw4w9WgXcQ"),
            "dQw4w9WgXcQ")

    def test_shorts_url_returns_id(self):
        self.assertEqual(
            videodl.video_id("https://youtube.com/shorts/abc123-XY9"),
            "abc123-XY9")

    def test_extra_params_ignored(self):
        self.assertEqual(
            videodl.video_id(
                "https://www.youtube.com/watch?si=xyz&v=dQw4w9WgXcQ&t=42"),
            "dQw4w9WgXcQ")

    def test_non_youtube_rejected(self):
        for url in ("https://vk.com/video123",
                    "https://example.com/watch?v=abc"):
            self.assertIsNone(videodl.video_id(url), url)

    def test_youtube_without_id_rejected(self):
        for url in ("https://youtube.com/",
                    "https://www.youtube.com/results?search_query=hi",
                    "youtube.com/watch?v=abc",
                    ""):
            self.assertIsNone(videodl.video_id(url), repr(url))

    def test_instagram_reel_returns_shortcode(self):
        self.assertEqual(
            videodl.video_id("https://www.instagram.com/reel/DgiLhGbOACI/"
                             "?utm_source=ig_web_copy_link&cnvx=NTc4MTIwNjQ2YQ=="),
            "DgiLhGbOACI")

    def test_instagram_p_and_tv_paths(self):
        self.assertEqual(videodl.video_id("https://instagram.com/p/Abc123/"), "Abc123")
        self.assertEqual(videodl.video_id("https://www.instagram.com/tv/Abc123"), "Abc123")

    def test_instagram_bare_page_rejected(self):
        for url in ("https://www.instagram.com/",
                    "https://www.instagram.com/username/",
                    "https://www.instagram.com/explore/tags/cat/"):
            self.assertIsNone(videodl.video_id(url), url)

    def test_tiktok_video_url_returns_id(self):
        self.assertEqual(
            videodl.video_id("https://www.tiktok.com/@user/video/7123456789012345678"
                             "?is_from_webapp=1&sender_device=pc"),
            "7123456789012345678")

    def test_tiktok_short_link_accepted(self):
        self.assertEqual(videodl.video_id("https://vm.tiktok.com/ZMabcdef1/"),
                         "ZMabcdef1")

    def test_tiktok_bare_profile_rejected(self):
        for url in ("https://www.tiktok.com/",
                    "https://www.tiktok.com/@username"):
            self.assertIsNone(videodl.video_id(url), url)


class BuildArgs(unittest.TestCase):
    def setUp(self):
        self.outdir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_out")
        self.args = videodl.build_args("https://youtu.be/abc", self.outdir, node=None)

    def test_core_flags_present(self):
        for flag in ("--no-playlist", "--max-filesize", "45M", "--remux-video", "mp4"):
            self.assertIn(flag, self.args)

    def test_format_selector_prefers_muxed_mp4(self):
        i = self.args.index("-f")
        self.assertIn("b[ext=mp4]", self.args[i + 1])

    def test_output_name_carries_title(self):
        i = self.args.index("-o")
        self.assertIn("%(title)s", self.args[i + 1])
        self.assertTrue(self.args[i + 1].startswith(self.outdir), self.args[i + 1])

    def test_url_is_last(self):
        self.assertEqual(self.args[-1], "https://youtu.be/abc")

    def test_js_runtime_added_only_with_node(self):
        with_node = videodl.build_args("https://youtu.be/abc", self.outdir, node="C:/node.exe")
        self.assertIn("--js-runtimes", with_node)
        self.assertNotIn("--js-runtimes", self.args)


class ClassifyFailure(unittest.TestCase):
    def test_file_too_large(self):
        log = 'ERROR:Requested format is not available ... File is larger than max-filesize'
        self.assertEqual(videodl.classify_failure(log, timed_out=False), "too_large")

    def test_bot_check(self):
        log = ("ERROR: Sign in to confirm you're not a bot. "
               "This helps keep out bots and abusive scripts.")
        self.assertEqual(videodl.classify_failure(log, timed_out=False), "blocked")

    def test_video_unavailable(self):
        log = "ERROR: Video unavailable. This video has been removed."
        self.assertEqual(videodl.classify_failure(log, timed_out=False), "unavailable")

    def test_instagram_login_required_is_unavailable(self):
        log = "ERROR: Login required: To access this reel, please log into your account."
        self.assertEqual(videodl.classify_failure(log, timed_out=False), "unavailable")

    def test_timeout_wins_over_log(self):
        self.assertEqual(videodl.classify_failure("partial log", timed_out=True), "timeout")

    def test_unknown_log_is_generic(self):
        self.assertEqual(videodl.classify_failure("boom", timed_out=False), "generic")

    def test_every_kind_has_user_message(self):
        for kind in ("too_large", "blocked", "unavailable", "timeout", "generic"):
            msg = videodl.FAILURE_MESSAGES[kind]
            self.assertTrue(msg and msg.strip(), kind)


if __name__ == "__main__":
    unittest.main()
