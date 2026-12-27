#!/usr/bin/env python3
"""Record a short video of the dashboard clicking through tabs, as WebM and as a GIF.

For review evidence: a GIF shows inline in a GitHub comment, a video does not.

    python3 scripts/tools/record_dashboard.py --out /tmp/rec --tabs Candidates,Gate
    python3 scripts/tools/record_dashboard.py --live http://127.0.0.1:7878 --run my_run --out /tmp/rec

Needs `pip install playwright && python -m playwright install chromium`, and ffmpeg.
Without --live it serves the committed static export, as shoot_dashboard.py does.
"""
from __future__ import annotations

import argparse
import contextlib
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from shoot_dashboard import STATIC, serve  # noqa: E402


def record(url: str, run: str, tabs: list[str], out: Path, pause_ms: int) -> Path:
    from playwright.sync_api import sync_playwright

    out.mkdir(parents=True, exist_ok=True)
    size = {"width": 1280, "height": 720}
    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context(viewport=size, record_video_dir=str(out), record_video_size=size)
        page = ctx.new_page()
        page.goto(url)
        page.wait_for_timeout(pause_ms)
        page.get_by_text(run).first.click()
        page.wait_for_timeout(pause_ms)
        for tab in tabs:
            role = page.get_by_role("tab", name=tab)
            (role if role.count() else page.get_by_text(tab, exact=True)).first.click()
            page.wait_for_timeout(pause_ms)
        video = Path(page.video.path())
        ctx.close()  # the video file is complete only after the context closes
        browser.close()
    return video


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", metavar="URL", help="a running dashboard instead of the static export")
    ap.add_argument("--run", default="run_full", help="visible name of the run row to open")
    ap.add_argument("--tabs", default="Overview,Candidates,Gate,Tasks", help="comma-separated tab labels")
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--name", default="dashboard", help="output file name, without extension")
    ap.add_argument("--pause-ms", type=int, default=1200)
    a = ap.parse_args()

    httpd = None
    if a.live:
        url = a.live
    else:
        port, httpd = serve(STATIC)
        url = f"http://127.0.0.1:{port}/index.html"
    try:
        webm = record(url, a.run, [t.strip() for t in a.tabs.split(",") if t.strip()], a.out, a.pause_ms)
    finally:
        if httpd:
            with contextlib.suppress(Exception):
                httpd.shutdown()
    final = webm.rename(a.out / f"{a.name}.webm")
    gif = a.out / f"{a.name}.gif"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-i", str(final),
                    "-vf", "fps=8,scale=960:-1", "-loop", "0", str(gif)], check=True)
    print(final)
    print(gif)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
