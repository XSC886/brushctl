"""离线真实浏览器回归：同页多份文档、阅读器重定向和懒加载。"""
import unittest

from playwright.async_api import async_playwright

from brushctl.farm import pdfmod


class ReaderTests(unittest.IsolatedAsyncioTestCase):
    async def test_nested_reader_without_screen_url(self):
        async with async_playwright() as pw:
            browser = await pw.chromium.launch()
            try:
                page = await browser.new_page()
                await page.set_content('<iframe></iframe><iframe></iframe>')
                other, shell = page.main_frame.child_frames
                await other.set_content('<main style="height:1200px">first</main>')
                await shell.set_content('<iframe></iframe>')
                reader = shell.child_frames[0]
                await reader.set_content('''<!doctype html>
                    <div style="overflow:auto;height:120px">
                      <main style="height:600px">second</main>
                    </div>
                    <script>
                    document.querySelector('div').onscroll = function () {
                        if (this.scrollTop >= 480)
                            this.firstElementChild.style.height = '980px';
                    };
                    </script>''')
                result = await pdfmod.read_all(page, shell, step_wait=.08, max_steps=35)
                self.assertTrue(result['reach_end'])
                self.assertEqual(result['height'], 980)
                self.assertEqual(result['endTop'], 860)
                self.assertEqual(await other.evaluate('scrollY'), 0)
                await page.evaluate("document.querySelectorAll('iframe')[1].remove()")
                self.assertFalse((await pdfmod.read_all(page, shell))['ok'])
            finally:
                await browser.close()


if __name__ == '__main__':
    unittest.main()
