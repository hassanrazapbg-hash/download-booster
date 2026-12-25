"use strict";

const DEFAULTS = {
  enabled: true,
  port: 45678,
  token: "",
  minSizeMB: 1
};

const BRIDGE_TIMEOUT_MS = 1500;
const SKIP_PROTOCOLS = new Set(["blob:", "data:", "chrome:", "edge:", "file:", "about:"]);

function getConfig() {
  return new Promise((resolve) => {
    chrome.storage.local.get(DEFAULTS, (items) => {
      const port = Number(items.port);
      const minSizeMB = Number(items.minSizeMB);
      resolve({
        enabled: Boolean(items.enabled),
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
  return base && base.trim() ? base.trim() : undefined;
}

function pauseDownload(id) {
  return new Promise((resolve) => {
    chrome.downloads.pause(id, () => {
      resolve(!chrome.runtime.lastError);
    });
  });
}

function resumeDownload(id) {
  return new Promise((resolve) => {
    chrome.downloads.resume(id, () => {
      resolve(!chrome.runtime.lastError);
    });
  });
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

chrome.downloads.onCreated.addListener((downloadItem) => {
  void handleDownloadCreated(downloadItem);
});

async function handleDownloadCreated(downloadItem) {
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

  const paused = await pauseDownload(downloadItem.id);
  if (!paused) {
    return;
  }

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
    const filename = extractFilename(downloadItem);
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
  } else {
    await resumeDownload(downloadItem.id);
  }
}
