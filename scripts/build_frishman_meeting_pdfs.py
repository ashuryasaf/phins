"""Print staff copies of the bilingual brief and slides using their PHINS letterhead.

Build-time only: run with Playwright and Chrome/Chromium installed. The browser
is served only this document and its checked-in assets; no server or login.
"""
import shutil
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright


STATIC = Path(__file__).resolve().parents[1] / "web_portal" / "static"
BRIEF = "/internal/frishman-meeting.html"
DECK = "/internal/frishman-presentation.html"
ASSETS = {BRIEF: "text/html", DECK: "text/html", "/phins-document.css": "text/css",
          "/phins-logo.svg": "image/svg+xml", "/viewer-language.js": "text/javascript",
          "/phins-doc-return.js": "text/javascript", "/phins-brand-mark.js": "text/javascript"}


def build():
    def serve(route):
        path = urlsplit(route.request.url).path
        if path not in ASSETS:
            return route.abort()
        route.fulfill(path=STATIC / path.lstrip("/"), content_type=ASSETS[path] + (
            "" if path.endswith(".svg") else "; charset=utf-8"))

    with sync_playwright() as pw, tempfile.TemporaryDirectory(dir=STATIC / "internal") as stage:
        browser = pw.chromium.launch(executable_path=shutil.which("google-chrome") or shutil.which("chromium"))
        try:
            page = browser.new_page()
            page.route("**/*", serve)
            for lang, suffix in (("en", ""), ("he", ".he")):
                # Absolute destinations embedded in the PDF use the published
                # site. The route above still serves every request from disk.
                for doc in (BRIEF, DECK):
                    page.goto(f"https://www.phins.ai{doc}?lang={lang}")
                    page.locator(f'html[lang="{lang}"] h1:visible').wait_for()
                    page.pdf(path=Path(stage) / f"{Path(doc).stem}{suffix}.pdf",
                             format="A4", prefer_css_page_size=True, print_background=True)
            for pdf in Path(stage).glob("*.pdf"):
                pdf.replace(STATIC / "internal" / pdf.name)
        finally:
            browser.close()


if __name__ == "__main__":
    build()
