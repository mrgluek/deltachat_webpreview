"""AI_CHAIN: one ordered provider:model chain for /ai, /tldr and friends. No network, no real database."""
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from unittest.mock import MagicMock, patch

os.environ.setdefault("DB_PATH", tempfile.NamedTemporaryFile(suffix=".db", delete=False).name)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bot

_REAL_LOG_AI_CHAIN = bot.database.log_ai_chain


def _gemini_ok(text="Gemini answer."):
    return {"candidates": [{"content": {"parts": [{"text": text}]}}]}


def _or_ok(model, text="OpenRouter answer."):
    return {"model": model, "choices": [{"message": {"content": text}}]}


class FakeNet:
    """Stands in for bot._urlopen. `plan` maps "gemini:<model>" / "openrouter:<model>" to an outcome:
    "ok", an HTTP code (int), "timeout" or "empty". Unlisted steps fail with 503. Time advances `cost` s per call."""

    def __init__(self, plan, cost=1.0):
        self.plan = plan
        self.cost = cost
        self.calls = []
        self.limits = []
        self.now = 1_000_000.0

    def clock(self):
        return self.now

    def __call__(self, req, timeout=None):
        self.now += self.cost
        if "openrouter.ai" in req.full_url:
            key = "openrouter:" + json.loads(req.data)["model"]
        else:
            key = "gemini:" + req.full_url.split("/models/")[1].split(":generateContent")[0]
        self.calls.append((key, timeout))
        payload = json.loads(req.data)
        self.limits.append(payload.get("maxOutputTokens") or payload.get("generationConfig", {}).get("maxOutputTokens")
                           or payload.get("max_tokens"))
        outcome = self.plan.get(key, 503)
        if isinstance(outcome, list):  # a sequence of outcomes, one per call of the same step
            outcome = outcome.pop(0)
        if outcome in ("cut", "cut_empty"):
            text = "" if outcome == "cut_empty" else "A cut-off answer that is long enough to be trimmed back. And a half sen"
            if key.startswith("gemini:"):
                body = {"candidates": [{"finishReason": "MAX_TOKENS", "content": {"parts": [{"text": text}]}}],
                        "usageMetadata": {"promptTokenCount": 11, "candidatesTokenCount": 7, "thoughtsTokenCount": 99}}
            else:
                body = {"model": key.split(":", 1)[1], "usage": {"prompt_tokens": 11, "completion_tokens": 7},
                        "choices": [{"finish_reason": "length", "message": {"content": text}}]}
            m = MagicMock()
            m.__enter__.return_value.read.return_value = json.dumps(body).encode()
            return m
        if outcome == "timeout":
            raise TimeoutError("timed out")
        if isinstance(outcome, int):
            raise urllib.error.HTTPError(req.full_url, outcome, "err", {}, None)
        body = {"candidates": []} if outcome == "empty" else (
            _gemini_ok() if key.startswith("gemini:") else _or_ok(key.split(":", 1)[1]))
        m = MagicMock()
        m.__enter__.return_value.read.return_value = json.dumps(body).encode()
        return m

    @property
    def keys(self):
        return [k for k, _ in self.calls]


