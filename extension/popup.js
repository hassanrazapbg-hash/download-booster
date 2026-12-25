"use strict";

const DEFAULTS = {
  enabled: true,
  showVideoButton: true,
  port: 45678,
  token: "",
  minSizeMB: 1
};

const HEALTH_TIMEOUT_MS = 2000;
const SAVE_DEBOUNCE_MS = 300;

document.addEventListener("DOMContentLoaded", () => {
  const enabledInput = document.getElementById("enabled");
  const showVideoButtonInput = document.getElementById("showVideoButton");
  const portInput = document.getElementById("port");
  const minSizeInput = document.getElementById("minSizeMB");
  const tokenInput = document.getElementById("token");
  const toggleTokenBtn = document.getElementById("toggleTokenBtn");
  const testBtn = document.getElementById("testBtn");
  const statusEl = document.getElementById("status");
  let saveTimer = null;

  function setStatus(message, kind) {
    statusEl.textContent = message;
    statusEl.className = kind || "";
  }

  function parseAndValidateForm() {
    const portText = portInput.value.trim();
    const port = Number(portText);
    if (!portText || !Number.isInteger(port) || port < 1 || port > 65535) {
      return { valid: false, error: "Port must be a whole number between 1 and 65535." };
    }
    const minText = minSizeInput.value.trim();
    const minSizeMB = Number(minText);
    if (!minText || !Number.isFinite(minSizeMB) || minSizeMB < 0) {
      return { valid: false, error: "Min Size (MB) must be 0 or greater." };
    }
    return {
      valid: true,
      config: {
        enabled: Boolean(enabledInput.checked),
        showVideoButton: Boolean(showVideoButtonInput.checked),
        port,
        minSizeMB,
        token: tokenInput.value.trim()
      }
    };
  }

  function saveForm(showSavedFeedback = true) {
    const parsed = parseAndValidateForm();
    if (!parsed.valid) {
      setStatus(parsed.error, "err");
      return null;
    }
    chrome.storage.local.set(parsed.config, () => {
      if (chrome.runtime && chrome.runtime.lastError) {
        setStatus(`Failed to save: ${chrome.runtime.lastError.message}`, "err");
        return;
      }
      if (showSavedFeedback) {
        setStatus("Saved.", "ok");
      }
    });
    return parsed.config;
  }

  function scheduleSave() {
    if (saveTimer !== null) {
      clearTimeout(saveTimer);
    }
    saveTimer = setTimeout(() => {
      saveTimer = null;
      saveForm(true);
    }, SAVE_DEBOUNCE_MS);
  }

  async function checkConnection({ silent = false } = {}) {
    const parsed = parseAndValidateForm();
    if (!parsed.valid) {
      if (!silent) {
        setStatus(parsed.error, "err");
      }
      return;
    }
    const config = parsed.config;

    if (!config.token) {
      if (!silent) {
        setStatus("Paste your Auth Token from Download Booster Settings.", "err");
      }
      return;
    }

    if (!silent) {
      testBtn.disabled = true;
      setStatus("Checking connection...", "");
    }

    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), HEALTH_TIMEOUT_MS);
    try {
      const response = await fetch(`http://127.0.0.1:${config.port}/health`, {
        method: "GET",
        headers: { "X-Auth-Token": config.token },
        signal: controller.signal
      });
      if (response.status === 200) {
        const body = await response.json();
        setStatus(`Connected to ${body.app || "Download Booster"}.`, "ok");
      } else if (response.status === 401) {
        setStatus("Unauthorized: check your Auth Token.", "err");
      } else {
        setStatus(`Unexpected status: HTTP ${response.status}`, "err");
      }
    } catch {
      setStatus(`Cannot reach http://127.0.0.1:${config.port}.`, "err");
    } finally {
      clearTimeout(timer);
      if (!silent) {
        testBtn.disabled = false;
      }
    }
  }

  toggleTokenBtn.addEventListener("click", () => {
    const reveal = tokenInput.type === "password";
    tokenInput.type = reveal ? "text" : "password";
    toggleTokenBtn.textContent = reveal ? "Hide" : "Show";
  });

  chrome.storage.local.get(DEFAULTS, (items) => {
    enabledInput.checked = Boolean(items.enabled);
    showVideoButtonInput.checked = items.showVideoButton !== false;
    portInput.value = String(items.port ?? DEFAULTS.port);
    minSizeInput.value = String(items.minSizeMB ?? DEFAULTS.minSizeMB);
    const savedToken = typeof items.token === "string" ? items.token : "";
    tokenInput.value = savedToken;
    if (savedToken.trim()) {
      checkConnection({ silent: true });
    }
  });

  enabledInput.addEventListener("change", () => saveForm(true));
  showVideoButtonInput.addEventListener("change", () => saveForm(true));
  portInput.addEventListener("change", () => saveForm(true));
  minSizeInput.addEventListener("change", () => saveForm(true));
  tokenInput.addEventListener("change", () => saveForm(true));
  portInput.addEventListener("input", scheduleSave);
  minSizeInput.addEventListener("input", scheduleSave);
  tokenInput.addEventListener("input", scheduleSave);

  testBtn.addEventListener("click", async () => {
    if (saveTimer !== null) {
      clearTimeout(saveTimer);
      saveTimer = null;
    }
    const config = saveForm(false);
    if (!config) {
      return;
    }
    await checkConnection({ silent: false });
  });
});
