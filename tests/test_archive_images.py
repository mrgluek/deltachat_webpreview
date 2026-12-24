"""Recompression of the images monolith inlines: only the data URIs change, at a flat memory cost."""
import base64
import io
import os
import tempfile
import tracemalloc
import unittest
from unittest.mock import AsyncMock, patch

from PIL import Image

import bot


def _png(size=200):
    buf = io.BytesIO()
    Image.frombytes("RGB", (size, size), os.urandom(size * size * 3)).save(buf, "PNG")
    return base64.b64encode(buf.getvalue()).decode()


class Recompression(unittest.TestCase):
    def _run(self, html: bytes) -> bytes:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "output.html")
        with open(path, "wb") as f:
            f.write(html)
        bot.compress_monolith_html(path)
        self.assertEqual(os.listdir(tmp.name), ["output.html"])
        with open(path, "rb") as f:
            return f.read()

    def test_image_sources_are_recompressed(self):
        png = _png()
        html = f'<p>a</p><img alt="x > y" src="data:image/png;base64,{png}"><IMG SRC=\'data:image/png;base64,{png}\'/>'
        out = self._run(html.encode())
        self.assertEqual(out.count(b"data:image/webp;base64,"), 2)
        self.assertNotIn(b"data:image/png", out)
        self.assertLess(len(out), len(html))
        self.assertTrue(out.startswith(b'<p>a</p><img alt="x > y" src="data:image/webp;base64,'))
        self.assertTrue(out.endswith(b"'/>"))

    def test_everything_else_is_left_byte_for_byte(self):
        png = _png()
        small = _png(4)
        html = (b"\xff\xfe<!DOCTYPE html>\r\n<script>var a = '<b></b>';</script>"
                + f'<img data-src="data:image/png;base64,{png}">'.encode()
                + f'<input type="image" src="data:image/png;base64,{png}">'.encode()
                + f'<script>x.src="data:image/png;base64,{png}"</script>'.encode()
                + f'<img src="data:image/png;base64,{small}">'.encode()
                + b'<img src="data:image/svg+xml;base64,' + base64.b64encode(b"<svg/>" * 4000) + b'">'
                + b'<img src="data:image/png;base64,' + b"A" * 20000 + b'">')
        self.assertEqual(self._run(html), html)

    def test_memory_does_not_grow_with_the_number_of_tags(self):
        html = b"<html><body>" + b"<b></b>" * 100_000 + b"</body></html>"
        tracemalloc.start()
        try:
            self.assertEqual(self._run(html), html)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertLess(peak, 5 * len(html))


class MonolithMemory(unittest.TestCase):
    def _command(self, **values):
        with patch.multiple(bot, **values), patch("shutil.which", return_value="/usr/bin/prlimit"), \
                patch.object(bot, "_run_monolith_process", new_callable=AsyncMock, return_value=(0, "")) as run, \
                patch.object(bot, "_is_anubis_blocked", return_value=False):
            bot._run_monolith_job("https://example.org/", "/nonexistent/output.html")
        return run.call_args[0][0]

    def test_monolith_runs_under_a_memory_limit(self):
        self.assertEqual(self._command(MONOLITH_MEMORY_MB=1024)[:4],
                         ["/usr/bin/prlimit", f"--data={1024 * 1024 * 1024}", "--", "monolith"])

    def test_the_limit_can_be_switched_off(self):
        self.assertEqual(self._command(MONOLITH_MEMORY_MB=0)[0], "monolith")


if __name__ == "__main__":
    unittest.main()
