# Bayangan — our stealth browser

Built 2026-12-25 after CloakBrowser went key-gated (wrapper ≥0.7: license
key every launch, free key = email + 1 concurrent session + binary
call-home). Bayangan is our own layer over the **keyless Chromium 146
binary already on this machine** (`~/.cloakbrowser/`): no key, no account,
no call-home, $0.

Single file, Python stdlib only (`bayangan.py`). The optional `curl_cffi`
fast path lives in `.venv/` (57MB) and is only used with `--fast`.

## Use

```bash
cd ~/workspace/bayangan
./bayangan.py test --online              # fingerprint + fonts + sannysoft proof
./bayangan.py fetch https://example.com/ # rendered text
./bayangan.py fetch URL --dump markdown  # or links|structured|assets|html|text
./bayangan.py fetch URL --geoip          # align tz/locale/GPS to exit IP
./bayangan.py fetch URL --screenshot out.png --eval "document.title"
./bayangan.py fetch URL --fast           # curl_cffi TLS impersonation, no browser
./bayangan.py fetch URL --profile alt    # different persistent identity
./bayangan.py fetch URL --xvfb           # headed under Xvfb
./bayangan.py scrape URL1 URL2 --concurrency 4 --dump links   # parallel, JSON
./bayangan.py mcp                        # MCP server (stdio) for agents
./bayangan.py mcp --port 9223            # MCP over HTTP, isolated sessions
./bayangan.py profiles                   # profile vault list
./bayangan.py profile create sg --preset windows-sg --geoip
./bayangan.py identity default           # show profile identity
```

Library:

```python
from bayangan import launch
with launch(profile="default") as page:
    page.goto("https://example.com")
    print(page.title(), page.text())
    page.click("a.more")
    page.type("#q", "salatiga"); page.press("Enter")
    page.screenshot("out.png")
```

## How it works

- **Raw CDP, no Playwright/Puppeteer, never `Runtime.enable`** — the
  automation-protocol leak that gives most drivers away. Own stdlib
  WebSocket client, so zero dependencies.
- **Identity from the binary's C++ `--fingerprint*` flags** (seed,
  platform=windows, GPU vendor/renderer, cores, screen, timezone), not JS
  injection — values are native, no patched getters to spot.
  `--fingerprint-locale` is deliberately *not* used: it collapses
  `navigator.languages` to one entry (a tell). `--lang` + `--accept-lang`
  gives the real list (`id-ID,id,en-US,en`).
- **One persistent identity per profile** (`profiles/<name>/identity.json`:
  seed, coherent GPU, screen, timezone, locale, mode), plus a persistent
  Chrome profile. Same seed ⇒ same canvas hash across launches (proven);
  different seed ⇒ different hash (proven).
- **Human input**: bezier mouse path with smoothstep easing and jitter,
  realistic press/type timing, trusted CDP events (`isTrusted=true`,
  proven in `tests/test_local.py`).
- **WebRTC locked** to `disable_non_proxied_udp`; component update, domain
  reliability and pings disabled (no call-home).
- **v0.2 steals (Camoufox/Lightpanda/Obscura, 2026-12-25)**:
  - `--geoip`: exit-IP lookup (ipwho.is → ip-api.com, free/no-key, through
    the same proxy) aligns timezone, locale and fake GPS to the real exit
    before launch. Caveat: a rotating proxy pool can move the exit between
    lookup and page load.
  - **Windows fonts**: profile-local fontconfig aliases the standard
    Windows families to metric clones — Carlito=Calibri, Caladea=Cambria
    (true metric clones, bundled in `fonts/`, OFL), the rest to
    Liberation/DejaVu/Noto. Before: only Arial + Times New Roman present
    under a Windows UA. After: all 14 probed families present.
  - **Profile vault + presets** (`windows-id/us/sg/nl`, `android-id`):
    coherent tz/locale/GPS/screen per profile; android adds Pixel 8 UA +
    client hints, touch, 412×839 metrics, Adreno GPU.
  - **Fake GPS** via `Emulation.setGeolocationOverride` + pre-granted
    permission (Salatiga by default, geoip-aligned with `--geoip`).
  - **Agent dump modes**: markdown / links / structured (JSON-LD + OG +
    meta) / assets / text / html — token-cheap views of the rendered page.
  - **`scrape`**: parallel workers (one profile per slot), input-order JSON.
  - **`mcp`**: native MCP server, 11 tools (navigate/snapshot-with-refs/
    click/type/press/evaluate/dump/screenshot/wait/network/close), stdio
    or HTTP with `Mcp-Session-Id` isolation, `--tools` allowlist.
  - **Tracker blocking + SSRF guard in the relay**: ~70 curated tracker/
    fingerprinting domains (extend via `blocklist.txt`) refused at CONNECT
    level — invisible to pages; private/loopback targets refused unless
    `--allow-private-network` (loopback forced through the relay with
    `--proxy-bypass-list=<-loopback>`). Detik.com probe: 12 blocked.
