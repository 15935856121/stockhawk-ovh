"""Capture desktop and mobile mockups from the actual Telegram renderers."""
import base64
import html
import os
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("SECRET_KEY", "preview-" + "k" * 40)
DATA = tempfile.TemporaryDirectory(prefix="stockhawk-telegram-preview-")
os.environ["DATA_DIR"] = DATA.name

from playwright.sync_api import sync_playwright  # noqa: E402

from app import labels, notify, stockcard  # noqa: E402
from app.dcmap import SITES  # noqa: E402
from app.i18n import T, lang_scope  # noqa: E402
from app.ovh_engine import dc_label  # noqa: E402
from app.telegram_export import render_png  # noqa: E402

CSS = """
  *{box-sizing:border-box}
  body{margin:0;background:#eef1f5;color:#192235;font:15px/1.55 -apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif}
  main{max-width:1260px;margin:auto;padding:28px 24px 36px}
  header{margin-bottom:20px}
  h1{margin:0;font-size:26px;letter-spacing:-.02em}
  header p{margin:4px 0 0;color:#4b596d}
  .messages{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:16px;align-items:start}
  .message{min-width:0}
  .bubble{padding:16px;border:1px solid #d9dfe9;border-radius:14px;background:#fff;overflow-wrap:anywhere}
  .bubble h2{margin:0 0 12px;font-size:17px}
  .bubble p{margin:10px 0}
  .bubble table{width:100%;border-collapse:collapse}
  .bubble td{border:1px solid #d9dfe9;padding:6px 8px}
  .bubble td:first-child{font-size:13px;width:29%}
  .bubble tr:nth-child(2n){background:#f5f8fc}
  .bubble blockquote{margin:12px 0;padding:4px 10px;background:#edf4ff;border-radius:7px}
  .bubble footer{margin-top:8px;color:#4b596d;font-size:13px}
  .bubble i{font-size:13px;color:#4b596d;font-style:normal}
  .bubble s{color:#526077}
  .bubble a{color:#165a9a;font-weight:650;text-underline-offset:3px}
  .export{display:block;margin-top:12px;background:#edf4ff;border:1px solid #c4d7ee;padding:8px 10px;border-radius:7px;text-decoration:none}
  .export small{display:block;font-size:12px;font-weight:500;color:#4b596d}
  .actions{display:grid;gap:4px;margin-top:5px}
  .key{border:1px solid #c0d3ec;border-radius:8px;background:#e4eefb;color:#1a4f84;text-align:center;padding:8px;font-weight:600}
  @media(max-width:900px){.messages{grid-template-columns:repeat(2,minmax(0,1fr))}}
  @media(max-width:600px){main{padding:18px 12px 24px}.messages{grid-template-columns:1fr;gap:14px}}
"""


def stock_preview(sold=False):
    info = {**notify.SAMPLE_CARD, "mode": T("仅提醒"), "task": T("任务 #{0}", 3)}
    info.update(memory=labels.ram_label(info["memory_code"]), storage=labels.disk_label(info["storage_code"]),
                city=SITES["rbx"][0], others=dc_label("gra"), detected="2026-11-21 23:04:05",
                links=stockcard.order_links(**info["order"]))
    sold_at = "2026-11-21 23:10:12" if sold else ""
    card, _, keyboard = stockcard.notice(info, sold_at=sold_at)
    return card.render_rich(sold_at=sold_at)["html"], keyboard, card.share


def bubble(message, keyboard, share):
    buttons = "".join(f'<div class="key">{html.escape(button["text"])}</div>' for row in keyboard for button in row)
    export = ""
    if share:
        base64_png = base64.b64encode(render_png(share)).decode("ascii")
        name = html.escape(T("保存脱敏图片.png"))
        export = f'<a class="export" href="data:image/png;base64,{base64_png}" download="{name}">{name}<small>PNG</small></a>'
    return (f'<article class="message"><div class="bubble">{message}{export}</div>'
            f'<div class="actions">{buttons}</div></article>')


def page(lang):
    with lang_scope(lang):
        orders = []
        for category in ("order", "paid", "delivered", "system"):
            _, _, link = notify.SAMPLES[category]
            card = notify.sample_telegram_card(category)
            keyboard = [[{"text": T("查看 OVH 订单")}]] if link else []
            orders.append((card.render_rich()["html"], keyboard, card.share))
        messages = [stock_preview(), *orders[:2], stock_preview(sold=True), *orders[2:]]
        title = "Telegram 频道通知预览" if lang == "zh" else "Telegram channel previews"
        subtitle = "StockHawk · 模拟数据" if lang == "zh" else "StockHawk · Sample data"
        content = "".join(bubble(*example) for example in messages)
    return (f'<!doctype html><html lang="{lang}"><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
            f'<title>{title}</title><style>{CSS}</style><main><header><h1>{title}</h1><p>{subtitle}</p></header>'
            f'<div class="messages">{content}</div></main></html>')


if __name__ == "__main__":
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(tempfile.gettempdir())
    out.mkdir(parents=True, exist_ok=True)
    with lang_scope("zh"):
        (out / "telegram-share-delivered-zh.png").write_bytes(render_png(notify.sample_telegram_card("delivered").share))
    with sync_playwright() as p:
        browser = p.chromium.launch(channel="chrome")
        for width, languages, suffix in ((1220, ("zh", "en"), ""), (375, ("zh",), "-mobile")):
            view = browser.new_page(viewport={"width": width, "height": 860}, device_scale_factor=2)
            for lang in languages:
                view.set_content(page(lang))
                assert view.locator(".message").count() == 6
                assert view.locator(".export").count() == 5
                assert view.evaluate("document.documentElement.scrollWidth === innerWidth")
                destination = out / f"telegram-card-{lang}{suffix}.png"
                view.locator("main").screenshot(path=destination)
                print("wrote", destination)
            view.close()
        browser.close()
