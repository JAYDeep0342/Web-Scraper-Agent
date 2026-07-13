"""Throwaway probe: find real JustDial listing-card selectors."""
import asyncio
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from browser.browser_manager import BrowserManager


async def main():
    manager = BrowserManager(headless=True)
    try:
        context = await manager.new_context()
        page = await context.new_page()
        url = "https://www.justdial.com/Mumbai/Gyms"
        await page.goto(url, wait_until="domcontentloaded", timeout=30000)
        await page.wait_for_timeout(4000)

        title = await page.title()
        print("TITLE:", title)

        await page.screenshot(path="scratch/jd_probe.png", full_page=False)

        # Try to find repeating listing card containers by looking for elements
        # that contain both a heading-like child and a tel: or phone-looking pattern.
        info = await page.evaluate(r"""
            () => {
                const out = {};
                out.bodyTextSample = document.body.innerText.slice(0, 1500);

                // Look for anchors/buttons with tel: links
                const telEls = Array.from(document.querySelectorAll('a[href^="tel:"], [href^="tel:"]'));
                out.telCount = telEls.length;
                out.telSample = telEls.slice(0, 3).map(e => ({
                    href: e.getAttribute('href'),
                    outerHTML: e.outerHTML.slice(0, 300)
                }));

                // Common JustDial card class guesses
                const guesses = ['.resultbox', '.store-details', '.jcn', '.cntanr', 'li.cntanr', '.comp-info', '[class*="resultbox"]'];
                out.guessCounts = {};
                for (const g of guesses) {
                    try { out.guessCounts[g] = document.querySelectorAll(g).length; } catch(e) { out.guessCounts[g] = 'ERR'; }
                }
                return out;
            }
        """)
        import json
        print(json.dumps(info, indent=2)[:4000])

        html = await page.content()
        with open("scratch/jd_probe.html", "w", encoding="utf-8") as f:
            f.write(html)
        print("HTML length:", len(html))

        await context.close()
    finally:
        await manager.close()


if __name__ == "__main__":
    asyncio.run(main())
