"use strict";

const DEFAULTS = {
  enabled: true,
  showVideoButton: true,
  port: 45678,
  token: "",
  minSizeMB: 1
};

const BRIDGE_TIMEOUT_MS = 1500;
const MEDIA_PROBE_TIMEOUT_MS = 30000;
const MEDIA_GENERIC_PRIMARY_WITH_STREAMS_TIMEOUT_MS = 8000;
const MEDIA_FALLBACK_PROBE_TIMEOUT_MS = 12000;
const MEDIA_DOWNLOAD_TIMEOUT_MS = 8000;
const PROBE_CACHE_TTL_MS = 120000;
const DUPLICATE_WINDOW_MS = 5000;
const BADGE_DURATION_MS = 4000;
const MAX_STREAMS_PER_TAB = 24;
const MAX_FALLBACK_PROBES = 6;
const STREAM_STORAGE_PREFIX = "db_tab_streams_";
const TAB_URL_STORAGE_PREFIX = "db_tab_url_";
const SKIP_PROTOCOLS = new Set(["blob:", "data:", "chrome:", "edge:", "file:", "about:"]);
const GENERIC_FILENAMES = new Set(["", "download", "download.bin", "file", "uc"]);
const KNOWN_YTDLP_PORTAL_HOSTS = [
  "youtube.com",
  "youtu.be",
  "youtube-nocookie.com",
  "vimeo.com",
  "twitch.tv",
  "tiktok.com",
  "instagram.com",
  "facebook.com",
  "fb.watch",
  "x.com",
  "twitter.com",
  "reddit.com",
  "dailymotion.com",
  "soundcloud.com",
  "bilibili.com"
];

const EXCLUDED_STREAM_HOSTS = [
  "googlevideo.com",
  "gvt1.com",
  "doubleclick.net",
  "googlesyndication.com",
  "googleadservices.com",
  "imasdk.googleapis.com",
  "dai.google.com",
  "2mdn.net",
  "adservice.google.com",
  "adnxs.com",
  "adsrvr.org",
  "spotxchange.com",
  "pubmatic.com",
  "rubiconproject.com",
  "openx.net",
  "criteo.com",
  "taboola.com",
  "outbrain.com",
  "moatads.com",
  "scorecardresearch.com",
  "demdex.net",
  "amazon-adsystem.com",
  "springserve.com",
  "innovid.com",
  "teads.tv",
  "fwmrm.net",
  "freewheel.tv",
  "jwpltx.com",
  "stickyadstv.com",
  "serving-sys.com",
  "flashtalking.com",
  "extremereach.io",
  "vidible.tv",
  "adsafeprotected.com",
  "casalemedia.com",
  "smartadserver.com",
  "doubleverify.com",
  "adroll.com",
  "cedexis.com"
];

const SEGMENT_EXT_RE = /\.(ts|m4s|cmfv|cmfa|vtt|srt|ttml|key|jpg|jpeg|png|webp|gif|svg|css|js|mjs|json|woff2?|ttf|ico)$/i;
const AD_PATH_RE = /\/(ads|vast|vpaid|preroll|midroll|postroll|adbreak|advert)\//i;
const SEGMENT_PATH_RE = /((^|\/)(seg|chunk|frag|segment)[-_]|\/init\.mp4(\?|$))/i;
const MASTER_MANIFEST_RE = /(^|[-_./])(master|manifest|index|playlist|adp(\.\d+)?|abr|multi|main|hls|dash|vod|live|auto|default)(\.|[-_]|$)/i;
const VARIANT_MANIFEST_RE = /(^|[-_./])(chunklist|media[_-]|prog[_-]index|level[_-]|track[_-]|audio[_-]|video[_-]|sub[_-]|subs[_-]|subtitle|captions?|iframe|trickplay|rendition|band[_-]|bitrate[_-]|stream[_-]\d+|v\.f\d+|a\.f\d+|\d{3,4}p|\d{3,4}k)(\.|[-_]|$)/i;
const DIRECT_VIDEO_EXT_RE = /\.(mp4|m4v|webm|mov|mkv|ogv|flv)$/i;
const DIRECT_AUDIO_EXT_RE = /\.(m4a|mp3|aac|ogg|opus)$/i;
const HLS_CONTENT_TYPE_RE = /(application\/(vnd\.apple\.mpegurl|x-mpegurl)|audio\/(x-)?mpegurl|text\/(vnd\.apple\.)?mpegurl)/i;
const DASH_CONTENT_TYPE_RE = /application\/dash\+xml/i;

const recentHandoffs = new Map();
const tabMediaStreams = new Map();
const tabLastUrls = new Map();
const probeResultCache = new Map();
const probeInFlight = new Map();
let badgeClearTimer = null;

function getConfig() {
  return new Promise((resolve) => {
    chrome.storage.local.get(DEFAULTS, (items) => {
      const port = Number(items.port);
      const minSizeMB = Number(items.minSizeMB);
      resolve({
        enabled: Boolean(items.enabled),
        showVideoButton: items.showVideoButton !== false,
        port: Number.isInteger(port) && port >= 1 && port <= 65535 ? port : DEFAULTS.port,
        token: typeof items.token === "string" ? items.token.trim() : "",
        minSizeMB: Number.isFinite(minSizeMB) && minSizeMB >= 0 ? minSizeMB : DEFAULTS.minSizeMB
      });
    });
  });
}

function getDownloadSize(item) {
  if (typeof item.totalBytes === "number" && item.totalBytes >= 0) {
    return item.totalBytes;
  }
  if (typeof item.fileSize === "number" && item.fileSize >= 0) {
    return item.fileSize;
  }
  return -1;
}

function extractFilename(item) {
  if (!item.filename || typeof item.filename !== "string") {
    return undefined;
  }
  const normalized = item.filename.replace(/\\/g, "/");
  const base = normalized.split("/").pop();
  const trimmed = base ? base.trim() : "";
  if (!trimmed || GENERIC_FILENAMES.has(trimmed.toLowerCase())) {
    return undefined;
  }
  return trimmed;
}

function deriveDisplayFilename(item, extractedName, targetUrl) {
  if (extractedName) {
    return extractedName;
  }
  if (item && typeof item.filename === "string" && item.filename.trim()) {
    const base = item.filename.replace(/\\/g, "/").split("/").pop();
    if (base && base.trim()) {
      return base.trim();
    }
  }
  try {
    const parsed = new URL(targetUrl);
    const segments = parsed.pathname.split("/").filter(Boolean);
    if (segments.length > 0) {
      const last = decodeURIComponent(segments[segments.length - 1]).trim();
      if (last) {
        return last;
      }
    }
    return parsed.hostname || "Download";
  } catch {
    return "Download";
  }
}

