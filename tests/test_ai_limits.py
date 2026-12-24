"""Daily limits for AI requests (/ai, /tldr, preview summaries)."""
import unittest
from unittest.mock import patch

from tests.fakes import FakeBot
from tests.test_audit_fixes import Setup, DbConnCounter

import bot
import database


class AiLimits(Setup):
    ADMIN = 42

    def setUp(self):
        super().setUp()
        bot._job_ctx.user_id = None
        self.addCleanup(lambda: setattr(bot._job_ctx, "user_id", None))
        self.bot = FakeBot()
        for p in (patch.object(bot, "GEMINI_API_KEY", "key"), patch.object(bot, "OPENROUTER_API_KEY", ""),
                  patch.object(bot, "AI_CHAIN", []), patch.object(bot, "dc_bot_instance", self.bot),
                  patch.object(bot, "_is_dc_admin", side_effect=lambda b, a, cid: cid == self.ADMIN),
                  patch.object(bot, "AI_DAILY_LIMIT", 5, create=True),
                  patch.object(bot, "AI_USER_DAILY_LIMIT", 2, create=True)):
            p.start()
            self.addCleanup(p.stop)
        model = patch.object(bot, "_call_gemini_models", return_value=bot.AIText("An answer.", "m"))
        self.model = model.start()
        self.addCleanup(model.stop)

    def _ask(self, user, prompt):
        bot._job_ctx.user_id = user
        with patch.object(bot, "_send") as send, patch.object(bot, "_react"):
            bot._do_ai_query(self.bot, 1, 1, 7, user, prompt)
        return send.call_args[0][3]

    def test_one_user(self):
        self.assertIn("An answer", self._ask(100, "one"))
        self.assertIn("An answer", self._ask(100, "two"))
        self.assertIn("your 2 AI requests", self._ask(100, "three"))
        self.assertEqual(self.model.call_count, 2)
        self.assertIn("An answer", self._ask(101, "three"))

    def test_all_users_together(self):
        for i in range(5):
            self.assertIn("An answer", self._ask(100 + i, f"q{i}"))
        self.assertIn("daily limit", self._ask(200, "q"))
        self.assertEqual(self.model.call_count, 5)

    def test_the_admin_is_not_limited(self):
        for i in range(7):
            self.assertIn("An answer", self._ask(self.ADMIN, f"q{i}"))

    def test_a_cached_answer_is_free(self):
        for _ in range(4):
            self.assertIn("An answer", self._ask(100, "same"))
        self.assertEqual(self.model.call_count, 1)
        self.assertIn("An answer", self._ask(100, "other"))

    def test_zero_switches_a_limit_off(self):
        with patch.object(bot, "AI_DAILY_LIMIT", 0, create=True), patch.object(bot, "AI_USER_DAILY_LIMIT", 0, create=True):
            for i in range(9):
                self.assertIn("An answer", self._ask(100, f"q{i}"))

    def test_tldr_answers_with_the_reason_and_previews_go_without_a_summary(self):
        self._ask(100, "one")
        self._ask(100, "two")
        bot._job_ctx.user_id = 100
        text = "A long enough paragraph of article text. " * 5
        with patch.object(bot, "_send") as send, patch.object(bot, "_react") as react:
            bot._do_tldr_text(self.bot, 1, 1, 7, 100, text)
        self.assertIn("your 2 AI requests", send.call_args[0][3])
        self.assertEqual(react.call_args[0][3], "⏱")
        caption = bot._format_preview_caption("Title", "https://example.org/a", "readability", 1, jina_markdown=text)
        self.assertEqual(caption, "🔗 [Title](https://example.org/a)")
        self.assertEqual(self.model.call_count, 2)

    def test_the_check_uses_one_connection(self):
        with DbConnCounter() as counter:
            self.assertIsNone(database.reserve_ai_request(100, 5, 2))
        self.assertEqual(counter.count, 1)


if __name__ == "__main__":
    unittest.main()
