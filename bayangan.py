#!/usr/bin/env python3
"""Bayangan — our own stealth headless browser layer.

Zero-dependency Python (stdlib only) driving the keyless CloakBrowser
Chromium 146 binary already on this machine, over raw CDP.

Design rules:
  * No Playwright/Puppeteer layer, and we never send Runtime.enable —
    the automation-protocol leak that gives most drivers away.
  * No JS fingerprint injection. Identity comes from the binary's own
    C++-level --fingerprint* flags, so values are native, not patched
    getters a detector can spot.
  * One persistent identity per profile: same seed, GPU, screen,
    timezone and locale on every launch, stored in identity.json.
  * No key, no account, no call-home: component update / domain
    reliability / pings are disabled at launch.
  * curl_cffi fast path first for plain fetches (optional venv),
    full browser only when JS rendering is actually needed.

Usage:
  bayangan.py fetch URL [--profile NAME] [--xvfb|--headed] [--proxy URL]
                        [--dump text|html|markdown|links|structured|assets]
                        [--geoip] [--screenshot FILE] [--eval JS] [--fast]
  bayangan.py scrape URL... [--concurrency N] [--dump ...] [--eval JS]
  bayangan.py mcp [--port N] [--profile NAME] [--geoip]
  bayangan.py profiles | profile create NAME [--preset P] [--geoip]
  bayangan.py test [--online] [--profile NAME] [--xvfb]
  bayangan.py identity [NAME]
  bayangan.py version

v0.2 steals (Camoufox / Lightpanda / Obscura, 2026-12-25):
  geoip identity alignment, Windows font aliases, profile vault +
  presets, agent dump modes, parallel scrape, MCP server, tracker
  blocking + SSRF guard in the local relay, fake GPS.

Library:
  from bayangan import launch
  with launch(profile="default") as page:
      page.goto("https://example.com")
      print(page.title(), page.text())
      page.click("a.more"); page.type("#q", "salatiga"); page.press("Enter")
"""
from __future__ import annotations

import argparse
import base64
import concurrent.futures
import hashlib
import http.client
import http.server
import ipaddress
import json
import os
import random
import re
import secrets
import signal
import socket
import threading
import struct
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path

VERSION = "0.2.0"
ROOT = Path(__file__).resolve().parent
PROFILES = ROOT / "profiles"