function pruneRecentHandoffs(now) {
  for (const [key, ts] of recentHandoffs.entries()) {
    if (now - ts >= DUPLICATE_WINDOW_MS) {
      recentHandoffs.delete(key);
    }
  }
}

function isRecentHandoff(urls, now) {
  pruneRecentHandoffs(now);
  for (const url of urls) {
    if (!url) {
      continue;
    }
    const ts = recentHandoffs.get(url);
    if (typeof ts === "number" && now - ts < DUPLICATE_WINDOW_MS) {
      return true;
    }
  }
  return false;
}

function recordRecentHandoff(urls, now) {
  for (const url of urls) {
    if (url) {
      recentHandoffs.set(url, now);
    }
  }
}

function clearRecentHandoff(urls) {
  for (const url of urls) {
    if (url) {
      recentHandoffs.delete(url);
    }
  }
}

function flashBadge(text = "\u2713", color = "#16a34a") {
  try {
    if (!chrome.action || typeof chrome.action.setBadgeText !== "function") {
      return;
    }
    chrome.action.setBadgeBackgroundColor({ color }, () => {
      void chrome.runtime.lastError;
    });
    chrome.action.setBadgeText({ text }, () => {
      void chrome.runtime.lastError;
    });
    if (badgeClearTimer !== null) {
      clearTimeout(badgeClearTimer);
      badgeClearTimer = null;
    }
    badgeClearTimer = setTimeout(() => {
      badgeClearTimer = null;
      chrome.action.setBadgeText({ text: "" }, () => {
        void chrome.runtime.lastError;
      });
    }, BADGE_DURATION_MS);
  } catch {
    // Ignore badge errors
  }
}

function sendToastToActiveTab(message, isError = false) {
  try {
    if (!chrome.tabs || typeof chrome.tabs.query !== "function") {
      return;
    }
    chrome.tabs.query({ active: true, lastFocusedWindow: true }, (tabs) => {
      if (chrome.runtime.lastError || !Array.isArray(tabs) || tabs.length === 0) {
        return;
      }
      const tab = tabs[0];
      if (!tab || typeof tab.id !== "number") {
        return;
      }
      try {
        chrome.tabs.sendMessage(
          tab.id,
          { type: "SHOW_TOAST", message, isError: Boolean(isError) },
          () => {
            void chrome.runtime.lastError;
          }
        );
      } catch {
        // Tab may not have content script injected
      }
    });
  } catch {
    // Best-effort tab toast
  }
}

function cancelAndEraseDownload(id) {
  return new Promise((resolve) => {
    chrome.downloads.cancel(id, () => {
      chrome.downloads.erase({ id }, () => {
        resolve();
      });
    });
  });
}

function getCookieHeader(url) {
  return new Promise((resolve) => {
    chrome.cookies.getAll({ url }, (cookies) => {
      if (chrome.runtime.lastError || !Array.isArray(cookies) || cookies.length === 0) {
        resolve("");
        return;
      }
      const header = cookies.map((c) => `${c.name}=${c.value}`).join("; ");
      resolve(header);
    });
  });
}

chrome.runtime.onInstalled.addListener(() => {
  chrome.storage.local.get(null, (existing) => {
    const missing = {};
    for (const [key, value] of Object.entries(DEFAULTS)) {
      if (!(key in existing)) {
        missing[key] = value;
      }
    }
    if (Object.keys(missing).length > 0) {
      chrome.storage.local.set(missing);
    }
  });
});

chrome.downloads.onDeterminingFilename.addListener((downloadItem, suggest) => {
  let suggested = false;
  const safeSuggest = () => {
    if (!suggested) {
      suggested = true;
      try {
        suggest();
      } catch {
        // Ignore if already cancelled
      }
    }
  };
  void handleDeterminingFilename(downloadItem, safeSuggest);
  return true;
});

async function handleDeterminingFilename(downloadItem, safeSuggest) {
  try {
    const config = await getConfig();
    if (!config.enabled || !config.token) {
      return;
    }

    const targetUrl = downloadItem.finalUrl || downloadItem.url;
    if (!targetUrl || typeof targetUrl !== "string") {
      return;
    }

    let parsedUrl;
    try {
      parsedUrl = new URL(targetUrl);
    } catch {
      return;
    }
    if (SKIP_PROTOCOLS.has(parsedUrl.protocol)) {
      return;
    }
    if (parsedUrl.protocol !== "http:" && parsedUrl.protocol !== "https:") {
      return;
    }

    const knownSize = getDownloadSize(downloadItem);
    const minBytes = config.minSizeMB * 1024 * 1024;
    if (knownSize >= 0 && knownSize < minBytes) {
      return;
    }

    const filename = extractFilename(downloadItem);
    const displayName = deriveDisplayFilename(downloadItem, filename, targetUrl);
    const candidateUrls = [downloadItem.finalUrl, downloadItem.url].filter(Boolean);
    const now = Date.now();

    if (isRecentHandoff(candidateUrls, now)) {
      await cancelAndEraseDownload(downloadItem.id);
      flashBadge("\u2713", "#16a34a");
      sendToastToActiveTab("Already sent to Download Booster", false);
      return;
    }

    recordRecentHandoff(candidateUrls, now);

    let handedOff = false;
    try {
      const cookieHeader = await getCookieHeader(targetUrl);
      const headers = {};
      if (navigator.userAgent) {
        headers["User-Agent"] = navigator.userAgent;
      }
      if (cookieHeader) {
        headers["Cookie"] = cookieHeader;
      }
      if (downloadItem.referrer) {
        headers["Referer"] = downloadItem.referrer;
      }

      const payload = {
        url: targetUrl,
        headers
      };
      if (filename) {
        payload.filename = filename;
      }

      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), BRIDGE_TIMEOUT_MS);
      try {
        const response = await fetch(`http://127.0.0.1:${config.port}/add`, {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            "X-Auth-Token": config.token
          },
          body: JSON.stringify(payload),
          signal: controller.signal
        });
        if (response.status === 200 || response.status === 201) {
          handedOff = true;
        }
      } finally {
        clearTimeout(timer);
      }
    } catch {
      handedOff = false;
    }

    if (handedOff) {
      await cancelAndEraseDownload(downloadItem.id);
      flashBadge("\u2713", "#16a34a");
      sendToastToActiveTab(`Sent to Download Booster: ${displayName}`, false);
    } else {
      clearRecentHandoff(candidateUrls);
    }
  } finally {
    safeSuggest();
  }
}

function normalizeTabUrl(rawUrl) {
  if (!rawUrl || typeof rawUrl !== "string") {
    return "";
  }
  try {
    const parsed = new URL(rawUrl);
    return `${parsed.origin}${parsed.pathname}${parsed.search}`;
  } catch {
    return rawUrl.split("#")[0];
  }
}

