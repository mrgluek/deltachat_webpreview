"""A preview picture that is only a logo is drawn small on a wide canvas; everything else stays."""
import io
import os
import random
import sys
import tempfile
import unittest
from email.message import Message
from unittest.mock import MagicMock, patch

_TEST_DB = tempfile.NamedTemporaryFile(suffix=".db", delete=False).name
os.environ["DB_PATH"] = _TEST_DB
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bot
import database
from PIL import Image, ImageChops, ImageDraw, ImageFilter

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


def _grain(img, sd, seed=3):
    r = random.Random(seed)
    n = Image.frombytes("L", img.size, bytes(max(0, min(255, int(r.gauss(128, sd)))) for _ in range(img.width * img.height)))
    return ImageChops.add(img, Image.merge("RGB", (n, n, n)), 1, -128)


def _portrait(bg):
    g = Image.linear_gradient("L").resize((900, 900))
    light = Image.merge("RGB", [g.point(lambda v: 70 + v * 2 // 3)] * 3)
    mask = Image.new("L", (900, 900)); d = ImageDraw.Draw(mask)
    d.ellipse([300, 140, 600, 520], fill=255); d.ellipse([180, 480, 720, 860], fill=255)
    img = Image.composite(light, Image.new("RGB", (900, 900), (bg,) * 3), mask.filter(ImageFilter.GaussianBlur(3)))
    return _grain(img, 5)


def _screenshot():
    img = Image.new("RGB", (900, 900), (235, 235, 235)); d = ImageDraw.Draw(img)
    d.rectangle([70, 70, 830, 830], fill=(30, 30, 30))
    for y in range(140, 800, 110):
        d.text((100, y), "$ journalctl -u bot --since today", fill=(200, 200, 200), font_size=28)
    return img


def _chart():
    img = Image.new("RGB", (900, 900), (255, 255, 255)); d = ImageDraw.Draw(img)
    for i, h in enumerate((300, 520, 420, 650)):
        d.rectangle([130 + i * 180, 800 - h, 250 + i * 180, 800], fill=(40, 100, 200))
    d.line([(100, 800), (860, 800)], fill=(0, 0, 0), width=4)
    return img


def _soft_portrait(bg):
    g = Image.linear_gradient("L").resize((900, 900))
    light = Image.merge("RGB", [g.point(lambda v: 90 + v // 2)] * 3)
    mask = Image.new("L", (900, 900)); d = ImageDraw.Draw(mask)
    d.ellipse([300, 140, 600, 520], fill=255); d.ellipse([180, 480, 720, 860], fill=255)
    return _grain(Image.composite(light, Image.new("RGB", (900, 900), (bg,) * 3), mask.filter(ImageFilter.GaussianBlur(2))), 2)


def _product():
    img = Image.new("RGB", (900, 900), (255, 255, 255)); d = ImageDraw.Draw(img)
    d.rounded_rectangle([270, 130, 630, 770], 50, fill=(35, 35, 38))
    d.rounded_rectangle([295, 180, 605, 710], 20, fill=(62, 64, 70))
    return _grain(img.filter(ImageFilter.GaussianBlur(2)), 2)


# pictures that pass for a flat graphic or nearly so: only the missing site icon keeps them as they are
REALISTIC = {
    "grayscale portrait on black": lambda: _portrait(0),
    "grayscale portrait on white": lambda: _portrait(255),
    "soft portrait on black": lambda: _soft_portrait(0),
    "soft portrait on white": lambda: _soft_portrait(255),
    "studio product": _product,
    "framed screenshot": _screenshot,
    "bar chart": _chart,
}


def _data(img, fmt="PNG", **kw):
    buf = io.BytesIO()
    img.save(buf, fmt, **kw)
    return buf.getvalue()


def _response(data, content_type="image/png"):
    r = MagicMock()
    r.__enter__.return_value = r
    r.headers = Message()
    r.headers["Content-Type"] = content_type
    body = io.BytesIO(data)
    r.read.side_effect = body.read
    r.read1.side_effect = body.read
    return r


class LogoPreview(unittest.TestCase):
    def fetch(self, data, url="https://cdn.example.org/a.png", icon=True):
        if icon:
            url = bot._SiteLogoURL(url)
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

    def assert_unchanged(self, img, **kw):
        out = self.fetch(_data(img), **kw)
        scale = min(1, 800 / max(img.size))
        self.assertEqual(out.size, (int(img.width * scale), int(img.height * scale)))

    def test_pictures_that_are_not_the_site_icon_keep_their_size(self):
        for name, make in {**REALISTIC, "logo-like": _logo, "text card": _text_card}.items():
            with self.subTest(name):
                self.assert_unchanged(make(), icon=False)

    def test_photos_and_banners_keep_their_size_even_as_the_site_icon(self):
        for name, img in (
            ("noise", _photo()),
            ("blurred noise", _photo().filter(ImageFilter.GaussianBlur(12))),
            ("product photo on white", _product_photo()),
            ("soft portrait on black", _soft_portrait(0)),
            ("soft portrait on white", _soft_portrait(255)),
            ("grayscale portrait on white", _portrait(255)),
            ("banner", _logo("RGB", WHITE, size=(1200, 630))),
            ("blank", Image.new("RGB", (900, 900), WHITE)),
        ):
            with self.subTest(name):
                self.assert_unchanged(img)

    def test_banners_are_not_decoded_again(self):
        path = os.path.join(tempfile.mkdtemp(), "og_x.webp")
        _logo("RGB", WHITE, size=(800, 420)).save(path, "WEBP")
        with patch.object(Image.Image, "convert", side_effect=AssertionError("decoded")):
            self.assertFalse(bot._shrink_logo(path))

    def test_failed_write_leaves_the_picture_and_no_temp_file(self):
        folder = tempfile.mkdtemp()
        path = os.path.join(folder, "og_x.webp")
        _logo().save(path, "WEBP")
        with open(path, "rb") as f:
            before = f.read()
        with patch.object(bot.os, "replace", side_effect=OSError("disk full")):
            self.assertFalse(bot._shrink_logo(path))
        self.assertEqual(os.listdir(folder), ["og_x.webp"])
        with open(path, "rb") as f:
            self.assertEqual(f.read(), before)

    def test_animation_is_left_alone(self):
        gif = _data(_logo("RGB", WHITE), "GIF", save_all=True, append_images=[_app_icon().resize((900, 900))])
        self.assertEqual(self.fetch(gif).size, (800, 800))


class SiteIcon(unittest.TestCase):
    PAGE = "https://forum.example.org/t/1"
    IMAGE = "https://cdn.example.org/original/1X/b8676421.png"

    def check(self, links, image=IMAGE):
        return bot._is_site_icon(image, self.PAGE, f"<head>{links}</head>")

    def test_matches(self):
        for link in (
            f'<link rel="icon" href="{self.IMAGE}">',
            '<link rel="apple-touch-icon" type="image/png" href="https://cdn.example.org/optimized/1X/b8676421_2_180x180.png">',
            "<link href='//cdn.example.org/b8676421-32x32.png' rel='shortcut icon'>",
        ):
            with self.subTest(link):
                self.assertTrue(self.check(link))

    def test_does_not_match(self):
        for link in (
            "",
            '<link rel="icon" href="/favicon.ico">',
            '<link rel="preload" href="https://cdn.example.org/original/1X/b8676421.png">',
            '<link rel="icon" href="https://other.example.org/b8676421_180x180.png">',
            '<link rel="icon" href="https://cdn.example.org/b8676421.png?id=2">',
            '<link rel="icon" href="http://[broken">',
        ):
            with self.subTest(link):
                self.assertFalse(self.check(link))

    def test_page_parse_marks_the_picture_and_fetches_the_page_once(self):
        page = (f'<meta property="og:title" content="T"><meta property="og:image" content="{self.IMAGE}">'
                f'<link rel="apple-touch-icon" href="{self.IMAGE}">').encode()
        with patch.object(bot, "_urlopen", side_effect=lambda *a, **k: _response(page, "text/html")) as urlopen, \
                patch.object(bot, "_is_valid_image_url", return_value=True):
            image = bot._get_og_preview_data(self.PAGE)[1]
        self.assertIsInstance(image, bot._SiteLogoURL)
        self.assertEqual(urlopen.call_count, 1)


if __name__ == "__main__":
    unittest.main()
