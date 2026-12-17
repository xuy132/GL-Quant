/**
 * 观澜量化 · 外载实时行情与分时/日周月K线模块
 * 放置路径：assets/market-live.js
 * 功能：
 *  1. 三大指数（上证、深证成指、创业板指）定时刷新（默认 10s，支持配置 5s/10s）
 *  2. 点击股票（自动识别 6 位代码或绑定 data-code / data-name）弹出分时、日K、周K、月K行情图
 */
(function () {
  "use strict";

  const CONFIG = {
    // 三大指数刷新间隔（毫秒）：5000 = 5s，10000 = 10s
    indexRefreshMs: 10000,
    // 请求超时（毫秒）
    timeoutMs: 7500,
    // 默认 K 线周期：'intraday' | 'daily' | 'weekly' | 'monthly'
    defaultPeriod: "intraday",
    // 三大指数定义
    indices: [
      { key: "sh", code: "000001", secid: "1.000001", sina: "s_sh000001", name: "上证指数" },
      { key: "sz", code: "399001", secid: "0.399001", sina: "s_sz399001", name: "深证成指" },
      { key: "cy", code: "399006", secid: "0.399006", sina: "s_sz399006", name: "创业板指" },
    ],
  };

  const state = {
    timerId: null,
    isFetchingIndex: false,
    lastIndexData: {},
    modalStock: { code: "", name: "", period: CONFIG.defaultPeriod },
    chartInstance: null,
    activeController: null,
    requestSeq: 0,
  };

  // ==================== 工具函数 ====================
  function cleanCode(raw) {
    if (!raw) return "";
    const m = String(raw).match(/(?:sh|sz|bj)?(\d{6})/i);
    return m ? m[1] : "";
  }

  function toSecId(code6) {
    if (!code6) return "";
    if (code6.startsWith("6") || code6.startsWith("5") || code6.startsWith("9")) {
      return `1.${code6}`;
    }
    return `0.${code6}`;
  }

  function toPrefixSymbol(code6) {
    if (!code6) return "";
    if (code6.startsWith("6") || code6.startsWith("5") || code6.startsWith("9")) {
      return `sh${code6}`;
    }
    return `sz${code6}`;
  }

  function getBeijingMinutes() {
    const now = new Date();
    const parts = new Intl.DateTimeFormat("en-GB", {
      timeZone: "Asia/Shanghai",
      weekday: "short",
      hour: "2-digit",
      minute: "2-digit",
      hour12: false,
    }).formatToParts(now);

    const wd = parts.find((p) => p.type === "weekday")?.value || "";
    const h = Number(parts.find((p) => p.type === "hour")?.value || 0);
    const m = Number(parts.find((p) => p.type === "minute")?.value || 0);
    const isWeekend = wd === "Sat" || wd === "Sun";
    return { isWeekend, mins: h * 60 + m, h, m };
  }

  function isTradingSession() {
    const { isWeekend, mins } = getBeijingMinutes();
    if (isWeekend) return false;
    return (mins >= 9 * 60 + 15 && mins <= 11 * 60 + 35) || (mins >= 12 * 60 + 55 && mins <= 15 * 60 + 35);
  }

  function formatBeijingNow() {
    return new Intl.DateTimeFormat("zh-CN", {
      timeZone: "Asia/Shanghai",
      hour12: false,
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    }).format(new Date());
  }

  async function fetchWithTimeout(url, timeoutMs = CONFIG.timeoutMs, signal) {
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), timeoutMs);
    if (signal) {
      signal.addEventListener("abort", () => ctrl.abort(), { once: true });
    }
    try {
      const resp = await fetch(url, {
        signal: ctrl.signal,
        cache: "no-store",
      });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      return resp;
    } finally {
      clearTimeout(timer);
    }
  }

  function fetchJsonp(baseUrl, timeoutMs = CONFIG.timeoutMs, signal, cbParamName = "cb") {
    return new Promise((resolve, reject) => {
      if (signal?.aborted) {
        reject(new Error("Aborted"));
        return;
      }
      const cbName = `__gl_jsonp_${Date.now()}_${Math.floor(Math.random() * 100000)}`;
      const sep = baseUrl.includes("?") ? "&" : "?";
      const script = document.createElement("script");
      let finished = false;

      const cleanup = () => {
        if (finished) return;
        finished = true;
        clearTimeout(timer);
        try {
          delete window[cbName];
        } catch (_) {
          window[cbName] = undefined;
        }
        if (script.parentNode) script.parentNode.removeChild(script);
      };

      const onAbort = () => {
        cleanup();
        reject(new Error("Aborted"));
      };

      const timer = setTimeout(() => {
        cleanup();
        reject(new Error("JSONP timeout"));
      }, timeoutMs);

      if (signal) {
        signal.addEventListener("abort", onAbort, { once: true });
      }

      window[cbName] = (json) => {
        cleanup();
        resolve(json);
      };

      script.onerror = () => {
        cleanup();
        reject(new Error("JSONP script error"));
      };

      script.src = `${baseUrl}${sep}${encodeURIComponent(cbParamName)}=${encodeURIComponent(cbName)}`;
      document.head.appendChild(script);
    });
  }

  // ==================== 1. 三大指数实时拉取与渲染 ====================
  function ensureIndexBar() {
    let bar = document.getElementById("gl-live-index-bar");
    if (bar) return bar;

    bar = document.createElement("div");
    bar.id = "gl-live-index-bar";
    bar.style.cssText = [
      "display:flex",
      "flex-wrap:wrap",
      "align-items:center",
      "justify-content:space-between",
      "gap:12px",
      "padding:12px 16px",
      "margin:0",
      "border-radius:16px",
      "background:rgba(14,18,28,0.82)",
      "border:1px solid rgba(255,255,255,0.06)",
      "color:#e8eef8",
      "font-size:13px",
      "backdrop-filter:blur(16px)",
    ].join(";");

    bar.innerHTML = `
      <div id="gl-index-cards" style="display:flex;flex-wrap:wrap;gap:16px;align-items:center;"></div>
      <div style="display:flex;align-items:center;gap:8px;font-size:12px;color:#8b9bb4;">
        <span id="gl-index-status">准备同步指数...</span>
        <button type="button" id="gl-index-interval-btn" style="padding:4px 10px;border-radius:999px;border:1px solid rgba(255,255,255,0.1);background:rgba(255,255,255,0.03);color:#c5d0e0;cursor:pointer;">
          刷新: ${CONFIG.indexRefreshMs / 1000}s
        </button>
        <button type="button" id="gl-index-refresh-now" style="padding:4px 10px;border-radius:999px;border:1px solid rgba(94,177,255,0.35);background:rgba(94,177,255,0.1);color:#5eb1ff;cursor:pointer;">
          立即刷新
        </button>
      </div>
    `;

    const header = document.querySelector("header") || document.body.firstElementChild;
    if (header && header.parentNode) {
      header.parentNode.insertBefore(bar, header.nextSibling);
    } else {
      document.body.prepend(bar);
    }

    document.getElementById("gl-index-interval-btn")?.addEventListener("click", (e) => {
      CONFIG.indexRefreshMs = CONFIG.indexRefreshMs === 10000 ? 5000 : 10000;
      e.currentTarget.textContent = `刷新: ${CONFIG.indexRefreshMs / 1000}s`;
      restartIndexLoop();
      refreshIndices(true);
    });

    document.getElementById("gl-index-refresh-now")?.addEventListener("click", () => {
      refreshIndices(true);
    });

    return bar;
  }

  function renderIndices(items) {
    ensureIndexBar();
    const container = document.getElementById("gl-index-cards");
    const statusEl = document.getElementById("gl-index-status");
    if (!container) return;

    container.innerHTML = items
      .map((item) => {
        const pct = Number(item.pct || 0);
        const diff = Number(item.diff || 0);
        const price = Number(item.price || 0);
        const color = pct > 0 ? "#ef4444" : pct < 0 ? "#22c55e" : "#cbd5e1";
        const sign = pct > 0 ? "+" : "";
        return `
          <div data-index-code="${item.code}" style="display:flex;align-items:baseline;gap:6px;cursor:pointer;padding:2px 6px;border-radius:6px;background:rgba(30,41,59,0.55);" title="点击查看 ${item.name} 走势">
            <span style="font-weight:600;color:#f8fafc;">${item.name}</span>
            <span style="font-weight:700;color:${color};">${price ? price.toFixed(2) : "--"}</span>
            <span style="font-size:12px;color:${color};">${sign}${diff.toFixed(2)} (${sign}${pct.toFixed(2)}%)</span>
          </div>
        `;
      })
      .join("");

    container.querySelectorAll("[data-index-code]").forEach((el) => {
      el.addEventListener("click", () => {
        const code = el.getAttribute("data-index-code");
        const found = items.find((x) => x.code === code);
        openChartModal(code, found?.name || code);
      });
    });

    if (statusEl) {
      const modeText = isTradingSession() ? "交易时段实时" : "非交易时段保底";
      statusEl.textContent = `${modeText} · 更新 ${formatBeijingNow()}`;
    }
  }

  function mapIndexJson(diffList) {
    if (!Array.isArray(diffList) || diffList.length === 0) {
      throw new Error("Index list empty");
    }
    return CONFIG.indices.map((meta) => {
      const row = diffList.find((d) => String(d.f12) === meta.code) || {};
      return {
        ...meta,
        price: Number(row.f2 || 0),
        pct: Number(row.f3 || 0),
        diff: Number(row.f4 || 0),
      };
    });
  }

  async function fetchIndicesFromEastmoney() {
    const secids = CONFIG.indices.map((x) => x.secid).join(",");
    const baseUrl = `https://push2.eastmoney.com/api/qt/ulist.np/get?fltt=2&fields=f12,f14,f2,f3,f4&secids=${encodeURIComponent(secids)}`;
    try {
      const resp = await fetchWithTimeout(baseUrl);
      const json = await resp.json();
      return mapIndexJson(json?.data?.diff);
    } catch (_) {
      const json = await fetchJsonp(baseUrl);
      return mapIndexJson(json?.data?.diff);
    }
  }

  async function refreshIndices(force = false) {
    ensureIndexBar();
    if (state.isFetchingIndex) return;
    if (!force && document.hidden) return;
    if (!force && !isTradingSession() && Object.keys(state.lastIndexData).length > 0) {
      const statusEl = document.getElementById("gl-index-status");
      if (statusEl) statusEl.textContent = `非交易时段暂停高频 · 上次 ${formatBeijingNow()}`;
      return;
    }

    state.isFetchingIndex = true;
    try {
      const list = await fetchIndicesFromEastmoney();
      list.forEach((item) => {
        if (item.price > 0) state.lastIndexData[item.code] = item;
      });
      renderIndices(list);
    } catch (err) {
      const statusEl = document.getElementById("gl-index-status");
      const cachedList = CONFIG.indices
        .map((m) => state.lastIndexData[m.code])
        .filter(Boolean);
      if (cachedList.length > 0) {
        renderIndices(cachedList);
      }
      if (statusEl) {
        statusEl.textContent = `指数同步延迟（保留上一帧）· ${formatBeijingNow()}`;
      }
      console.warn("[market-live] 指数刷新失败:", err?.message || err);
    } finally {
      state.isFetchingIndex = false;
    }
  }

  function startIndexLoop() {
    if (state.timerId) clearInterval(state.timerId);
    state.timerId = setInterval(() => {
      refreshIndices(false);
    }, CONFIG.indexRefreshMs);
  }

  function restartIndexLoop() {
    startIndexLoop();
  }

  // ==================== 2. 分时 / 日 / 周 / 月 K 线弹窗 ====================
  function ensureChartModal() {
    let modal = document.getElementById("gl-kline-modal");
    if (modal) return modal;

    modal = document.createElement("div");
    modal.id = "gl-kline-modal";
    modal.style.cssText = [
      "position:fixed",
      "inset:0",
      "z-index:9999",
      "display:none",
      "align-items:center",
      "justify-content:center",
      "background:rgba(2,6,23,0.78)",
      "backdrop-filter:blur(4px)",
      "padding:14px",
    ].join(";");

    modal.innerHTML = `
      <div style="width:100%;max-width:860px;background:#0f172a;border:1px solid rgba(148,163,184,0.25);border-radius:14px;overflow:hidden;box-shadow:0 20px 50px rgba(0,0,0,0.6);color:#f8fafc;">
        <div style="display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:10px;padding:12px 16px;border-bottom:1px solid rgba(148,163,184,0.16);background:#111827;">
          <div style="display:flex;align-items:center;gap:10px;">
            <strong id="gl-modal-title" style="font-size:16px;">股票行情</strong>
            <span id="gl-modal-sub" style="font-size:12px;color:#94a3b8;">加载中...</span>
          </div>
          <div style="display:flex;align-items:center;gap:6px;">
            <button type="button" data-period="intraday" class="gl-period-btn" style="padding:4px 10px;border-radius:6px;border:1px solid rgba(148,163,184,0.25);background:#1e293b;color:#e2e8f0;cursor:pointer;font-size:12px;">分时</button>
            <button type="button" data-period="daily" class="gl-period-btn" style="padding:4px 10px;border-radius:6px;border:1px solid rgba(148,163,184,0.25);background:#1e293b;color:#e2e8f0;cursor:pointer;font-size:12px;">日K</button>
            <button type="button" data-period="weekly" class="gl-period-btn" style="padding:4px 10px;border-radius:6px;border:1px solid rgba(148,163,184,0.25);background:#1e293b;color:#e2e8f0;cursor:pointer;font-size:12px;">周K</button>
            <button type="button" data-period="monthly" class="gl-period-btn" style="padding:4px 10px;border-radius:6px;border:1px solid rgba(148,163,184,0.25);background:#1e293b;color:#e2e8f0;cursor:pointer;font-size:12px;">月K</button>
            <button type="button" id="gl-modal-close" style="margin-left:6px;padding:4px 10px;border-radius:6px;border:1px solid rgba(248,113,113,0.4);background:rgba(127,29,29,0.35);color:#fca5a5;cursor:pointer;font-size:12px;">关闭</button>
          </div>
        </div>
        <div id="gl-chart-box" style="width:100%;height:410px;position:relative;padding:8px;">
          <canvas id="gl-chart-canvas" style="width:100%;height:100%;display:block;"></canvas>
          <div id="gl-chart-empty" style="display:none;position:absolute;inset:8px;align-items:center;justify-content:center;color:#94a3b8;font-size:13px;background:rgba(15,23,42,0.75);border-radius:10px;">
            暂无该周期行情数据，请稍后重试
          </div>
        </div>
      </div>
    `;

    document.body.appendChild(modal);

    modal.addEventListener("click", (e) => {
      if (e.target === modal || e.target?.id === "gl-modal-close") {
        closeChartModal();
      }
    });

    modal.querySelectorAll(".gl-period-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const p = btn.getAttribute("data-period");
        if (!p) return;
        state.modalStock.period = p;
        highlightPeriodBtn(p);
        loadAndRenderStockChart();
      });
    });

    return modal;
  }

  function clearChartDisplay(message = "") {
    if (state.chartInstance) {
      state.chartInstance.dispose();
      state.chartInstance = null;
    }
    const echartsDiv = document.getElementById("gl-echarts-mount");
    if (echartsDiv) echartsDiv.style.display = "none";

    const canvas = document.getElementById("gl-chart-canvas");
    if (canvas) {
      const ctx = canvas.getContext("2d");
      if (ctx) ctx.clearRect(0, 0, canvas.width, canvas.height);
    }

    const emptyEl = document.getElementById("gl-chart-empty");
    if (emptyEl) {
      if (message) {
        emptyEl.textContent = message;
        emptyEl.style.display = "flex";
      } else {
        emptyEl.style.display = "none";
      }
    }
  }

  function highlightPeriodBtn(period) {
    document.querySelectorAll(".gl-period-btn").forEach((btn) => {
      const active = btn.getAttribute("data-period") === period;
      btn.style.background = active ? "#0284c7" : "#1e293b";
      btn.style.borderColor = active ? "#38bdf8" : "rgba(148,163,184,0.25)";
      btn.style.color = active ? "#ffffff" : "#e2e8f0";
    });
  }

  function closeChartModal() {
    const modal = document.getElementById("gl-kline-modal");
    if (modal) modal.style.display = "none";
    if (state.activeController) {
      state.activeController.abort();
      state.activeController = null;
    }
  }

  function openChartModal(rawCode, name = "") {
    const code6 = cleanCode(rawCode);
    if (!code6) return;

    ensureChartModal();
    state.modalStock = {
      code: code6,
      name: name || code6,
      period: state.modalStock.period || CONFIG.defaultPeriod,
    };

    const modal = document.getElementById("gl-kline-modal");
    const title = document.getElementById("gl-modal-title");
    const sub = document.getElementById("gl-modal-sub");
    if (title) title.textContent = `${state.modalStock.name} (${code6})`;
    if (sub) sub.textContent = "正在拉取行情数据...";

    highlightPeriodBtn(state.modalStock.period);
    modal.style.display = "flex";
    loadAndRenderStockChart();
  }

  function parseIntradayJson(json) {
    const trends = json?.data?.trends;
    if (!Array.isArray(trends) || trends.length === 0) {
      throw new Error("Intraday trends empty");
    }
    const preClose = Number(json?.data?.preClose || 0);
    const points = trends.map((line) => {
      const parts = String(line).split(",");
      return {
        time: parts[0]?.slice(11) || parts[0] || "",
        open: Number(parts[1] || 0),
        close: Number(parts[2] || 0),
        high: Number(parts[3] || 0),
        low: Number(parts[4] || 0),
        avg: Number(parts[7] || parts[2] || 0),
        volume: Number(parts[5] || 0),
      };
    });
    return { type: "intraday", preClose, points };
  }

  async function fetchIntradayData(code6, signal) {
    const secid = toSecId(code6);
    const url = `https://push2.eastmoney.com/api/qt/stock/trends2/get?secid=${encodeURIComponent(secid)}&fields1=f1,f2,f3,f4,f5,f6,f7,f8&fields2=f51,f52,f53,f54,f55,f56,f57,f58&iscr=0&ndays=1`;
    try {
      const resp = await fetchWithTimeout(url, CONFIG.timeoutMs, signal);
      const json = await resp.json();
      return parseIntradayJson(json);
    } catch (_) {
      const json = await fetchJsonp(url, CONFIG.timeoutMs, signal);
      return parseIntradayJson(json);
    }
  }

  function parseEastmoneyKlines(json, period) {
    const klines = json?.data?.klines;
    if (!Array.isArray(klines) || klines.length === 0) {
      throw new Error("Eastmoney kline empty");
    }
    const candles = klines.map((line) => {
      const p = String(line).split(",");
      return {
        date: p[0],
        open: Number(p[1] || 0),
        close: Number(p[2] || 0),
        low: Number(p[4] || 0),
        high: Number(p[3] || 0),
        volume: Number(p[5] || 0),
        pct: Number(p[8] || 0),
      };
    });
    return { type: "kline", period, candles, source: "eastmoney" };
  }

  function getWeekKey(dateStr) {
    const d = new Date(`${dateStr}T00:00:00+08:00`);
    if (Number.isNaN(d.getTime())) return dateStr;
    const day = (d.getUTCDay() + 6) % 7;
    const monday = new Date(d.getTime() - day * 86400000);
    return monday.toISOString().slice(0, 10);
  }

  function aggregateCandles(dailyCandles, period) {
    if (period === "daily" || !Array.isArray(dailyCandles) || dailyCandles.length === 0) {
      return dailyCandles;
    }
    const bucketMap = new Map();
    dailyCandles.forEach((c) => {
      const key = period === "weekly" ? getWeekKey(c.date) : String(c.date || "").slice(0, 7);
      if (!bucketMap.has(key)) {
        bucketMap.set(key, {
          date: c.date,
          open: c.open,
          close: c.close,
          low: c.low,
          high: c.high,
          volume: c.volume,
          _firstClose: c.open,
        });
      } else {
        const b = bucketMap.get(key);
        b.date = c.date;
        b.close = c.close;
        b.high = Math.max(b.high, c.high);
        b.low = Math.min(b.low, c.low);
        b.volume += c.volume;
      }
    });

    const out = [];
    let prevClose = 0;
    for (const b of bucketMap.values()) {
      const base = prevClose || b._firstClose || b.open || 1;
      const pct = Number((((b.close - base) / base) * 100).toFixed(2));
      out.push({
        date: b.date,
        open: b.open,
        close: b.close,
        low: b.low,
        high: b.high,
        volume: b.volume,
        pct,
      });
      prevClose = b.close;
    }
    return out;
  }

  function parseTencentDailyJson(json, code6) {
    const prefix = toPrefixSymbol(code6);
    const stockObj = json?.data?.[prefix] || {};
    const rawList = Array.isArray(stockObj.qfqday)
      ? stockObj.qfqday
      : Array.isArray(stockObj.day)
      ? stockObj.day
      : [];

    const validRows = rawList.filter((row) => Array.isArray(row) && row.length >= 5);
    if (validRows.length === 0) {
      throw new Error("Tencent daily kline empty");
    }

    let prev = 0;
    return validRows.map((row) => {
      const date = String(row[0] || "").slice(0, 10);
      const open = Number(row[1] || 0);
      const close = Number(row[2] || 0);
      const high = Number(row[3] || 0);
      const low = Number(row[4] || 0);
      const volume = Number(row[5] || 0);
      const base = prev || open || 1;
      const pct = Number((((close - base) / base) * 100).toFixed(2));
      prev = close;
      return { date, open, close, low, high, volume, pct };
    });
  }

  async function fetchTencentDailyCandles(code6, signal) {
    const prefix = toPrefixSymbol(code6);
    const url = `https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param=${encodeURIComponent(prefix)},day,,,240,qfq`;
    const resp = await fetchWithTimeout(url, CONFIG.timeoutMs, signal);
    const text = await resp.text();
    const start = text.indexOf("{");
    const end = text.lastIndexOf("}");
    if (start < 0 || end <= start) {
      throw new Error("Tencent response not JSON");
    }
    const json = JSON.parse(text.slice(start, end + 1));
    return parseTencentDailyJson(json, code6);
  }

  async function fetchKlineData(code6, period, signal) {
    const kltMap = { daily: 101, weekly: 102, monthly: 103 };
    const klt = kltMap[period] || 101;
    const secid = toSecId(code6);
    const emUrl = `https://push2his.eastmoney.com/api/qt/stock/kline/get?secid=${encodeURIComponent(secid)}&fields1=f1,f2,f3,f4,f5,f6&fields2=f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61&klt=${klt}&fqt=1&end=20500101&lmt=120`;

    // 1. 优先尝试东财 fetch
    try {
      const resp = await fetchWithTimeout(emUrl, CONFIG.timeoutMs, signal);
      const json = await resp.json();
      return parseEastmoneyKlines(json, period);
    } catch (_) {
      // ignore and try next fallback
    }

    // 2. 尝试东财 JSONP
    try {
      const json = await fetchJsonp(emUrl, CONFIG.timeoutMs, signal, "cb");
      return parseEastmoneyKlines(json, period);
    } catch (_) {
      // ignore and try tencent fallback
    }

    // 3. 兜底：腾讯日线 JSON + 本地聚合周K/月K
    const daily = await fetchTencentDailyCandles(code6, signal);
    const candles = period === "daily" ? daily.slice(-120) : aggregateCandles(daily, period).slice(-120);
    if (!candles.length) {
      throw new Error("Fallback kline empty");
    }
    return { type: "kline", period, candles, source: "tencent_fallback" };
  }

  function renderWithECharts(payload) {
    const box = document.getElementById("gl-chart-box");
    const canvas = document.getElementById("gl-chart-canvas");
    const emptyEl = document.getElementById("gl-chart-empty");
    if (!window.echarts || !box) return false;

    if (emptyEl) emptyEl.style.display = "none";
    if (canvas) canvas.style.display = "none";

    let chartDiv = document.getElementById("gl-echarts-mount");
    if (!chartDiv) {
      chartDiv = document.createElement("div");
      chartDiv.id = "gl-echarts-mount";
      chartDiv.style.cssText = "width:100%;height:100%;";
      box.appendChild(chartDiv);
    }
    chartDiv.style.display = "block";

    if (state.chartInstance) {
      state.chartInstance.dispose();
      state.chartInstance = null;
    }
    const chart = window.echarts.init(chartDiv, null, { renderer: "canvas" });
    state.chartInstance = chart;

    if (payload.type === "intraday") {
      const times = payload.points.map((x) => x.time);
      const prices = payload.points.map((x) => x.close);
      const avgs = payload.points.map((x) => x.avg);
      chart.setOption({
        backgroundColor: "transparent",
        tooltip: { trigger: "axis" },
        legend: { data: ["现价", "均价"], textStyle: { color: "#cbd5e1" } },
        grid: { left: 52, right: 20, top: 36, bottom: 28 },
        xAxis: { type: "category", data: times, axisLabel: { color: "#94a3b8" } },
        yAxis: { scale: true, splitLine: { lineStyle: { color: "rgba(148,163,184,0.12)" } }, axisLabel: { color: "#94a3b8" } },
        series: [
          { name: "现价", type: "line", data: prices, showSymbol: false, lineStyle: { width: 2, color: "#38bdf8" } },
          { name: "均价", type: "line", data: avgs, showSymbol: false, lineStyle: { width: 1.5, type: "dashed", color: "#f59e0b" } },
        ],
      });
    } else {
      const dates = payload.candles.map((x) => x.date);
      const ohlc = payload.candles.map((x) => [x.open, x.close, x.low, x.high]);
      chart.setOption({
        backgroundColor: "transparent",
        tooltip: { trigger: "axis", axisPointer: { type: "cross" } },
        grid: { left: 56, right: 20, top: 24, bottom: 52 },
        xAxis: { type: "category", data: dates, axisLabel: { color: "#94a3b8" } },
        yAxis: { scale: true, splitLine: { lineStyle: { color: "rgba(148,163,184,0.12)" } }, axisLabel: { color: "#94a3b8" } },
        dataZoom: [{ type: "inside", start: 40, end: 100 }, { type: "slider", start: 40, end: 100, height: 18, bottom: 8 }],
        series: [
          {
            name: "K线",
            type: "candlestick",
            data: ohlc,
            itemStyle: {
              color: "#ef4444",
              color0: "#22c55e",
              borderColor: "#ef4444",
              borderColor0: "#22c55e",
            },
          },
        ],
      });
    }

    return true;
  }

  function renderFallbackCanvas(payload) {
    const emptyEl = document.getElementById("gl-chart-empty");
    if (emptyEl) emptyEl.style.display = "none";

    const echartsDiv = document.getElementById("gl-echarts-mount");
    if (echartsDiv) echartsDiv.style.display = "none";

    const canvas = document.getElementById("gl-chart-canvas");
    if (!canvas) return;
    canvas.style.display = "block";

    const rect = canvas.getBoundingClientRect();
    const dpr = window.devicePixelRatio || 1;
    const w = Math.max(300, rect.width || 780);
    const h = Math.max(240, rect.height || 380);
    canvas.width = w * dpr;
    canvas.height = h * dpr;

    const ctx = canvas.getContext("2d");
    ctx.scale(dpr, dpr);
    ctx.clearRect(0, 0, w, h);

    const pad = { top: 24, right: 16, bottom: 32, left: 54 };
    const plotW = w - pad.left - pad.right;
    const plotH = h - pad.top - pad.bottom;

    if (payload.type === "intraday") {
      const vals = payload.points.map((p) => p.close);
      if (!vals.length) return;
      const minV = Math.min(...vals);
      const maxV = Math.max(...vals);
      const span = maxV - minV || 1;

      ctx.strokeStyle = "#38bdf8";
      ctx.lineWidth = 2;
      ctx.beginPath();
      vals.forEach((v, idx) => {
        const x = pad.left + (idx / Math.max(1, vals.length - 1)) * plotW;
        const y = pad.top + (1 - (v - minV) / span) * plotH;
        if (idx === 0) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
      });
      ctx.stroke();

      ctx.fillStyle = "#94a3b8";
      ctx.font = "11px sans-serif";
      ctx.fillText(maxV.toFixed(2), 6, pad.top + 8);
      ctx.fillText(minV.toFixed(2), 6, pad.top + plotH);
      ctx.fillText(payload.points[0]?.time || "", pad.left, h - 10);
      ctx.fillText(payload.points[payload.points.length - 1]?.time || "", pad.left + plotW - 36, h - 10);
    } else {
      const list = payload.candles.slice(-60);
      if (!list.length) return;
      const lows = list.map((x) => x.low);
      const highs = list.map((x) => x.high);
      const minV = Math.min(...lows);
      const maxV = Math.max(...highs);
      const span = maxV - minV || 1;
      const stepW = plotW / list.length;
      const barW = Math.max(2, stepW * 0.62);

      list.forEach((c, i) => {
        const cx = pad.left + i * stepW + stepW / 2;
        const yHigh = pad.top + (1 - (c.high - minV) / span) * plotH;
        const yLow = pad.top + (1 - (c.low - minV) / span) * plotH;
        const yOpen = pad.top + (1 - (c.open - minV) / span) * plotH;
        const yClose = pad.top + (1 - (c.close - minV) / span) * plotH;
        const up = c.close >= c.open;
        const color = up ? "#ef4444" : "#22c55e";

        ctx.strokeStyle = color;
        ctx.lineWidth = 1;
        ctx.beginPath();
        ctx.moveTo(cx, yHigh);
        ctx.lineTo(cx, yLow);
        ctx.stroke();

        ctx.fillStyle = color;
        const topY = Math.min(yOpen, yClose);
        const boxH = Math.max(1.5, Math.abs(yClose - yOpen));
        ctx.fillRect(cx - barW / 2, topY, barW, boxH);
      });

      ctx.fillStyle = "#94a3b8";
      ctx.font = "11px sans-serif";
      ctx.fillText(maxV.toFixed(2), 6, pad.top + 8);
      ctx.fillText(minV.toFixed(2), 6, pad.top + plotH);
      ctx.fillText(list[0]?.date || "", pad.left, h - 10);
      ctx.fillText(list[list.length - 1]?.date || "", pad.left + plotW - 64, h - 10);
    }
  }

  async function loadAndRenderStockChart() {
    const { code, name, period } = state.modalStock;
    if (!code) return;

    if (state.activeController) {
      state.activeController.abort();
    }
    const ctrl = new AbortController();
    state.activeController = ctrl;
    const seq = ++state.requestSeq;

    const sub = document.getElementById("gl-modal-sub");
    const labelMap = { intraday: "分时图", daily: "日K线", weekly: "周K线", monthly: "月K线" };
    clearChartDisplay("");
    if (sub) sub.textContent = `${labelMap[period] || period} · 正在加载...`;

    try {
      const payload =
        period === "intraday"
          ? await fetchIntradayData(code, ctrl.signal)
          : await fetchKlineData(code, period, ctrl.signal);

      if (ctrl.signal.aborted || seq !== state.requestSeq) return;

      const usedECharts = renderWithECharts(payload);
      if (!usedECharts) {
        renderFallbackCanvas(payload);
      }

      if (sub) {
        if (payload.type === "intraday" && payload.points.length) {
          const last = payload.points[payload.points.length - 1];
          sub.textContent = `分时 · 最新 ${last.close.toFixed(2)}（${last.time}）`;
        } else if (payload.candles?.length) {
          const last = payload.candles[payload.candles.length - 1];
          const srcTip = payload.source === "tencent_fallback" ? " · 腾讯兜底" : "";
          sub.textContent = `${labelMap[period]} · 收盘 ${last.close.toFixed(2)}（${last.date}）· 涨跌 ${last.pct >= 0 ? "+" : ""}${last.pct}%${srcTip}`;
        }
      }
    } catch (err) {
      if (ctrl.signal.aborted || seq !== state.requestSeq) return;
      clearChartDisplay(`${name} (${code}) ${labelMap[period] || period}加载失败，请稍后重试`);
      if (sub) sub.textContent = `${name} (${code}) 行情加载失败，请稍后重试`;
      console.warn("[market-live] K线加载失败:", err?.message || err);
    }
  }

  // ==================== 3. 页面点击股票绑定 ====================
  function bindStockClicks() {
    document.addEventListener("click", (e) => {
      if (e.target.closest("#gl-kline-modal") || e.target.closest("#gl-index-interval-btn") || e.target.closest("#gl-index-refresh-now")) {
        return;
      }

      const target = e.target.closest("[data-code], [data-stock], tr, .stock-card, .candidate-card, button, a");
      if (!target) return;

      const rawAttr = target.getAttribute("data-code") || target.getAttribute("data-stock") || "";
      const code6 = cleanCode(rawAttr) || cleanCode(target.textContent || "");
      if (!code6) return;

      const textLen = (target.textContent || "").trim().length;
      if (!rawAttr && textLen > 80) return;

      const explicitName = target.getAttribute("data-name") || "";
      const extractedName = explicitName || (target.textContent || "").replace(code6, "").trim().split(/\s+/)[0] || code6;
      openChartModal(code6, extractedName);
    });
  }

  // ==================== 初始化入口 ====================
  function init() {
    ensureIndexBar();
    bindStockClicks();
    refreshIndices(true);
    startIndexLoop();

    document.addEventListener("visibilitychange", () => {
      if (!document.hidden) {
        refreshIndices(false);
      }
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }

  window.GLMarketLive = {
    openChartModal,
    closeChartModal,
    refreshIndices: () => refreshIndices(true),
    setIntervalMs: (ms) => {
      CONFIG.indexRefreshMs = Number(ms) || 10000;
      restartIndexLoop();
    },
  };
})();