function isExcludedStreamHost(hostname) {
  const host = (hostname || "").toLowerCase();
  if (!host || host === "localhost" || host === "127.0.0.1" || host === "::1") {
    return true;
  }
  for (const blocked of EXCLUDED_STREAM_HOSTS) {
    if (host === blocked || host.endsWith(`.${blocked}`)) {
      return true;
    }
  }
  return false;
}

function classifyMediaUrl(rawUrl, contentType = "") {
  if (!isHttpUrl(rawUrl)) {
    return null;
  }
  let parsed;
  try {
    parsed = new URL(rawUrl);
  } catch {
    return null;
  }
  if (isExcludedStreamHost(parsed.hostname)) {
    return null;
  }

  const pathname = parsed.pathname || "";
  const lowerPath = pathname.toLowerCase();
  if (AD_PATH_RE.test(lowerPath)) {
    return null;
  }
  const filename = lowerPath.split("/").pop() || "";
  const ct = String(contentType || "").toLowerCase().split(";")[0].trim();

  if (HLS_CONTENT_TYPE_RE.test(ct) || lowerPath.endsWith(".m3u8") || lowerPath.includes(".m3u8/")) {
    return {
      kind: "hls",
      isMasterHint: MASTER_MANIFEST_RE.test(filename),
      isVariantHint: VARIANT_MANIFEST_RE.test(filename)
    };
  }
  if (DASH_CONTENT_TYPE_RE.test(ct) || lowerPath.endsWith(".mpd") || lowerPath.includes(".mpd/")) {
    return {
      kind: "dash",
      isMasterHint: true,
      isVariantHint: false
    };
  }

  if (SEGMENT_EXT_RE.test(lowerPath) || SEGMENT_PATH_RE.test(lowerPath)) {
    return null;
  }
  if (ct === "video/mp2t" || ct === "application/octet-stream") {
    if (!DIRECT_VIDEO_EXT_RE.test(lowerPath) && !DIRECT_AUDIO_EXT_RE.test(lowerPath)) {
      return null;
    }
  }

  if (DIRECT_VIDEO_EXT_RE.test(lowerPath) || (ct.startsWith("video/") && ct !== "video/mp2t")) {
    return { kind: "video", isMasterHint: false, isVariantHint: false };
  }
  if (DIRECT_AUDIO_EXT_RE.test(lowerPath) || ct.startsWith("audio/")) {
    return { kind: "audio", isMasterHint: false, isVariantHint: false };
  }
  return null;
}

function getHeaderValue(headersList, name) {
  if (!Array.isArray(headersList)) {
    return "";
  }
  const target = name.toLowerCase();
  for (const h of headersList) {
    if (h && typeof h.name === "string" && h.name.toLowerCase() === target && typeof h.value === "string") {
      return h.value;
    }
  }
  return "";
}

function persistTabStreams(tabId, streamMap) {
  try {
    if (!chrome.storage || !chrome.storage.session) {
      return;
    }
    const key = `${STREAM_STORAGE_PREFIX}${tabId}`;
    const entries = Array.from(streamMap.values());
    chrome.storage.session.set({ [key]: entries }, () => {
      void chrome.runtime.lastError;
    });
  } catch {
    // Best-effort session persistence
  }
}

function clearTabStreams(tabId) {
  if (typeof tabId !== "number" || tabId < 0) {
    return;
  }
  tabMediaStreams.delete(tabId);
  try {
    if (chrome.storage && chrome.storage.session) {
      chrome.storage.session.remove(`${STREAM_STORAGE_PREFIX}${tabId}`, () => {
        void chrome.runtime.lastError;
      });
    }
  } catch {
    // Ignore session storage errors
  }
}

function trimTabStreams(streamMap) {
  while (streamMap.size > MAX_STREAMS_PER_TAB) {
    let evictKey = null;
    let evictScore = Infinity;
    for (const [key, item] of streamMap.entries()) {
      const isManifest = item.kind === "hls" || item.kind === "dash";
      const score = (isManifest ? 1e15 : 0) + (item.lastSeenAt || 0);
      if (score < evictScore) {
        evictScore = score;
        evictKey = key;
      }
    }
    if (evictKey === null) {
      break;
    }
    streamMap.delete(evictKey);
  }
}

function persistTabUrl(tabId, normalizedUrl) {
  if (typeof tabId !== "number" || tabId < 0 || !normalizedUrl) {
    return;
  }
  try {
    if (!chrome.storage || !chrome.storage.session) {
      return;
    }
    chrome.storage.session.set({ [`${TAB_URL_STORAGE_PREFIX}${tabId}`]: normalizedUrl }, () => {
      void chrome.runtime.lastError;
    });
  } catch {
    // Best-effort session persistence
  }
}

function loadPersistedTabUrl(tabId) {
  const inMem = tabLastUrls.get(tabId);
  if (typeof inMem === "string" && inMem) {
    return Promise.resolve(inMem);
  }
  return new Promise((resolve) => {
    if (typeof tabId !== "number" || tabId < 0 || !chrome.storage || !chrome.storage.session) {
      resolve("");
      return;
    }
    const key = `${TAB_URL_STORAGE_PREFIX}${tabId}`;
    chrome.storage.session.get([key], (items) => {
      if (!chrome.runtime.lastError && items && typeof items[key] === "string") {
        tabLastUrls.set(tabId, items[key]);
        resolve(items[key]);
      } else {
        resolve("");
      }
    });
  });
}

function clearPersistedTabUrl(tabId) {
  tabLastUrls.delete(tabId);
  try {
    if (chrome.storage && chrome.storage.session) {
      chrome.storage.session.remove(`${TAB_URL_STORAGE_PREFIX}${tabId}`, () => {
        void chrome.runtime.lastError;
      });
    }
  } catch {
    // Ignore session storage errors
  }
}

function notifyTabStreamsUpdated(tabId, kind) {
  try {
    if (typeof tabId !== "number" || tabId < 0 || !chrome.tabs || typeof chrome.tabs.sendMessage !== "function") {
      return;
    }
    chrome.tabs.sendMessage(
      tabId,
      { type: "STREAMS_UPDATED", kind },
      () => {
        void chrome.runtime.lastError;
      }
    );
  } catch {
    // Best-effort notification
  }
}

