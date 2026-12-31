"""Exercise the gift panel with local markup and simulated API responses."""
import os
from pathlib import Path

import pytest


def test_gift_balance_checks_only_confirmed_amounts():
    playwright = pytest.importorskip("playwright.sync_api")
    web = Path(__file__).resolve().parent.parent / "web"
    index = (web / "index.html").read_text(encoding="utf-8")
    start = index.index('<section id="panel-gift"')
    with playwright.sync_playwright() as driver:
        try:
            browser = driver.chromium.launch(headless=True, executable_path=os.environ.get("AETHERSWAP_TEST_BROWSER"))
        except playwright.Error as exc:
            if "Executable doesn't exist" in str(exc):
                pytest.skip("Playwright Chromium is not installed")
            raise
        page = browser.new_page(offline=True)
        page.set_content(index[start:index.index("</section>", start) + len("</section>")])
        page.evaluate("""() => {
            window.wallet = {
                ok: true, currency_verified: true, currency_id: 23, currency_symbol: '¥',
                balance_known: true, balance_raw: 0, balance_display: '¥0.00'
            };
            window.showToast = msg => window.notice = msg;
            window.appConfirm = async msg => { window.confirmation = msg; return false; };
            window.fetch = async url => ({json: async () => ({
                '/api/gift/balance': wallet,
                '/api/gift/friends': {ok: true, friends: [{steamid: '123', name: 'Test'}]},
                '/api/gift/editions': {ok: true, editions: [{id: '12', name: 'Test', price: '¥ 8.00'}]}
            })[url]});
        }""")
        page.add_script_tag(path=str(web / "js" / "gift.js"))
        page.click("#btn-gift-fetch-friends")
        page.click(".gift-friend-card")
        page.fill("#gift-store-url", "https://store.steampowered.com/app/123/")
        page.click("#btn-gift-fetch-editions")
        page.click("#btn-gift-send")
        assert "余额不足" in page.evaluate("notice")

        page.evaluate("Object.assign(wallet, {balance_known: false, balance_raw: null})")
        page.click("#btn-gift-refresh-balance")
        page.click("#btn-gift-send")
        assert "余额未知" in page.evaluate("confirmation")
        assert "¥0.00" not in page.evaluate("confirmation")

        page.evaluate("() => { wallet.currency_verified = false; window.confirmation = ''; }")
        page.click("#btn-gift-refresh-balance")
        page.click("#btn-gift-send")
        assert "币种未验证" in page.evaluate("notice")
        assert page.evaluate("confirmation") == ""
        browser.close()