# Coherent Windows GPU identities: (vendor, renderer). Picked by seed and
# then frozen into identity.json so a profile never changes GPU.
GPU_POOL = [
    ("Google Inc. (NVIDIA)", "ANGLE (NVIDIA, NVIDIA GeForce RTX 3070 Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    ("Google Inc. (NVIDIA)", "ANGLE (NVIDIA, NVIDIA GeForce RTX 3060 Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    ("Google Inc. (NVIDIA)", "ANGLE (NVIDIA, NVIDIA GeForce GTX 1660 SUPER Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    ("Google Inc. (NVIDIA)", "ANGLE (NVIDIA, NVIDIA GeForce RTX 4060 Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    ("Google Inc. (Intel)", "ANGLE (Intel, Intel(R) UHD Graphics 630 Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    ("Google Inc. (Intel)", "ANGLE (Intel, Intel(R) Iris(R) Xe Graphics Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    ("Google Inc. (AMD)", "ANGLE (AMD, AMD Radeon RX 6600 Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    ("Google Inc. (AMD)", "ANGLE (AMD, AMD Radeon RX 580 Series Direct3D11 vs_5_0 ps_5_0, D3D11)"),
]
# Weighted toward 1920x1080, the most common desktop resolution.
SCREEN_POOL = [(1920, 1080)] * 5 + [(1366, 768), (1536, 864), (1440, 900), (1600, 900)]


# Profile-vault presets (Panda/Camoufox steal): one coherent identity
# bundle per profile. lat/lon feed the fake-GPS override so geolocation
# agrees with timezone/locale instead of contradicting them.
PRESETS = {
    "windows-id": dict(platform="windows", timezone="Asia/Jakarta", locale="id-ID",
                       latitude=-7.3305, longitude=110.5084),   # Salatiga
    "windows-us": dict(platform="windows", timezone="America/New_York", locale="en-US",
                       latitude=40.7128, longitude=-74.0060),
    "windows-sg": dict(platform="windows", timezone="Asia/Singapore", locale="en-SG",
                       latitude=1.3521, longitude=103.8198),
    "windows-nl": dict(platform="windows", timezone="Europe/Amsterdam", locale="nl-NL",
                       latitude=52.3676, longitude=4.9041),
    "android-id": dict(platform="android", timezone="Asia/Jakarta", locale="id-ID",
                       latitude=-7.3305, longitude=110.5084,
                       screen_width=412, screen_height=839),
}
COUNTRY_LOCALE = {"ID": "id-ID", "US": "en-US", "SG": "en-SG", "MY": "ms-MY",
                  "NL": "nl-NL", "DE": "de-DE", "GB": "en-GB", "JP": "ja-JP",
                  "AU": "en-AU", "FR": "fr-FR", "BR": "pt-BR", "IN": "en-IN",
                  "PH": "en-PH", "VN": "vi-VN", "TH": "th-TH", "KR": "ko-KR"}


# ---------------------------------------------------------------- identity
@dataclass
class Identity:
    profile: str
    seed: int
    platform: str = "windows"
    gpu_vendor: str = ""
    gpu_renderer: str = ""
    hardware_concurrency: int = 8
    device_memory: int = 8
    screen_width: int = 1920
    screen_height: int = 1080
    timezone: str = "Asia/Jakarta"
    locale: str = "id-ID"
    mode: str = "headless"  # canvas hash differs headless vs headed; pin it
    preset: str = "windows-id"
    latitude: float | None = -7.3305
    longitude: float | None = 110.5084
    geoip: bool = False       # align tz/locale/GPS to exit IP at launch
    proxy_host: str = ""      # display only; credentials never stored

    def save(self) -> None:
        f = PROFILES / self.profile / "identity.json"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps(asdict(self), indent=2) + "\n")

    @classmethod
    def load_or_create(cls, profile: str, seed: int | None = None,
                       timezone: str | None = None, locale: str | None = None,
                       mode: str | None = None, preset: str | None = None,
                       geoip: bool | None = None) -> "Identity":
        d = PROFILES / profile
        d.mkdir(parents=True, exist_ok=True)
        f = d / "identity.json"
        if f.exists():
            raw = json.loads(f.read_text())
            known = {k: v for k, v in raw.items() if k in cls.__dataclass_fields__}
            ident = cls(**known)
            # Per-launch overrides win but are not persisted.
            if seed is not None:
                ident.seed = seed
            if timezone:
                ident.timezone = timezone
            if locale:
                ident.locale = locale
            if geoip is not None:
                ident.geoip = geoip
            return ident
        s = seed if seed is not None else random.randint(10000, 99999)
        rng = random.Random(s)
        vendor, renderer = GPU_POOL[s % len(GPU_POOL)]
        w, h = SCREEN_POOL[rng.randrange(len(SCREEN_POOL))]
        p = PRESETS.get(preset or "windows-id", PRESETS["windows-id"])
        if p["platform"] == "android":
            vendor = "Qualcomm"
            renderer = "ANGLE (Qualcomm, Adreno (TM) 730, OpenGL ES 3.2)"
        ident = cls(profile=profile, seed=s, gpu_vendor=vendor, gpu_renderer=renderer,
                    screen_width=p.get("screen_width", w),
                    screen_height=p.get("screen_height", h),
                    platform=p["platform"],
                    timezone=timezone or p["timezone"], locale=locale or p["locale"],
                    latitude=p.get("latitude"), longitude=p.get("longitude"),
                    preset=preset or "windows-id", geoip=bool(geoip),
                    mode=mode or "headless")
        ident.save()
        return ident

    def accept_languages(self) -> str:
        # A real Chrome reports a list, e.g. id-ID,id,en-US,en.
        # --fingerprint-locale collapses it to one entry (a tell), so we
        # deliberately do NOT use that flag; --lang + --accept-lang instead.
        base = self.locale.split("-")[0]
        langs = [self.locale, base, "en-US", "en"]
        return ",".join(dict.fromkeys(langs))

    def flags(self) -> list[str]:
        # The binary only knows desktop platforms; android identity is
        # applied via CDP UA/touch/metrics override instead (probed:
        # --fingerprint-platform=android falls back to a Linux UA).
        platform = self.platform if self.platform in ("windows", "macos", "linux") else "windows"
        flags = [
            f"--fingerprint={self.seed}",
            f"--fingerprint-hardware-concurrency={self.hardware_concurrency}",
            f"--fingerprint-device-memory={self.device_memory}",
            f"--fingerprint-timezone={self.timezone}",
            f"--lang={self.locale}",
            f"--accept-lang={self.accept_languages()}",
            f"--window-size={self.screen_width},{self.screen_height}",
        ]
        # GPU identity from C++ flags for every platform (android gets
        # Adreno values). Platform/screen flags are desktop-only: for
        # android they would contradict the CDP UA/metrics override
        # (Win32 platform, desktop screen).
        flags += [
            f"--fingerprint-gpu-vendor={self.gpu_vendor}",
            f"--fingerprint-gpu-renderer={self.gpu_renderer}",
            f"--fingerprint-screen-width={self.screen_width}",
            f"--fingerprint-screen-height={self.screen_height}",
        ]
        if self.platform != "android":
            flags.append(f"--fingerprint-platform={platform}")
        return flags


def find_binary() -> Path:
    env = os.environ.get("BAYANGAN_CHROME")
    if env and Path(env).exists():
        return Path(env)
    cands = sorted(Path.home().glob(".cloakbrowser/*/chrome"), reverse=True)
    if cands:
        return cands[0]
    for name in ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable"):
        p = subprocess.run(["which", name], capture_output=True, text=True).stdout.strip()
        if p:
            print(f"warning: using stock {name} — no C++ fingerprint patches", file=sys.stderr)
            return Path(p)
    raise FileNotFoundError("no Chromium binary found; set BAYANGAN_CHROME")


def redact(url: str) -> str:
    return re.sub(r"(://)[^@/]+@", r"\1***@", url)


# ------------------------------------------------------- geoip alignment
def lookup_geo(proxy: str | None = None) -> dict | None:
    """Exit-IP geolocation via free no-key APIs, through the same proxy
    the browser will use — so the identity matches the real exit, not
    the machine's LAN. Returns {ip,country_code,city,timezone,lat,lon}
    or None. Camoufox's geoip=True is the idea being stolen."""
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy, "https": proxy} if proxy else {}))
    for url in ("https://ipwho.is/", "http://ip-api.com/json/?fields=status,countryCode,city,lat,lon,timezone,query"):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "bayangan-geoip"})
            with opener.open(req, timeout=10) as r:
                d = json.loads(r.read().decode())
            if url.startswith("https://ipwho"):
                if not d.get("success"):
                    continue
                tz = (d.get("timezone") or {}).get("id")
                return {"ip": d.get("ip"), "country_code": d.get("country_code"),
                        "city": d.get("city"), "timezone": tz,
                        "latitude": d.get("latitude"), "longitude": d.get("longitude")}
            if d.get("status") == "success":
                return {"ip": d.get("query"), "country_code": d.get("countryCode"),
                        "city": d.get("city"), "timezone": d.get("timezone"),
                        "latitude": d.get("lat"), "longitude": d.get("lon")}
        except Exception:
            continue
    return None


def apply_geoip(ident: Identity, proxy: str | None) -> dict | None:
    geo = lookup_geo(proxy)
    if not geo:
        print("warning: geoip lookup failed; keeping identity tz/locale",
              file=sys.stderr)
        return None
    changed = []
    if geo.get("timezone") and geo["timezone"] != ident.timezone:
        changed.append(f"tz {ident.timezone}->{geo['timezone']}")
        ident.timezone = geo["timezone"]
    loc = COUNTRY_LOCALE.get(geo.get("country_code") or "")
    if loc and loc != ident.locale:
        changed.append(f"locale {ident.locale}->{loc}")
        ident.locale = loc
    if geo.get("latitude") is not None:
        ident.latitude, ident.longitude = geo["latitude"], geo["longitude"]
    print(f"geoip: exit {geo.get('ip')} {geo.get('city')},{geo.get('country_code')} "
          f"tz={ident.timezone} locale={ident.locale} gps={ident.latitude},{ident.longitude}"
          + (f" (aligned: {', '.join(changed)})" if changed else " (already aligned)"),
          file=sys.stderr)
    return geo


# --------------------------------------------------------- Windows fonts
# A Windows UA with only Linux fonts is a classic tell (probed 2026-12-25:
# Calibri/Segoe UI/Consolas/Tahoma/Verdana/Georgia all missing). We alias
# the standard Windows families to metric-compatible clones via a
# profile-local fontconfig: Carlito=Calibri and Caladea=Cambria are true
# metric clones (bundled in fonts/, OFL); the rest map to the closest
# Liberation/DejaVu/Noto face so width-based font probes see them present.
FONT_ALIASES = {
    "Calibri": "Carlito", "Cambria": "Caladea",
    "Segoe UI": "Noto Sans", "Segoe UI Semibold": "Noto Sans",
    "Consolas": "Liberation Mono", "Lucida Console": "DejaVu Sans Mono",
    "Courier New": "Liberation Mono",
    "Arial": "Liberation Sans", "Arial Narrow": "Liberation Sans",
    "Helvetica": "Liberation Sans", "Tahoma": "Liberation Sans",
    "Verdana": "DejaVu Sans", "Trebuchet MS": "Liberation Sans",
    "Microsoft Sans Serif": "Liberation Sans", "Candara": "Noto Sans",
    "Corbel": "Noto Sans", "Franklin Gothic Medium": "Liberation Sans",
    "Century Gothic": "DejaVu Sans", "Comic Sans MS": "DejaVu Sans",
    "Impact": "Liberation Sans",
    "Times New Roman": "Liberation Serif", "Georgia": "Liberation Serif",
    "Palatino Linotype": "Liberation Serif", "Book Antiqua": "Liberation Serif",
    "Garamond": "Liberation Serif", "Constantia": "Noto Serif",
    "Bookman Old Style": "DejaVu Serif", "Papyrus": "DejaVu Serif",
}


def write_fontconfig(profile_dir: Path) -> Path:
    """Profile-local fontconfig with Windows-family aliases. Returned
    path goes in FONTCONFIG_FILE for the Chrome process only."""
    aliases = "\n".join(
        f'  <alias><family>{win}</family><prefer><family>{clone}</family></prefer></alias>'
        for win, clone in FONT_ALIASES.items())
    bundled = ROOT / "fonts"
    dirs = ["/usr/share/fonts", "/usr/local/share/fonts", str(bundled)]
    dir_xml = "\n".join(f"  <dir>{d}</dir>" for d in dirs if Path(d).exists())
    cache = profile_dir / "fontcache"
    cache.mkdir(parents=True, exist_ok=True)
    xml = f"""<?xml version="1.0"?>
<!DOCTYPE fontconfig SYSTEM "fonts.dtd">
<fontconfig>
{dir_xml}
  <cachedir>{cache}</cachedir>
{aliases}
  <alias><family>sans-serif</family><prefer><family>Liberation Sans</family><family>Noto Sans</family></prefer></alias>
  <alias><family>serif</family><prefer><family>Liberation Serif</family><family>Noto Serif</family></prefer></alias>
  <alias><family>monospace</family><prefer><family>Liberation Mono</family><family>DejaVu Sans Mono</family></prefer></alias>
</fontconfig>
"""
    f = profile_dir / "fonts.conf"
    if not f.exists() or f.read_text() != xml:
        f.write_text(xml)
    return f


# ------------------------------------------------------- stdlib websocket
class WebSocket:
    """Minimal RFC 6455 client — enough for CDP, no dependencies."""

    def __init__(self, url: str, timeout: float = 30.0):
        u = urllib.parse.urlparse(url)
        self.sock = socket.create_connection((u.hostname, u.port or 80), timeout=timeout)
        self.sock.settimeout(timeout)
        key = base64.b64encode(secrets.token_bytes(16)).decode()
        path = u.path + (("?" + u.query) if u.query else "")
        req = (f"GET {path} HTTP/1.1\r\nHost: {u.hostname}:{u.port}\r\n"
               f"Upgrade: websocket\r\nConnection: Upgrade\r\n"
               f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n")
        self.sock.sendall(req.encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("websocket handshake closed")
            buf += chunk
        head, self._buf = buf.split(b"\r\n\r\n", 1)
        if b" 101 " not in head.split(b"\r\n", 1)[0]:
            raise ConnectionError(f"websocket handshake failed: {head.splitlines()[0]!r}")
        self._frag = b""

    def send(self, text: str) -> None:
        data = text.encode()
        mask = secrets.token_bytes(4)
        n = len(data)
        if n < 126:
            header = struct.pack("!BB", 0x81, 0x80 | n)
        elif n < 65536:
            header = struct.pack("!BBH", 0x81, 0x80 | 126, n)
        else:
            header = struct.pack("!BBQ", 0x81, 0x80 | 127, n)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        self.sock.sendall(header + mask + masked)

    def _read(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("websocket closed")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def recv(self) -> str:
        while True:
            b0, b1 = self._read(2)
            fin, opcode = b0 & 0x80, b0 & 0x0F
            masked, n = b1 & 0x80, b1 & 0x7F
            if n == 126:
                n = struct.unpack("!H", self._read(2))[0]
            elif n == 127:
                n = struct.unpack("!Q", self._read(8))[0]
            mask = self._read(4) if masked else None
            payload = self._read(n) if n else b""
            if mask:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            if opcode == 0x9:  # ping -> pong
                self._send_control(0x8A, payload)
                continue
            if opcode == 0x8:
                raise ConnectionError("websocket close frame")
            self._frag += payload
            if fin:
                msg, self._frag = self._frag, b""
                return msg.decode()

    def _send_control(self, opcode_byte: int, payload: bytes) -> None:
        mask = secrets.token_bytes(4)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(struct.pack("!BB", opcode_byte, 0x80 | len(payload)) + mask + masked)

    def close(self) -> None:
        try:
            self._send_control(0x88, b"")
            self.sock.close()
        except OSError:
            pass


class CDP:
    """Raw DevTools protocol. Deliberately never sends *.enable —
    Runtime.enable in particular is observable by pages."""

    def __init__(self, ws_url: str):
        self.ws = WebSocket(ws_url)
        self._id = 0
        self.events: list[dict] = []

    def call(self, method: str, params: dict | None = None, timeout: float = 30.0):
        self._id += 1
        mid = self._id
        self.ws.sock.settimeout(timeout)
        self.ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        while True:
            msg = json.loads(self.ws.recv())
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(f"CDP {method}: {msg['error'].get('message')}")
                return msg.get("result", {})
            self.events.append(msg)

    def close(self) -> None:
        self.ws.close()


DUMP_JS = {
    "links": """Array.from(document.querySelectorAll('a[href]')).map(a=>({text:(a.innerText||'').trim().slice(0,120),href:a.href}))""",
    "assets": """(()=>{const s=new Set();performance.getEntriesByType('resource').forEach(r=>s.add(r.name));
      document.querySelectorAll('img[src],script[src],link[href],source[src]').forEach(e=>s.add(e.src||e.href));
      return Array.from(s).filter(Boolean).map(u=>({url:u}));})()""",
    "structured": """(()=>{const meta={};document.querySelectorAll('meta[name],meta[property]').forEach(m=>{
        meta[m.getAttribute('name')||m.getAttribute('property')]=m.getAttribute('content')});
      const ld=[];document.querySelectorAll('script[type="application/ld+json"]').forEach(s=>{
        try{ld.push(JSON.parse(s.textContent))}catch(e){}});
      const canon=document.querySelector('link[rel=canonical]');
      return {url:location.href,title:document.title,canonical:canon?canon.href:null,
        description:meta.description||meta['og:description']||null,meta,jsonLd:ld};})()""",
    "markdown": """(()=>{const skip=new Set(['SCRIPT','STYLE','NOSCRIPT','SVG','IFRAME','NAV','FOOTER','HEADER','FORM']);
      const out=[];const seen=new Set();
      const inline=e=>{let t='';e.childNodes.forEach(n=>{if(n.nodeType===3)t+=n.textContent;
        else if(n.nodeType===1&&!skip.has(n.tagName)){const inner=inline(n);
          t+=n.tagName==='A'&&n.href?`[${inner.trim()}](${n.href})`:inner;}});return t.replace(/\\s+/g,' ');};
      const walk=e=>{for(const c of e.children){if(skip.has(c.tagName))continue;
        const tag=c.tagName;
        if(/^H[1-6]$/.test(tag)){const t=inline(c).trim();if(t)out.push('#'.repeat(+tag[1])+' '+t);}
        else if(tag==='P'||tag==='BLOCKQUOTE'){const t=inline(c).trim();if(t.length>1&&!seen.has(t)){seen.add(t);out.push(t);}}
        else if(tag==='LI'){const t=inline(c).trim();if(t)out.push('- '+t);}
        else if(tag==='PRE'){out.push('```\\n'+c.innerText+'\\n```');}
        else walk(c);}};
      walk(document.body||document.documentElement);
      return '# '+(document.title||'')+'\\n\\n'+out.join('\\n\\n');})()""",
}

SNAPSHOT_JS = """(()=>{const els=Array.from(document.querySelectorAll(
  'a[href],button,input,select,textarea,[role=button],[onclick]')).filter(e=>{
  const r=e.getBoundingClientRect();return r.width>0&&r.height>0;}).slice(0,120);
  const refs=els.map((e,i)=>{e.setAttribute('data-bayangan-ref',String(i));
    return {ref:i,tag:e.tagName.toLowerCase(),type:e.getAttribute('type')||undefined,
      text:(e.innerText||e.value||e.getAttribute('aria-label')||e.placeholder||'').trim().slice(0,80),
      href:e.href||undefined};});
  return {url:location.href,title:document.title,
    text:(document.body?document.body.innerText:'').slice(0,6000),refs};})()"""


# ------------------------------------------------------------------- page
class Page:
    def __init__(self, cdp: CDP, browser: "Browser"):
        self.cdp = cdp
        self.browser = browser
        self._mouse = (random.uniform(100, 400), random.uniform(100, 300))

    # -- navigation / content
    def goto(self, url: str, wait_until: str = "load", timeout: float = 45.0) -> None:
        r = self.cdp.call("Page.navigate", {"url": url}, timeout=timeout)
        if r.get("errorText"):
            raise RuntimeError(f"navigate {url}: {r['errorText']}")
        deadline = time.time() + timeout
        want = "complete" if wait_until == "load" else "interactive"
        state = ""
        while time.time() < deadline:
            try:
                state = self.eval("document.readyState")
            except Exception:
                state = ""
            if state == want or (want == "interactive" and state == "complete"):
                break
            time.sleep(0.15)
        else:
            # Heavy ad pages may never fire load; interactive is usable.
            if state not in ("interactive", "complete"):
                raise TimeoutError(f"goto {url}: readyState stuck at {state or 'unknown'}")
        if wait_until == "networkidle":
            self._wait_network_idle(deadline)
        if self.browser.identity.platform == "android":
            # Device-metrics override set on about:blank does not survive
            # navigation (probed); re-apply on the real page.
            ident = self.browser.identity
            try:
                self.cdp.call("Emulation.setDeviceMetricsOverride",
                              {"width": ident.screen_width, "height": ident.screen_height,
                               "deviceScaleFactor": 2.625, "mobile": True})
            except Exception:
                pass

    def _wait_network_idle(self, deadline: float) -> None:
        last, stable_since = -1, time.time()
        while time.time() < deadline:
            try:
                n = self.eval("performance.getEntriesByType('resource').length")
            except Exception:
                return
            if n != last:
                last, stable_since = n, time.time()
            elif time.time() - stable_since > 0.6:
                return
            time.sleep(0.2)

    def eval(self, expr: str, timeout: float = 30.0):
        r = self.cdp.call("Runtime.evaluate", {
            "expression": expr, "returnByValue": True, "awaitPromise": True,
        }, timeout=timeout)
        if "exceptionDetails" in r:
            d = r["exceptionDetails"]
            desc = (d.get("exception") or {}).get("description") or d.get("text", "JS error")
            raise RuntimeError(f"eval: {desc}")
        return (r.get("result") or {}).get("value")

    def title(self) -> str:
        return self.eval("document.title") or ""

    def url(self) -> str:
        return self.eval("location.href") or ""

    def text(self) -> str:
        return self.eval("document.body ? document.body.innerText : ''") or ""

    def html(self) -> str:
        return self.eval("document.documentElement.outerHTML") or ""

    # -- agent dump modes (Lightpanda/Obscura steal): token-cheap views
    def dump(self, mode: str):
        if mode == "text":
            return self.text()
        if mode == "html":
            return self.html()
        if mode in DUMP_JS:
            return self.eval(DUMP_JS[mode])
        raise ValueError(f"unknown dump mode {mode}")

    def snapshot(self) -> dict:
        """Readable text + numbered refs on interactive elements, so an
        agent can click by ref instead of burning tokens on screenshots
        (Obscura MCP browser_snapshot steal)."""
        return self.eval(SNAPSHOT_JS)

    def network_requests(self) -> list[dict]:
        return self.eval(
            "performance.getEntriesByType('resource').map(r=>({url:r.name,"
            "type:r.initiatorType,ms:Math.round(r.duration),bytes:r.transferSize||0}))") or []

    def screenshot(self, path: str | Path) -> Path:
        r = self.cdp.call("Page.captureScreenshot", {"format": "png"}, timeout=60)
        p = Path(path)
        p.write_bytes(base64.b64decode(r["data"]))
        return p

    def cookies(self) -> list[dict]:
        try:
            return self.cdp.call("Network.getAllCookies").get("cookies", [])
        except RuntimeError:
            return self.cdp.call("Storage.getCookies").get("cookies", [])

    def wait_for(self, selector: str, timeout: float = 15.0) -> None:
        deadline = time.time() + timeout
        sel = json.dumps(selector)
        while time.time() < deadline:
            if self.eval(f"!!document.querySelector({sel})"):
                return
            time.sleep(0.2)
        raise TimeoutError(f"wait_for {selector}")

    # -- human input (trusted CDP events, curved path, real timing)
    def _move_to(self, x: float, y: float) -> None:
        x0, y0 = self._mouse
        dist = max(1.0, ((x - x0) ** 2 + (y - y0) ** 2) ** 0.5)
        steps = max(8, min(40, int(dist / 18)))
        # Quadratic bezier with a perpendicular control-point offset.
        mx, my = (x0 + x) / 2, (y0 + y) / 2
        off = random.uniform(-0.18, 0.18) * dist
        cx, cy = mx - (y - y0) / dist * off, my + (x - x0) / dist * off
        for i in range(1, steps + 1):
            t = i / steps
            ease = t * t * (3 - 2 * t)  # smoothstep: slow-fast-slow
            px = (1 - ease) ** 2 * x0 + 2 * (1 - ease) * ease * cx + ease ** 2 * x
            py = (1 - ease) ** 2 * y0 + 2 * (1 - ease) * ease * cy + ease ** 2 * y
            self.cdp.call("Input.dispatchMouseEvent", {
                "type": "mouseMoved", "x": px + random.uniform(-0.6, 0.6),
                "y": py + random.uniform(-0.6, 0.6), "buttons": 0})
            time.sleep(random.uniform(0.006, 0.02))
        self._mouse = (x, y)

    def click(self, selector: str | None = None, x: float | None = None,
              y: float | None = None) -> None:
        if selector is not None:
            sel = json.dumps(selector)
            self.wait_for(selector)
            rect = self.eval(
                f"(()=>{{const e=document.querySelector({sel});"
                f"e.scrollIntoView({{block:'center'}});const r=e.getBoundingClientRect();"
                f"return {{x:r.x,y:r.y,w:r.width,h:r.height}}}})()")
            if not rect or rect["w"] == 0:
                raise RuntimeError(f"click: {selector} not visible")
            x = rect["x"] + rect["w"] * random.uniform(0.35, 0.65)
            y = rect["y"] + rect["h"] * random.uniform(0.35, 0.65)
            time.sleep(random.uniform(0.15, 0.4))  # settle after scroll
        self._move_to(x, y)
        time.sleep(random.uniform(0.05, 0.18))
        for typ, buttons in (("mousePressed", 1), ("mouseReleased", 0)):
            self.cdp.call("Input.dispatchMouseEvent", {
                "type": typ, "x": x, "y": y, "button": "left",
                "buttons": buttons, "clickCount": 1})
            time.sleep(random.uniform(0.06, 0.14))

    def type(self, selector: str | None, text: str) -> None:
        if selector:
            self.click(selector)
        for ch in text:
            self.cdp.call("Input.dispatchKeyEvent", {
                "type": "keyDown", "text": ch, "key": ch})
            self.cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": ch})
            time.sleep(random.uniform(0.04, 0.14) if ch != " " else random.uniform(0.08, 0.22))

    _KEYS = {"Enter": (13, "Enter"), "Tab": (9, "Tab"), "Escape": (27, "Escape"),
             "Backspace": (8, "Backspace"), "ArrowDown": (40, "ArrowDown"),
             "ArrowUp": (38, "ArrowUp")}

    def press(self, key: str) -> None:
        code, name = self._KEYS.get(key, (0, key))
        for typ in ("keyDown", "keyUp"):
            self.cdp.call("Input.dispatchKeyEvent", {
                "type": typ, "key": name, "code": name,
                "windowsVirtualKeyCode": code, "nativeVirtualKeyCode": code})
            time.sleep(random.uniform(0.04, 0.1))

    def scroll(self, dy: int = 600) -> None:
        x, y = self._mouse
        for _ in range(max(1, abs(dy) // 120)):
            self.cdp.call("Input.dispatchMouseEvent", {
                "type": "mouseWheel", "x": x, "y": y,
                "deltaX": 0, "deltaY": 120 if dy > 0 else -120})
            time.sleep(random.uniform(0.05, 0.16))


# ------------------------------------------------------------ proxy relay
# Tracker/ad/fingerprinting domains blocked at the relay (Obscura blocks
# 3,520; ours is a curated core list + optional blocklist.txt beside this
# file, one domain per line). Blocking at CONNECT level is invisible to
# the page — no extension, no JS hook for a detector to find.
TRACKER_DOMAINS = {
    "google-analytics.com", "googletagmanager.com", "doubleclick.net",
    "googlesyndication.com", "googleadservices.com", "adservice.google.com",
    "facebook.net", "connect.facebook.net", "analytics.twitter.com",
    "ads-twitter.com", "snap.licdn.com", "bat.bing.com", "clarity.ms",
    "hotjar.com", "static.hotjar.com", "fullstory.com", "mixpanel.com",
    "api.mixpanel.com", "segment.io", "api.segment.io", "amplitude.com",
    "api.amplitude.com", "heap.io", "heapanalytics.com", "mouseflow.com",
    "crazyegg.com", "optimizely.com", "cdn.optimizely.com", "fingerprintjs.com",
    "fpjs.io", "api.fpjs.io", "scorecardresearch.com", "quantserve.com",
    "chartbeat.com", "parsely.com", "newrelic.com", "js-agent.newrelic.com",
    "sentry.io", "browser.sentry-cdn.com", "bugsnag.com", "logrocket.io",
    "smartlook.com", "luckyorange.com", "inspectlet.com", "criteo.com",
    "criteo.net", "taboola.com", "outbrain.com", "amazon-adsystem.com",
    "adsrvr.org", "rubiconproject.com", "pubmatic.com", "openx.net",
    "casalemedia.com", "smartadserver.com", "adnxs.com", "moatads.com",
    "doubleverify.com", "iasds01.com", "krxd.net", "bluekai.com",
    "demdex.net", "omtrdc.net", "everesttech.net", "mathtag.com",
    "bidswitch.net", "sharethrough.com", "yieldmo.com", "3lift.com",
    "teads.tv", "spotxchange.com", "springserve.com", "indexww.com",
}


def _load_blocklist() -> set[str]:
    domains = set(TRACKER_DOMAINS)
    f = ROOT / "blocklist.txt"
    if f.exists():
        for line in f.read_text().splitlines():
            line = line.strip().lower()
            if line and not line.startswith("#"):
                domains.add(line)
    return domains


def _is_private_host(host: str) -> bool:
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
    except ValueError:
        return host in ("localhost",) or host.endswith(".local") or host.endswith(".internal")


class ProxyRelay:
    """Local no-auth CONNECT relay. Three jobs:
    1. Inject upstream proxy credentials (Chromium cannot use proxy
       credentials from a URL; ERR_TUNNEL_CONNECTION_FAILED proven on
       this VM 2026-10-18). Credentials live only in memory, never logged.
    2. Block tracker domains at CONNECT level (invisible to pages).
    3. SSRF guard: refuse private/loopback targets unless allowed —
       matters once agents drive the browser (Obscura steal).
    With upstream_url=None it relays direct, still doing 2 and 3.
    """

    def __init__(self, upstream_url: str | None = None, block_trackers: bool = True,
                 allow_private: bool = False):
        self.blocklist = _load_blocklist() if block_trackers else set()
        self.allow_private = allow_private
        self.blocked_count = 0
        if upstream_url:
            u = urllib.parse.urlparse(upstream_url)
            self.up_host, self.up_port = u.hostname, u.port or 3128
            user = urllib.parse.unquote(u.username or "")
            pw = urllib.parse.unquote(u.password or "")
            self._auth = base64.b64encode(f"{user}:{pw}".encode()).decode()
        else:
            self.up_host = self.up_port = None
            self._auth = ""
        self.server = socket.socket()
        self.server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.server.bind(("127.0.0.1", 0))
        self.server.listen(64)
        self.port = self.server.getsockname()[1]
        self._stop = False
        threading.Thread(target=self._accept_loop, daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def close(self) -> None:
        self._stop = True
        try:
            self.server.close()
        except OSError:
            pass

    def _accept_loop(self) -> None:
        while not self._stop:
            try:
                client, _ = self.server.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(client,), daemon=True).start()

    def _handle(self, client: socket.socket) -> None:
        upstream = None
        try:
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = client.recv(4096)
                if not chunk:
                    return
                data += chunk
            head, rest = data.split(b"\r\n\r\n", 1)
            lines = head.split(b"\r\n")
            method, target = lines[0].split(b" ", 2)[:2]
            # Resolve destination host for blocklist + SSRF checks.
            if method == b"CONNECT":
                host = target.decode(errors="ignore").rsplit(":", 1)[0].strip("[]").lower()
                dest_port = int(target.rsplit(b":", 1)[1]) if b":" in target else 443
            else:
                u = urllib.parse.urlparse(target.decode(errors="ignore"))
                host = (u.hostname or "").lower()
                dest_port = u.port or 80
            if host and (not self.allow_private and _is_private_host(host)
                          or any(host == d or host.endswith("." + d)
                                 for d in self.blocklist)):
                self.blocked_count += 1
                client.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
                return
            if self.up_host:  # upstream proxy: CONNECT tunnel / forwarded request
                upstream = socket.create_connection((self.up_host, self.up_port), timeout=20)
                if method == b"CONNECT":
                    upstream.sendall(b"CONNECT " + target + b" HTTP/1.1\r\nHost: " + target +
                                     b"\r\nProxy-Authorization: Basic " +
                                     self._auth.encode() + b"\r\n\r\n")
                    resp = b""
                    while b"\r\n\r\n" not in resp:
                        chunk = upstream.recv(4096)
                        if not chunk:
                            return
                        resp += chunk
                    if b" 200" not in resp.split(b"\r\n", 1)[0]:
                        client.sendall(resp)
                        return
                    client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                    if rest:
                        upstream.sendall(rest)
                else:  # plain HTTP proxy request
                    lines.insert(1, b"Proxy-Authorization: Basic " + self._auth.encode())
                    upstream.sendall(b"\r\n".join(lines) + b"\r\n\r\n" + rest)
            else:  # direct relay (tracker blocking + SSRF guard only)
                upstream = socket.create_connection((host, dest_port), timeout=20)
                if method == b"CONNECT":
                    client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                    if rest:
                        upstream.sendall(rest)
                else:
                    # Rewrite absolute-URI to origin form for the origin server.
                    u = urllib.parse.urlparse(target.decode(errors="ignore"))
                    path = u.path or "/"
                    if u.query:
                        path += "?" + u.query
                    lines[0] = method + b" " + path.encode() + b" HTTP/1.1"
                    upstream.sendall(b"\r\n".join(lines) + b"\r\n\r\n" + rest)
            threading.Thread(target=self._pump, args=(client, upstream), daemon=True).start()
            self._pump(upstream, client)
        except OSError:
            pass
        finally:
            for s in (client, upstream):
                try:
                    if s:
                        s.close()
                except OSError:
                    pass

    @staticmethod
    def _pump(src: socket.socket, dst: socket.socket) -> None:
        try:
            while True:
                data = src.recv(65536)
                if not data:
                    break
                dst.sendall(data)
        except OSError:
            pass
        try:
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def _import_local_cas(profile_dir: Path) -> Path | None:
    """If this machine has locally-installed CAs (e.g. an egress MITM CA in
    /usr/local/share/ca-certificates), import them into a profile-local NSS
    db and return a HOME for Chrome that trusts them. Without this, HTTPS
    through such a proxy dies with a privacy error — Chromium does not read
    the system CA bundle the way curl does."""
    ca_files = sorted(Path("/usr/local/share/ca-certificates").glob("*.crt"))
    extra = os.environ.get("BAYANGAN_CA_CERT")
    if extra and Path(extra).exists():
        ca_files.append(Path(extra))
    if not ca_files:
        return None
    if subprocess.run(["which", "certutil"], capture_output=True).returncode != 0:
        print("warning: local CA present but certutil missing; HTTPS via proxy "
              "may hit privacy errors", file=sys.stderr)
        return None
    home = profile_dir / "home"
    nssdb = home / ".pki" / "nssdb"
    nssdb.mkdir(parents=True, exist_ok=True)
    marker = nssdb / ".bayangan-ca-imported"
    digest = hashlib.sha256(b"".join(f.read_bytes() for f in ca_files)).hexdigest()
    if not marker.exists() or marker.read_text().strip() != digest:
        if not (nssdb / "cert9.db").exists():
            subprocess.run(["certutil", "-d", f"sql:{nssdb}", "-N", "--empty-password"],
                           capture_output=True)
        for i, f in enumerate(ca_files):
            subprocess.run(["certutil", "-d", f"sql:{nssdb}", "-A",
                            "-n", f"bayangan-local-ca-{i}", "-t", "C,,", "-i", str(f)],
                           capture_output=True)
        marker.write_text(digest + "\n")
    return home


# ---------------------------------------------------------------- browser
class Browser:
    def __init__(self, profile: str = "default", mode: str = "headless",
                 proxy: str | None = None, seed: int | None = None,
                 timezone: str | None = None, locale: str | None = None,
                 extra_args: list[str] | None = None, preset: str | None = None,
                 geoip: bool | None = None, block_trackers: bool = True,
                 allow_private: bool = False):
        self.identity = Identity.load_or_create(profile, seed, timezone, locale,
                                                mode=mode, preset=preset, geoip=geoip)
        self.block_trackers = block_trackers
        self.allow_private = allow_private
        self.mode = mode
        if self.identity.mode != mode:
            print(f"warning: profile {profile!r} identity was created in "
                  f"{self.identity.mode} mode, launching {mode} — canvas hash "
                  f"will differ from previous visits", file=sys.stderr)
        self.proxy = proxy
        self.extra_args = extra_args or []
        self.proc: subprocess.Popen | None = None
        self.xvfb: subprocess.Popen | None = None
        self.relay: ProxyRelay | None = None
        self.port: int | None = None
        self.pages: list[Page] = []

    def __enter__(self) -> Page:
        return self.start()

    def __exit__(self, *exc) -> None:
        self.close()

    def start(self) -> Page:
        binary = find_binary()
        ident = self.identity
        user_data = PROFILES / ident.profile / "chrome"
        user_data.mkdir(parents=True, exist_ok=True)
        lock = user_data / "SingletonLock"
        if lock.is_symlink():
            try:
                pid = int(os.readlink(lock).rsplit("-", 1)[1])
                os.kill(pid, 0)
                raise RuntimeError(
                    f"profile {ident.profile!r} is already in use (chrome pid {pid}); "
                    f"use a different --profile for concurrent runs")
            except (ValueError, IndexError, ProcessLookupError):
                pass  # stale lock; chrome will reclaim it
            except PermissionError:
                raise RuntimeError(f"profile {ident.profile!r} is already in use")
        # Stale port file from a previous run would point at a dead browser.
        (user_data / "DevToolsActivePort").unlink(missing_ok=True)

        if ident.geoip:
            apply_geoip(ident, self.proxy)
        env = dict(os.environ)
        env["TZ"] = ident.timezone
        # Windows font aliases for this Chrome process only.
        env["FONTCONFIG_FILE"] = str(write_fontconfig(PROFILES / ident.profile))
        # Force, don't setdefault: a host LANG=en_US leaks into
        # Intl.DateTimeFormat().resolvedOptions().locale (seen on colibri).
        env["LANG"] = ident.locale.replace("-", "_") + ".UTF-8"
        env["LANGUAGE"] = ident.locale.split("-")[0]
        # Chromium reads proxy env vars itself and mishandles authenticated
        # proxies; we control proxying explicitly via --proxy-server only.
        for k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY",
                  "all_proxy", "ALL_PROXY"):
            env.pop(k, None)
        proxy_arg = None
        u = urllib.parse.urlparse(self.proxy) if self.proxy else None
        if u and u.username:  # credentials -> local relay injects them
            self.relay = ProxyRelay(self.proxy, self.block_trackers, self.allow_private)
            proxy_arg = self.relay.url
            home = _import_local_cas(PROFILES / ident.profile)
            if home:
                env["HOME"] = str(home)
        elif self.proxy:
            proxy_arg = self.proxy
        elif self.block_trackers or not self.allow_private:
            # No upstream proxy: direct relay still blocks trackers and
            # guards private targets, invisibly to pages.
            self.relay = ProxyRelay(None, self.block_trackers, self.allow_private)
            proxy_arg = self.relay.url

        args = [str(binary),
                # Root (this VM/container) cannot use the Chromium sandbox;
                # on a normal desktop user the sandbox stays on.
                *(["--no-sandbox"] if os.geteuid() == 0 else []),
                "--remote-debugging-port=0",
                "--remote-debugging-address=127.0.0.1",
                f"--user-data-dir={user_data}",
                "--no-first-run", "--no-default-browser-check",
                "--disable-dev-shm-usage",
                # No call-home: no component updates, metrics, or pings.
                "--disable-component-update", "--disable-domain-reliability",
                "--no-pings", "--disable-client-side-phishing-detection",
                # WebRTC must never leak a non-proxied address.
                "--webrtc-ip-handling-policy=disable_non_proxied_udp",
                "--force-webrtc-ip-handling-policy",
                ] + ident.flags()
        if self.mode == "headless":
            args.append("--headless=new")
        elif self.mode == "xvfb":
            disp = self._start_xvfb()
            env["DISPLAY"] = disp
        elif self.mode == "headed":
            if not env.get("DISPLAY"):
                raise RuntimeError("headed mode needs DISPLAY; use --xvfb instead")
        else:
            raise ValueError(f"unknown mode {self.mode}")
        if proxy_arg:
            args.append(f"--proxy-server={proxy_arg}")
            # Chrome implicitly bypasses the proxy for loopback, which
            # would let private targets slip past the relay SSRF guard.
            args.append("--proxy-bypass-list=<-loopback>")
        args += self.extra_args
        args.append("about:blank")

        # Pre-grant geolocation in profile prefs so the fake-GPS override
        # is readable without a permission prompt (CDP grantPermissions
        # alone still denied in probe, 2026-12-25).
        if ident.latitude is not None:
            pref_dir = user_data / "Default"
            pref_dir.mkdir(parents=True, exist_ok=True)
            pref_file = pref_dir / "Preferences"
            try:
                prefs = json.loads(pref_file.read_text()) if pref_file.exists() else {}
            except Exception:
                prefs = {}
            prof = prefs.setdefault("profile", {})
            vals = prof.setdefault("default_content_setting_values", {})
            changed = vals.get("geolocation") != 1
            vals["geolocation"] = 1
            # A past auto-denied prompt stores a per-origin block exception
            # (setting=2) that overrides the default allow; drop those.
            exc = prof.setdefault("content_settings", {}).setdefault(
                "exceptions", {}).setdefault("geolocation", {})
            kept = {k: v for k, v in exc.items() if v.get("setting") != 2}
            if kept != exc:
                exc.clear(); exc.update(kept); changed = True
            if changed:
                pref_file.write_text(json.dumps(prefs))

        log = open(PROFILES / ident.profile / "chrome.log", "ab")
        self.proc = subprocess.Popen(args, env=env, stdout=log, stderr=log,
                                     start_new_session=True)
        self.port = self._wait_port(user_data)
        page = self._first_page()
        self.pages.append(page)
        self._apply_identity_overrides(page)
        return page

    def _apply_identity_overrides(self, page: Page) -> None:
        ident = self.identity
        if ident.latitude is not None and ident.longitude is not None:
            try:  # fake GPS agreeing with tz/locale (Panda/Camoufox steal)
                # Override alone still hits the permission prompt; grant
                # geolocation at browser level so the fake fix is readable.
                conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
                conn.request("GET", "/json/version")
                ws = json.loads(conn.getresponse().read())["webSocketDebuggerUrl"]
                conn.close()
                bcdp = CDP(ws)
                bcdp.call("Browser.grantPermissions", {"permissions": ["geolocation"]})
                bcdp.close()
                page.cdp.call("Emulation.setGeolocationOverride",
                              {"latitude": ident.latitude, "longitude": ident.longitude,
                               "accuracy": 50})
            except Exception:
                pass
        if ident.platform == "android":
            try:
                page.cdp.call("Emulation.setUserAgentOverride", {
                    "userAgent": ("Mozilla/5.0 (Linux; Android 14; Pixel 8) "
                                  "AppleWebKit/537.36 (KHTML, like Gecko) "
                                  "Chrome/146.0.0.0 Mobile Safari/537.36"),
                    "platform": "Android",
                    "userAgentMetadata": {
                        "brands": [{"brand": "Chromium", "version": "146"},
                                   {"brand": "Google Chrome", "version": "146"},
                                   {"brand": "Not=A?Brand", "version": "24"}],
                        "fullVersion": "146.0.0.0", "platform": "Android",
                        "platformVersion": "14.0.0", "architecture": "arm",
                        "model": "Pixel 8", "mobile": True}})
                page.cdp.call("Emulation.setTouchEmulationEnabled",
                              {"enabled": True, "maxTouchPoints": 5})
                page.cdp.call("Emulation.setDeviceMetricsOverride",
                              {"width": ident.screen_width, "height": ident.screen_height,
                               "deviceScaleFactor": 2.625, "mobile": True})
            except Exception:
                pass

    def _start_xvfb(self) -> str:
        for n in range(90, 120):
            if not Path(f"/tmp/.X{n}-lock").exists():
                w, h = self.identity.screen_width, self.identity.screen_height
                self.xvfb = subprocess.Popen(
                    ["Xvfb", f":{n}", "-screen", "0", f"{w}x{h}x24", "-nolisten", "tcp"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                time.sleep(0.6)
                if self.xvfb.poll() is None:
                    return f":{n}"
        raise RuntimeError("could not start Xvfb")

    def _wait_port(self, user_data: Path, timeout: float = 20.0) -> int:
        f = user_data / "DevToolsActivePort"
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"chrome exited early rc={self.proc.returncode}; "
                                   f"see profiles/{self.identity.profile}/chrome.log")
            if f.exists():
                lines = f.read_text().splitlines()
                if lines and lines[0].isdigit():
                    return int(lines[0])
            time.sleep(0.1)
        raise TimeoutError("chrome DevTools port never appeared")

    def _targets(self) -> list[dict]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("GET", "/json/list")
        data = conn.getresponse().read()
        conn.close()
        return json.loads(data)

    def _first_page(self) -> Page:
        deadline = time.time() + 15
        while time.time() < deadline:
            for t in self._targets():
                if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
                    return Page(CDP(t["webSocketDebuggerUrl"]), self)
            time.sleep(0.2)
        raise TimeoutError("no page target")

    def new_page(self, url: str = "about:blank") -> Page:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("PUT", "/json/new?" + urllib.parse.quote(url, safe=":/?&=#%"))
        t = json.loads(conn.getresponse().read())
        conn.close()
        page = Page(CDP(t["webSocketDebuggerUrl"]), self)
        self.pages.append(page)
        self._apply_identity_overrides(page)
        return page

    def close(self) -> None:
        for p in self.pages:
            try:
                p.cdp.close()
            except Exception:
                pass
        self.pages.clear()
        for proc in (self.proc, self.xvfb):
            if proc and proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                    proc.wait(timeout=5)
                except Exception:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except Exception:
                        pass
        self.proc = self.xvfb = None
        if self.relay:
            self.relay.close()
            self.relay = None


def launch(**kwargs) -> Browser:
    """Context manager yielding the first Page: `with launch() as page:`"""
    return Browser(**kwargs)


# ------------------------------------------------------------- fast path
def fast_fetch(url: str, proxy: str | None = None, impersonate: str = "chrome146") -> tuple[int, str]:
    """TLS-impersonating HTTP fetch via curl_cffi (optional .venv).
    Returns (status, text). Raises if curl_cffi is unavailable —
    we never fake the fast path with plain urllib."""
    try:
        from curl_cffi import requests as cffi_requests
    except ImportError:
        venv_py = ROOT / ".venv" / "bin" / "python"
        if not venv_py.exists():
            raise RuntimeError("curl_cffi not installed (no .venv); use the browser path")
        code = ("import sys,json;from curl_cffi import requests;"
                "r=requests.get(sys.argv[1],impersonate=sys.argv[3],"
                "proxy=sys.argv[2] or None,timeout=30);"
                "sys.stdout.write(json.dumps([r.status_code,r.text]))")
        out = subprocess.run([str(venv_py), "-c", code, url, proxy or "", impersonate],
                             capture_output=True, text=True, timeout=60)
        if out.returncode != 0:
            raise RuntimeError(f"fast_fetch failed: {out.stderr.strip()[-300:]}")
        status, text = json.loads(out.stdout)
        return status, text
    r = cffi_requests.get(url, impersonate=impersonate, proxy=proxy, timeout=30)
    return r.status_code, r.text


# -------------------------------------------------------------------- CLI
FINGERPRINT_JS = r"""
(() => {
  const gl = (() => { try {
    const g = document.createElement('canvas').getContext('webgl');
    const e = g.getExtension('WEBGL_debug_renderer_info');
    return g.getParameter(e.UNMASKED_VENDOR_WEBGL) + ' | ' + g.getParameter(e.UNMASKED_RENDERER_WEBGL);
  } catch (err) { return 'error: ' + err; } })();
  const canvas = (() => {
    const c = document.createElement('canvas'); c.width = 200; c.height = 50;
    const x = c.getContext('2d');
    x.fillStyle = '#f60'; x.fillRect(10, 10, 100, 30);
    x.fillStyle = '#069'; x.font = '16px Arial'; x.fillText('Bayangan 123', 12, 32);
    const s = c.toDataURL(); let h = 0;
    for (let i = 0; i < s.length; i++) h = (h * 31 + s.charCodeAt(i)) >>> 0;
    return h.toString(16);
  })();
  return {
    webdriver: navigator.webdriver,
    ua: navigator.userAgent,
    platform: navigator.platform,
    cores: navigator.hardwareConcurrency,
    deviceMemory: navigator.deviceMemory,
    language: navigator.language,
    languages: navigator.languages,
    timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
    intlLocale: Intl.DateTimeFormat().resolvedOptions().locale,
    screen: screen.width + 'x' + screen.height,
    avail: screen.availWidth + 'x' + screen.availHeight,
    dpr: devicePixelRatio,
    plugins: navigator.plugins.length,
    touch: navigator.maxTouchPoints,
    chrome: !!window.chrome,
    webgl: gl,
    canvasHash: canvas,
  };
})()
"""


def _browser_kwargs(a) -> dict:
    mode = "xvfb" if getattr(a, "xvfb", False) else (
        "headed" if getattr(a, "headed", False) else "headless")
    proxy = getattr(a, "proxy", None)
    if not proxy and not getattr(a, "no_proxy", False):
        # Like curl: honour the environment proxy by default (on this VM
        # there is no direct internet). --no-proxy forces a direct exit.
        proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
        if proxy and not getattr(a, "geoip", False):
            print("note: using environment proxy; exit-IP location may not "
                  "match identity timezone/locale (try --geoip)", file=sys.stderr)
    return dict(profile=a.profile, mode=mode, proxy=proxy,
                seed=getattr(a, "seed", None), timezone=getattr(a, "timezone", None),
                locale=getattr(a, "locale", None), preset=getattr(a, "preset", None),
                geoip=True if getattr(a, "geoip", False) else None,
                block_trackers=not getattr(a, "no_block_trackers", False),
                allow_private=getattr(a, "allow_private_network", False))


def _wait_options(page: Page, a) -> None:
    if getattr(a, "wait_selector", None):
        page.wait_for(a.wait_selector, timeout=a.timeout)
    if getattr(a, "wait_script", None):
        deadline = time.time() + a.timeout
        while time.time() < deadline:
            if page.eval(a.wait_script):
                break
            time.sleep(0.25)
        else:
            raise TimeoutError(f"wait-script never truthy: {a.wait_script}")
    if getattr(a, "wait_ms", 0):
        time.sleep(a.wait_ms / 1000)


def cmd_fetch(a) -> int:
    if a.fast:
        status, text = fast_fetch(a.url, proxy=a.proxy)
        print(f"status={status} bytes={len(text)} (curl_cffi fast path)")
        print(text[:4000])
        return 0
    kw = _browser_kwargs(a)
    browser = launch(**kw)
    with browser as page:
        page.goto(a.url, wait_until=a.wait, timeout=a.timeout)
        _wait_options(page, a)
        print(f"url={page.url()}")
        print(f"title={page.title()}")
        if browser.relay and browser.relay.blocked_count:
            print(f"trackers_blocked={browser.relay.blocked_count}")
        if a.screenshot:
            page.screenshot(a.screenshot)
            print(f"screenshot={a.screenshot}")
        if a.eval:
            print(json.dumps(page.eval(a.eval), indent=2, default=str))
        else:
            mode = a.dump or ("html" if a.html else "text")
            out = page.dump(mode)
            print(out[:20000] if isinstance(out, str)
                  else json.dumps(out, indent=2, default=str)[:20000])
    return 0


def cmd_scrape(a) -> int:
    """Parallel scrape (Obscura steal): one profile per worker slot,
    results in input order, JSON out."""
    base = _browser_kwargs(a)

    def job(idx_url):
        idx, url = idx_url
        kw = dict(base, profile=f"scrape-{idx % a.concurrency}")
        try:
            with launch(**kw) as page:
                page.goto(url, wait_until=a.wait, timeout=a.timeout)
                _wait_options(page, a)
                result = page.eval(a.eval) if a.eval else page.dump(a.dump)
                return {"url": url, "ok": True, "title": page.title(),
                        "result": result}
        except Exception as e:
            return {"url": url, "ok": False, "error": str(e)}

    with concurrent.futures.ThreadPoolExecutor(max_workers=a.concurrency) as ex:
        results = list(ex.map(job, enumerate(a.urls)))
    print(json.dumps(results, indent=2, default=str))
    return 0 if all(r["ok"] for r in results) else 1


def cmd_test(a) -> int:
    kw = _browser_kwargs(a)
    ident = Identity.load_or_create(a.profile, a.seed, a.timezone, a.locale,
                                    preset=getattr(a, "preset", None))
    print(f"identity profile={ident.profile} seed={ident.seed} preset={ident.preset} "
          f"gpu={ident.gpu_renderer} screen={ident.screen_width}x{ident.screen_height} "
          f"tz={ident.timezone} locale={ident.locale} gps={ident.latitude},{ident.longitude}")
    browser = launch(**kw)
    with browser as page:
        ident = browser.identity  # geoip may have aligned it
        fp = page.eval(FINGERPRINT_JS)
        print(json.dumps(fp, indent=2))
        fonts = page.eval(FONT_PROBE_JS)
        print("fonts present:", ", ".join(k for k, v in fonts.items() if v))
        print("fonts missing:", ", ".join(k for k, v in fonts.items() if not v) or "none")
        checks = {
            "webdriver not true": fp["webdriver"] is not True,
            "no HeadlessChrome UA": "HeadlessChrome" not in fp["ua"],
            "platform Win32": fp["platform"] == "Win32" or ident.platform == "android",
            "timezone matches identity": fp["timezone"] == ident.timezone,
            "screen matches identity": fp["screen"] == f"{ident.screen_width}x{ident.screen_height}",
            "webgl matches identity": ident.gpu_renderer in fp["webgl"],
            "plugins present": fp["plugins"] >= 3,
            "window.chrome present": fp["chrome"] is True,
            "windows fonts present": all(fonts.values()),
        }
        for name, ok in checks.items():
            print(f"{'PASS' if ok else 'FAIL'}  {name}")
        if a.online:
            for name, url in [("example.com", "https://example.com/"),
                              ("sannysoft", "https://bot.sannysoft.com/")]:
                try:
                    page.goto(url, timeout=30)
                    body = page.text()
                    print(f"online {name}: title={page.title()!r} text_bytes={len(body)}")
                    if name == "sannysoft":
                        low = body.lower()
                        print(f"online sannysoft: passed-mentions={low.count('passed')} "
                              f"failed-mentions={low.count('failed')}")
                        for ln in body.splitlines():
                            if "failed" in ln.lower():
                                print(f"  FAIL-LINE: {ln.strip()}")
                except Exception as e:
                    print(f"online {name}: FAILED {e}")
            if browser.relay:
                print(f"trackers_blocked={browser.relay.blocked_count}")
        return 0 if all(checks.values()) else 1


FONT_PROBE_JS = r"""
(() => {
  const names = ['Calibri','Cambria','Segoe UI','Consolas','Tahoma','Verdana',
                 'Georgia','Trebuchet MS','Comic Sans MS','Impact',
                 'Palatino Linotype','Lucida Console','Arial','Times New Roman'];
  const c = document.createElement('canvas').getContext('2d');
  const probe = 'mmmmmmmmmmlliWW123';
  const width = f => { c.font = '72px ' + f; return c.measureText(probe).width; };
  const bases = ['monospace', 'sans-serif', 'serif'].map(width);
  const out = {};
  for (const n of names) out[n] = bases.some(b => width(`'${n}',monospace`) !== b
                                               || width(`'${n}',sans-serif`) !== b);
  return out;
})()
"""


def cmd_identity(a) -> int:
    ident = Identity.load_or_create(a.profile)
    print(json.dumps(asdict(ident), indent=2))
    return 0


def cmd_profiles(a) -> int:
    if a.action == "create":
        ident = Identity.load_or_create(a.name, preset=a.preset,
                                        geoip=True if a.geoip else None)
        if a.geoip:
            ident.geoip = True
            ident.save()
        print(json.dumps(asdict(ident), indent=2))
        return 0
    rows = []
    for d in sorted(PROFILES.iterdir()) if PROFILES.exists() else []:
        f = d / "identity.json"
        if f.exists():
            i = json.loads(f.read_text())
            rows.append({k: i.get(k) for k in
                         ("profile", "preset", "seed", "timezone", "locale",
                          "screen_width", "screen_height", "geoip", "proxy_host")})
    print(json.dumps(rows, indent=2))
    return 0


# --------------------------------------------------------------------- MCP
# Lightpanda/Obscura steal: native MCP so agents (Hermes, pi, opencode)
# drive Bayangan directly. stdio by default; --port for HTTP with
# per-session isolation via Mcp-Session-Id. Tool filtering (--tools)
# keeps definitions out of the client's context.
MCP_TOOLS = [
    ("browser_navigate", "Navigate to a URL", {"url": "string", "waitUntil": "string"}),
    ("browser_snapshot", "URL, title, readable text and numbered element refs", {}),
    ("browser_click", "Click by snapshot ref or CSS selector", {"ref": "number", "selector": "string"}),
    ("browser_type", "Type text into an element (ref or selector), human timing",
     {"ref": "number", "selector": "string", "text": "string"}),
    ("browser_press_key", "Press a key (Enter, Tab, Escape, ...)", {"key": "string"}),
    ("browser_evaluate", "Evaluate a JS expression, return the value", {"expression": "string"}),
    ("browser_dump", "Dump page as markdown|links|structured|assets|text|html", {"mode": "string"}),
    ("browser_screenshot", "PNG screenshot of the current page", {}),
    ("browser_wait_for", "Wait for a CSS selector", {"selector": "string", "timeout": "number"}),
    ("browser_network_requests", "Resource requests made by the current page", {}),
    ("browser_close", "Close the browser and reset state", {}),
]


class MCPSession:
    def __init__(self, browser_kwargs: dict):
        self.kw = browser_kwargs
        self.browser: Browser | None = None
        self.page: Page | None = None
        self.lock = threading.Lock()

    def _ensure(self) -> Page:
        if self.page is None:
            self.browser = launch(**self.kw)
            self.page = self.browser.start()
        return self.page

    def close(self) -> None:
        if self.browser:
            self.browser.close()
        self.browser = self.page = None

    def call_tool(self, name: str, args: dict) -> list[dict]:
        with self.lock:
            if name == "browser_close":
                self.close()
                return [{"type": "text", "text": "closed"}]
            page = self._ensure()
            if name == "browser_navigate":
                page.goto(args["url"], wait_until=args.get("waitUntil", "load"))
                out = {"url": page.url(), "title": page.title()}
            elif name == "browser_snapshot":
                out = page.snapshot()
            elif name == "browser_click":
                sel = args.get("selector") or f"[data-bayangan-ref='{int(args['ref'])}']"
                page.click(sel)
                out = {"url": page.url(), "title": page.title()}
            elif name == "browser_type":
                sel = args.get("selector") or f"[data-bayangan-ref='{int(args['ref'])}']"
                page.type(sel, args["text"])
                out = {"typed": len(args["text"])}
            elif name == "browser_press_key":
                page.press(args["key"])
                out = {"pressed": args["key"], "url": page.url()}
            elif name == "browser_evaluate":
                out = page.eval(args["expression"])
            elif name == "browser_dump":
                out = page.dump(args.get("mode", "markdown"))
            elif name == "browser_screenshot":
                r = page.cdp.call("Page.captureScreenshot", {"format": "png"}, timeout=60)
                return [{"type": "image", "data": r["data"], "mimeType": "image/png"}]
            elif name == "browser_wait_for":
                page.wait_for(args["selector"], timeout=float(args.get("timeout", 15)))
                out = {"found": args["selector"]}
            elif name == "browser_network_requests":
                out = page.network_requests()
            else:
                raise ValueError(f"unknown tool {name}")
            text = out if isinstance(out, str) else json.dumps(out, default=str)
            return [{"type": "text", "text": text[:30000]}]


def _mcp_handle(session: MCPSession, msg: dict, allowed: set[str] | None) -> dict | None:
    method, mid = msg.get("method"), msg.get("id")
    if method == "initialize":
        result = {"protocolVersion": "2024-11-05",
                  "capabilities": {"tools": {}},
                  "serverInfo": {"name": "bayangan", "version": VERSION}}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": [
            {"name": n, "description": d,
             "inputSchema": {"type": "object",
                             "properties": {k: {"type": v} for k, v in props.items()}}}
            for n, d, props in MCP_TOOLS if allowed is None or n in allowed]}
    elif method == "tools/call":
        params = msg.get("params") or {}
        try:
            content = session.call_tool(params["name"], params.get("arguments") or {})
            result = {"content": content, "isError": False}
        except Exception as e:
            result = {"content": [{"type": "text", "text": f"error: {e}"}],
                      "isError": True}
    elif method and method.startswith("notifications/"):
        return None
    else:
        if mid is None:
            return None
        return {"jsonrpc": "2.0", "id": mid,
                "error": {"code": -32601, "message": f"method not found: {method}"}}
    if mid is None:
        return None
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def cmd_mcp(a) -> int:
    if a.list_tools:
        print(",".join(n for n, _, _ in MCP_TOOLS))
        return 0
    kw = _browser_kwargs(a)
    allowed = set(a.tools.split(",")) if a.tools else None
    if not a.port:  # stdio transport
        session = MCPSession(kw)
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                resp = _mcp_handle(session, json.loads(line), allowed)
            except Exception as e:
                resp = {"jsonrpc": "2.0", "id": None,
                        "error": {"code": -32700, "message": str(e)}}
            if resp is not None:
                sys.stdout.write(json.dumps(resp) + "\n")
                sys.stdout.flush()
        session.close()
        return 0
    # HTTP transport with isolated sessions (Lightpanda steal)
    sessions: dict[str, MCPSession] = {}
    sessions_lock = threading.Lock()

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            if self.path != "/mcp":
                self.send_response(404); self.end_headers(); return
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            sid = self.headers.get("Mcp-Session-Id")
            with sessions_lock:
                if not sid or sid not in sessions:
                    sid = secrets.token_hex(8)
                    sessions[sid] = MCPSession(kw)
                session = sessions[sid]
            try:
                resp = _mcp_handle(session, json.loads(body), allowed)
            except Exception as e:
                resp = {"jsonrpc": "2.0", "id": None,
                        "error": {"code": -32700, "message": str(e)}}
            payload = json.dumps(resp).encode() if resp is not None else b""
            self.send_response(200 if resp is not None else 202)
            self.send_header("Content-Type", "application/json")
            self.send_header("Mcp-Session-Id", sid)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_DELETE(self):
            sid = self.headers.get("Mcp-Session-Id")
            with sessions_lock:
                s = sessions.pop(sid, None)
            if s:
                s.close()
            self.send_response(204); self.end_headers()

    print(f"bayangan mcp http://127.0.0.1:{a.port}/mcp", file=sys.stderr)
    http.server.ThreadingHTTPServer(("127.0.0.1", a.port), Handler).serve_forever()
    return 0



def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="bayangan", description="Our stealth browser layer (keyless Cloak v146 + raw CDP)")
    sub = p.add_subparsers(dest="cmd", required=True)

    def common(sp):
        sp.add_argument("--profile", default="default")
        sp.add_argument("--preset", default=None, choices=sorted(PRESETS))
        sp.add_argument("--seed", type=int, default=None)
        sp.add_argument("--timezone", default=None)
        sp.add_argument("--locale", default=None)
        sp.add_argument("--geoip", action="store_true",
                        help="align timezone/locale/GPS to the exit IP at launch")
        sp.add_argument("--proxy", default=None, help="http:// or socks5:// proxy URL (credentials OK, relayed locally)")
        sp.add_argument("--no-proxy", action="store_true", help="ignore environment proxy, direct exit")
        sp.add_argument("--no-block-trackers", action="store_true",
                        help="disable relay tracker-domain blocking")
        sp.add_argument("--allow-private-network", action="store_true",
                        help="allow private/loopback targets (SSRF guard off)")
        sp.add_argument("--xvfb", action="store_true", help="headed under Xvfb")
        sp.add_argument("--headed", action="store_true")

    def wait_args(sp):
        sp.add_argument("--wait", default="load",
                        choices=["load", "domcontentloaded", "networkidle"])
        sp.add_argument("--wait-selector", default=None)
        sp.add_argument("--wait-script", default=None, help="JS expression; wait until truthy")
        sp.add_argument("--wait-ms", type=int, default=0)
        sp.add_argument("--timeout", type=float, default=45)

    f = sub.add_parser("fetch")
    f.add_argument("url")
    wait_args(f)
    f.add_argument("--dump", default=None,
                   choices=["text", "html", "markdown", "links", "structured", "assets"])
    f.add_argument("--screenshot", default=None)
    f.add_argument("--eval", default=None)
    f.add_argument("--html", action="store_true")
    f.add_argument("--fast", action="store_true", help="curl_cffi TLS-impersonation fetch, no browser")
    common(f)
    f.set_defaults(fn=cmd_fetch)

    s = sub.add_parser("scrape")
    s.add_argument("urls", nargs="+")
    s.add_argument("--concurrency", type=int, default=4)
    s.add_argument("--dump", default="markdown",
                   choices=["text", "html", "markdown", "links", "structured", "assets"])
    s.add_argument("--eval", default=None)
    wait_args(s)
    common(s)
    s.set_defaults(fn=cmd_scrape)

    m = sub.add_parser("mcp")
    m.add_argument("--port", type=int, default=0, help="HTTP transport port (default stdio)")
    m.add_argument("--tools", default=None, help="comma-separated tool allowlist")
    m.add_argument("--list-tools", action="store_true")
    common(m)
    m.set_defaults(fn=cmd_mcp)

    pr = sub.add_parser("profiles")
    pr.set_defaults(fn=cmd_profiles, action="list")

    pc = sub.add_parser("profile")
    pc.add_argument("action", choices=["create"])
    pc.add_argument("name")
    pc.add_argument("--preset", default="windows-id", choices=sorted(PRESETS))
    pc.add_argument("--geoip", action="store_true")
    pc.set_defaults(fn=cmd_profiles)

    t = sub.add_parser("test")
    t.add_argument("--online", action="store_true", help="also try example.com + bot.sannysoft.com")
    common(t)
    t.set_defaults(fn=cmd_test)

    i = sub.add_parser("identity")
    i.add_argument("profile", nargs="?", default="default")
    i.set_defaults(fn=cmd_identity)

    v = sub.add_parser("version")
    v.set_defaults(fn=lambda a: print(f"bayangan {VERSION}") or 0)

    a = p.parse_args(argv)
    try:
        return a.fn(a)
    except (RuntimeError, TimeoutError, FileNotFoundError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