function recordTabStream(tabId, url, meta = {}) {
  if (typeof tabId !== "number" || tabId < 0 || !isHttpUrl(url)) {
    return;
  }
  let streamMap = tabMediaStreams.get(tabId);
  if (!streamMap) {
    streamMap = new Map();
    tabMediaStreams.set(tabId, streamMap);
  }

  const now = Date.now();
  const existing = streamMap.get(url);
  const isNewStream = !existing;
  const mergedHeaders = {
    ...(existing && existing.headers ? existing.headers : {}),
    ...(meta.headers || {})
  };
  const currentTabUrl = tabLastUrls.get(tabId) || "";
  const record = {
    url,
    kind: meta.kind || (existing && existing.kind) || "video",
    isMasterHint: Boolean(meta.isMasterHint || (existing && existing.isMasterHint)),
    isVariantHint: meta.isVariantHint !== undefined ? Boolean(meta.isVariantHint) : Boolean(existing && existing.isVariantHint),
    source: meta.source || (existing && existing.source) || "webRequest",
    contentType: meta.contentType || (existing && existing.contentType) || "",
    contentLength: typeof meta.contentLength === "number" && meta.contentLength > 0
      ? meta.contentLength
      : (existing && existing.contentLength) || 0,
    headers: mergedHeaders,
    pageUrl: (existing && existing.pageUrl) || currentTabUrl,
    firstSeenAt: (existing && existing.firstSeenAt) || now,
    lastSeenAt: now
  };

  streamMap.set(url, record);
  trimTabStreams(streamMap);
  persistTabStreams(tabId, streamMap);

  if (isNewStream && (record.kind === "hls" || record.kind === "dash")) {
    clearTabProbeCache(tabId);
    notifyTabStreamsUpdated(tabId, record.kind);
  }
}

function removeTabStream(tabId, url) {
  const streamMap = tabMediaStreams.get(tabId);
  if (!streamMap || !streamMap.has(url)) {
    return;
  }
  streamMap.delete(url);
  persistTabStreams(tabId, streamMap);
}

function loadTabStreams(tabId) {
  return new Promise((resolve) => {
    const merged = new Map();
    const inMem = tabMediaStreams.get(tabId);
    if (inMem) {
      for (const [u, rec] of inMem.entries()) {
        merged.set(u, rec);
      }
    }
    if (typeof tabId !== "number" || tabId < 0 || !chrome.storage || !chrome.storage.session) {
      resolve(merged);
      return;
    }
    const key = `${STREAM_STORAGE_PREFIX}${tabId}`;
    chrome.storage.session.get([key], (items) => {
      if (!chrome.runtime.lastError && items && Array.isArray(items[key])) {
        for (const rec of items[key]) {
          if (rec && typeof rec.url === "string" && !merged.has(rec.url)) {
            merged.set(rec.url, rec);
          }
        }
      }
      resolve(merged);
    });
  });
}

function getStreamDirectoryKey(rawUrl) {
  try {
    const parsed = new URL(rawUrl);
    const idx = parsed.pathname.lastIndexOf("/");
    const dir = idx >= 0 ? parsed.pathname.slice(0, idx) : "";
    return `${parsed.origin}${dir}`;
  } catch {
    return rawUrl;
  }
}

function rankStreamCandidates(streamMap, pageCandidates, pageUrl) {
  const combined = new Map();
  const normalizedPage = normalizeTabUrl(pageUrl);

  const upsert = (url, meta, isResourceTiming = false) => {
    if (!isHttpUrl(url)) {
      return;
    }
    if (normalizeTabUrl(url) === normalizedPage) {
      return;
    }
    if (
      !isResourceTiming &&
      meta.pageUrl &&
      normalizedPage &&
      normalizeTabUrl(meta.pageUrl) !== normalizedPage
    ) {
      return;
    }
    const info = classifyMediaUrl(url, meta.contentType || "");
    if (!info) {
      return;
    }
    const prev = combined.get(url);
    const keepPrevTiming = Boolean(prev && isResourceTiming && prev.source === "webRequest");
    combined.set(url, {
      url,
      kind: info.kind,
      isMasterHint: Boolean(info.isMasterHint || (prev && prev.isMasterHint)),
      isVariantHint: Boolean(info.isVariantHint && !(prev && prev.isMasterHint)),
      source: meta.source === "video-element" || (prev && prev.source === "video-element")
        ? "video-element"
        : (prev && prev.source) || meta.source || "webRequest",
      contentLength: Math.max(Number(meta.contentLength) || 0, (prev && prev.contentLength) || 0),
      headers: {
        ...(prev && prev.headers ? prev.headers : {}),
        ...(meta.headers || {})
      },
      firstSeenAt: keepPrevTiming
        ? prev.firstSeenAt
        : (prev ? Math.min(prev.firstSeenAt, meta.firstSeenAt || prev.firstSeenAt) : (meta.firstSeenAt || Date.now())),
      lastSeenAt: keepPrevTiming
        ? prev.lastSeenAt
        : (prev ? Math.max(prev.lastSeenAt, meta.lastSeenAt || prev.lastSeenAt) : (meta.lastSeenAt || Date.now()))
    });
  };

  if (streamMap) {
    for (const rec of streamMap.values()) {
      upsert(rec.url, rec, false);
    }
  }
  if (Array.isArray(pageCandidates)) {
    const baseTs = Date.now() - 60000;
    for (let i = 0; i < pageCandidates.length; i += 1) {
      const item = pageCandidates[i];
      if (typeof item === "string") {
        upsert(item, { source: "resource-timing", firstSeenAt: baseTs + i, lastSeenAt: baseTs + i }, true);
      } else if (item && typeof item.url === "string") {
        const startOffset =
          typeof item.startTime === "number" && Number.isFinite(item.startTime) && item.startTime >= 0
            ? Math.min(59000, Math.floor(item.startTime))
            : i;
        upsert(
          item.url,
          {
            source: item.source || "resource-timing",
            firstSeenAt: baseTs + startOffset,
            lastSeenAt: baseTs + startOffset
          },
          true
        );
      }
    }
  }

  const list = Array.from(combined.values());
  const earliestByDir = new Map();
  const latestByDir = new Map();
  for (const item of list) {
    if (item.kind !== "hls" && item.kind !== "dash") {
      continue;
    }
    const dir = getStreamDirectoryKey(item.url);
    const prevEarly = earliestByDir.get(dir);
    if (!prevEarly || item.firstSeenAt < prevEarly.firstSeenAt) {
      earliestByDir.set(dir, item);
    }
    const prevLate = latestByDir.get(dir) || 0;
    if (item.lastSeenAt > prevLate) {
      latestByDir.set(dir, item.lastSeenAt);
    }
  }

  const scoreOf = (item) => {
    let score = 0;
    if (item.kind === "hls" || item.kind === "dash") {
      score = 400;
      if (item.isMasterHint) {
        score += 80;
      }
      if (item.isVariantHint) {
        score -= 70;
      }
      const dir = getStreamDirectoryKey(item.url);
      if (earliestByDir.get(dir) === item) {
        score += 40;
      }
    } else if (item.kind === "video") {
      score = 200;
      if (item.source === "video-element") {
        score += 60;
      }
      if (item.contentLength >= 1024 * 1024) {
        score += 30;
      } else if (item.contentLength > 0 && item.contentLength < 150 * 1024) {
        score -= 90;
      }
    } else {
      score = 100;
    }
    return score;
  };

  list.sort((a, b) => {
    const scoreDiff = scoreOf(b) - scoreOf(a);
    if (scoreDiff !== 0) {
      return scoreDiff;
    }
    const dirA = getStreamDirectoryKey(a.url);
    const dirB = getStreamDirectoryKey(b.url);
    if (dirA === dirB) {
      return a.firstSeenAt - b.firstSeenAt;
    }
    const burstDiff = (latestByDir.get(dirB) || b.lastSeenAt) - (latestByDir.get(dirA) || a.lastSeenAt);
    if (burstDiff !== 0) {
      return burstDiff;
    }
    return b.lastSeenAt - a.lastSeenAt;
  });

  return list;
}

