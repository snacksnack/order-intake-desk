"""The production build's PDF path under the screen's CSP (ADR 0026), checked before the rest of the screen: the
worker starts through the one Trusted Types policy, the page paints with its fonts, evidence boxes sit on the ink,
and nothing is refused."""

from tests.browser.conftest import ORIGIN

# Measured 2026-12-10 on the reportlab fixture at scale 1.5 (headless Chromium, DPR 1): 16 boxes, ink outside a box
# at most 0.16 px, left/right edge gap at most 1.14 px. Tolerances in CSS px.
MAX_INK_OUTSIDE_BOX = 1.0
MAX_HORIZONTAL_GAP = 2.0

INK = """
() => {
  const canvas = document.querySelector('.pdf-page canvas');
  const ctx = canvas.getContext('2d');
  const ratio = canvas.width / canvas.getBoundingClientRect().width;
  const origin = canvas.getBoundingClientRect();
  const pad = 3;
  const out = [];
  for (const el of document.querySelectorAll('.pdf-page .pdf-box')) {
    const r = el.getBoundingClientRect();
    const x0 = Math.max(0, Math.floor((r.left - origin.left - pad) * ratio));
    const y0 = Math.max(0, Math.floor((r.top - origin.top - pad) * ratio));
    const w = Math.ceil((r.width + 2 * pad) * ratio), h = Math.ceil((r.height + 2 * pad) * ratio);
    const px = ctx.getImageData(x0, y0, w, h).data;
    let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity, ink = 0;
    for (let y = 0; y < h; y++) for (let x = 0; x < w; x++) {
      const i = (y * w + x) * 4;
      if (px[i] + px[i + 1] + px[i + 2] < 384) {
        ink++; minX = Math.min(minX, x); maxX = Math.max(maxX, x); minY = Math.min(minY, y); maxY = Math.max(maxY, y);
      }
    }
    const toCss = (v, base) => base + v / ratio;
    const left = r.left - origin.left, top = r.top - origin.top;
    const inkL = toCss(minX, x0 / ratio), inkR = toCss(maxX + 1, x0 / ratio);
    const inkT = toCss(minY, y0 / ratio), inkB = toCss(maxY + 1, y0 / ratio);
    out.push({ segment: el.dataset.segment, ink,
      outside: Math.max(0, left - inkL, inkR - (left + r.width), top - inkT, inkB - (top + r.height)),
      gap: Math.max(Math.abs(inkL - left), Math.abs(left + r.width - inkR)) });
  }
  return out;
}
"""


def test_a_pdf_original_paints_with_fonts_and_aligned_boxes_under_the_csp(screen, desk):
    case = desk.upload_case()
    page = screen.page
    response = page.goto(f"/cases/{case['case_id']}")
    csp = response.headers["content-security-policy"]
    assert "require-trusted-types-for 'script'" in csp and "trusted-types harbor-pdf-worker" in csp
    assert "unsafe" not in csp and "connect-src 'self' http://127.0.0.1:57070" in csp
    try:
        page.wait_for_selector(".pdf-page[data-painted='true']", timeout=15000)
    except Exception:
        print("DEBUG", screen.violations, screen.errors, page.content()[:2000], screen.responses)
        raise

    # The worker started through the policy (a refused Worker would leave nothing painted and a TT violation).
    worker_urls = [w.url for w in page.workers]
    assert len(worker_urls) == 1 and worker_urls[0].startswith(f"{ORIGIN}/assets/pdf.worker")

    # Fonts: the standard 14 fonts came from this origin, not the system (useSystemFonts is off).
    fonts = [(status, url) for status, url in screen.responses if "/assets/pdfjs-" in url]
    assert fonts and all(status == 200 and url.startswith(ORIGIN) for status, url in fonts), fonts
    boxes = page.evaluate(INK)
    assert len(boxes) >= 10
    assert all(b["ink"] > 0 for b in boxes), [b for b in boxes if not b["ink"]]
    worst_outside = max(b["outside"] for b in boxes)
    worst_gap = max(b["gap"] for b in boxes)
    print(f"measured: {len(boxes)} boxes, ink outside box <= {worst_outside:.2f}px, edge gap <= {worst_gap:.2f}px")
    assert worst_outside <= MAX_INK_OUTSIDE_BOX, boxes
    assert worst_gap <= MAX_HORIZONTAL_GAP, boxes
    screen.clean()
