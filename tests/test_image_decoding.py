"""What the decoder is asked to do stays within the pixel limits: scans of large JPEGs, later frames."""
import io
import os
import struct
import unittest
from unittest.mock import MagicMock, patch

from PIL import Image

import bot


def _jpeg(side, **kw):
    buf = io.BytesIO()
    Image.new("RGB", (side, side), (10, 20, 30)).save(buf, "JPEG", **kw)
    return buf.getvalue()


def _header(sof_marker, components, scan_components):
    """The marker segments of a JPEG up to the first scan."""
    sof = struct.pack(">BHHB", 8, 16, 16, components) + b"".join(bytes((i + 1, 0x11, 0)) for i in range(components))
    sos = bytes((scan_components,)) + b"\x01\x00" * scan_components + b"\x00\x3f\x00"
    return b"".join([b"\xff\xd8",
                     b"\xff\xfe\x00\x04hi",
                     b"junk\xff\xff",  # libjpeg skips both
                     bytes((0xFF, sof_marker)) + struct.pack(">H", len(sof) + 2) + sof,
                     b"\xff\xda" + struct.pack(">H", len(sos) + 2) + sos])


def _animation(format, sizes):
    frames = [Image.new("RGB", (s, s), (i * 90, 0, 0)) for i, s in enumerate(sizes)]
    buf = io.BytesIO()
    frames[0].save(buf, format, save_all=True, append_images=frames[1:])
    return buf.getvalue()


def _growing_gif(small, large, disposal=0):
    """A GIF whose second frame is larger than the screen declared for the first one."""
    def parts(side, shade):
        buf = io.BytesIO()
        Image.new("P", (side, side), shade).save(buf, "GIF")
        data = buf.getvalue()
        return data, data.index(b",", 13)
    first, _ = parts(small, 1)
    second, start = parts(large, 2)
    control = b"!\xf9\x04" + bytes((disposal << 2,)) + b"\x0a\x00\x00\x00"
    return first[:-1] + control + second[start:-1] + b";"


class JpegScans(unittest.TestCase):
    def test_scans_are_read_from_the_header(self):
        for marker, components, scanned, expected in (
                (0xC0, 3, 3, False), (0xC0, 1, 1, False), (0xC1, 4, 4, False),
                (0xC0, 3, 1, True), (0xC2, 3, 3, True), (0xC2, 1, 1, True)):
            with self.subTest(marker=hex(marker), components=components, scanned=scanned):
                self.assertEqual(bot._jpeg_needs_full_buffer(io.BytesIO(_header(marker, components, scanned))), expected)
        self.assertTrue(bot._jpeg_needs_full_buffer(io.BytesIO(b"\xff\xd8\xff\xe0\x00")))

    def test_limit_for_progressive_jpegs(self):
        with patch.multiple(bot, MAX_IMAGE_PIXELS=1_000_000, MAX_MULTISCAN_JPEG_PIXELS=2_000_000):
            with self.assertRaises(bot.ImageRefused):
                bot._open_image(_jpeg(1800, progressive=True))
            for data in (_jpeg(1800), _jpeg(1400, progressive=True)):
                with bot._open_image(data) as img:
                    img.load()
                    self.assertLessEqual(img.size[0] * img.size[1], 1_000_000)

    def test_a_refused_image_is_not_stored_as_it_came(self):
        response = MagicMock()
        response.headers = {"Content-Type": "image/jpeg"}
        cm = MagicMock()
        cm.__enter__.return_value = response
        path = os.path.join(bot.CACHE_DIR, "og_decodetest.jpg")
        self.addCleanup(lambda: os.path.exists(path) and os.remove(path))
        with patch.multiple(bot, MAX_IMAGE_PIXELS=1_000_000, MAX_MULTISCAN_JPEG_PIXELS=2_000_000), \
                patch.object(bot, "_urlopen", return_value=cm), \
                patch.object(bot, "_read_body", return_value=_jpeg(1800, progressive=True)):
            self.assertIsNone(bot._download_cached_image("https://example.org/a.jpg", "decodetest"))
        self.assertFalse(os.path.exists(path))


