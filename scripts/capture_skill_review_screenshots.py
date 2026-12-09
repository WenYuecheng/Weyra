"""Capture 6 real Textual TUI screenshots for the skill evolution review workflow.

Uses the offline demos (`weyra.demos.run_skill_review_tui_demo`) + Playwright Chromium
with CJK cell-width preservation (reusing `scripts/capture_readme.py` rasterization).

Run from repository root:
    .venv/bin/python scripts/capture_skill_review_screenshots.py
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
import sys
import tempfile
import xml.etree.ElementTree as ET

from rich.cells import cell_len

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from weyra.demos import run_skill_review_tui_demo  # noqa: E402


async def rasterize_svg(svg_text: str, page, out_png: Path) -> None:
    """Rasterize a Textual SVG export to PNG while preserving CJK terminal cell widths."""
    ET.register_namespace("", "http://www.w3.org/2000/svg")
    ET.register_namespace("xlink", "http://www.w3.org/1999/xlink")
    screen = ET.fromstring(svg_text)
    for element in screen.iter("{http://www.w3.org/2000/svg}text"):
        text = element.text or ""
        if text and "textLength" in element.attrib:
            length = float(element.attrib["textLength"])
            element.set("textLength", str(length * cell_len(text) / len(text)))
    fixed_svg = ET.tostring(screen, encoding="unicode")
    width, height = map(float, screen.attrib["viewBox"].split()[2:])
    await page.set_viewport_size({"width": round(width), "height": round(height)})
    await page.set_content(
        "<!doctype html><style>html,body{margin:0}svg{display:block}"
        'svg text{font-family:Menlo,"PingFang SC","Noto Sans CJK SC",monospace!important}'
        "</style>" + fixed_svg,
    )
    await page.evaluate("document.fonts.ready")
    await page.screenshot(path=str(out_png))
    print(f"Captured {out_png.name}", flush=True)


async def main() -> None:
    from playwright.async_api import async_playwright

    os.environ.pop("NO_COLOR", None)
    dest = ROOT / "docs" / "screenshots"
    dest.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="weyra-skill-shots-") as tmp:
        tmp_path = Path(tmp)
        svg_dir = tmp_path / "svgs"
        proj_dir = tmp_path / "proj"
        proj_dir.mkdir()

        await run_skill_review_tui_demo("learn_success", project=proj_dir, capture_dir=svg_dir)
        await run_skill_review_tui_demo("reconstruct_replay", project=proj_dir, capture_dir=svg_dir)
        await run_skill_review_tui_demo("regression_blocked", project=proj_dir, capture_dir=svg_dir)

        mapping = [
            ("learn_success-01-suggestion-card.svg", "06-skill-suggestion.png"),
            ("learn_success-03-review-modal.svg", "07-skill-review-modal.png"),
            ("learn_success-04-validation-result.svg", "08-skill-validation-passed.png"),
            ("reconstruct_replay-03b-reconstruct-filled.svg", "09-skill-reconstruct.png"),
            ("regression_blocked-04-validation-result.svg", "10-skill-regression-blocked.png"),
            ("learn_success-02-skills-pending-panel.svg", "11-skills-pending-panel.png"),
        ]

        async with async_playwright() as pw:
            browser = await pw.chromium.launch()
            try:
                page = await browser.new_page()
                await page.route("https://**/*", lambda route: route.abort())
                for svg_name, png_name in mapping:
                    svg_file = svg_dir / svg_name
                    assert svg_file.is_file(), f"Missing SVG {svg_file}"
                    await rasterize_svg(svg_file.read_text(encoding="utf-8"), page, dest / png_name)
            finally:
                await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
