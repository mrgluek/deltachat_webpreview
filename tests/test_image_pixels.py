"""2.33.4: MAX_IMAGE_PIXELS setting, JPEG draft(), and the pixel check on every decode path."""
import io
import os
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

_TEST_DB = tempfile.NamedTemporaryFile(suffix=".db", delete=False).name
os.environ["DB_PATH"] = _TEST_DB
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bot
import database
from PIL import Image, ImageFile

database.DB_PATH = _TEST_DB


def _png(w, h, mode="1"):
    buf = io.BytesIO()
    Image.new(mode, (w, h)).save(buf, "PNG")  # a few KB: huge declared size, nothing big in memory
    return buf.getvalue()


def _jpeg(w, h):
    buf = io.BytesIO()
    Image.new("L", (w, h), 90).save(buf, "JPEG", quality=70)
    return buf.getvalue()


class Decoded(BaseException):
    """BaseException: the bot's own `except Exception` must not swallow it."""


class NoDecode:
    """Fails the test if any pixel is decoded."""
    def __enter__(self):
        self.p = patch.object(ImageFile.ImageFile, "load", side_effect=Decoded("pixels decoded"))
        self.p.start()
    def __exit__(self, *a):
        self.p.stop()


class Setting(unittest.TestCase):
    def parse(self, value):
        env = {} if value is None else {"MAX_IMAGE_PIXELS": value}
        with patch.dict(os.environ, env, clear=False):
            if value is None:
                os.environ.pop("MAX_IMAGE_PIXELS", None)
            return bot._env_int("MAX_IMAGE_PIXELS", 20_000_000, 4_000_000, 100_000_000)

    def test_env_parsing(self):
        self.assertEqual(self.parse(None), 20_000_000)
        self.assertEqual(self.parse("30000000"), 30_000_000)
        self.assertEqual(self.parse("lots"), 20_000_000)
        self.assertEqual(self.parse(""), 20_000_000)
        self.assertEqual(self.parse("1"), 4_000_000)
        self.assertEqual(self.parse("999999999999"), 100_000_000)

    def test_module_default_and_pillow_sync(self):
        self.assertEqual(bot.MAX_IMAGE_PIXELS, 20_000_000)  # tests run without the variable
        self.assertGreaterEqual(Image.MAX_IMAGE_PIXELS, bot.MAX_IMAGE_PIXELS)


class JpegDraft(unittest.TestCase):
    def test_48mp_jpeg_is_reduced_under_the_limit(self):
        data = _jpeg(8000, 6000)
        img = bot._open_image(data)
        self.assertEqual(img.original_size, (8000, 6000))
        self.assertLessEqual(img.size[0] * img.size[1], bot.MAX_IMAGE_PIXELS)
        self.assertEqual(img.size, (4000, 3000))  # 1/2 scale: 12 MP
        img.load()
        self.assertEqual(img.size, (4000, 3000))

    def test_48mp_jpeg_gets_a_preview(self):
        out = io.BytesIO()
        w, h, _ = bot._save_image_as_webp(bot._open_image(_jpeg(8000, 6000)), out, max_dim=800, quality=70)
        self.assertEqual((w, h), (800, 600))

    def test_jpeg_that_cannot_be_reduced_is_refused(self):
        with patch.object(bot, "MAX_IMAGE_PIXELS", 500_000), NoDecode():  # 48 MP / 64 = 750k: too big even at 1/8
            with self.assertRaises(ValueError):
                bot._open_image(_jpeg(8000, 6000))

    def test_jpeg_when_draft_does_not_reduce_is_refused(self):
        with patch("PIL.JpegImagePlugin.JpegImageFile.draft", lambda self, mode, size: None), NoDecode():
            with self.assertRaises(ValueError):
                bot._open_image(_jpeg(8000, 6000))

    def test_jpeg_source_cap(self):
        with patch.object(bot, "MAX_JPEG_SOURCE_PIXELS", 40_000_000), NoDecode():
            with self.assertRaises(ValueError):
                bot._open_image(_jpeg(8000, 6000))

    def test_png_over_limit_is_not_reduced(self):
        with NoDecode():
            with self.assertRaises(ValueError):
                bot._open_image(_png(6000, 5000))  # 30 MP