class ChainBase(unittest.TestCase):
    def setUp(self):
        bot._GEMINI_MODEL_COOLDOWNS.clear()
        bot._OPENROUTER_COOLDOWNS.clear()
        bot._GEMINI_KEY_BACKOFF.clear()
        bot._GEMINI_TOOLS_BACKOFF.clear()
        self.stats = MagicMock()
        patches = [
            patch.object(bot, "GEMINI_API_KEY", "g_secret_key"),
            patch.object(bot, "OPENROUTER_API_KEY", "or_secret_key"),
            patch.object(bot, "GEMINI_SEARCH_API_KEY", ""),
            patch.object(bot, "GEMINI_TOOLS", []),
            patch.object(bot.database, "log_api_call"),
            patch.object(bot.database, "log_ai_chain", self.stats),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def run_chain(self, chain, plan, cost=1.0, **kw):
        net = FakeNet(plan, cost)
        with patch.object(bot, "AI_CHAIN", bot._parse_ai_chain(chain)), \
             patch.object(bot, "_urlopen", net), patch("bot.time.time", net.clock):
            return net, bot._call_gemini_api("hi", **kw)


class ParseTest(unittest.TestCase):
    def test_mixed_repeated_and_colons(self):
        got = bot._parse_ai_chain(
            "openrouter:anthropic/claude-haiku-5.5, gemini:models/gemini-4-hydrogen,openrouter:qwen/qwen3.8-27b:free,gemini:gemini-4-hydrogen")
        self.assertEqual(got, [("openrouter", "anthropic/claude-haiku-5.5"), ("gemini", "gemini-4-hydrogen"),
                               ("openrouter", "qwen/qwen3.8-27b:free"), ("gemini", "gemini-4-hydrogen")])

    def test_invalid_entries_are_ignored(self):
        with self.assertLogs("webpreview_bot", "WARNING") as cm:
            got = bot._parse_ai_chain("nope:x,gemini:,justamodel,,gemini:ok")
        self.assertEqual(got, [("gemini", "ok")])
        self.assertEqual(len(cm.records), 3)

    def test_unset_is_empty(self):
        self.assertEqual(bot._parse_ai_chain(""), [])
        self.assertEqual(bot.AI_CHAIN, [] if not os.environ.get("AI_CHAIN") else bot.AI_CHAIN)


class ChainTest(ChainBase):
    def test_order_and_first_success_stops(self):
        net, ans = self.run_chain("openrouter:haiku,gemini:g1,gemini:g2", {"openrouter:haiku": 503, "gemini:g1": "ok"})
        self.assertEqual(net.keys, ["openrouter:haiku", "gemini:g1"])
        self.assertEqual(ans.model, "g1")

    def test_haiku_first_wins(self):
        net, ans = self.run_chain("openrouter:haiku,gemini:g1", {"openrouter:haiku": "ok"})
        self.assertEqual(net.keys, ["openrouter:haiku"])
        self.assertEqual(ans, "OpenRouter answer.")

    def test_mixed_and_repeated_provider(self):
        plan = {"gemini:g1": 503, "openrouter:o1": 503, "gemini:g2": "ok"}
        net, ans = self.run_chain("gemini:g1,openrouter:o1,gemini:g2,openrouter:o3", plan)
        self.assertEqual(net.keys, ["gemini:g1", "openrouter:o1", "gemini:g2"])
        self.assertEqual(ans.model, "g2")

    def test_same_model_repeated_is_tried_per_step_only_once_in_cooldown(self):
        net, ans = self.run_chain("gemini:g1,openrouter:o1,gemini:g1", {})
        self.assertIsNone(ans)
        # g1 failed with 503, so its second step is skipped (cooldown); each step reaches the network at most once
        self.assertEqual(net.keys, ["gemini:g1", "openrouter:o1"])

    def test_openrouter_skipped_for_audio_chain_continues(self):
        net, ans = self.run_chain("openrouter:o1,gemini:g1", {"gemini:g1": "ok"},
                                  media_bytes=b"audio", media_mime="audio/ogg")
        self.assertEqual(net.keys, ["gemini:g1"])
        self.assertEqual(ans.model, "g1")

    def test_audio_with_haiku_first_goes_straight_to_gemini(self):
        net, ans = self.run_chain("openrouter:anthropic/claude-haiku-5.5,gemini:g1,gemini:g2",
                                  {"gemini:g1": "ok"}, cost=5.0, media_bytes=b"audio", media_mime="audio/ogg")
        self.assertEqual(net.keys, ["gemini:g1"])              # no OpenRouter call
        self.assertEqual(net.now, 1_000_000.0 + 5.0)           # only Gemini's own call took time: no wait, no timeout
        self.assertEqual(bot._OPENROUTER_COOLDOWNS, {})        # Haiku was not marked as failed
        self.assertEqual(ans.model, "g1")

    def test_openrouter_still_gets_images(self):
        net, ans = self.run_chain("openrouter:o1,gemini:g1", {"openrouter:o1": "ok"},
                                  image_bytes=b"img", image_mime="image/png")
        self.assertEqual(net.keys, ["openrouter:o1"])

    def test_gemma_skipped_for_media(self):
        net, ans = self.run_chain("gemini:gemma-4-31b-it,gemini:g1", {"gemini:g1": "ok"}, image_bytes=b"i")
        self.assertEqual(net.keys, ["gemini:g1"])

    def test_missing_keys_skip_provider(self):
        with patch.object(bot, "OPENROUTER_API_KEY", ""):
            net, ans = self.run_chain("openrouter:o1,gemini:g1", {"gemini:g1": "ok"})
        self.assertEqual(net.keys, ["gemini:g1"])

    def test_search_ignores_chain(self):
        with patch.object(bot, "GEMINI_SEARCH_API_KEY", "s_key"), patch.object(bot, "GEMINI_SEARCH_MODELS", ["gs"]):
            net, ans = self.run_chain("openrouter:o1,gemini:g1", {"gemini:gs": "ok"}, search=True)
        self.assertEqual(net.keys, ["gemini:gs"])

    def test_search_has_no_fallback(self):
        with patch.object(bot, "GEMINI_SEARCH_API_KEY", "s_key"), patch.object(bot, "GEMINI_SEARCH_MODELS", ["gs"]):
            net, ans = self.run_chain("openrouter:o1,gemini:g1", {}, search=True)
        self.assertIsNone(ans)
        self.assertEqual(net.keys, ["gemini:gs"])


class CooldownAndBudgetTest(ChainBase):
    def test_503_cooldown_is_short_and_skips_next_request(self):
        net, _ = self.run_chain("openrouter:o1,gemini:g1", {"openrouter:o1": 503, "gemini:g1": "ok"})
        left = bot._OPENROUTER_COOLDOWNS["o1"] - net.now
        self.assertTrue(60 <= left <= 120, left)
        net2, ans = self.run_chain("openrouter:o1,gemini:g1", {"gemini:g1": "ok"})
        self.assertEqual(net2.keys, ["gemini:g1"])

    def test_gemini_503_cooldown_short_and_timeout_five_minutes(self):
        net, _ = self.run_chain("gemini:a,gemini:b,gemini:c", {"gemini:a": 503, "gemini:b": "timeout", "gemini:c": "ok"})
        self.assertTrue(60 <= bot._GEMINI_MODEL_COOLDOWNS["a"] - net.now <= 120)
        self.assertAlmostEqual(bot._GEMINI_MODEL_COOLDOWNS["b"] - net.now, 300, delta=5)

    def test_openrouter_timeout_cooldown_five_minutes(self):
        net, _ = self.run_chain("openrouter:o1,gemini:g1", {"openrouter:o1": "timeout", "gemini:g1": "ok"})
        self.assertAlmostEqual(bot._OPENROUTER_COOLDOWNS["o1"] - net.now, 300, delta=5)

    def test_all_models_of_provider_cooling_down_skip_at_once(self):
        self.run_chain("openrouter:o1,openrouter:o2,gemini:g1", {"gemini:g1": "ok"})
        net, ans = self.run_chain("openrouter:o1,openrouter:o2,gemini:g1", {"gemini:g1": "ok"}, cost=0.0)
        self.assertEqual(net.keys, ["gemini:g1"])
        self.assertEqual(net.now, 1_000_000.0)  # nothing waited

    def test_everything_in_cooldown_makes_no_call(self):
        self.run_chain("openrouter:o1,gemini:g1", {})
        net, ans = self.run_chain("openrouter:o1,gemini:g1", {})
        self.assertEqual(net.calls, [])
        self.assertIsNone(ans)

    def test_max_timeouts_counts_across_groups(self):
        chain = "gemini:a,openrouter:o1,gemini:b,gemini:c"
        net, ans = self.run_chain(chain, {"gemini:a": "timeout", "openrouter:o1": 503, "gemini:b": "timeout", "gemini:c": "ok"})
        self.assertEqual(bot.GEMINI_MAX_TIMEOUTS, 2)
        self.assertNotIn("gemini:c", net.keys)
        self.assertIsNone(ans)

    def test_bound_on_calls_and_total_time(self):
        chain = ",".join(f"gemini:g{i}" for i in range(8)) + "," + ",".join(f"openrouter:o{i}" for i in range(8)) + ",gemini:g0"
        steps = len(bot._parse_ai_chain(chain))
        # slow 503s: Gemini budget is 30 s, OpenRouter 60 s
        net, ans = self.run_chain(chain, {}, cost=7.0)
        self.assertLessEqual(len(net.calls), steps)
        self.assertEqual(len(set(net.keys)), len(net.keys))  # no model is called twice
        elapsed = net.now - 1_000_000.0
        self.assertLessEqual(elapsed, bot.GEMINI_TIME_BUDGET + bot.OPENROUTER_TIME_BUDGET + 7.0)
        self.assertLessEqual(sum(1 for k in net.keys if k.startswith("gemini")), 5)

    def test_per_call_timeout_never_exceeds_remaining_budget(self):
        net, _ = self.run_chain("gemini:a,gemini:b,gemini:c,gemini:d,gemini:e", {}, cost=9.0)
        for _, timeout in net.calls:
            self.assertLessEqual(timeout, 30)


class LogAndStatsTest(ChainBase):
    def test_one_info_line_without_secrets(self):
        with self.assertLogs("webpreview_bot", "INFO") as cm:
            self.run_chain("openrouter:haiku,gemini:g1", {"openrouter:haiku": "timeout", "gemini:g1": "ok"},
                           media_bytes=None)
        lines = [r.getMessage() for r in cm.records if r.getMessage().startswith("AI chain (AI_CHAIN):")]
        self.assertEqual(len(lines), 1)
        self.assertIn("answered by gemini:g1", lines[0])
        self.assertIn("openrouter:haiku=timeout", lines[0])
        for secret in ("secret", "hi"):
            self.assertNotIn(secret, lines[0].replace("openrouter:haiku", ""))

    def test_audio_skip_is_logged(self):
        with self.assertLogs("webpreview_bot", "INFO") as cm:
            self.run_chain("openrouter:o1,gemini:g1", {"gemini:g1": "ok"}, media_bytes=b"a", media_mime="audio/ogg")
        self.assertTrue(any("openrouter:o1=unsupported_media" in r.getMessage() for r in cm.records))

    def test_stats_written_once_per_answer_with_called_models_only(self):
        self.run_chain("openrouter:o1,gemini:g1,gemini:g2", {"openrouter:o1": 503, "gemini:g1": "ok"})
        self.stats.assert_called_once()
        self.assertEqual(self.stats.call_args[0][0], [("openrouter", "o1", "http_503"), ("gemini", "g1", "ok")])

    def test_skipped_steps_not_counted(self):
        self.run_chain("openrouter:o1,gemini:g1", {"gemini:g1": "ok"}, media_bytes=b"a", media_mime="audio/ogg")
        self.assertEqual(self.stats.call_args[0][0], [("gemini", "g1", "ok")])

    def test_real_table_roundtrip(self):
        with tempfile.NamedTemporaryFile(suffix=".db") as f, patch.object(bot.database, "DB_PATH", f.name), \
             patch.object(bot.database, "log_ai_chain", _REAL_LOG_AI_CHAIN):
            bot.database.init_db()
            bot.database.log_ai_chain([("gemini", "g1", "ok"), ("gemini", "g1", "ok"), ("openrouter", "o1", "timeout")])
            self.assertEqual(bot.database.get_ai_chain_stats(0),
                             [("gemini", "g1", "ok", 2), ("openrouter", "o1", "timeout", 1)])


class TruncationTest(ChainBase):
    def test_empty_gemini_answer_from_reasoning_is_retried_with_double_limit(self):
        with self.assertLogs("webpreview_bot", "WARNING") as cm:
            net, ans = self.run_chain("gemini:g1,openrouter:o1", {"gemini:g1": ["cut_empty", "ok"]}, max_tokens=2048)
        self.assertEqual(net.keys, ["gemini:g1", "gemini:g1"])
        self.assertEqual(net.limits, [2048, 4096])
        self.assertEqual(ans.model, "g1")
        warn = [r.getMessage() for r in cm.records if "output limit" in r.getMessage()]
        self.assertEqual(len(warn), 1)
        for part in ("g1", "MAX_TOKENS", "thought_tokens=99", "output_tokens=7", "maxOutputTokens=2048"):
            self.assertIn(part, warn[0])
        self.assertNotIn("half sen", warn[0])
        self.assertEqual(self.stats.call_args[0][0], [("gemini", "g1", "empty_limit"), ("gemini", "g1", "ok")])

    def test_cut_off_answer_is_retried_once_then_used_trimmed(self):
        net, ans = self.run_chain("gemini:g1", {"gemini:g1": ["cut", "cut"]}, max_tokens=2048)
        self.assertEqual(len(net.calls), 2)  # one retry only, never a loop
        self.assertEqual(ans, "A cut-off answer that is long enough to be trimmed back.")

    def test_retry_is_bounded_per_request_across_steps(self):
        net, ans = self.run_chain("gemini:g1,openrouter:o1,gemini:g2",
                                  {"gemini:g1": "cut_empty", "openrouter:o1": "cut_empty", "gemini:g2": "cut_empty"}, max_tokens=2048)
        # steps + 1 retry at most
        self.assertLessEqual(len(net.calls), 3 + 1)
        self.assertIsNone(ans)

    def test_empty_after_retry_moves_to_next_step(self):
        net, ans = self.run_chain("gemini:g1,openrouter:o1", {"gemini:g1": ["cut_empty", "cut_empty"], "openrouter:o1": "ok"})
        self.assertEqual(net.keys, ["gemini:g1", "gemini:g1", "openrouter:o1"])
        self.assertEqual(ans, "OpenRouter answer.")

    def test_openrouter_length_retry_and_log(self):
        with self.assertLogs("webpreview_bot", "WARNING") as cm:
            net, ans = self.run_chain("openrouter:haiku,gemini:g1", {"openrouter:haiku": ["cut_empty", "ok"]}, max_tokens=2048)
        self.assertEqual(net.keys, ["openrouter:haiku", "openrouter:haiku"])
        self.assertEqual(net.limits, [2048 + bot.OPENROUTER_EXTRA_TOKENS, 4096 + bot.OPENROUTER_EXTRA_TOKENS])
        warn = [r.getMessage() for r in cm.records if "finish_reason=length" in r.getMessage()]
        self.assertEqual(len(warn), 1)
        self.assertIn("completion_tokens=7", warn[0])

    def test_retry_limit_capped(self):
        with patch.object(bot, "AI_RETRY_MAX_TOKENS", 3000):
            net, _ = self.run_chain("gemini:g1", {"gemini:g1": ["cut_empty", "ok"]}, max_tokens=2048)
        self.assertEqual(net.limits, [2048, 3000])

    def test_no_retry_when_already_at_cap(self):
        with patch.object(bot, "AI_RETRY_MAX_TOKENS", 2048):
            net, ans = self.run_chain("gemini:g1", {"gemini:g1": "cut"}, max_tokens=2048)
        self.assertEqual(len(net.calls), 1)
        self.assertEqual(ans, "A cut-off answer that is long enough to be trimmed back.")

    def test_search_is_not_retried(self):
        with patch.object(bot, "GEMINI_SEARCH_API_KEY", "s"), patch.object(bot, "GEMINI_SEARCH_MODELS", ["gs"]):
            net, ans = self.run_chain("gemini:g1", {"gemini:gs": "cut"}, search=True)
        self.assertEqual(len(net.calls), 1)

    def test_summary_budgets_default_to_old_values(self):
        self.assertEqual((bot.AI_SUMMARY_TOKENS, bot.AI_SHORT_SUMMARY_TOKENS, bot.AI_SUMMARY_CONTEXT_CHARS), (4096, 2048, 20000))
        self.assertEqual(bot.OPENROUTER_EXTRA_TOKENS, 2048)


class BackwardCompatTest(ChainBase):
    def run_default(self, plan, gem=("g1", "g2"), orm=("o1", "o2")):
        net = FakeNet(plan)
        with patch.object(bot, "AI_CHAIN", []), patch.object(bot, "GEMINI_MODELS", list(gem)), \
             patch.object(bot, "OPENROUTER_MODELS", list(orm)), \
             patch.object(bot, "_urlopen", net), patch("bot.time.time", net.clock):
            return net, bot._call_gemini_api("hi")

    def test_gemini_models_then_openrouter_models(self):
        net, ans = self.run_default({"openrouter:o2": "ok"})
        self.assertEqual(net.keys, ["gemini:g1", "gemini:g2", "openrouter:o1", "openrouter:o2"])
        self.assertEqual(ans.model, "o2")

    def test_gemini_success_first(self):
        net, ans = self.run_default({"gemini:g1": "ok"})
        self.assertEqual(net.keys, ["gemini:g1"])

    def test_legacy_5xx_cooldown_unchanged(self):
        net, _ = self.run_default({"gemini:g1": 503, "gemini:g2": "ok"})
        self.assertAlmostEqual(bot._GEMINI_MODEL_COOLDOWNS["g1"] - net.now, 300, delta=5)

    def test_legacy_default_logs_one_line(self):
        with self.assertLogs("webpreview_bot", "INFO") as cm:
            self.run_default({"gemini:g1": "ok"})
        self.assertEqual(sum(1 for r in cm.records if "answered by gemini:g1" in r.getMessage()), 1)


if __name__ == "__main__":
    unittest.main()