if (chrome.webRequest) {
  const webRequestFilter = { urls: ["http://*/*", "https://*/*"] };

  chrome.webRequest.onBeforeRequest.addListener((details) => {
    if (!details || details.tabId < 0 || details.method !== "GET") {
      return;
    }
    const info = classifyMediaUrl(details.url);
    if (!info) {
      return;
    }
    const headers = {};
    if (isHttpUrl(details.initiator)) {
      headers["Origin"] = details.initiator;
    }
    recordTabStream(details.tabId, details.url, {
      ...info,
      source: "webRequest",
      headers
    });
  }, webRequestFilter);

  const onBeforeSendHeadersHandler = (details) => {
    if (!details || details.tabId < 0 || details.method !== "GET") {
      return;
    }
    const tabMap = tabMediaStreams.get(details.tabId);
    const info = classifyMediaUrl(details.url);
    if (!info && !(tabMap && tabMap.has(details.url))) {
      return;
    }
    const captured = {};
    const referer = getHeaderValue(details.requestHeaders, "referer");
    const origin = getHeaderValue(details.requestHeaders, "origin");
    const userAgent = getHeaderValue(details.requestHeaders, "user-agent");
    if (referer) {
      captured["Referer"] = referer;
    }
    if (origin) {
      captured["Origin"] = origin;
    }
    if (userAgent) {
      captured["User-Agent"] = userAgent;
    }
    if (Object.keys(captured).length > 0) {
      recordTabStream(details.tabId, details.url, {
        ...(info || {}),
        source: "webRequest",
        headers: captured
      });
    }
  };

  try {
    chrome.webRequest.onBeforeSendHeaders.addListener(
      onBeforeSendHeadersHandler,
      webRequestFilter,
      ["requestHeaders", "extraHeaders"]
    );
  } catch {
    chrome.webRequest.onBeforeSendHeaders.addListener(
      onBeforeSendHeadersHandler,
      webRequestFilter,
      ["requestHeaders"]
    );
  }

  chrome.webRequest.onHeadersReceived.addListener(
    (details) => {
      if (!details || details.tabId < 0 || details.method !== "GET") {
        return;
      }
      if (typeof details.statusCode === "number" && details.statusCode >= 400) {
        removeTabStream(details.tabId, details.url);
        return;
      }
      const contentType = getHeaderValue(details.responseHeaders, "content-type");
      const rawLength = getHeaderValue(details.responseHeaders, "content-length");
      const contentLength = rawLength ? parseInt(rawLength, 10) : 0;
      const info = classifyMediaUrl(details.url, contentType);
      if (!info) {
        return;
      }
      recordTabStream(details.tabId, details.url, {
        ...info,
        source: "webRequest",
        contentType,
        contentLength: Number.isFinite(contentLength) && contentLength > 0 ? contentLength : 0
      });
    },
    webRequestFilter,
    ["responseHeaders"]
  );
}

function clearTabProbeCache(tabId) {
  const prefix = `${tabId}:`;
  for (const key of probeResultCache.keys()) {
    if (key.startsWith(prefix)) {
      probeResultCache.delete(key);
    }
  }
}

if (chrome.tabs) {
  if (chrome.tabs.onRemoved) {
    chrome.tabs.onRemoved.addListener((tabId) => {
      clearPersistedTabUrl(tabId);
      clearTabStreams(tabId);
      clearTabProbeCache(tabId);
    });
  }
  if (chrome.tabs.onUpdated) {
    chrome.tabs.onUpdated.addListener((tabId, changeInfo) => {
      if (!changeInfo || typeof changeInfo.url !== "string") {
        return;
      }
      const normalized = normalizeTabUrl(changeInfo.url);
      if (!normalized) {
        return;
      }
      const previousInMem = tabLastUrls.get(tabId);
      if (previousInMem) {
        tabLastUrls.set(tabId, normalized);
        persistTabUrl(tabId, normalized);
        if (previousInMem !== normalized) {
          clearTabStreams(tabId);
          clearTabProbeCache(tabId);
        }
        return;
      }
      void loadPersistedTabUrl(tabId).then((persistedPrev) => {
        tabLastUrls.set(tabId, normalized);
        persistTabUrl(tabId, normalized);
        if (persistedPrev && persistedPrev !== normalized) {
          clearTabStreams(tabId);
          clearTabProbeCache(tabId);
        }
      });
    });
  }
}

async function buildMediaHeaders(targetUrl, refererUrl, extraHeaders = null) {
  const headers = {};
  if (navigator.userAgent) {
    headers["User-Agent"] = navigator.userAgent;
  }
  if (refererUrl && typeof refererUrl === "string") {
    try {
      const parsedRef = new URL(refererUrl);
      if (parsedRef.protocol === "http:" || parsedRef.protocol === "https:") {
        headers["Referer"] = refererUrl;
        try {
          const parsedTarget = new URL(targetUrl);
          if (parsedTarget.origin !== parsedRef.origin) {
            headers["Origin"] = parsedRef.origin;
          }
        } catch {
          // Ignore target parse error
        }
      }
    } catch {
      // Ignore invalid referer URL
    }
  }
  if (extraHeaders && typeof extraHeaders === "object") {
    for (const [k, v] of Object.entries(extraHeaders)) {
      if (typeof k === "string" && typeof v === "string" && v.trim()) {
        headers[k] = v;
      }
    }
  }
  try {
    const cookieHeader = await getCookieHeader(targetUrl);
    if (cookieHeader) {
      headers["Cookie"] = cookieHeader;
    }
  } catch {
    // Best-effort cookie forwarding
  }
  return headers;
}

function isHttpUrl(rawUrl) {
  if (!rawUrl || typeof rawUrl !== "string") {
    return false;
  }
  try {
    const parsed = new URL(rawUrl);
    return parsed.protocol === "http:" || parsed.protocol === "https:";
  } catch {
    return false;
  }
}

