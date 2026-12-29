/* DutyFlow · app.js
   Progressive enhancement only: login, filters and row navigation work without JS.
   No external dependencies, no inline handlers (strict CSP). */
(function () {
  "use strict";

  var body = document.body;
  var page = body.getAttribute("data-page") || "";
  var watchUrl = body.getAttribute("data-watch-url") || "";
  var syncBox = document.querySelector("[data-sync-box]");
  var syncText = document.querySelector("[data-sync-text]");
  var refreshBtn = document.querySelector("[data-refresh]");
  var lastSnapshot = null;
  var syncing = false;
  var INTERVAL = parseInt(body.getAttribute("data-watch-interval") || "", 10);
  if (!INTERVAL || INTERVAL < 1000) INTERVAL = 15000;
  var INTERVAL_LABEL = Math.round(INTERVAL / 1000) + "s";

  function pad2(n) {
    return n < 10 ? "0" + n : String(n);
  }

  function clockLabel() {
    var d = new Date();
    return pad2(d.getHours()) + ":" + pad2(d.getMinutes()) + ":" + pad2(d.getSeconds());
  }

  function setSyncState(state, text) {
    if (!syncBox) return;
    syncBox.classList.remove("is-syncing", "is-stale");
    if (state) syncBox.classList.add(state);
    if (syncText && text) syncText.textContent = text;
  }

  function spin() {
    if (!refreshBtn) return;
    refreshBtn.classList.remove("is-spinning");
    /* restart the CSS animation */
    void refreshBtn.offsetWidth;
    refreshBtn.classList.add("is-spinning");
    window.setTimeout(function () {
      refreshBtn.classList.remove("is-spinning");
    }, 800);
  }

  function goToLogin() {
    var target = window.location.pathname + window.location.search;
    window.location.href = "/login?next=" + encodeURIComponent(target);
  }

  function fetchSnapshot() {
    return fetch(watchUrl, {
      method: "GET",
      credentials: "same-origin",
      cache: "no-store",
      headers: { "Accept": "application/json" }
    }).then(function (res) {
      if (res.status === 401) {
        goToLogin();
        throw new Error("session expired");
      }
      if (!res.ok) throw new Error("unexpected status " + res.status);
      return res.json();
    });
  }

  function checkForChanges(manual) {
    if (!watchUrl || syncing) return;
    syncing = true;
    if (manual) {
      spin();
      setSyncState("is-syncing", "正在核对…");
    }
    fetchSnapshot().then(function (data) {
      var key = JSON.stringify(data);
      if (lastSnapshot === null) {
        lastSnapshot = key;
        setSyncState("", "已同步 " + clockLabel() + " · " + INTERVAL_LABEL);
        return;
      }
      if (key !== lastSnapshot) {
        setSyncState("is-syncing", "检测到变更，正在刷新…");
        window.location.reload();
        return;
      }
      setSyncState("", "已同步 " + clockLabel() + " · " + INTERVAL_LABEL);
    }).catch(function (err) {
      if (err && err.message === "session expired") return;
      setSyncState("is-stale", "同步中断 · 点击刷新重试");
    }).then(function () {
      syncing = false;
    });
  }

  function initSync() {
    if (!syncBox) return;
    if (!watchUrl) {
      syncBox.classList.add("is-manual");
      if (syncText) syncText.textContent = "当前页 · 手动刷新";
      return;
    }
    if (syncText) syncText.textContent = "自动同步 · " + INTERVAL_LABEL;
    checkForChanges(false);
    window.setInterval(function () {
      if (!document.hidden) checkForChanges(false);
    }, INTERVAL);
    document.addEventListener("visibilitychange", function () {
      if (!document.hidden) checkForChanges(false);
    });
  }

  if (refreshBtn) {
    refreshBtn.addEventListener("click", function () {
      if (watchUrl) {
        checkForChanges(true);
      } else {
        spin();
        window.setTimeout(function () {
          window.location.reload();
        }, 120);
      }
    });
  }

  /* ---------- Status filter (console) ---------- */
  function initFilter() {
    var buttons = Array.prototype.slice.call(document.querySelectorAll("[data-filter]"));
    var rows = Array.prototype.slice.call(document.querySelectorAll("[data-rows] .ledger-row"));
    var empty = document.querySelector("[data-filter-empty]");
    if (!buttons.length || !rows.length) return;

    function apply(value) {
      var visible = 0;
      buttons.forEach(function (btn) {
        var active = btn.getAttribute("data-filter") === value;
        btn.classList.toggle("is-active", active);
        btn.setAttribute("aria-pressed", active ? "true" : "false");
      });
      rows.forEach(function (row) {
        var show = value === "all" || row.getAttribute("data-status") === value;
        row.hidden = !show;
        if (show) visible += 1;
      });
      if (empty) empty.hidden = visible !== 0;
    }

    buttons.forEach(function (btn) {
      btn.addEventListener("click", function () {
        apply(btn.getAttribute("data-filter") || "all");
      });
    });
  }

  /* ---------- Row navigation ---------- */
  function initRows() {
    var tbody = document.querySelector("[data-rows]");
    if (!tbody) return;
    tbody.addEventListener("click", function (event) {
      var row = event.target.closest(".ledger-row");
      if (!row) return;
      if (event.target.closest("a, button, input, select, textarea, label")) return;
      var href = row.getAttribute("data-href");
      if (!href) return;
      if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) {
        window.open(href, "_blank", "noopener");
        return;
      }
      var selection = window.getSelection ? String(window.getSelection()).trim() : "";
      if (selection) return;
      window.location.href = href;
    });
  }

  /* ---------- Copy to clipboard (works over plain HTTP too) ---------- */
  function copyText(text) {
    if (navigator.clipboard && window.isSecureContext) {
      return navigator.clipboard.writeText(text);
    }
    return new Promise(function (resolve, reject) {
      var area = document.createElement("textarea");
      area.value = text;
      area.setAttribute("readonly", "");
      area.setAttribute("aria-hidden", "true");
      area.className = "copy-proxy";
      document.body.appendChild(area);
      area.select();
      area.setSelectionRange(0, area.value.length);
      var ok = false;
      try {
        ok = document.execCommand("copy");
      } catch (err) {
        ok = false;
      }
      document.body.removeChild(area);
      if (ok) resolve();
      else reject(new Error("copy unavailable"));
    });
  }

  function initCopy() {
    var buttons = Array.prototype.slice.call(document.querySelectorAll("[data-copy-text]"));
    buttons.forEach(function (btn) {
      btn.addEventListener("click", function () {
        var text = btn.getAttribute("data-copy-text") || "";
        var label = btn.querySelector("[data-copy-label]");
        var original = label ? label.textContent : "";
        copyText(text).then(function () {
          btn.classList.add("is-copied");
          if (label) label.textContent = "已复制";
          window.setTimeout(function () {
            btn.classList.remove("is-copied");
            if (label) label.textContent = original;
          }, 1600);
        }).catch(function () {
          if (label) {
            label.textContent = "复制失败";
            window.setTimeout(function () {
              label.textContent = original;
            }, 1600);
          }
        });
      });
    });
  }

  /* ---------- Password visibility toggle ---------- */
  function initPasswordToggles() {
    var toggles = Array.prototype.slice.call(document.querySelectorAll("[data-password-toggle]"));
    toggles.forEach(function (btn) {
      btn.addEventListener("click", function () {
        var input = document.getElementById(btn.getAttribute("data-target") || "");
        if (!input) return;
        var show = input.type === "password";
        input.type = show ? "text" : "password";
        btn.classList.toggle("is-visible", show);
        btn.setAttribute("aria-pressed", show ? "true" : "false");
        btn.setAttribute("aria-label", show ? "隐藏密码" : "显示密码");
        input.focus();
        try {
          var end = input.value.length;
          input.setSelectionRange(end, end);
        } catch (err) {
          /* some input types reject selection; safe to ignore */
        }
      });
    });
  }

 initSync();
 initFilter();
 initRows();
  /* ---------- Incident replay player (M5) ---------- */
  function initReplay() {
    var panel = document.querySelector("[data-replay]");
    if (!panel) return;
    var track = panel.querySelector("[data-replay-track]");
    var items = Array.prototype.slice.call(panel.querySelectorAll("[data-replay-item]"));
    if (!track || !items.length) return;
    var chips = Array.prototype.slice.call(panel.querySelectorAll("[data-replay-layer]"));
    var prevBtn = panel.querySelector("[data-replay-prev]");
    var nextBtn = panel.querySelector("[data-replay-next]");
    var toggleBtn = panel.querySelector("[data-replay-toggle]");
    var toggleLabel = panel.querySelector("[data-replay-toggle-label]");
    var allBtn = panel.querySelector("[data-replay-all]");
    var fill = panel.querySelector("[data-replay-fill]");
    var positionEl = panel.querySelector("[data-replay-position]");
    var totalEl = panel.querySelector("[data-replay-total]");
    var noteEl = panel.querySelector("[data-replay-layer-note]");
    var noteAll = noteEl ? noteEl.textContent : "";
    var footEl = panel.querySelector("[data-replay-foot-text]");
    var footAll = footEl ? footEl.textContent : "";
    var state = { layer: "all", mode: "all", current: 0, playing: false, timer: null };
    var PLAY_MS = 1400;

    function matches(item) {
      var l = item.getAttribute("data-layer") || "";
      return state.layer === "all" ? l !== "audit" : l === state.layer;
    }

    function filtered() {
      return items.filter(matches);
    }

    function layerLabel(key) {
      for (var i = 0; i < chips.length; i++) {
        if (chips[i].getAttribute("data-replay-layer") === key) {
          var el = chips[i].querySelector(".replay-chip-label");
          return el ? el.textContent : key;
        }
      }
      return key;
    }

    function stopPlayback() {
      if (state.timer) {
        window.clearInterval(state.timer);
        state.timer = null;
      }
      state.playing = false;
      panel.classList.remove("is-playing");
      if (toggleLabel) toggleLabel.textContent = "播放";
      if (toggleBtn) toggleBtn.setAttribute("aria-pressed", "false");
    }

    function apply() {
      var visible = filtered();
      var total = visible.length;
      if (total === 0) {
        state.mode = "all";
        state.current = 0;
      } else if (state.mode === "step") {
        if (state.current < 1) state.current = 1;
        if (state.current > total) state.current = total;
      } else {
        state.current = total;
      }

      items.forEach(function (item) {
        var inLayer = matches(item);
        var pos = inLayer ? visible.indexOf(item) + 1 : 0;
        var hidden = !inLayer || (state.mode === "step" && pos > state.current);
        item.classList.toggle("is-hidden", hidden);
        item.classList.toggle("is-past", inLayer && state.mode === "step" && pos < state.current);
        item.classList.toggle("is-current", inLayer && state.mode === "step" && pos === state.current);
      });

      var shownPos = state.mode === "step" ? state.current : total;
      if (positionEl) positionEl.textContent = total ? String(shownPos) : "0";
      if (totalEl) totalEl.textContent = String(total);
      if (fill) fill.style.width = (total ? Math.round((shownPos / total) * 100) : 0) + "%";

      chips.forEach(function (chip) {
        var active = chip.getAttribute("data-replay-layer") === state.layer;
        chip.classList.toggle("is-active", active);
        chip.setAttribute("aria-pressed", active ? "true" : "false");
      });

      if (prevBtn) prevBtn.disabled = total <= 1 || (state.mode === "step" && state.current <= 1);
      if (nextBtn) nextBtn.disabled = total <= 1 || (state.mode === "step" && state.current >= total);
      if (toggleBtn) toggleBtn.disabled = total === 0;
      if (allBtn) allBtn.disabled = state.mode === "all";

      if (noteEl) {
        if (state.layer === "all") {
          noteEl.textContent = noteAll;
        } else if (state.layer === "audit") {
          noteEl.textContent = "当前只显示审计层（" + total + " 条，含哈希明细）；点「全部」回到事件、审批、执行与治理叙事。";
        } else {
          noteEl.textContent = "当前只显示「" + layerLabel(state.layer) + "」层（" + total + " 条）；点「全部」回到事件、审批、执行与治理叙事。";
        }
      }
      if (footEl) {
        if (state.mode === "step") {
          footEl.textContent = "已回放至第 " + shownPos + " / " + total + " 步 · 共 " + items.length + " 条记录（含审计层）";
        } else if (state.layer === "all") {
          footEl.textContent = footAll;
        } else {
          footEl.textContent = "当前仅显示「" + layerLabel(state.layer) + "」层 " + total + " 条 · 共 " + items.length + " 条记录（含审计层）";
        }
      }
    }

    function setLayer(key) {
      stopPlayback();
      state.layer = key;
      state.mode = "all";
      state.current = 0;
      apply();
    }

    function stepBy(delta) {
      stopPlayback();
      var total = filtered().length;
      if (!total) return;
      if (state.mode === "all") {
        state.mode = "step";
        state.current = delta < 0 ? Math.max(1, total - 1) : total;
      } else {
        state.current = Math.min(total, Math.max(1, state.current + delta));
      }
      apply();
    }

    function togglePlay() {
      if (state.playing) {
        stopPlayback();
        return;
      }
      var total = filtered().length;
      if (!total) return;
      if (state.mode === "all" || state.current >= total) {
        state.mode = "step";
        state.current = 1;
      } else {
        state.current += 1;
      }
      apply();
      if (state.current >= total) {
        stopPlayback();
        return;
      }
      state.playing = true;
      panel.classList.add("is-playing");
      if (toggleLabel) toggleLabel.textContent = "暂停";
      if (toggleBtn) toggleBtn.setAttribute("aria-pressed", "true");
      state.timer = window.setInterval(function () {
        var count = filtered().length;
        if (state.current >= count) {
          stopPlayback();
          return;
        }
        state.current += 1;
        apply();
        if (state.current >= count) stopPlayback();
      }, PLAY_MS);
    }

    chips.forEach(function (chip) {
      chip.addEventListener("click", function () {
        setLayer(chip.getAttribute("data-replay-layer") || "all");
      });
    });
    if (prevBtn) prevBtn.addEventListener("click", function () { stepBy(-1); });
    if (nextBtn) nextBtn.addEventListener("click", function () { stepBy(1); });
    if (toggleBtn) toggleBtn.addEventListener("click", togglePlay);
    if (allBtn) allBtn.addEventListener("click", function () {
      stopPlayback();
      state.mode = "all";
      apply();
    });
    items.forEach(function (item) {
      item.style.cursor = "pointer";
      item.addEventListener("click", function () {
        var visible = filtered();
        var pos = visible.indexOf(item);
        if (pos === -1) return;
        stopPlayback();
        state.mode = "step";
        state.current = pos + 1;
        apply();
      });
    });
    document.addEventListener("keydown", function (event) {
      if (event.defaultPrevented || event.ctrlKey || event.metaKey || event.altKey) return;
      var t = event.target;
      var tag = t && t.tagName ? t.tagName : "";
      var typing = tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || (t && t.isContentEditable);
      if (typing) return;
      var key = event.key;
      if (key === "ArrowLeft") {
        event.preventDefault();
        stepBy(-1);
      } else if (key === "ArrowRight") {
        event.preventDefault();
        stepBy(1);
      } else if (key === " " || key === "Spacebar") {
        if (tag === "BUTTON" || tag === "A" || (t && t.closest && t.closest("button, a, input, textarea, select, [contenteditable]"))) return;
        event.preventDefault();
        togglePlay();
      }
    });
    apply();
  }
  function initConfirms() {
    document.addEventListener("submit", function (event) {
      var form = event.target;
      if (!form || form.tagName !== "FORM") return;
      var submitter = event.submitter || null;
      var message = submitter ? submitter.getAttribute("data-confirm") : "";
      if (!message) return;
      if (!window.confirm(message)) {
        event.preventDefault();
      }
    });
  }

  initCopy();
  initPasswordToggles();
  initConfirms();
  initReplay();
})();
