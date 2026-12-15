import asyncio
import io
import json
import os
import shutil
import socket
from pathlib import Path

import httpx
import pytest
import uvicorn
from PIL import Image, ImageChops
from playwright.async_api import async_playwright, expect

from app.catalog import MODELS, ROUTES
from app.main import make_app
from conftest import approve, settings, signed
from test_app import configured

REFERENCE = Path(__file__).with_name("reference") / "AI_Assistant_Fullscreen.html"


class Stream(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks

    async def __aiter__(self):
        for chunk in self.chunks:
            await asyncio.sleep(.2)
            yield chunk


@pytest.fixture
async def web(tmp_path):
    cfg = settings(tmp_path)
    calls = []

    async def upstream(request):
        if request.method == "GET":
            return httpx.Response(200, json={"data":[{"id": ROUTES["forty-deepseek"].upstream}]})
        body = json.loads(request.content)
        calls.append(body)
        chunks = [
            b'data: {"choices":[{"delta":{"content":"**Answer**"}}]}\n\n',
            b'data: {"choices":[{"delta":{"content":" 2 + 2 = 4"}}]}\n\n',
            b'data: {"choices":[],"usage":{"prompt_tokens":35,"completion_tokens":12}}\n\n',
            b'data: [DONE]\n\n',
        ]
        return httpx.Response(200, stream=Stream(chunks), headers={"content-type":"text/event-stream"})

    app = make_app(cfg, telegram=False, transport=httpx.MockTransport(upstream))
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    address = f"http://127.0.0.1:{sock.getsockname()[1]}"
    cfg.origin = address
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        async with asyncio.timeout(5):
            while not server.started and not task.done():
                await asyncio.sleep(.05)
        assert server.started
        await approve(app.state.services)
        await configured(app.state.services)
        yield address, cfg, calls
    finally:
        server.should_exit = True
        await task
        sock.close()


@pytest.mark.parametrize("size", [(360, 800), (393, 873)])
async def test_mobile_visual_comparison_and_chat(web, size, tmp_path):
    chromium = shutil.which(os.getenv("CHROMIUM_PATH", "chromium"))
    if not chromium:
        pytest.skip("Set CHROMIUM_PATH to an installed Chromium")
    address, cfg, calls = web
    output = Path(os.getenv("VISUAL_OUTPUT", tmp_path))
    output.mkdir(parents=True, exist_ok=True)
    label = "x".join(map(str, size))
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(executable_path=chromium, headless=True, args=["--no-sandbox"])
        context = await browser.new_context(
            viewport=dict(zip(["width","height"], size)), device_scale_factor=1, is_mobile=True, has_touch=True
        )
        page = await context.new_page()
        failures = []
        page.on("pageerror", lambda error: failures.append(str(error)))
        await page.route(address + "/_reference", lambda route: route.fulfill(
            content_type="text/html", body=REFERENCE.read_text(),
        ))
        await page.goto(address + "/_reference")
        baseline = await page.screenshot(path=output / f"{label}-reference.png", animations="disabled")
        await page.click("#model")
        # Compare with the original layout after removing the retired menu option.
        await page.locator("#modelOptions").get_by_role("button", name="Qwen4 35B-A3B", exact=True).evaluate(
            "button => button.remove()"
        )
        menu_baseline = await page.screenshot(path=output / f"{label}-reference-models.png", animations="disabled")
        boot = json.dumps(signed(cfg, nonce=label))
        await page.route("https://telegram.org/js/telegram-web-app.js", lambda route: route.fulfill(
            content_type="application/javascript",
            body=f"""window.Telegram={{WebApp:{{initData:{boot}, ready(){{window.readyCalled=true}},
              expand(){{window.expandCalled=true}}, requestFullscreen(){{window.fullscreenCalled=true}},
              isVersionAtLeast(){{return true}}, onEvent(name, fn){{window[name]=fn}}}}}};""",
        ))
        await page.goto(address)
        await expect(page.get_by_text("Чем могу помочь?")).to_be_visible()
        assert await page.evaluate("window.readyCalled && window.expandCalled && window.fullscreenCalled")
        assert await page.locator("main").bounding_box() == {"x":0,"y":0,"width":size[0],"height":size[1]}
        built = await page.screenshot(path=output / f"{label}-built.png", animations="disabled")
        assert ImageChops.difference(Image.open(io.BytesIO(baseline)).convert("RGB"), Image.open(io.BytesIO(built)).convert("RGB")).getbbox() is None
        await page.click("#model")
        menu = await page.screenshot(path=output / f"{label}-built-models.png", animations="disabled")
        menu_box = await page.locator("#modelList").bounding_box()
        x, y, width, height = (menu_box[key] for key in ("x", "y", "width", "height"))
        crop = (round(x), round(y), round(x + width), round(y + height))
        reference_menu = Image.open(io.BytesIO(menu_baseline)).convert("RGB").crop(crop)
        built_menu = Image.open(io.BytesIO(menu)).convert("RGB").crop(crop)
        assert ImageChops.difference(reference_menu, built_menu).getbbox() is None
        for model in MODELS:
            await page.locator("#modelOptions").get_by_role("button", name=model, exact=True).click()
            await expect(page.locator("#modelName")).to_have_text(model)
            if model != MODELS[-1]:
                await page.click("#model")
        await page.click("#model")
        await page.locator("#modelOptions").get_by_role("button", name="Auto", exact=True).click()
        await page.locator("#hint").fill("Сколько будет 2 + 2?")
        await page.click("#send")
        await expect(page.get_by_role("button", name="Остановить")).to_be_visible()
        await expect(page.locator(".assistant strong")).to_have_text("Answer")
        await expect(page.locator(".assistant")).to_contain_text("2 + 2 = 4")
        assert len(calls) == 1
        await page.click("#menu")
        await expect(page.locator("#history")).to_contain_text("Сколько будет 2 + 2?")
        await page.locator("#history button").first.click()
        await expect(page.locator(".assistant strong")).to_have_text("Answer")
        await page.click("#web")
        await expect(page.locator("#toast")).to_contain_text("Веб-поиск недоступен")
        if size[0] == 393:
            await page.click("#new")
            await page.locator("#fileInput").set_input_files({
                "name":"notes.txt", "mimeType":"text/plain", "buffer":b"Section 1: a real extracted document.",
            })
            await expect(page.locator("#files")).to_contain_text("notes.txt")
            await page.locator("#hint").fill("Изучи вложение и составь подробный план.")
            await page.click("#send")
            await expect(page.get_by_text("Извлечён текст документа", exact=True)).to_be_visible()
            await expect(page.locator(".assistant strong")).to_have_text("Answer")
            assert "Section 1" in calls[-1]["messages"][-1]["content"]
            await page.screenshot(path=output / f"{label}-attachment-chat.png", animations="disabled")
        await page.evaluate("Telegram.WebApp.viewportHeight=430; window.viewportChanged()")
        assert (await page.locator("main").bounding_box())["height"] == 430
        assert await page.evaluate("document.documentElement.scrollHeight <= innerHeight")
        assert not failures
        await browser.close()