- **Authenticated-proxy relay** (the October blocker, solved): Chromium
  cannot use proxy credentials and fails `ERR_TUNNEL_CONNECTION_FAILED`
  against this VM's egress proxy. Bayangan starts a loopback CONNECT relay
  that injects `Proxy-Authorization` upstream (credentials only in memory,
  never logged), scrubs proxy env vars from Chrome's environment, and
  imports locally-installed CAs (`/usr/local/share/ca-certificates/*.crt`)
  into a profile-local NSS db so HTTPS through the MITM egress proxy
  verifies instead of dying on a privacy error. Proxy defaults to the
  environment proxy like curl; `--no-proxy` forces direct, `--proxy URL`
  overrides (credentials in the URL are fine — they go through the relay).

## Proven 2026-12-25 (this VM)

- `test`: webdriver not true, no HeadlessChrome UA, Win32, tz/locale/screen/
  WebGL all match identity, 5 plugins, `window.chrome` present — 8/8 PASS,
  ~0.8s headless launch+check.
- `test --online`: example.com loads; **bot.sannysoft.com all green**
  (WebDriver missing/passed, WebDriver Advanced passed, Chrome present,
  Plugins passed, Fingerprint Scanner ok) — screenshot `tests/sannysoft.png`.
- `tests/test_local.py`: seed stability/sensitivity, trusted human input,
  screenshot — ALL PASS.
- `--xvfb` headed mode: same 8/8 PASS (~3.2s).
- **v0.2 (2026-12-25)**: `test --online` 9/9 PASS incl. all 14 Windows
  fonts present, sannysoft 0 failed; `--geoip` aligned Asia/Jakarta →
  America/Denver/en-US for the VM's US exit; detik.com structured dump +
  12 trackers blocked; scrape 3 URLs parallel OK; MCP stdio
  initialize/tools/navigate/snapshot/dump/close OK; fake GPS returned
  Salatiga (-7.3305, 110.5084); SSRF guard refused 127.0.0.1; android
  preset: Android platform/UA/touch/412×839/Adreno coherent.

## Honest limits

- **Engine is frozen at Chromium 146** (keyless build, unmaintained).
  Detection evolves; when 146 gets too old, the same Bayangan layer can
  sit on Camoufox (open patched Firefox) or Patchright+Chrome. The binary
  is proprietary — own use, do not redistribute/bundle it.
- **Exit IP dominates**: datacenter/proxy IPs get blocked regardless of
  fingerprint. On this VM the exit is the egress proxy and its location
  may not match the identity's Asia/Jakarta timezone — for serious targets
  run Bayangan where the exit matches (desktop/colibri with a residential
  exit), and set `--timezone`/`--locale` to the exit's geography.
- **Canvas hash differs headless vs headed** for the same seed (different
  raster path). Identity pins its creation mode and Bayangan warns on a
  mode switch — don't switch modes for a profile that visits a target.
- Root (this VM) runs Chrome `--no-sandbox`; on a normal desktop user the
  sandbox stays on automatically.
- Sannysoft passing ≠ passing Cloudflare/DataDome on a given target.
  Test against the real target before trusting it.

## Moving it

Copy `bayangan.py` anywhere with Python 3.10+. Point `BAYANGAN_CHROME`
at a Chromium binary (the keyless Cloak 146 for the fingerprint patches;
stock Chrome works but warns and loses engine-level stealth). Profiles
are created next to the script.

## License

MIT (see `LICENSE`). The bundled fonts in `fonts/` (Carlito and Caladea)
are licensed separately under the SIL Open Font License 1.1 (OFL).
