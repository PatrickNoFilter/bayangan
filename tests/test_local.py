#!/usr/bin/env python3
"""Local proof: fingerprint identity, seed stability, human input, screenshot."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from bayangan import FINGERPRINT_JS, launch  # noqa: E402

HERE = Path(__file__).resolve().parent


def canvas_hash(profile, **kw):
    with launch(profile=profile, **kw) as page:
        return page.eval(FINGERPRINT_JS)


def main():
    fp1 = canvas_hash("default")
    fp2 = canvas_hash("default")
    assert fp1["canvasHash"] == fp2["canvasHash"], "same profile must keep canvas hash"
    print(f"PASS seed stability: canvas {fp1['canvasHash']} == {fp2['canvasHash']}")

    fp3 = canvas_hash("default", seed=12345)
    assert fp3["canvasHash"] != fp1["canvasHash"], "different seed must change canvas hash"
    print(f"PASS seed sensitivity: seed12345 canvas {fp3['canvasHash']} != {fp1['canvasHash']}")

    with launch(profile="default") as page:
        page.goto((HERE / "interact.html").as_uri())
        page.type("#q", "salatiga")
        page.click("#go")
        out = page.eval("document.getElementById('out').textContent")
        events = page.eval("window.__events.join(',')")
        assert "hasil: salatiga" in out, out
        assert "mousedown:true" in events and "keydown:true" in events, events
        print(f"PASS human input: {out}")
        print(f"PASS trusted events: {events}")
        shot = page.screenshot(HERE / "interact.png")
        size = shot.stat().st_size
        assert size > 5000, size
        print(f"PASS screenshot: {shot} {size} bytes")
        print(f"cookies: {len(page.cookies())} in profile")
    print("ALL LOCAL TESTS PASS")


if __name__ == "__main__":
    main()
