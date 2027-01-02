(function () {
  "use strict";

  if (window.__DB_VIDEO_OVERLAY_INIT__) {
    return;
  }
  window.__DB_VIDEO_OVERLAY_INIT__ = true;

  const MIN_VIDEO_WIDTH = 260;
  const MIN_VIDEO_HEIGHT = 140;
  const MUTATION_DEBOUNCE_MS = 350;
  const URL_POLL_MS = 500;
  const TOAST_DURATION_MS = 3500;

  let showVideoButton = true;
  let currentUrl = window.location.href;
  let navigationResourceFloor = 0;
  let dismissedForUrl = null;
  let activeVideo = null;
  let dropdownOpen = false;
  let activeProbeId = 0;
  let inFlightProbeUrl = null;
  let hoverPrefetchTimer = null;
  let rafId = null;
  let mutationTimer = null;
  let toastTimer = null;

  const probeCache = new Map();

  let rootEl = null;
  let dropdownEl = null;
  let titleEl = null;
  let subtitleEl = null;
  let bodyEl = null;
  let toastEl = null;

  function formatBytes(bytes) {
    if (typeof bytes !== "number" || !Number.isFinite(bytes) || bytes <= 0) {
      return "";
    }
    const units = ["B", "KB", "MB", "GB", "TB"];
    let value = bytes;
    let idx = 0;
    while (value >= 1024 && idx < units.length - 1) {
      value /= 1024;
      idx += 1;
    }
    const formatted = value >= 10 || idx === 0 ? value.toFixed(0) : value.toFixed(1);
    return `~${formatted} ${units[idx]}`;
  }

  function ensureUI() {
    if (rootEl && rootEl.isConnected) {
      return;
    }

    rootEl = document.createElement("div");
    rootEl.className = "db-vid-root";
    rootEl.setAttribute("data-db-vid-overlay", "1");

    const pillWrap = document.createElement("div");
    pillWrap.className = "db-vid-pill-wrap";

    const downloadBtn = document.createElement("button");
    downloadBtn.type = "button";
    downloadBtn.className = "db-vid-btn";
    downloadBtn.title = "Download this video with Download Booster";

    const svgNS = "http://www.w3.org/2000/svg";
    const icon = document.createElementNS(svgNS, "svg");
    icon.setAttribute("viewBox", "0 0 24 24");
    icon.setAttribute("aria-hidden", "true");
    icon.setAttribute("class", "db-vid-icon");

    const path = document.createElementNS(svgNS, "path");
    path.setAttribute("d", "M12 3v12m0 0-4-4m4 4 4-4M4 19h16");
    icon.appendChild(path);

    const btnText = document.createElement("span");
    btnText.textContent = "Download this video";

    downloadBtn.appendChild(icon);
    downloadBtn.appendChild(btnText);
    downloadBtn.addEventListener("mouseenter", () => {
      scheduleHoverPrefetch();
    });
    downloadBtn.addEventListener("mouseleave", () => {
      if (hoverPrefetchTimer !== null) {
        clearTimeout(hoverPrefetchTimer);
        hoverPrefetchTimer = null;
      }
    });
    downloadBtn.addEventListener("click", (evt) => {
      evt.preventDefault();
      evt.stopPropagation();
      toggleDropdown();
    });

    const dismissBtn = document.createElement("button");
    dismissBtn.type = "button";
    dismissBtn.className = "db-vid-dismiss";
    dismissBtn.setAttribute("aria-label", "Hide Download this video button");
    dismissBtn.title = "Hide for this page";
    dismissBtn.textContent = "\u00d7";
    dismissBtn.addEventListener("click", (evt) => {
      evt.preventDefault();
      evt.stopPropagation();
      dismissedForUrl = window.location.href;
      closeDropdown();
      hideOverlay();
    });

    pillWrap.appendChild(downloadBtn);
    pillWrap.appendChild(dismissBtn);

    dropdownEl = document.createElement("div");
    dropdownEl.className = "db-vid-dropdown";
    dropdownEl.addEventListener("click", (evt) => {
      evt.stopPropagation();
    });

    const header = document.createElement("div");
    header.className = "db-vid-header";

    const headerText = document.createElement("div");
    headerText.className = "db-vid-header-text";

    titleEl = document.createElement("div");
    titleEl.className = "db-vid-title";
    titleEl.textContent = "Download this video";

    subtitleEl = document.createElement("div");
    subtitleEl.className = "db-vid-subtitle";
    subtitleEl.textContent = "Choose quality";

    headerText.appendChild(titleEl);
    headerText.appendChild(subtitleEl);

    const refreshBtn = document.createElement("button");
    refreshBtn.type = "button";
    refreshBtn.className = "db-vid-refresh";
    refreshBtn.setAttribute("aria-label", "Refresh available qualities");
    refreshBtn.title = "Refresh qualities";
    refreshBtn.textContent = "\u21bb";
    refreshBtn.addEventListener("click", (evt) => {
      evt.preventDefault();
      evt.stopPropagation();
      const pageUrl = window.location.href;
      probeCache.delete(pageUrl);
      fetchQualities(pageUrl, { bypassCache: true });
    });

    header.appendChild(headerText);
    header.appendChild(refreshBtn);

    bodyEl = document.createElement("div");
    bodyEl.className = "db-vid-body";

    dropdownEl.appendChild(header);
    dropdownEl.appendChild(bodyEl);

    rootEl.appendChild(pillWrap);
    rootEl.appendChild(dropdownEl);

    if (document.documentElement) {
      document.documentElement.appendChild(rootEl);
    }

    ensureToast();
  }

  function ensureToast() {
    if (toastEl && toastEl.isConnected) {
      return;
    }
    toastEl = document.createElement("div");
    toastEl.className = "db-vid-toast";
    toastEl.setAttribute("role", "status");
    toastEl.setAttribute("aria-live", "polite");
    toastEl.addEventListener("click", (evt) => {
      if (!toastEl || !toastEl.classList.contains("db-vid-toast-ok")) {
        return;
      }
      evt.preventDefault();
      evt.stopPropagation();
      try {
        if (chrome && chrome.runtime && typeof chrome.runtime.sendMessage === "function") {
          chrome.runtime.sendMessage({ type: "OPEN_APP" }, () => {
            void chrome.runtime.lastError;
          });
        }
      } catch {
        // Ignore if extension context was invalidated
      }
      toastEl.classList.remove("db-vid-toast-show");
    });
    const host = document.documentElement || document.body;
    if (host) {
      host.appendChild(toastEl);
    }
  }

  function showToast(message, isError) {
    ensureToast();
    if (!toastEl) {
      return;
    }
    if (toastTimer !== null) {
      clearTimeout(toastTimer);
      toastTimer = null;
    }
    toastEl.textContent = message;
    toastEl.title = isError ? "" : "Click to open Download Booster";
    toastEl.className = `db-vid-toast db-vid-toast-show ${isError ? "db-vid-toast-err" : "db-vid-toast-ok"}`;
    toastTimer = setTimeout(() => {
      toastTimer = null;
      if (toastEl) {
        toastEl.classList.remove("db-vid-toast-show");
      }
    }, TOAST_DURATION_MS);
  }

  function hideOverlay() {
    if (rootEl) {
      rootEl.classList.remove("db-vid-visible");
    }
  }

  function closeDropdown() {
    dropdownOpen = false;
    if (dropdownEl) {
      dropdownEl.classList.remove("db-vid-open");
    }
  }

  function clearElement(el) {
    while (el.firstChild) {
      el.removeChild(el.firstChild);
    }
  }

  function renderLoading() {
    ensureUI();
    titleEl.textContent = document.title || "Download this video";
    subtitleEl.textContent = "Probing available formats...";
    clearElement(bodyEl);

    const wrap = document.createElement("div");
    wrap.className = "db-vid-loading";

    const spinner = document.createElement("span");
    spinner.className = "db-vid-spinner";

    const text = document.createElement("span");
    text.textContent = "Fetching qualities...";

    wrap.appendChild(spinner);
    wrap.appendChild(text);
    bodyEl.appendChild(wrap);
  }

  function renderError(message, pageUrl) {
    ensureUI();
    subtitleEl.textContent = "Could not load qualities";
    clearElement(bodyEl);

    const wrap = document.createElement("div");
    wrap.className = "db-vid-error";

    const msg = document.createElement("div");
    msg.textContent = message || "Download Booster desktop app is not running.";

    const retryBtn = document.createElement("button");
    retryBtn.type = "button";
    retryBtn.className = "db-vid-retry";
    retryBtn.textContent = "Retry";
    retryBtn.addEventListener("click", (evt) => {
      evt.preventDefault();
      evt.stopPropagation();
      probeCache.delete(pageUrl);
      fetchQualities(pageUrl, { bypassCache: true });
    });

    wrap.appendChild(msg);
    wrap.appendChild(retryBtn);
    bodyEl.appendChild(wrap);
  }

  function getActiveVideoHints() {
    const vid = (activeVideo && activeVideo.isConnected) ? activeVideo : findBestVideo();
    if (!vid) {
      return { videoWidth: 0, videoHeight: 0, videoDuration: 0 };
    }
    const videoWidth = Number.isFinite(vid.videoWidth) && vid.videoWidth > 0 ? Math.round(vid.videoWidth) : 0;
    const videoHeight = Number.isFinite(vid.videoHeight) && vid.videoHeight > 0 ? Math.round(vid.videoHeight) : 0;
    const videoDuration = Number.isFinite(vid.duration) && vid.duration > 0 ? vid.duration : 0;
    return { videoWidth, videoHeight, videoDuration };
  }

  function getEffectiveVideoHeight(hints) {
    if (!hints) {
      return 0;
    }
    if (hints.videoWidth >= 144 && hints.videoHeight > hints.videoWidth) {
      return hints.videoWidth;
    }
    return hints.videoHeight >= 144 ? hints.videoHeight : 0;
  }

  function getMaxProbedHeight(resp) {
    const formats = Array.isArray(resp && resp.formats) ? resp.formats : [];
    let best = 0;
    for (const f of formats) {
      if (f && f.mode === "video" && typeof f.height === "number" && f.height > best) {
        best = f.height;
      }
    }
    return best;
  }

  function collectPageMediaCandidates() {
    const candidates = [];
    const seen = new Set();
    const mediaRe = /\.(m3u8|mpd|mp4|m4v|webm|mov|mkv|ogv|flv|m4a|mp3|aac)(\?|#|\/|$)/i;
    const skipRe = /\.(ts|m4s|cmfv|cmfa|vtt|srt|key)(\?|#|$)/i;

    const addCandidate = (rawUrl, source, startTime) => {
      if (!rawUrl || typeof rawUrl !== "string") {
        return;
      }
      const trimmed = rawUrl.trim();
      if (!trimmed || seen.has(trimmed)) {
        return;
      }
      if (!trimmed.startsWith("http://") && !trimmed.startsWith("https://")) {
        return;
      }
      if (skipRe.test(trimmed)) {
        return;
      }
      seen.add(trimmed);
      const entry = { url: trimmed, source };
      if (typeof startTime === "number" && Number.isFinite(startTime) && startTime >= 0) {
        entry.startTime = startTime;
      }
      candidates.push(entry);
    };

    const inspectVideoEl = (videoEl) => {
      if (!videoEl) {
        return;
      }
      addCandidate(videoEl.currentSrc, "video-element");
      addCandidate(videoEl.src, "video-element");
      const sources = videoEl.querySelectorAll ? videoEl.querySelectorAll("source") : [];
      for (const srcEl of sources) {
        addCandidate(srcEl.src, "video-element");
      }
    };

    inspectVideoEl(activeVideo);
    for (const v of document.querySelectorAll("video")) {
      if (v !== activeVideo) {
        inspectVideoEl(v);
      }
    }

    try {
      if (window.performance && typeof window.performance.getEntriesByType === "function") {
        const entries = window.performance.getEntriesByType("resource");
        const startIdx = Math.max(navigationResourceFloor, entries.length - 250);
        for (let i = startIdx; i < entries.length; i += 1) {
          const entry = entries[i];
          const name = entry && entry.name;
          if (typeof name === "string" && mediaRe.test(name)) {
            addCandidate(name, "resource-timing", entry.startTime);
          }
        }
      }
    } catch {
      // Ignore performance API restrictions
    }

    return candidates.slice(0, 25);
  }

  function renderFormats(data, pageUrl) {
    ensureUI();
    const mediaTitle = (data && typeof data.title === "string" && data.title.trim())
      ? data.title.trim()
      : (document.title || "Download this video");
    const downloadUrl = (data && typeof data.media_url === "string" && data.media_url.trim())
      ? data.media_url.trim()
      : pageUrl;
    const formats = Array.isArray(data && data.formats) ? data.formats : [];

    titleEl.textContent = mediaTitle;
    titleEl.title = mediaTitle;
    subtitleEl.textContent = formats.length > 0
      ? `${formats.length} option${formats.length === 1 ? "" : "s"} available`
      : "No formats returned";

    clearElement(bodyEl);

    if (formats.length === 0) {
      renderError("No downloadable video qualities found on this page.", pageUrl);
      return;
    }

    const list = document.createElement("div");
    list.className = "db-vid-list";

    for (const fmt of formats) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "db-vid-item";

      const labelSpan = document.createElement("span");
      labelSpan.className = "db-vid-item-label";
      const labelText = typeof fmt.label === "string" && fmt.label.trim()
        ? fmt.label.trim()
        : (fmt.mode === "audio" ? "Audio Only (MP3)" : "Best Video");
      labelSpan.textContent = labelText;
      labelSpan.title = labelText;

      btn.appendChild(labelSpan);

      const sizeText = formatBytes(fmt.filesize_approx);
      if (sizeText) {
        const sizeSpan = document.createElement("span");
        sizeSpan.className = "db-vid-size";
        sizeSpan.textContent = sizeText;
        btn.appendChild(sizeSpan);
      }

      btn.addEventListener("click", (evt) => {
        evt.preventDefault();
        evt.stopPropagation();
        const targetDownloadUrl = (fmt && typeof fmt.media_url === "string" && fmt.media_url.trim())
          ? fmt.media_url.trim()
          : downloadUrl;
        requestMediaDownload(targetDownloadUrl, fmt, mediaTitle, btn);
      });

      list.appendChild(btn);
    }

    bodyEl.appendChild(list);
  }

  function requestMediaDownload(downloadUrl, fmt, mediaTitle, clickedBtn) {
    if (clickedBtn) {
      clickedBtn.disabled = true;
    }
    try {
      chrome.runtime.sendMessage(
        {
          type: "DOWNLOAD_MEDIA",
          url: downloadUrl,
          format_selector: fmt.format_selector || "best",
          mode: fmt.mode || "video",
          quality_label: fmt.label || "",
          title: mediaTitle || document.title || ""
        },
        (resp) => {
          if (clickedBtn) {
            clickedBtn.disabled = false;
          }
          if (chrome.runtime.lastError) {
            showToast("Extension communication error. Please reload the page.", true);
            return;
          }
          if (resp && resp.ok) {
            closeDropdown();
            showToast("Sent to Download Booster \u2713", false);
          } else {
            const errMsg = (resp && resp.error)
              ? resp.error
              : "Download Booster desktop app is not running.";
            showToast(errMsg, true);
          }
        }
      );
    } catch {
      if (clickedBtn) {
        clickedBtn.disabled = false;
      }
      showToast("Extension was reloaded. Please refresh this page (F5) and try again.", true);
    }
  }

  function scheduleHoverPrefetch() {
    if (hoverPrefetchTimer !== null) {
      clearTimeout(hoverPrefetchTimer);
    }
    hoverPrefetchTimer = setTimeout(() => {
      hoverPrefetchTimer = null;
      const pageUrl = window.location.href;
      if (dropdownOpen || probeCache.has(pageUrl) || inFlightProbeUrl === pageUrl) {
        return;
      }
      fetchQualities(pageUrl, { silent: true });
    }, 180);
  }

  function fetchQualities(pageUrl, options = {}) {
    const silent = Boolean(options.silent);
    const bypassCache = Boolean(options.bypassCache);
    if (!bypassCache && inFlightProbeUrl === pageUrl) {
      if (!silent) {
        renderLoading();
      }
      return;
    }

    const requestId = ++activeProbeId;
    inFlightProbeUrl = pageUrl;
    if (!silent) {
      renderLoading();
    }

    try {
      if (!chrome || !chrome.runtime || !chrome.runtime.id) {
        if (requestId === activeProbeId) {
          inFlightProbeUrl = null;
        }
        if (!silent) {
          renderError("Extension was reloaded. Please refresh this page (F5) and try again.", pageUrl);
        }
        return;
      }
      const hints = getActiveVideoHints();
      chrome.runtime.sendMessage(
        {
          type: "PROBE_MEDIA",
          url: pageUrl,
          title: document.title || "",
          candidates: collectPageMediaCandidates(),
          videoWidth: hints.videoWidth,
          videoHeight: hints.videoHeight,
          videoDuration: hints.videoDuration,
          bypassCache
        },
        (resp) => {
          if (requestId !== activeProbeId) {
            return;
          }
          inFlightProbeUrl = null;
          if (pageUrl !== window.location.href) {
            return;
          }
          if (chrome.runtime.lastError) {
            if (dropdownOpen) {
              renderError("Extension error: " + chrome.runtime.lastError.message, pageUrl);
            }
            return;
          }
          if (!resp || !resp.ok) {
            if (dropdownOpen) {
              const errMsg = (resp && resp.error)
                ? resp.error
                : "Download Booster desktop app is closed or unreachable.";
              renderError(errMsg, pageUrl);
            }
            return;
          }
          probeCache.set(pageUrl, {
            ...resp,
            _cachedVideoDuration: hints.videoDuration
          });
          if (dropdownOpen) {
            renderFormats(resp, pageUrl);
          }
        }
      );
    } catch {
      if (requestId === activeProbeId) {
        inFlightProbeUrl = null;
      }
      if (!silent && dropdownOpen) {
        renderError("Extension was reloaded. Please refresh this page (F5) and try again.", pageUrl);
      }
    }
  }

  function toggleDropdown() {
    ensureUI();
    if (dropdownOpen) {
      closeDropdown();
      return;
    }
    dropdownOpen = true;
    dropdownEl.classList.add("db-vid-open");

    const pageUrl = window.location.href;
    const cached = probeCache.get(pageUrl);
    if (cached) {
      const hints = getActiveVideoHints();
      const effectiveHeight = getEffectiveVideoHeight(hints);
      const cachedMaxHeight = getMaxProbedHeight(cached);
      const cachedDur = typeof cached._cachedVideoDuration === "number" ? cached._cachedVideoDuration : 0;
      const upgradedFromAd = cachedDur > 0 && cachedDur < 90 && hints.videoDuration > 180;
      const higherResAvailable = effectiveHeight > 0 && cachedMaxHeight < effectiveHeight;
      if (!upgradedFromAd && !higherResAvailable) {
        renderFormats(cached, pageUrl);
        return;
      }
      probeCache.delete(pageUrl);
      fetchQualities(pageUrl, { bypassCache: true });
      return;
    }
    fetchQualities(pageUrl);
  }

  function isEligibleVideo(el) {
    if (!el || !el.isConnected) {
      return false;
    }
    const style = window.getComputedStyle(el);
    if (!style || style.display === "none" || style.visibility === "hidden" || style.opacity === "0") {
      return false;
    }
    const rect = el.getBoundingClientRect();
    if (rect.width < MIN_VIDEO_WIDTH || rect.height < MIN_VIDEO_HEIGHT) {
      return false;
    }
    const inViewport =
      rect.bottom > 40 &&
      rect.top < window.innerHeight - 20 &&
      rect.right > 40 &&
      rect.left < window.innerWidth - 20;
    return inViewport;
  }

  function findBestVideo() {
    if (!showVideoButton || document.fullscreenElement) {
      return null;
    }
    if (dismissedForUrl === window.location.href) {
      return null;
    }

    const prioritySelectors = [
      "#movie_player video",
      "ytd-reel-video-renderer[is-active] video",
      "ytd-shorts video"
    ];
    for (const selector of prioritySelectors) {
      const candidate = document.querySelector(selector);
      if (isEligibleVideo(candidate)) {
        return candidate;
      }
    }

    const videos = document.querySelectorAll("video");
    let bestWithSrc = null;
    let bestWithSrcArea = 0;
    let bestAny = null;
    let bestAnyArea = 0;

    for (const video of videos) {
      if (!isEligibleVideo(video)) {
        continue;
      }
      const rect = video.getBoundingClientRect();
      const area = rect.width * rect.height;
      const hasMedia = Boolean(video.currentSrc || video.src || video.readyState > 0);
      if (hasMedia && area > bestWithSrcArea) {
        bestWithSrc = video;
        bestWithSrcArea = area;
      }
      if (area > bestAnyArea) {
        bestAny = video;
        bestAnyArea = area;
      }
    }

    return bestWithSrc || bestAny;
  }

  function positionOverlay() {
    if (!showVideoButton || document.fullscreenElement || dismissedForUrl === window.location.href) {
      hideOverlay();
      if (document.fullscreenElement) {
        closeDropdown();
      }
      return;
    }

    if (!activeVideo || !isEligibleVideo(activeVideo)) {
      activeVideo = findBestVideo();
    }

    if (!activeVideo) {
      hideOverlay();
      return;
    }

    ensureUI();
    const rect = activeVideo.getBoundingClientRect();
    const top = Math.max(8, Math.min(window.innerHeight - 44, rect.top + 10));
    const right = Math.max(8, Math.min(window.innerWidth - 210, window.innerWidth - rect.right + 10));

    rootEl.style.top = `${Math.round(top)}px`;
    rootEl.style.right = `${Math.round(right)}px`;
    rootEl.classList.add("db-vid-visible");
  }

  function schedulePositionUpdate() {
    if (rafId !== null) {
      return;
    }
    rafId = window.requestAnimationFrame(() => {
      rafId = null;
      positionOverlay();
    });
  }

  function rescanVideos() {
    activeVideo = findBestVideo();
    positionOverlay();
  }

  function scheduleMutationRescan() {
    if (mutationTimer !== null) {
      clearTimeout(mutationTimer);
    }
    mutationTimer = setTimeout(() => {
      mutationTimer = null;
      rescanVideos();
    }, MUTATION_DEBOUNCE_MS);
  }

  function handleNavigationChange() {
    const newUrl = window.location.href;
    if (newUrl === currentUrl) {
      return;
    }
    currentUrl = newUrl;
    try {
      if (window.performance && typeof window.performance.getEntriesByType === "function") {
        navigationResourceFloor = window.performance.getEntriesByType("resource").length;
      }
    } catch {
      // Ignore performance API restrictions
    }
    probeCache.delete(newUrl);
    dismissedForUrl = null;
    activeProbeId += 1;
    inFlightProbeUrl = null;
    if (hoverPrefetchTimer !== null) {
      clearTimeout(hoverPrefetchTimer);
      hoverPrefetchTimer = null;
    }
    closeDropdown();
    activeVideo = null;
    hideOverlay();
    try {
      if (chrome && chrome.runtime && typeof chrome.runtime.sendMessage === "function") {
        chrome.runtime.sendMessage({ type: "TAB_NAVIGATED", url: newUrl }, () => {
          void chrome.runtime.lastError;
        });
      }
    } catch {
      // Ignore if extension context was invalidated
    }
    setTimeout(rescanVideos, 250);
  }

  function initStorage() {
    if (!chrome || !chrome.storage || !chrome.storage.local) {
      rescanVideos();
      return;
    }
    chrome.storage.local.get({ showVideoButton: true }, (items) => {
      showVideoButton = items.showVideoButton !== false;
      if (!showVideoButton) {
        closeDropdown();
        hideOverlay();
      } else {
        rescanVideos();
      }
    });

    chrome.storage.onChanged.addListener((changes, area) => {
      if (area !== "local" || !changes.showVideoButton) {
        return;
      }
      showVideoButton = changes.showVideoButton.newValue !== false;
      if (!showVideoButton) {
        closeDropdown();
        hideOverlay();
      } else {
        dismissedForUrl = null;
        rescanVideos();
      }
    });
  }

  document.addEventListener("fullscreenchange", schedulePositionUpdate);
  window.addEventListener("resize", schedulePositionUpdate, { passive: true });
  window.addEventListener("scroll", schedulePositionUpdate, { passive: true, capture: true });
  window.addEventListener("popstate", handleNavigationChange);
  window.addEventListener("yt-navigate-finish", () => {
    handleNavigationChange();
    setTimeout(rescanVideos, 300);
  });

  document.addEventListener("click", (evt) => {
    if (!dropdownOpen || !rootEl) {
      return;
    }
    if (!rootEl.contains(evt.target)) {
      closeDropdown();
    }
  });

  document.addEventListener("keydown", (evt) => {
    if (evt.key === "Escape" && dropdownOpen) {
      closeDropdown();
    }
  });

  setInterval(handleNavigationChange, URL_POLL_MS);

  if (document.body) {
    const observer = new MutationObserver(scheduleMutationRescan);
    observer.observe(document.body, { childList: true, subtree: true });
  }

  if (chrome && chrome.runtime && chrome.runtime.onMessage) {
    chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
      if (!message || typeof message !== "object") {
        return false;
      }
      if (message.type === "SHOW_TOAST" && typeof message.message === "string" && message.message.trim()) {
        showToast(message.message.trim(), Boolean(message.isError));
        if (typeof sendResponse === "function") {
          sendResponse({ ok: true });
        }
        return true;
      }
      if (message.type === "STREAMS_UPDATED") {
        const pageUrl = window.location.href;
        probeCache.delete(pageUrl);
        if (dropdownOpen && !inFlightProbeUrl) {
          fetchQualities(pageUrl, { bypassCache: false });
        }
        if (typeof sendResponse === "function") {
          sendResponse({ ok: true });
        }
        return true;
      }
      return false;
    });
  }

  initStorage();
})();