def _picture(format, side=16):
    buf = io.BytesIO()
    Image.new("RGBA" if format in ("ICO", "ICNS") else "RGB", (side, side), (10, 20, 30)).save(buf, format)
    return buf.getvalue()


class Formats(unittest.TestCase):
    """Only common picture formats are decoded; anything else is not passed on either."""

    def _cache(self, data):
        response = MagicMock()
        response.headers = {"Content-Type": "image/jpeg"}
        cm = MagicMock()
        cm.__enter__.return_value = response
        with patch.object(bot, "_urlopen", return_value=cm), patch.object(bot, "_read_body", return_value=data):
            path = bot._download_cached_image("https://example.org/a.jpg", "formattest")
        if path:
            self.addCleanup(lambda: os.path.exists(path) and os.remove(path))
        return path

    def test_common_formats(self):
        for format in ("JPEG", "PNG", "GIF", "WEBP", "BMP", "MPO"):
            with self.subTest(format):
                with bot._open_image(_picture(format)) as img:
                    img.load()
                self.assertTrue(self._cache(_picture(format)).endswith(".webp"))

    def test_other_formats_are_refused(self):
        for format in ("ICO", "ICNS", "TIFF", "AVIF", "PPM"):
            with self.subTest(format):
                data = _picture(format, 128 if format == "ICNS" else 16)
                with self.assertRaises(bot.ImageRefused):
                    bot._open_image(data)
                self.assertIsNone(self._cache(data))
                self.assertEqual(bot.compress_image(data), data)

    def test_data_that_cannot_be_opened_is_not_passed_on(self):
        for data in (b"not a picture", _picture("PNG")[:20], _picture("WEBP")[:30]):
            with self.subTest(data[:12]):
                self.assertIsNone(self._cache(data))

    def test_a_large_picture_that_fails_to_decode_is_not_passed_on(self):
        with patch.object(bot, "MAX_IMAGE_PIXELS", 1_000_000):
            self.assertIsNone(self._cache(_jpeg(1800)[:-400]))

    def test_a_small_picture_that_fails_to_decode_is_kept_as_before(self):
        data = _jpeg(600)[:-200]
        with open(self._cache(data), "rb") as f:
            self.assertEqual(f.read(), data)


class LaterFrames(unittest.TestCase):
    def _save(self, data):
        out = io.BytesIO()
        with bot._open_image(data) as img:
            result = bot._save_image_as_webp(img, out)
        with Image.open(io.BytesIO(out.getvalue())) as saved:
            return result, saved.size, getattr(saved, "n_frames", 1)

    def test_a_larger_later_frame_leaves_a_still_picture(self):
        for name, data in (("gif", _growing_gif(16, 200)), ("mpo", _animation("MPO", [16, 200]))):
            with self.subTest(name):
                self.assertEqual(self._save(data), ((16, 16, False), (16, 16), 1))

    def test_nothing_is_allocated_for_the_larger_frame(self):
        allocated = []
        real = Image.core.fill

        def fill(mode, size, *args):
            allocated.append(size)
            return real(mode, size, *args)

        pictures = [_growing_gif(16, 200, disposal) for disposal in (2, 3)]  # built before the watch starts
        with patch.object(Image.core, "fill", fill):
            for data in pictures:
                self.assertEqual(self._save(data), ((16, 16, False), (16, 16), 1))
        self.assertNotIn((200, 200), allocated)

    def test_ordinary_animations_are_kept(self):
        for format in ("GIF", "WEBP", "PNG"):
            with self.subTest(format):
                self.assertEqual(self._save(_animation(format, [32, 32, 32])), ((32, 32, True), (32, 32), 3))


if __name__ == "__main__":
    unittest.main()