class DecodePaths(unittest.TestCase):
    """Every caller of _open_image (the only Image.open in the bot) refuses a 30 MP image before decoding."""
    BIG = None

    @classmethod
    def setUpClass(cls):
        cls.BIG = _png(6000, 5000)

    def _resp(self, data, ctype="image/png"):
        class R:
            headers = {"Content-Type": ctype}
            status = 200
            def __init__(s): s.d = data
            def read(s, n=-1):
                d, s.d = s.d, b""
                return d
            def __enter__(s): return s
            def __exit__(s, *a): return False
        return R()

    def test_preview_and_direct_image(self):  # _download_and_compress_image
        with NoDecode(), patch.object(bot, "_urlopen", return_value=self._resp(self.BIG)):
            ok, msg, _ = bot._download_and_compress_image("https://img.example.org/a.png", 1)
        self.assertFalse(ok)

    def test_inline_images_compress_image(self):
        with NoDecode():
            self.assertEqual(bot.compress_image(self.BIG), self.BIG)  # falls back to the bytes, nothing decoded

    def test_square_icon(self):
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
            f.write(self.BIG)
        try:
            with NoDecode():
                self.assertEqual(bot._make_square_icon(f.name), (None, ""))
        finally:
            os.unlink(f.name)

    def test_og_image_cache(self):  # _download_cached_image
        with NoDecode(), patch.object(bot, "CACHE_DIR", tempfile.mkdtemp()), \
                patch.object(bot, "_urlopen", return_value=self._resp(self.BIG)), \
                patch.object(bot, "_is_valid_image_url", return_value=True), \
                patch.object(bot, "_save_image_as_webp") as save:
            bot._download_cached_image("https://img.example.org/o.png", "abc")
        save.assert_not_called()

    def test_map_tile(self):  # _render_map_image
        with NoDecode(), patch.object(bot, "_urlopen", side_effect=lambda *a, **k: self._resp(self.BIG)):
            self.assertIsNone(bot._render_map_image("52.5,13.4,10", "abc"))

    def test_every_decode_goes_through_open_image(self):
        with open(bot.__file__, encoding="utf-8") as f:
            src = f.read()
        self.assertEqual(src.count("= Image.open("), 1)  # only inside _open_image


def _gif(w, h, n):
    frames = [Image.new("RGB", (w, h), (i * 4 % 256, i * 37 % 256, i * 91 % 256)) for i in range(n)]
    buf = io.BytesIO()
    frames[0].save(buf, "GIF", save_all=True, append_images=frames[1:], duration=50)
    return buf.getvalue()


class AnimationBound(unittest.TestCase):
    def _convert(self, data):
        out = io.BytesIO()
        w, h, animated = bot._save_image_as_webp(bot._open_image(data), out, max_dim=800, quality=70)
        res = Image.open(io.BytesIO(out.getvalue()))
        return w, h, animated, res

    def test_60_frames_of_800px_are_scaled_to_the_output_cap(self):
        w, h, animated, res = self._convert(_gif(800, 800, 60))
        self.assertTrue(animated)
        self.assertEqual(res.n_frames, 60)  # no frames dropped
        self.assertEqual(res.size, (w, h))
        self.assertLess(w, 800)
        self.assertLessEqual(60 * w * h, bot.MAX_ANIMATION_OUTPUT_PIXELS)  # what is held in memory

    def test_animation_under_the_cap_is_unchanged(self):
        w, h, animated, res = self._convert(_gif(400, 300, 20))
        self.assertTrue(animated)
        self.assertEqual((w, h), (400, 300))
        self.assertEqual(res.n_frames, 20)

    def test_too_small_to_keep_becomes_a_still(self):
        with patch.object(bot, "MAX_ANIMATION_OUTPUT_PIXELS", 60 * 100 * 100):  # would need 100 px frames
            w, h, animated, res = self._convert(_gif(800, 800, 60))
        self.assertFalse(animated)
        self.assertEqual((w, h, res.n_frames), (800, 800, 1))

    def test_large_frames_are_not_animated(self):
        with patch.object(bot, "MAX_ANIMATION_FRAME_PIXELS", 100 * 100):
            _, _, animated, res = self._convert(_gif(200, 200, 5))
        self.assertFalse(animated)
        self.assertEqual(res.n_frames, 1)

    def test_pixels_times_frames_is_bounded(self):
        with patch.object(bot, "MAX_ANIMATION_PIXELS", 16 * 16 * 9):  # 10 frames: one too many
            _, _, animated, _ = self._convert(_gif(16, 16, 10))
        self.assertFalse(animated)


if __name__ == "__main__":
    unittest.main()