async function readJsonSafe(response) {
  try {
    return await response.json();
  } catch {
    return null;
  }
}

function formatUserFriendlyProbeError(rawError, pageUrl, hadCandidates) {
  const errStr = String(rawError || "").trim();
  const isDrmUrl = /\/drm(\/|$|\?)/i.test(String(pageUrl || ""));
  if (isDrmUrl || /\b(drm|widevine|fairplay|playready|sample-aes)\b/i.test(errStr)) {
    return "This video is DRM-protected and cannot be downloaded.";
  }
  if (/unsupported url/i.test(errStr)) {
    return hadCandidates
      ? "Could not extract a downloadable stream from this page. The video may be protected or unsupported."
      : "No downloadable video stream detected yet. Play the video for a moment and click Retry.";
  }
  const cleaned = errStr.replace(/^ERROR:\s*/i, "").trim();
  return cleaned || "Could not load video qualities for this page.";
}

function isKnownYtdlpPortal(rawUrl) {
  try {
    const host = (new URL(rawUrl).hostname || "").toLowerCase();
    return KNOWN_YTDLP_PORTAL_HOSTS.some((h) => host === h || host.endsWith(`.${h}`));
  } catch {
    return false;
  }
}

function getExpectedVideoHeight(videoWidth, videoHeight) {
  const w = typeof videoWidth === "number" && Number.isFinite(videoWidth) ? Math.round(videoWidth) : 0;
  const h = typeof videoHeight === "number" && Number.isFinite(videoHeight) ? Math.round(videoHeight) : 0;
  if (w >= 144 && h > w) {
    return w;
  }
  return h >= 144 ? h : 0;
}

function summarizeProbeFormats(data) {
  const formats = Array.isArray(data && data.formats) ? data.formats : [];
  const heights = new Set();
  let maxHeight = 0;
  for (const f of formats) {
    if (!f || f.mode !== "video") {
      continue;
    }
    const h = typeof f.height === "number" && Number.isFinite(f.height) ? f.height : 0;
    if (h > 0) {
      heights.add(h);
      if (h > maxHeight) {
        maxHeight = h;
      }
    }
  }
  const duration =
    data && typeof data.duration === "number" && Number.isFinite(data.duration) && data.duration > 0
      ? data.duration
      : 0;
  return {
    maxHeight,
    videoCount: heights.size,
    hasConcreteHeights: heights.size > 0,
    duration
  };
}

function isBetterProbeEntry(next, current, expectedHeight, expectedDuration) {
  if (!current) {
    return true;
  }
  const a = next.summary;
  const b = current.summary;
  if (expectedHeight > 0) {
    const aMeets = a.maxHeight >= expectedHeight ? 1 : 0;
    const bMeets = b.maxHeight >= expectedHeight ? 1 : 0;
    if (aMeets !== bMeets) {
      return aMeets > bMeets;
    }
  }
  if (expectedDuration >= 120 && a.duration > 0 && b.duration > 0) {
    const aIsShortAd = a.duration < 60 && expectedDuration >= 120 ? 1 : 0;
    const bIsShortAd = b.duration < 60 && expectedDuration >= 120 ? 1 : 0;
    if (aIsShortAd !== bIsShortAd) {
      return aIsShortAd < bIsShortAd;
    }
  }
  if (a.maxHeight !== b.maxHeight) {
    return a.maxHeight > b.maxHeight;
  }
  if (a.videoCount !== b.videoCount) {
    return a.videoCount > b.videoCount;
  }
  if (a.hasConcreteHeights !== b.hasConcreteHeights) {
    return a.hasConcreteHeights;
  }
  return false;
}

function areSameVideoManifests(a, b) {
  if (!a || !b || !a.mediaUrl || !b.mediaUrl || a.mediaUrl === b.mediaUrl) {
    return false;
  }
  if (a.summary.duration > 30 && b.summary.duration > 30) {
    if (Math.abs(a.summary.duration - b.summary.duration) <= 5) {
      return true;
    }
  }
  try {
    const dirA = getStreamDirectoryKey(a.mediaUrl);
    const dirB = getStreamDirectoryKey(b.mediaUrl);
    return dirA === dirB;
  } catch {
    return false;
  }
}

function mergeComplementaryProbes(best, probedEntries) {
  if (!best || !best.data || !Array.isArray(best.data.formats)) {
    return best;
  }
  const baseFormats = best.data.formats.map((f) => ({ ...f }));
  const existingHeights = new Set();
  for (const f of baseFormats) {
    if (f && f.mode === "video" && typeof f.height === "number" && f.height > 0) {
      existingHeights.add(f.height);
    }
  }

  let mergedAny = false;
  for (const entry of probedEntries) {
    if (entry === best || !entry || !entry.data || !Array.isArray(entry.data.formats)) {
      continue;
    }
    if (!areSameVideoManifests(best, entry)) {
      continue;
    }
    for (const f of entry.data.formats) {
      if (!f || f.mode !== "video" || typeof f.height !== "number" || f.height <= 0) {
        continue;
      }
      if (!existingHeights.has(f.height)) {
        existingHeights.add(f.height);
        baseFormats.push({ ...f, media_url: entry.mediaUrl });
        mergedAny = true;
      }
    }
  }

  if (!mergedAny) {
    return best;
  }

  const videoFormats = baseFormats
    .filter((f) => f && f.mode === "video")
    .sort((a, b) => (Number(b.height) || 0) - (Number(a.height) || 0));
  const otherFormats = baseFormats.filter((f) => !f || f.mode !== "video");
  const mergedData = { ...best.data, formats: [...videoFormats, ...otherFormats] };
  return {
    ...best,
    data: mergedData,
    summary: summarizeProbeFormats(mergedData)
  };
}

