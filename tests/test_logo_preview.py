"""A preview picture that is only a logo is drawn small on a wide canvas; everything else stays."""
import io
import os
import random
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

_TEST_DB = tempfile.NamedTemporaryFile(suffix=".db", delete=False).name
os.environ["DB_PATH"] = _TEST_DB
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bot
import database
from PIL import Image, ImageDraw, ImageFilter

database.DB_PATH = _TEST_DB

WHITE, TEAL, BLACK = (255, 255, 255), (90, 188, 191), (0, 0, 0)


def _logo(mode="RGBA", background=(0, 0, 0, 0), mark=TEAL, size=(900, 900)):
    img = Image.new(mode, size, background)
    draw = ImageDraw.Draw(img)
    draw.ellipse([35, 35, size[0] - 35, size[1] - 35], fill=mark)
    draw.line([(280, 660), (450, 240), (620, 620), (370, 440)], fill=WHITE, width=60)
    return img


def _app_icon():
    img = Image.new("RGB", (512, 512), (30, 60, 200))
    ImageDraw.Draw(img).rectangle([140, 140, 372, 372], fill=WHITE)
    return img


def _photo(size=(900, 900)):
    rnd = random.Random(1)
    small = Image.frombytes("RGB", (60, 60), bytes(rnd.getrandbits(8) for _ in range(60 * 60 * 3)))
    return small.resize(size, Image.Resampling.BICUBIC)


def _product_photo():
    img = Image.new("RGB", (900, 900), WHITE)
    img.paste(_photo((500, 500)), (200, 200))
    return img


def _text_card(background=WHITE, ink=BLACK):
    img = Image.new("RGB", (900, 900), background)
    draw = ImageDraw.Draw(img)
    for y in range(80, 820, 45):
        draw.text((60, y), "The quick brown fox jumps over the lazy dog " * 3, fill=ink, font_size=28)
    return img


def _line_chart():
    img = Image.new("RGB", (900, 900), WHITE)
    draw = ImageDraw.Draw(img)
    draw.line([(80, 80), (80, 820), (820, 820)], fill=BLACK, width=4)
    draw.line([(80, 700), (250, 500), (400, 560), (600, 250), (820, 120)], fill=(200, 30, 30), width=5)
    return img


def _qr():
    rnd = random.Random(2)
    img = Image.new("L", (33, 33), 255)
    for x in range(4, 29):
        for y in range(4, 29):
            img.putpixel((x, y), 255 * rnd.getrandbits(1))
    return img.resize((900, 900), Image.Resampling.NEAREST).convert("RGB")


def _data(img, fmt="PNG", **kw):
    buf = io.BytesIO()
    img.save(buf, fmt, **kw)
    return buf.getvalue()


def _response(data):
    r = MagicMock()
    r.__enter__.return_value = r
    r.headers = {"Content-Type": "image/png"}
    body = io.BytesIO(data)
    r.read.side_effect = body.read
    r.read1.side_effect = body.read
    return r


class LogoPreview(unittest.TestCase):
    def fetch(self, data, url="https://cdn.example.org/a.png"):
        with patch.object(bot, "CACHE_DIR", tempfile.mkdtemp()), \
                patch.object(bot, "_is_valid_image_url", return_value=True), \
                patch.object(bot, "_urlopen", side_effect=lambda *a, **k: _response(data)) as urlopen:
            path = bot._download_cached_image(url, "logotest")
        self.assertEqual(urlopen.call_count, 1)  # the verdict costs no request
        with Image.open(path) as img:
            img.load()
        self.assertEqual(os.listdir(os.path.dirname(path)), [os.path.basename(path)])
        return img

    def test_logos_are_drawn_small_on_a_wide_canvas(self):
        for name, img, corner in (
            ("transparent", _logo(), WHITE),
            ("flat white", _logo("RGB", WHITE), WHITE),
            ("full-bleed icon", _app_icon(), (30, 60, 200)),
            ("white mark on transparent", _logo(mark=(250, 250, 250)), (40, 40, 40)),
        ):
            with self.subTest(name):
                out = self.fetch(_data(img)).convert("RGB")
                self.assertEqual(out.size, bot.LOGO_CANVAS)
                for got, want in zip(out.getpixel((2, 2)), corner):
                    self.assertAlmostEqual(got, want, delta=4)
                # nothing but canvas outside the logo box
                left = (bot.LOGO_CANVAS[0] - bot.LOGO_SIZE) // 2
                side = out.crop((0, 0, left - 2, out.height))
                self.assertTrue(all(hi - lo <= 8 for lo, hi in side.getextrema()))

    def test_other_pictures_keep_their_size(self):
        for name, img in (
            ("photo", _photo()),
            ("blurred photo", _photo().filter(ImageFilter.GaussianBlur(12))),
            ("product photo on white", _product_photo()),
            ("text card", _text_card()),
            ("text on colour", _text_card((30, 60, 200), WHITE)),
            ("line chart", _line_chart()),
            ("QR code", _qr()),
            ("banner", _logo("RGB", WHITE, size=(1200, 630))),
            ("blank", Image.new("RGB", (900, 900), WHITE)),
        ):
            with self.subTest(name):
                out = self.fetch(_data(img))
                scale = min(1, 800 / max(img.size))
                self.assertEqual(out.size, (int(img.width * scale), int(img.height * scale)))

    def test_animation_and_post_pictures_are_left_alone(self):
        gif = _data(_logo("RGB", WHITE), "GIF", save_all=True, append_images=[_app_icon().resize((900, 900))])
        self.assertEqual(self.fetch(gif).size, (800, 800))
        for url in ("https://pbs.twimg.com/media/a.png", "https://scontent.cdninstagram.com/a.png"):
            self.assertEqual(self.fetch(_data(_logo()), url).size, (800, 800))


if __name__ == "__main__":
    unittest.main()
