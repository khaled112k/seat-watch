"""فحص مؤقت: يطبع بنية الخريطة (أسماء الأقسام وألوانها) في ملخص تشغيل GitHub."""
import json
import os

from playwright.sync_api import sync_playwright

import watch_local as w

JS = r"""() => {
  const res = {url: location.href, canvas: document.querySelectorAll('canvas').length,
               svg: document.querySelectorAll('svg').length, total: document.querySelectorAll('*').length, items: []};
  const re = /^(S\d{2}|\d{3})$/;
  for (const el of document.querySelectorAll('*')) {
    if (el.children.length) continue;
    const t = (el.textContent || '').trim();
    if (!re.test(t)) continue;
    const r = el.getBoundingClientRect();
    const chain = []; let p = el;
    for (let i = 0; i < 4 && p; i++) { chain.push(p.tagName + '.' + ((p.getAttribute && p.getAttribute('class')) || '').slice(0, 50)); p = p.parentElement; }
    let shape = null;
    const g = el.closest('g');
    if (g && g.parentElement) {
      const sib = g.parentElement.querySelector('path,rect,polygon');
      if (sib) { const cs = getComputedStyle(sib); shape = {tag: sib.tagName, fill: cs.fill, op: cs.fillOpacity, cls: (sib.getAttribute('class') || '').slice(0, 50)}; }
    }
    res.items.push({t, x: Math.round(r.x), y: Math.round(r.y), chain, shape});
    if (res.items.length > 70) break;
  }
  return res;
}"""


def main():
    raw = os.environ["WEBOOK_STATE"]
    out = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, proxy=w.proxy_cfg())
        ctx = w.make_context(browser, raw)
        page = ctx.new_page()
        w.open_map(page, settle=12000)
        out.append("frames: " + json.dumps([f.url[:80] for f in page.frames], ensure_ascii=False))
        for fr in page.frames:
            if "seatcloud" in fr.url:
                try:
                    out.append(json.dumps(fr.evaluate(JS), ensure_ascii=False))
                except Exception as e:
                    out.append("خطأ: " + str(e))
        browser.close()
    text = "\n".join(out)
    print(text[:3000])
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write("```\n" + text + "\n```\n")


if __name__ == "__main__":
    main()
