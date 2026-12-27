from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import shutil
import subprocess
import threading
from typing import Any

import pytest
import yt_dlp

from src import media_engine
from src.media_engine import MediaError, probe_media

ROOT = Path(__file__).resolve().parents[1]
EXT_DIR = ROOT / "extension"


def test_manifest_includes_webrequest_permission() -> None:
    manifest = json.loads((EXT_DIR / "manifest.json").read_text(encoding="utf-8"))
    assert "webRequest" in manifest["permissions"]


def test_probe_media_rejects_drm_only_formats(monkeypatch: pytest.MonkeyPatch) -> None:
    drm_info = {
        "title": "Protected Episode",
        "formats": [
            {"format_id": "1", "height": 1080, "vcodec": "avc1", "acodec": "none", "has_drm": True},
            {"format_id": "2", "height": 720, "vcodec": "avc1", "acodec": "mp4a", "has_drm": True},
        ],
    }

    class FakeYDL:
        def __init__(self, opts: dict[str, Any]) -> None:
            self.opts = opts

        def __enter__(self) -> FakeYDL:
            return self

        def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
            return None

        def extract_info(self, url: str, download: bool = False) -> dict[str, Any]:
            return drm_info

    monkeypatch.setattr(yt_dlp, "YoutubeDL", FakeYDL)
    with pytest.raises(MediaError, match="DRM-protected"):
        probe_media("https://aryplus.tv/video/v2/drm/3/abc/def")


