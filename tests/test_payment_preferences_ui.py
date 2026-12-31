import mimetypes
import os
from pathlib import Path
from urllib.parse import urlparse

import pytest


@pytest.fixture(scope="module")
def payment_browser():
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as driver:
        try:
            browser = driver.chromium.launch(
                headless=True, executable_path=os.environ.get("AETHERSWAP_TEST_BROWSER"))
        except playwright.Error as exc:
            if "Executable doesn't exist" in str(exc):
                pytest.skip("Playwright Chromium is not installed")
            raise
        yield browser
        browser.close()


@pytest.fixture(params=[1280, 390])
def settings_page(payment_browser, request):
    web = Path(__file__).resolve().parent.parent / "web"
    page = payment_browser.new_page(viewport={"width": request.param, "height": 900})
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))

    def local_only(route):
        url = urlparse(route.request.url)
        if url.hostname != "aetherswap.test":
            route.fulfill(body="", content_type="application/javascript")
            return
        path = web / url.path.lstrip("/") if url.path != "/" else web / "index.html"
        assert not url.path.startswith("/api/"), "UI checks must not call a real API"
        if path.suffix == ".js":
            source = path.read_text(encoding="utf-8") if path.name in ("utils.js", "settings.js") else ""
            route.fulfill(body=source, content_type="application/javascript")
        elif path.is_file():
            route.fulfill(path=str(path), content_type=mimetypes.guess_type(path)[0] or "application/octet-stream")
        else:
            route.fulfill(status=404, body="")

    page.route("**/*", local_only)
    try:
        page.goto("http://aetherswap.test/")
        page.evaluate("""async () => {
          document.querySelectorAll('.panel').forEach(panel => panel.classList.remove('active'));
          el('panel-settings').classList.add('active');
          window.storedConfig = {
            buff: {pay_method: 'wechat'},
            steam_guard: {shared_secret: 'shared'},
            steam_confirm: {enabled: true, identity_secret: 'identity', device_id: 'device'},
          };
          window.savedConfigs = [];
          updateUXStatus = () => {};
          setupInventoryAutoRefresh = () => {};
          fetchJson = async (url, options = {}) => {
            if (url === '/api/status') return {};
            if (url !== '/api/config') throw new Error('Unexpected request ' + url);
            if (options.method === 'POST') {
              const patch = JSON.parse(options.body).config;
              savedConfigs.push(patch);
              for (const [section, fields] of Object.entries(patch)) {
                storedConfig[section] = {...storedConfig[section], ...fields};
              }
              return {ok: true, config: storedConfig};
            }
            return {config: storedConfig};
          };
          await loadConfig();
        }""")
        yield page
    finally:
        page.close()
    assert not errors


def test_payment_selection_priority_save_and_reload(settings_page):
    page = settings_page
    alipay = page.locator("#cfg-pay-alipay")
    wechat = page.locator("#cfg-pay-wechat")
    badge = page.locator(".field:has(#cfg-pay-alipay) .field-status")
    priority = page.locator("#cfg-pay-priority")
    desktop_payment = page.locator("#cfg-desktop-payment-enabled")
    duration = page.locator("#cfg-desktop-payment-duration")
    assert duration.input_value() == "30"
    duration.fill("45")
    assert desktop_payment.is_checked()
    desktop_payment.uncheck()
    assert wechat.is_checked() and not alipay.is_checked()
    assert badge.text_content() == "已选 1 种"
    assert priority.is_disabled()
    alipay.check()
    assert badge.text_content() == "已选 2 种"
    assert priority.is_enabled()
    for preferred, expected in [("alipay", ["alipay", "wechat"]), ("wechat", ["wechat", "alipay"])]:
        priority.select_option(preferred)
        page.evaluate("saveConfigFromForm()")
        assert page.evaluate("storedConfig.buff.pay_methods") == expected
        assert page.evaluate("storedConfig.buff.pay_method") == preferred
        assert page.evaluate("storedConfig.notify.desktop_payment_enabled") is False
        assert page.evaluate("storedConfig.notify.desktop_payment_duration_seconds") == 45
        assert duration.input_value() == "45"
        assert not desktop_payment.is_checked()
        assert alipay.is_checked() and wechat.is_checked()
        assert priority.input_value() == preferred
    alipay.uncheck()
    assert badge.text_content() == "已选 1 种"
    assert priority.is_disabled()
    page.evaluate("saveConfigFromForm()")
    assert page.evaluate("storedConfig.buff.pay_methods") == ["wechat"]
    desktop_payment.check()
    page.evaluate("saveConfigFromForm()")
    assert page.evaluate("storedConfig.notify.desktop_payment_enabled") is True
    wechat.uncheck()
    assert badge.text_content() == "未选择"
    assert "is-empty" in badge.get_attribute("class")
    error = page.evaluate("async () => { try { await saveConfigFromForm(); } catch (err) { return err.message; } }")
    assert "至少选择一种" in error
    assert page.evaluate("savedConfigs.length") == 4
    alipay.check()
    assert badge.text_content() == "已选 1 种"
    assert "is-filled" in badge.get_attribute("class")
    assert priority.input_value() == "alipay"


def test_steam_fields_can_be_cleared_and_reloaded(settings_page):
    page = settings_page
    shared = page.locator("#cfg-steam-shared-secret")
    identity = page.locator("#cfg-steam-identity-secret")
    device = page.locator("#cfg-steam-device-id")
    assert [field.input_value() for field in (shared, identity, device)] == ["shared", "identity", "device"]
    badges = page.locator(".field:has(input[id^='cfg-steam-'][type=password]) .field-status")
    assert badges.all_text_contents() == ["已配置", "已配置", "已填写"]
    shared.fill("")
    identity.fill("   ")
    device.fill("")
    assert badges.all_text_contents() == ["未配置", "未配置", "未填写"]
    page.evaluate("saveConfigFromForm()")
    patch = page.evaluate("savedConfigs[0]")
    assert patch["steam_guard"]["shared_secret"] == ""
    assert patch["steam_confirm"] == {"enabled": True, "identity_secret": "", "device_id": ""}
    assert [field.input_value() for field in (shared, identity, device)] == ["", "", ""]


def test_missing_steam_fields_are_omitted(settings_page):
    page = settings_page
    page.locator("#cfg-steam-shared-secret").evaluate("node => node.remove()")
    page.locator("#cfg-steam-identity-secret").fill("  new identity  ")
    page.locator("#cfg-steam-device-id").evaluate("node => node.remove()")
    page.evaluate("saveConfigFromForm()")
    patch = page.evaluate("savedConfigs[0]")
    assert "steam_guard" not in patch
    assert patch["steam_confirm"] == {"enabled": True, "identity_secret": "new identity"}
    assert page.evaluate("storedConfig.steam_guard.shared_secret") == "shared"
    assert page.evaluate("storedConfig.steam_confirm.device_id") == "device"