async function probeUrlWithBridge(config, targetUrl, headers, timeoutMs, bypassCache = false, minHeight = 0) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  const backendTimeoutSec = Math.max(5, Math.min(25, Math.floor((timeoutMs - 2000) / 1000)));
  try {
    const payload = { url: targetUrl, headers, timeout: backendTimeoutSec };
    if (bypassCache) {
      payload.bypass_cache = true;
    }
    if (typeof minHeight === "number" && Number.isFinite(minHeight) && minHeight > 0) {
      payload.min_height = Math.round(minHeight);
    }
    const response = await fetch(`http://127.0.0.1:${config.port}/api/media/probe`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Auth-Token": config.token
      },
      body: JSON.stringify(payload),
      signal: controller.signal
    });

    const data = await readJsonSafe(response);
    if (response.status === 401) {
      return {
        ok: false,
        retryable: false,
        unauthorized: true,
        error: "Unauthorized: check your Auth Token in the extension popup."
      };
    }
    if (response.status === 504) {
      return {
        ok: false,
        retryable: true,
        timedOut: true,
        error: (data && data.error) ? data.error : "Timed out while fetching video qualities."
      };
    }
    if (!response.ok) {
      return {
        ok: false,
        retryable: true,
        error: (data && data.error) ? data.error : `Failed to fetch qualities (HTTP ${response.status}).`
      };
    }
    if (!data || typeof data !== "object") {
      return { ok: false, retryable: true, error: "Invalid response from Download Booster." };
    }
    if (!Array.isArray(data.formats) || data.formats.length === 0) {
      return { ok: false, retryable: true, error: "No downloadable video qualities found." };
    }
    return { ok: true, data };
  } catch (err) {
    if (err && err.name === "AbortError") {
      return { ok: false, retryable: true, timedOut: true, error: "Timed out while fetching video qualities." };
    }
    return {
      ok: false,
      retryable: false,
      unreachable: true,
      error: `Download Booster desktop app is not reachable on port ${config.port}.`
    };
  } finally {
    clearTimeout(timer);
  }
}

async function handleProbeMedia(message, sender) {
  const config = await getConfig();
  if (!config.token) {
    return {
      ok: false,
      error: "Auth token missing. Open the Download Booster extension popup to configure your token."
    };
  }

  const targetUrl = typeof message.url === "string" ? message.url.trim() : "";
  if (!isHttpUrl(targetUrl)) {
    return { ok: false, error: "Invalid video page URL." };
  }

  const bypassCache = Boolean(message.bypassCache);
  const tabId = sender && sender.tab && typeof sender.tab.id === "number" ? sender.tab.id : -1;
  const normalizedTarget = normalizeTabUrl(targetUrl);
  const cacheKey = `${tabId}:${normalizedTarget}`;
  const expectedHeight = getExpectedVideoHeight(message.videoWidth, message.videoHeight);
  const expectedDuration =
    typeof message.videoDuration === "number" && Number.isFinite(message.videoDuration) && message.videoDuration > 0
      ? message.videoDuration
      : 0;

  if (tabId >= 0 && normalizedTarget) {
    const prevTabUrl = await loadPersistedTabUrl(tabId);
    if (prevTabUrl && prevTabUrl !== normalizedTarget) {
      clearTabStreams(tabId);
      clearTabProbeCache(tabId);
    }
    tabLastUrls.set(tabId, normalizedTarget);
    persistTabUrl(tabId, normalizedTarget);
  }

  if (!bypassCache) {
    const cached = probeResultCache.get(cacheKey);
    if (cached && (Date.now() - cached.ts) < PROBE_CACHE_TTL_MS) {
      const cachedSummary = summarizeProbeFormats(cached.result);
      if (expectedHeight <= 0 || cachedSummary.maxHeight >= expectedHeight) {
        return cached.result;
      }
      probeResultCache.delete(cacheKey);
    }
    const existing = probeInFlight.get(cacheKey);
    if (existing) {
      return existing;
    }
  } else {
    probeResultCache.delete(cacheKey);
  }

  const runProbe = async () => {
    const pageTitle = typeof message.title === "string" ? message.title.trim() : "";
    const refererUrl = (sender && sender.tab && sender.tab.url) || targetUrl;
    const headers = await buildMediaHeaders(targetUrl, refererUrl);
    const knownPortal = isKnownYtdlpPortal(targetUrl);

    const tabStreams = await loadTabStreams(tabId);
    const candidates = rankStreamCandidates(tabStreams, message.candidates, targetUrl);
    const primaryTimeoutMs =
      candidates.length > 0 && !knownPortal
        ? MEDIA_GENERIC_PRIMARY_WITH_STREAMS_TIMEOUT_MS
        : MEDIA_PROBE_TIMEOUT_MS;

    let bestEntry = null;
    const probedEntries = [];

    const primary = await probeUrlWithBridge(
      config,
      targetUrl,
      headers,
      primaryTimeoutMs,
      bypassCache,
      expectedHeight
    );
    if (primary.ok) {
      const primarySummary = summarizeProbeFormats(primary.data);
      const primaryEntry = {
        data: primary.data,
        mediaUrl: targetUrl,
        summary: primarySummary,
        sniffed: false,
        candidate: null
      };
      bestEntry = primaryEntry;
      probedEntries.push(primaryEntry);

      const primaryLooksIncomplete =
        !primarySummary.hasConcreteHeights ||
        (expectedHeight > 0 && primarySummary.maxHeight < expectedHeight) ||
        (!knownPortal && primarySummary.videoCount <= 1);

      if (!primaryLooksIncomplete || knownPortal) {
        const okRes = { ...primary.data, media_url: targetUrl, ok: true };
        probeResultCache.set(cacheKey, { ts: Date.now(), result: okRes });
        return okRes;
      }
    } else if (!primary.retryable) {
      return { ok: false, error: primary.error };
    }

    // Re-load sniffed streams in case new manifests arrived while primary was probing.
    const latestTabStreams = await loadTabStreams(tabId);
    const latestCandidates = rankStreamCandidates(latestTabStreams, message.candidates, targetUrl);

    let lastCandidateError = "";
    const probedMasterDirs = new Set();
    const maxAttempts = Math.min(latestCandidates.length, MAX_FALLBACK_PROBES);
    for (let i = 0; i < maxAttempts; i += 1) {
      const candidate = latestCandidates[i];
      const candDir = getStreamDirectoryKey(candidate.url);

      // Skip variant playlists in a directory where a master manifest already succeeded cleanly.
      if (
        candidate.isVariantHint &&
        !candidate.isMasterHint &&
        probedMasterDirs.has(candDir)
      ) {
        continue;
      }

      const candHeaders = await buildMediaHeaders(candidate.url, refererUrl, candidate.headers);
      const probeRes = await probeUrlWithBridge(
        config,
        candidate.url,
        candHeaders,
        MEDIA_FALLBACK_PROBE_TIMEOUT_MS,
        bypassCache,
        expectedHeight
      );
      if (probeRes.ok) {
        const summary = summarizeProbeFormats(probeRes.data);
        const entry = {
          data: probeRes.data,
          mediaUrl: candidate.url,
          summary,
          sniffed: true,
          candidate
        };
        probedEntries.push(entry);
        if (
          (candidate.kind === "hls" || candidate.kind === "dash") &&
          summary.videoCount >= 2 &&
          !candidate.isVariantHint
        ) {
          probedMasterDirs.add(candDir);
        }
        if (isBetterProbeEntry(entry, bestEntry, expectedHeight, expectedDuration)) {
          bestEntry = entry;
        }

        const meetsExpectation =
          bestEntry &&
          bestEntry.summary.videoCount >= 2 &&
          (expectedHeight <= 0 || bestEntry.summary.maxHeight >= expectedHeight);

        if (meetsExpectation) {
          // Check if any remaining candidate is a distinct master manifest (e.g. DASH/HEVC 4K
          // alongside HLS 1080p); if not, stop early to stay snappy.
          let hasDistinctMasterAhead = false;
          for (let j = i + 1; j < maxAttempts; j += 1) {
            const nextCand = latestCandidates[j];
            const nextDir = getStreamDirectoryKey(nextCand.url);
            const isDistinctMaster =
              (nextCand.kind === "dash" || (nextCand.kind === "hls" && nextCand.isMasterHint && !nextCand.isVariantHint)) &&
              (nextDir !== candDir || nextCand.kind !== candidate.kind);
            if (isDistinctMaster) {
              hasDistinctMasterAhead = true;
              break;
            }
          }
          if (!hasDistinctMasterAhead) {
            break;
          }
        }
      } else {
        if (probeRes.unreachable || probeRes.unauthorized) {
          if (bestEntry) {
            break;
          }
          return { ok: false, error: probeRes.error };
        }
        if (probeRes.error) {
          lastCandidateError = probeRes.error;
        }
      }
    }

    if (bestEntry) {
      const finalEntry = mergeComplementaryProbes(bestEntry, probedEntries);
      const resolvedTitle = finalEntry.sniffed
        ? (pageTitle || (finalEntry.data && finalEntry.data.title) || "Untitled Media")
        : ((finalEntry.data && finalEntry.data.title) || pageTitle || "Untitled Media");
      const okRes = {
        ...finalEntry.data,
        title: resolvedTitle,
        media_url: finalEntry.mediaUrl,
        ...(finalEntry.sniffed ? { sniffed: true } : {}),
        ok: true
      };
      probeResultCache.set(cacheKey, { ts: Date.now(), result: okRes });
      return okRes;
    }

    return {
      ok: false,
      error: formatUserFriendlyProbeError(lastCandidateError || primary.error, targetUrl, latestCandidates.length > 0)
    };
  };

  const promise = runProbe();
  if (!bypassCache) {
    probeInFlight.set(cacheKey, promise);
  }
  try {
    return await promise;
  } finally {
    if (probeInFlight.get(cacheKey) === promise) {
      probeInFlight.delete(cacheKey);
    }
  }
}