def test_probe_media_real_hls_master_playlist() -> None:
    master_m3u8 = (
        "#EXTM3U\n"
        "#EXT-X-VERSION:3\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=3500000,RESOLUTION=1920x1080\n"
        "v.f100820.m3u8\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=1800000,RESOLUTION=1280x720\n"
        "v.f100810.m3u8\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=854x480\n"
        "v.f100800.m3u8\n"
    ).encode("utf-8")

    variant_m3u8 = (
        "#EXTM3U\n"
        "#EXT-X-VERSION:3\n"
        "#EXT-X-TARGETDURATION:4\n"
        "#EXTINF:4.0,\n"
        "seg0.ts\n"
        "#EXT-X-ENDLIST\n"
    ).encode("utf-8")

    seen_headers: list[dict[str, str]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            seen_headers.append(
                {
                    "referer": self.headers.get("Referer", ""),
                    "origin": self.headers.get("Origin", ""),
                }
            )
            if "adp.10.m3u8" in self.path:
                body = master_m3u8
            elif self.path.endswith(".m3u8"):
                body = variant_m3u8
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.apple.mpegurl")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{port}/be8170a0vodtranssgp1313565080/ep42/adp.10.m3u8?sign=abc"
        res = probe_media(
            url,
            headers={
                "Referer": "https://aryplus.tv/video/v2/3/a/b",
                "Origin": "https://aryplus.tv",
            },
            timeout=10.0,
        )
        heights = [f["height"] for f in res["formats"] if f["mode"] == "video"]
        assert heights == [1080, 720, 480]
        assert any(
            h["referer"] == "https://aryplus.tv/video/v2/3/a/b"
            and h["origin"] == "https://aryplus.tv"
            for h in seen_headers
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_extension_background_stream_sniffing_and_fallback_with_node() -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed on PATH")

    bg_path = (EXT_DIR / "background.js").as_posix()
    script = f"""
const fs = require("fs");
const vm = require("vm");

const listeners = {{
  onBeforeRequest: [],
  onBeforeSendHeaders: [],
  onHeadersReceived: [],
  onMessage: [],
  onUpdated: [],
  onRemoved: [],
}};
const sessionStore = {{}};
const fetchCalls = [];

const chromeMock = {{
  runtime: {{
    lastError: null,
    getURL: (p) => "chrome-extension://test/" + p,
    onInstalled: {{ addListener: () => {{}} }},
    onMessage: {{ addListener: (fn) => listeners.onMessage.push(fn) }},
  }},
  storage: {{
    local: {{
      get: (defaults, cb) => cb({{ ...defaults, token: "tok123", port: 45678, enabled: true }}),
      set: (_obj, cb) => cb && cb(),
    }},
    session: {{
      get: (keys, cb) => {{
        const out = {{}};
        for (const k of keys) {{
          if (k in sessionStore) out[k] = sessionStore[k];
        }}
        cb(out);
      }},
      set: (obj, cb) => {{
        Object.assign(sessionStore, obj);
        if (cb) cb();
      }},
      remove: (key, cb) => {{
        delete sessionStore[key];
        if (cb) cb();
      }},
    }},
  }},
  downloads: {{
    onDeterminingFilename: {{ addListener: () => {{}} }},
    cancel: (_id, cb) => cb && cb(),
    erase: (_q, cb) => cb && cb(),
  }},
  cookies: {{
    getAll: (_q, cb) => cb([]),
  }},
  action: {{
    setBadgeBackgroundColor: (_o, cb) => cb && cb(),
    setBadgeText: (_o, cb) => cb && cb(),
  }},
  tabs: {{
    query: (_q, cb) => cb([]),
    onRemoved: {{ addListener: (fn) => listeners.onRemoved.push(fn) }},
    onUpdated: {{ addListener: (fn) => listeners.onUpdated.push(fn) }},
  }},
  notifications: {{
    create: (_id, _opts, cb) => cb && cb(),
  }},
  webRequest: {{
    onBeforeRequest: {{ addListener: (fn) => listeners.onBeforeRequest.push(fn) }},
    onBeforeSendHeaders: {{ addListener: (fn) => listeners.onBeforeSendHeaders.push(fn) }},
    onHeadersReceived: {{ addListener: (fn) => listeners.onHeadersReceived.push(fn) }},
  }},
}};

async function mockFetch(url, opts) {{
  const body = JSON.parse(opts.body);
  fetchCalls.push({{ url, body }});
  if (url.endsWith("/api/media/probe")) {{
    if (body.url.includes("slow-spa.example.com/watch")) {{
      const err = new Error("Aborted");
      err.name = "AbortError";
      throw err;
    }}
    if (body.url.includes("aryplus.tv/video/v2/3/")) {{
      return {{
        ok: false,
        status: 502,
        json: async () => ({{ ok: false, error: "ERROR: Unsupported URL: " + body.url }}),
      }};
    }}
    if (body.url.includes("adp.10.m3u8")) {{
      return {{
        ok: true,
        status: 200,
        json: async () => ({{
          ok: true,
          title: "adp.10",
          formats: [
            {{ format_selector: "bestvideo[height<=1080]+bestaudio/best[height<=1080]", mode: "video", label: "1080p" }},
            {{ format_selector: "bestvideo[height<=720]+bestaudio/best[height<=720]", mode: "video", label: "720p" }},
          ],
        }}),
      }};
    }}
    return {{
      ok: false,
      status: 502,
      json: async () => ({{ ok: false, error: "ERROR: Unsupported URL: " + body.url }}),
    }};
  }}
  if (url.endsWith("/api/media/download")) {{
    return {{
      ok: true,
      status: 202,
      json: async () => ({{ ok: true, download_id: "dl-99" }}),
    }};
  }}
  throw new Error("Unexpected fetch: " + url);
}}

const sandbox = {{
  chrome: chromeMock,
  fetch: mockFetch,
  URL,
  AbortController,
  setTimeout,
  clearTimeout,
  navigator: {{ userAgent: "Mozilla/5.0 TestChrome" }},
  console,
}};
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync({json.dumps(bg_path)}, "utf8"), sandbox);

(async () => {{
  const pageUrl = "https://aryplus.tv/video/v2/3/6b2fd03092e0761fa82efaa7/6a57868b5bf57c474cc00a50";
  const masterUrl = "https://vod.cdn.example.com/be8170a0vodtranssgp1313565080/ep42/adp.10.m3u8?sign=xyz";
  const variantUrl = "https://vod.cdn.example.com/be8170a0vodtranssgp1313565080/ep42/v.f100820.m3u8?sign=xyz";
  const adUrl = "https://redirector.gvt1.com/videoplayback/ad.mp4";
  const segUrl = "https://vod.cdn.example.com/be8170a0vodtranssgp1313565080/ep42/seg001.ts";

  // Simulate Chrome webRequest sniffing on tab 7
  for (const url of [adUrl, masterUrl, variantUrl, segUrl]) {{
    listeners.onBeforeRequest.forEach((fn) => fn({{ tabId: 7, method: "GET", url, initiator: "https://aryplus.tv" }}));
    listeners.onBeforeSendHeaders.forEach((fn) => fn({{
      tabId: 7,
      method: "GET",
      url,
      requestHeaders: [
        {{ name: "Referer", value: "https://aryplus.tv/" }},
        {{ name: "Origin", value: "https://aryplus.tv" }},
      ],
    }}));
    listeners.onHeadersReceived.forEach((fn) => fn({{
      tabId: 7,
      method: "GET",
      url,
      statusCode: 200,
      responseHeaders: [{{ name: "Content-Type", value: url.endsWith(".m3u8") ? "application/vnd.apple.mpegurl" : "video/mp4" }}],
    }}));
  }}

  const sendMsg = (msg, tabId = 7, tabUrl = pageUrl) =>
    new Promise((resolve) => {{
      listeners.onMessage[0](msg, {{ tab: {{ id: tabId, url: tabUrl }} }}, resolve);
    }});

  // 1. Probe pageUrl -> falls back to masterUrl (not adUrl, not segUrl, not variantUrl first)
  const probeResp = await sendMsg({{
    type: "PROBE_MEDIA",
    url: pageUrl,
    title: "Dar-E-Nijaat - Episode 42",
    candidates: [],
  }});

  if (!probeResp.ok) throw new Error("Expected probe ok, got: " + JSON.stringify(probeResp));
  if (probeResp.media_url !== masterUrl) throw new Error("Expected masterUrl, got: " + probeResp.media_url);
  if (probeResp.title !== "Dar-E-Nijaat - Episode 42") throw new Error("Expected page title, got: " + probeResp.title);
  if (probeResp.formats.length !== 2) throw new Error("Expected 2 formats");

  // Verify Origin & Referer headers were forwarded to bridge
  const masterProbeCall = fetchCalls.find((c) => c.body.url === masterUrl);
  if (!masterProbeCall) throw new Error("Missing master probe call");
  if (masterProbeCall.body.headers.Origin !== "https://aryplus.tv") {{
    throw new Error("Missing Origin header: " + JSON.stringify(masterProbeCall.body.headers));
  }}

  // 2. Download uses media_url and forwards captured Origin/Referer
  const dlResp = await sendMsg({{
    type: "DOWNLOAD_MEDIA",
    url: probeResp.media_url,
    format_selector: probeResp.formats[0].format_selector,
    mode: "video",
    quality_label: "1080p",
    title: probeResp.title,
  }});
  if (!dlResp.ok || dlResp.download_id !== "dl-99") throw new Error("Download failed: " + JSON.stringify(dlResp));
  const dlCall = fetchCalls.find((c) => c.url.endsWith("/api/media/download"));
  if (dlCall.body.url !== masterUrl || dlCall.body.headers.Origin !== "https://aryplus.tv") {{
    throw new Error("Bad download payload: " + JSON.stringify(dlCall.body));
  }}

  // 3. DRM URL with no streams gives clean DRM message
  const drmUrl = "https://aryplus.tv/video/v2/drm/3/abc/def";
  const drmResp = await sendMsg({{ type: "PROBE_MEDIA", url: drmUrl, title: "DRM Show", candidates: [] }}, 99, drmUrl);
  if (drmResp.ok || !/DRM-protected/i.test(drmResp.error)) {{
    throw new Error("Expected DRM error message, got: " + JSON.stringify(drmResp));
  }}

  // 4. Tab URL navigation clears old streams
  listeners.onUpdated.forEach((fn) => fn(7, {{ url: pageUrl }}));
  listeners.onUpdated.forEach((fn) => fn(7, {{ url: "https://aryplus.tv/video/v2/3/other/ep43" }}));
  const afterNav = await sendMsg({{
    type: "PROBE_MEDIA",
    url: "https://aryplus.tv/video/v2/3/other/ep43",
    title: "Ep 43",
    candidates: [],
  }}, 7, "https://aryplus.tv/video/v2/3/other/ep43");
  if (afterNav.ok) throw new Error("Expected old streams to be cleared on navigation");
  if (!/No downloadable video stream detected/i.test(afterNav.error)) {{
    throw new Error("Expected friendly message, got: " + afterNav.error);
  }}

  // 5. Primary webpage timeout still falls back to sniffed stream
  const slowPage = "https://slow-spa.example.com/watch/ep1";
  listeners.onBeforeRequest.forEach((fn) => fn({{ tabId: 8, method: "GET", url: masterUrl, initiator: "https://slow-spa.example.com" }}));
  const slowResp = await sendMsg({{
    type: "PROBE_MEDIA",
    url: slowPage,
    title: "Slow SPA Video",
    candidates: [],
  }}, 8, slowPage);
  if (!slowResp.ok || slowResp.media_url !== masterUrl) {{
    throw new Error("Expected fallback after primary timeout, got: " + JSON.stringify(slowResp));
  }}

  console.log("ALL_JS_ASSERTIONS_PASSED");
}})().catch((err) => {{
  console.error(err);
  process.exit(1);
}});
"""
    proc = subprocess.run(
        [node, "-e", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Node test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "ALL_JS_ASSERTIONS_PASSED" in proc.stdout


def test_youtube_fast_probe_and_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []

    class FakeYDL:
        def __init__(self, opts: dict[str, Any]) -> None:
            self.opts = opts
            calls.append(dict(opts))

        def __enter__(self) -> FakeYDL:
            return self

        def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
            return None

        def extract_info(self, url: str, download: bool = False) -> dict[str, Any]:
            # First call uses fast player_skip=js; simulate empty formats to verify fallback.
            yt_args = (self.opts.get("extractor_args") or {}).get("youtube") or {}
            if "js" in (yt_args.get("player_skip") or []):
                return {"title": "Fallback YT", "formats": []}
            return {
                "title": "Fallback YT",
                "formats": [
                    {"format_id": "137", "ext": "mp4", "vcodec": "avc1", "acodec": "none", "height": 1080, "filesize": 10_000_000},
                ],
            }

    monkeypatch.setattr(yt_dlp, "YoutubeDL", FakeYDL)
    res = probe_media("https://www.youtube.com/watch?v=fallback123")
    assert len(calls) == 2
    assert calls[0]["extractor_args"]["youtube"]["player_skip"] == ["js"]
    assert "player_skip" not in calls[1]["extractor_args"]["youtube"]
    assert any(f["height"] == 1080 for f in res["formats"])


def test_local_api_media_probe_timeout_returns_504() -> None:
    import httpx

    from src.local_api import LocalApiServer

    def _slow_probe(_req: Any) -> dict[str, Any]:
        raise TimeoutError()

    with LocalApiServer(port=0, token="probe-timeout-tok", on_media_probe=_slow_probe) as srv:
        resp = httpx.post(
            f"http://127.0.0.1:{srv.port}/api/media/probe",
            headers={"X-Auth-Token": "probe-timeout-tok"},
            json={"url": "https://example.com/video", "timeout": 10},
            timeout=5.0,
        )
        assert resp.status_code == 504
        body = resp.json()
        assert body["ok"] is False
        assert "timed out" in body["error"].lower()
