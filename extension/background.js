"use strict";

const DEFAULTS = {
  enabled: true,
  showVideoButton: true,
  port: 45678,
  token: "",
  minSizeMB: 1
};

const BRIDGE_TIMEOUT_MS = 1500;
const MEDIA_PROBE_TIMEOUT_MS = 20000;
const MEDIA_DOWNLOAD_TIMEOUT_MS = 8000;
const DUPLICATE_WINDOW_MS = 5000;
const BADGE_DURATION_MS = 4000;
const SKIP_PROTOCOLS = new Set(["blob:", "data:", "chrome:", "edge:", "file:", "about:"]);
const GENERIC_FILENAMES = new Set(["", "download", "download.bin", "file", "uc"]);

const recentHandoffs = new Map();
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

function showBrowserNotification(title, message) {
  try {
    if (!chrome.notifications || typeof chrome.notifications.create !== "function") {
      return;
    }
    const notifId = `db-handoff-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    chrome.notifications.create(
      notifId,
      {
        type: "basic",
        iconUrl: chrome.runtime.getURL("icons/icon128.png"),
        title,
        message
      },
      () => {
        void chrome.runtime.lastError;
      }
    );
  } catch {
    // Best-effort browser notification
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
      showBrowserNotification("Already sent to Download Booster", displayName);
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
      showBrowserNotification("Sent to Download Booster", displayName);
    } else {
      clearRecentHandoff(candidateUrls);
    }
  } finally {
    safeSuggest();
  }
}

async function buildMediaHeaders(targetUrl, refererUrl) {
  const headers = {};
  if (navigator.userAgent) {
    headers["User-Agent"] = navigator.userAgent;
  }
  if (refererUrl && typeof refererUrl === "string") {
    try {
      const parsedRef = new URL(refererUrl);
      if (parsedRef.protocol === "http:" || parsedRef.protocol === "https:") {
        headers["Referer"] = refererUrl;
      }
    } catch {
      // Ignore invalid referer URL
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

  const refererUrl = (sender && sender.tab && sender.tab.url) || targetUrl;
  const headers = await buildMediaHeaders(targetUrl, refererUrl);

  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), MEDIA_PROBE_TIMEOUT_MS);
  try {
    const response = await fetch(`http://127.0.0.1:${config.port}/api/media/probe`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Auth-Token": config.token
      },
      body: JSON.stringify({ url: targetUrl, headers }),
      signal: controller.signal
    });

    const data = await readJsonSafe(response);
    if (response.status === 401) {
      return { ok: false, error: "Unauthorized: check your Auth Token in the extension popup." };
    }
    if (!response.ok) {
      return {
        ok: false,
        error: (data && data.error) ? data.error : `Failed to fetch qualities (HTTP ${response.status}).`
      };
    }
    if (!data || typeof data !== "object") {
      return { ok: false, error: "Invalid response from Download Booster." };
    }
    return { ...data, ok: true };
  } catch (err) {
    if (err && err.name === "AbortError") {
      return { ok: false, error: "Timed out while fetching video qualities." };
    }
    return {
      ok: false,
      error: `Download Booster desktop app is not reachable on port ${config.port}.`
    };
  } finally {
    clearTimeout(timer);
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

  const refererUrl = (sender && sender.tab && sender.tab.url) || targetUrl;
  const headers = await buildMediaHeaders(targetUrl, refererUrl);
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

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (!message || typeof message !== "object") {
    return false;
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