async function handleDownloadMedia(message, sender) {
  const config = await getConfig();
  if (!config.token) {
    return {
      ok: false,
      error: "Auth token missing. Open the Download Booster extension popup to configure your token."
    };
  }

  const targetUrl = typeof message.url === "string" ? message.url.trim() : "";
  if (!isHttpUrl(targetUrl)) {
    return { ok: false, error: "Invalid video page URL." };
  }
  const formatSelector = typeof message.format_selector === "string" ? message.format_selector.trim() : "";
  if (!formatSelector) {
    return { ok: false, error: "Missing video quality format selector." };
  }

  const tabId = sender && sender.tab && typeof sender.tab.id === "number" ? sender.tab.id : -1;
  const refererUrl = (sender && sender.tab && sender.tab.url) || targetUrl;
  let capturedHeaders = null;
  if (tabId >= 0) {
    const tabStreams = await loadTabStreams(tabId);
    const matched = tabStreams.get(targetUrl);
    if (matched && matched.headers) {
      capturedHeaders = matched.headers;
    }
  }
  const headers = await buildMediaHeaders(targetUrl, refererUrl, capturedHeaders);
  const payload = {
    url: targetUrl,
    format_selector: formatSelector,
    mode: typeof message.mode === "string" && message.mode.trim() ? message.mode.trim() : "video",
    quality_label: typeof message.quality_label === "string" ? message.quality_label : "",
    title: typeof message.title === "string" ? message.title : "",
    headers
  };

  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), MEDIA_DOWNLOAD_TIMEOUT_MS);
  try {
    const response = await fetch(`http://127.0.0.1:${config.port}/api/media/download`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Auth-Token": config.token
      },
      body: JSON.stringify(payload),
      signal: controller.signal
    });

    const data = await readJsonSafe(response);
    if (response.status === 401) {
      return { ok: false, error: "Unauthorized: check your Auth Token in the extension popup." };
    }
    if (response.status === 200 || response.status === 201 || response.status === 202) {
      return { ...(data && typeof data === "object" ? data : {}), ok: true };
    }
    return {
      ok: false,
      error: (data && data.error) ? data.error : `Failed to start download (HTTP ${response.status}).`
    };
  } catch (err) {
    if (err && err.name === "AbortError") {
      return { ok: false, error: "Timed out sending download to Download Booster." };
    }
    return {
      ok: false,
      error: `Download Booster desktop app is not reachable on port ${config.port}.`
    };
  } finally {
    clearTimeout(timer);
  }
}

async function handleOpenApp() {
  const config = await getConfig();
  if (!config.token) {
    return { ok: false, error: "Auth token missing." };
  }
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), BRIDGE_TIMEOUT_MS);
  try {
    const response = await fetch(`http://127.0.0.1:${config.port}/show`, {
      method: "POST",
      headers: {
        "X-Auth-Token": config.token
      },
      signal: controller.signal
    });
    return { ok: response.ok };
  } catch {
    return { ok: false, error: "Download Booster desktop app is not reachable." };
  } finally {
    clearTimeout(timer);
  }
}

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (!message || typeof message !== "object") {
    return false;
  }
  if (message.type === "TAB_NAVIGATED") {
    const tabId = sender && sender.tab && typeof sender.tab.id === "number" ? sender.tab.id : -1;
    const normalized = normalizeTabUrl(typeof message.url === "string" ? message.url : "");
    if (tabId >= 0) {
      if (normalized) {
        tabLastUrls.set(tabId, normalized);
        persistTabUrl(tabId, normalized);
      }
      clearTabStreams(tabId);
      clearTabProbeCache(tabId);
    }
    sendResponse({ ok: true });
    return true;
  }
  if (message.type === "OPEN_APP") {
    handleOpenApp()
      .then(sendResponse)
      .catch((err) => sendResponse({ ok: false, error: String(err && err.message ? err.message : err) }));
    return true;
  }
  if (message.type === "PROBE_MEDIA") {
    handleProbeMedia(message, sender)
      .then(sendResponse)
      .catch((err) => sendResponse({ ok: false, error: String(err && err.message ? err.message : err) }));
    return true;
  }
  if (message.type === "DOWNLOAD_MEDIA") {
    handleDownloadMedia(message, sender)
      .then(sendResponse)
      .catch((err) => sendResponse({ ok: false, error: String(err && err.message ? err.message : err) }));
    return true;
  }
  return false;
});
