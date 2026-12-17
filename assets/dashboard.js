(function () {
  "use strict";

  const DEFAULT_STRATEGIES = [
    { key: "breakout", name: "放量突破", items: [] },
    { key: "pullback", name: "缩量回踩", items: [] },
    { key: "oversold", name: "超跌反转", items: [] },
    { key: "trend_quality", name: "趋势质量", items: [] },
    { key: "money_flow", name: "资金热度", items: [] },
    { key: "balanced_multi", name: "均衡多因子", items: [] },
    { key: "low_vol_quality", name: "低波质量", items: [] },
    { key: "double_low", name: "双低选股", items: [] },
  ];

  const state = {
    portfolio: null,
    plan: null,
    morning: null,
    dayMap: {},
    viewYear: 2026,
    viewMonth: 11,
    selectedDate: null,
    chartInstance: null,
    expandedStrategyKeys: {},
  };

  const fmtMoney = (v) =>
    "¥" + Number(v || 0).toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });

  const fmtPct = (v) => {
    const n = Number(v || 0);
    return (n >= 0 ? "+" : "") + n.toFixed(2) + "%";
  };

  async function fetchJsonSafe(url) {
    try {
      const res = await fetch(`${url}?t=${Date.now()}`);
      if (!res.ok) return null;
      return await res.json();
    } catch {
      return null;
    }
  }

  function renderAnnouncementBanner(plan, morning) {
    const planAnn = plan && plan.announcement_check ? plan.announcement_check : null;
    const morningAnn = morning && morning.announcement_check ? morning.announcement_check : null;
    const ann = planAnn || morningAnn;

    const banner = document.getElementById("announcementBanner");
    const dot = document.getElementById("bannerDot");
    const text = document.getElementById("bannerText");
    const badge = document.getElementById("bannerBadge");
    if (!banner || !dot || !text || !badge) return;

    if (!ann) {
      text.textContent = "已对盘后选股计划池内股票做近期（近 7 天）公告排雷，未检出减持 / 立案 / 退市等高风险信号。";
      return;
    }

    text.textContent = ann.summary_text || "已完成近期公告排雷。";
    if (Number(ann.high_risk_count || 0) > 0) {
      banner.className = "rounded-2xl border border-rose-500/35 bg-rose-950/25 px-4 py-3 text-xs sm:text-sm text-rose-100/95 flex flex-col sm:flex-row sm:items-center sm:justify-between gap-2.5";
      dot.className = "inline-block h-2 w-2 rounded-full bg-rose-400";
      badge.className = "shrink-0 self-start sm:self-center rounded-full border border-rose-500/30 bg-rose-500/10 px-2.5 py-0.5 text-[11px] font-medium text-rose-300";
      badge.textContent = `高危拦截 ${ann.high_risk_count} 只`;
    } else {
      banner.className = "rounded-2xl border border-emerald-500/25 bg-emerald-950/20 px-4 py-3 text-xs sm:text-sm text-emerald-100/95 flex flex-col sm:flex-row sm:items-center sm:justify-between gap-2.5";
      dot.className = "inline-block h-2 w-2 rounded-full bg-emerald-400";
      badge.className = "shrink-0 self-start sm:self-center rounded-full border border-emerald-500/30 bg-emerald-500/10 px-2.5 py-0.5 text-[11px] font-medium text-emerald-300";
      badge.textContent = "安全放行";
    }
  }

  function renderAccountSummary(p, plan) {
    const initCap = Number((p && (p.init_capital || p.initial_capital)) || 100000);
    const totalAssets = Number((p && p.total_assets) || initCap);
    const cash = Number((p && p.cash) || initCap);
    const mv = Math.max(0, totalAssets - cash);
    const retPct = Number((p && p.total_return_pct) || ((totalAssets / initCap - 1) * 100));
    const maxDd = Number((p && p.max_drawdown_pct) || 0);
    const stats = (p && p.stats) || {};
    const positions = (p && p.positions) || [];

    document.getElementById("updatedAt").textContent =
      p && p.updated_at ? String(p.updated_at).replace("T", " ").slice(0, 19) : "--";
    document.getElementById("activeStrategies").textContent =
      plan && Array.isArray(plan.strategies) && plan.strategies.length
        ? plan.strategies.join(" · ")
        : DEFAULT_STRATEGIES.map((s) => s.name).join(" · ");

    document.getElementById("totalAssets").textContent = fmtMoney(totalAssets);
    document.getElementById("assetsSub").textContent = `持仓 ${positions.length} 只`;

    const retEl = document.getElementById("totalReturnPct");
    retEl.textContent = fmtPct(retPct);
    retEl.className = `metric-value mt-2 text-xl sm:text-2xl font-semibold font-mono ${retPct >= 0 ? "text-signal-up" : "text-signal-down"}`;

    document.getElementById("maxDrawdownPct").textContent = `最大回撤 -${Math.abs(maxDd).toFixed(2)}%`;
    document.getElementById("cashBalance").textContent = fmtMoney(cash);
    document.getElementById("marketValueSub").textContent = `持仓市值 ${fmtMoney(mv)}`;

    document.getElementById("winRate").textContent = `${Number(stats.win_rate || 0).toFixed(1)}%`;
    document.getElementById("winLossSub").textContent =
      `${stats.win_trades || 0}胜 / ${stats.loss_trades || 0}负 · 盈亏比 ${Number(stats.profit_loss_ratio || 0).toFixed(2)}`;

    if (positions.length > 0) {
      const desc = positions
        .map((pos) => {
          const pct = Number(pos.unrealized_pct || 0);
          return `${pos.code} ${pos.name}（${pos.shares}股 · 成本${Number(pos.buy_price).toFixed(2)} → 现价${Number(pos.last_price || pos.buy_price).toFixed(2)} · 浮盈${fmtPct(pct)} · 止损${Number(pos.stop_loss || 0).toFixed(2)}）`;
        })
        .join(" ； ");
      document.getElementById("currentPositionsLine").textContent = `当前持仓（${positions.length}/3）：${desc}`;
    } else {
      document.getElementById("currentPositionsLine").textContent = "当前持仓：暂无持仓（空仓观望）";
    }

    const cands = (plan && plan.candidates) || [];
    if (cands.length > 0) {
      const top = cands
        .slice(0, 5)
        .map((c) => `${c.code} ${c.name}[${c.strategy || "多策略"} ${c.score}分]`)
        .join("、");
      document.getElementById("nextPlanLine").textContent = `盘后候选（${cands.length}只）：${top}`;
    } else {
      document.getElementById("nextPlanLine").textContent = "盘后候选：暂无符合条件标的";
    }
  }

  function renderPlanCandidates(plan) {
    const cands = (plan && plan.candidates) || [];
    const badge = document.getElementById("planCountBadge");
    const planEl = document.getElementById("planListContainer");
    if (!badge || !planEl) return;

    badge.textContent = `${cands.length} 只候选`;
    if (!cands.length) {
      planEl.innerHTML = `<div class="col-span-full text-mist-400 py-6 text-center">暂无达标盘后选股计划</div>`;
      return;
    }

    planEl.innerHTML = cands
      .map((c, idx) => {
        const br = Array.isArray(c.buy_range) ? `${c.buy_range[0]}~${c.buy_range[1]}` : "--";
        return `
          <div data-code="${c.code}" data-name="${c.name}" class="group cursor-pointer rounded-2xl border border-white/[0.06] bg-ink-900/55 p-3.5 flex flex-col justify-between gap-2.5 hover:border-sky-400/40 hover:bg-ink-800/50 transition">
            <div class="flex items-start justify-between gap-2">
              <div class="min-w-0">
                <div class="font-semibold text-white tracking-tight">
                  <span class="text-mist-400 font-mono text-[11px] mr-1">#${idx + 1}</span>
                  <span class="font-mono text-signal-accent">${c.code}</span>
                  <span class="ml-1.5">${c.name || ""}</span>
                </div>
              </div>
              <span class="shrink-0 rounded-full border border-sky-500/25 bg-sky-500/10 px-2 py-0.5 text-[10px] text-sky-300">${c.strategy || "多策略"}</span>
            </div>
            <div class="text-mist-300 leading-relaxed text-[11px]">${c.reason || ""}</div>
            <div class="flex flex-wrap items-center justify-between gap-2 font-mono text-[11px] pt-2 border-t border-white/[0.05]">
              <span class="text-signal-warn">${Number(c.score || 0).toFixed(1)}分 · 现价 ${Number(c.price || 0).toFixed(2)}</span>
              <span class="text-mist-400">区间 ${br} · 止损 <span class="text-signal-up">${Number(c.stop_loss || 0).toFixed(2)}</span></span>
            </div>
          </div>
        `;
      })
      .join("");
  }

  function resolveStrategyGroups(plan) {
    if (plan && Array.isArray(plan.strategy_groups) && plan.strategy_groups.length > 0) {
      return plan.strategy_groups;
    }
    const strNames =
      plan && Array.isArray(plan.strategies) && plan.strategies.length > 0
        ? plan.strategies
        : DEFAULT_STRATEGIES.map((s) => s.name);

    return strNames.map((name, idx) => ({
      key: `s_${idx}`,
      name,
      items: [],
    }));
  }

  function renderStrategyGroups(plan) {
    const grid = document.getElementById("strategyGroupsGrid");
    const meta = document.getElementById("strategyGroupsMeta");
    if (!grid) return;

    const groups = resolveStrategyGroups(plan);
    const totalHits = groups.reduce((acc, g) => acc + ((g.items && g.items.length) || 0), 0);
    if (meta) {
      meta.textContent = `${groups.length} 个策略 · 共命中 ${totalHits} 条`;
    }

    grid.innerHTML = groups
      .map((grp) => {
        const key = String(grp.key || grp.name);
        const items = Array.isArray(grp.items) ? grp.items : [];
        const isExpanded = !!state.expandedStrategyKeys[key];
        const visibleItems = isExpanded ? items : items.slice(0, 5);
        const hasMore = items.length > 5;

        const rowsHtml = items.length
          ? visibleItems
              .map(
                (it, i) => `
                <div data-code="${it.code}" data-name="${it.name}" class="cursor-pointer rounded-xl border border-white/[0.05] bg-ink-950/50 px-2.5 py-2 flex items-center justify-between gap-2 hover:border-emerald-400/35 hover:bg-ink-800/40 transition">
                  <div class="min-w-0">
                    <div class="font-medium text-white truncate"><span class="text-mist-400 text-[10px] mr-0.5">#${i + 1}</span> <span class="font-mono text-[11px] text-signal-accent">${it.code}</span> ${it.name}</div>
                    <div class="text-[10px] text-mist-400 truncate mt-0.5">${it.reason || ""}</div>
                  </div>
                  <div class="text-right font-mono shrink-0">
                    <div class="text-signal-warn text-[11px]">${Number(it.strategy_score ?? it.score ?? 0).toFixed(1)}分</div>
                    <div class="text-mist-200 text-[11px]">${Number(it.price || 0).toFixed(2)}</div>
                  </div>
                </div>
              `
              )
              .join("")
          : `<div class="rounded-xl border border-dashed border-white/10 bg-ink-950/30 px-3 py-6 text-center text-mist-400">暂无符合条件标的</div>`;

        const moreBtnHtml = hasMore
          ? `<button type="button" data-toggle-strategy="${key}" class="mt-2 w-full rounded-xl border border-white/10 bg-white/[0.03] py-1.5 text-[11px] text-signal-accent hover:bg-white/[0.06] transition">${
              isExpanded ? "收起（仅看前 5 只）" : `查看更多（共 ${items.length} 只）`
            }</button>`
          : "";

        return `
          <div class="rounded-2xl border border-white/[0.06] bg-ink-900/50 p-3.5 flex flex-col justify-between">
            <div>
              <div class="flex items-center justify-between gap-2 pb-2.5 mb-2.5 border-b border-white/[0.05]">
                <span class="font-semibold text-white text-sm tracking-tight">${grp.name}</span>
                <span class="rounded-full border border-emerald-500/25 bg-emerald-500/10 px-2 py-0.5 text-[11px] font-mono text-emerald-300">${items.length} 只</span>
              </div>
              <div class="space-y-2">${rowsHtml}</div>
            </div>
            ${moreBtnHtml}
          </div>
        `;
      })
      .join("");

    grid.querySelectorAll("[data-toggle-strategy]").forEach((btn) => {
      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        const k = btn.getAttribute("data-toggle-strategy");
        if (!k) return;
        state.expandedStrategyKeys[k] = !state.expandedStrategyKeys[k];
        renderStrategyGroups(state.plan);
      });
    });
  }

  function buildDayMap(portfolio) {
    const curve = (portfolio && portfolio.equity_curve) || [];
    const trades = (portfolio && (portfolio.all_trades || portfolio.trades)) || [];
    const map = {};

    for (let i = 0; i < curve.length; i++) {
      const pt = curve[i];
      const prevEq =
        i > 0
          ? Number(curve[i - 1].equity || pt.equity)
          : Number((portfolio && (portfolio.init_capital || portfolio.initial_capital)) || pt.equity);
      const curEq = Number(pt.equity || prevEq);
      const dayPct = prevEq > 0 ? (curEq / prevEq - 1) * 100 : 0;
      map[pt.date] = {
        date: pt.date,
        equity: curEq,
        benchmark: Number(pt.benchmark || curEq),
        dayPct,
        trades: [],
      };
    }

    for (const tr of trades) {
      const d = tr.date || tr.exit_date || tr.entry_date;
      if (!d) continue;
      if (!map[d]) {
        map[d] = { date: d, equity: null, benchmark: null, dayPct: 0, trades: [] };
      }
      map[d].trades.push(tr);
    }

    return map;
  }

  function openDayDetailModal(dateStr, dayMap) {
    const modal = document.getElementById("dayDetailModal");
    const labelEl = document.getElementById("modalDateLabel");
    const equityEl = document.getElementById("modalDateEquity");
    const tradesEl = document.getElementById("modalDateTrades");
    if (!modal || !labelEl || !equityEl || !tradesEl) return;

    const info = dateStr && dayMap ? dayMap[dateStr] : null;
    labelEl.textContent = dateStr || "--";

    if (info && info.equity !== null && info.equity !== undefined) {
      equityEl.textContent = `当日总权益 ${fmtMoney(info.equity)}（日变动 ${fmtPct(info.dayPct)}）`;
    } else {
      equityEl.textContent = "当日无净值记录";
    }

    const trades = (info && info.trades) || [];
    if (!trades.length) {
      tradesEl.innerHTML = `<div class="rounded-lg border border-slate-800/80 bg-slate-950/50 px-3 py-4 text-center text-slate-500">该日暂无买卖交割记录</div>`;
    } else {
      tradesEl.innerHTML = trades
        .map((t) => {
          const isBuy = t.side === "buy";
          const sideBadge = isBuy
            ? `<span class="rounded bg-rose-500/20 px-1.5 py-0.5 text-rose-300 font-medium">买入</span>`
            : `<span class="rounded bg-emerald-500/20 px-1.5 py-0.5 text-emerald-300 font-medium">卖出</span>`;
          const pnlHtml =
            !isBuy && t.pnl !== undefined
              ? `<span class="font-mono ${Number(t.pnl) >= 0 ? "text-rose-400" : "text-emerald-400"}">盈亏 ${Number(t.pnl) >= 0 ? "+" : ""}${Number(t.pnl).toFixed(2)}</span>`
              : "";
          return `
            <div data-code="${t.code || ""}" data-name="${t.name || ""}" class="cursor-pointer flex flex-wrap items-center justify-between gap-2 rounded-lg bg-slate-950/70 border border-slate-800 px-3 py-2 hover:border-sky-500/40">
              <div class="flex items-center gap-2">
                ${sideBadge}
                <span class="font-mono font-semibold text-white">${t.code || ""}</span>
                <span class="text-slate-200">${t.name || ""}</span>
                <span class="font-mono text-slate-300">${t.shares || 0}股 @ ${Number(t.price || t.sell_price || t.buy_price || 0).toFixed(2)}</span>
              </div>
              <div class="flex items-center gap-3 text-slate-400">
                <span>${t.reason || ""}</span>
                ${pnlHtml}
              </div>
            </div>
          `;
        })
        .join("");
    }

    modal.classList.remove("hidden");
    modal.classList.add("flex");
  }

  function closeDayDetailModal() {
    const modal = document.getElementById("dayDetailModal");
    if (!modal) return;
    modal.classList.add("hidden");
    modal.classList.remove("flex");
  }

  function renderCalendar() {
    const dayMap = buildDayMap(state.portfolio);
    state.dayMap = dayMap;

    const year = state.viewYear;
    const month = state.viewMonth;

    document.getElementById("calendarMonthLabel").textContent = `${year}年 ${month + 1}月`;

    const firstDay = new Date(year, month, 1);
    const lastDay = new Date(year, month + 1, 0);
    const startWeekday = firstDay.getDay();
    const totalDays = lastDay.getDate();

    const grid = document.getElementById("calendarGrid");
    grid.innerHTML = "";

    for (let i = 0; i < startWeekday; i++) {
      const empty = document.createElement("div");
      empty.className = "rounded-xl bg-ink-950/25 border border-white/[0.03] min-h-[64px] sm:min-h-[78px]";
      grid.appendChild(empty);
    }

    const positions = (state.portfolio && state.portfolio.positions) || [];

    for (let day = 1; day <= totalDays; day++) {
      const mm = String(month + 1).padStart(2, "0");
      const dd = String(day).padStart(2, "0");
      const dateStr = `${year}-${mm}-${dd}`;
      const info = dayMap[dateStr];
      const isSelected = state.selectedDate === dateStr;

      let tagText = "";
      let pctText = "";
      let pctColor = "text-slate-400";
      let borderTint = "";

      if (info) {
        const buys = info.trades.filter((t) => t.side === "buy");
        const sells = info.trades.filter((t) => t.side === "sell");
        if (buys.length > 0 && sells.length > 0) {
          tagText = "换仓调仓";
        } else if (buys.length > 0) {
          tagText = "开盘买入";
        } else if (sells.length > 0) {
          tagText = sells[0].reason ? `卖出·${String(sells[0].reason).slice(0, 4)}` : "平仓卖出";
        } else if (positions.length > 0) {
          tagText = `持仓(${positions.length}只)`;
        } else {
          tagText = "空仓观望";
        }

        pctText = fmtPct(info.dayPct);
        if (info.dayPct > 0.01) {
          pctColor = "text-signal-up";
          borderTint = "border-rose-400/30";
        } else if (info.dayPct < -0.01) {
          pctColor = "text-signal-down";
          borderTint = "border-emerald-400/30";
        }
      }

      const cell = document.createElement("button");
      cell.type = "button";
      cell.className = `cal-day rounded-xl p-1.5 sm:p-2 text-left flex flex-col justify-between ${borderTint} ${isSelected ? "selected" : ""}`;
      cell.innerHTML = `
        <div class="flex items-center justify-between text-[10px] sm:text-xs">
          <span class="font-mono font-semibold text-mist-100">${day}</span>
          ${info && info.trades.length ? `<span class="rounded-full bg-sky-500/15 px-1.5 text-[9px] sm:text-[10px] text-sky-300">${info.trades.length}</span>` : ""}
        </div>
        <div class="text-[9px] sm:text-[11px] text-mist-300 truncate mt-0.5 leading-tight">${tagText}</div>
        <div class="text-[10px] sm:text-[11px] font-mono ${pctColor}">${pctText}</div>
      `;
      cell.addEventListener("click", () => {
        state.selectedDate = dateStr;
        renderCalendar();
        openDayDetailModal(dateStr, state.dayMap);
      });
      grid.appendChild(cell);
    }

    if (!state.selectedDate) {
      const dates = Object.keys(dayMap).sort();
      state.selectedDate = dates.length
        ? dates[dates.length - 1]
        : `${year}-${String(month + 1).padStart(2, "0")}-${String(new Date().getDate()).padStart(2, "0")}`;
    }
  }

  function renderEquityChart(portfolio) {
    const curve = (portfolio && portfolio.equity_curve) || [];
    const labels = curve.map((p) => p.date);
    const eqData = curve.map((p) => Number(p.equity || 100000));
    const bmData = curve.map((p) => Number(p.benchmark || 100000));

    const canvas = document.getElementById("equityChart");
    if (!canvas || !window.Chart) return;
    const ctx = canvas.getContext("2d");
    if (state.chartInstance) {
      state.chartInstance.destroy();
    }
    state.chartInstance = new window.Chart(ctx, {
      type: "line",
      data: {
        labels,
        datasets: [
          {
            label: "策略总资产",
            data: eqData,
            borderColor: "#5eb1ff",
            backgroundColor: "rgba(94, 177, 255, 0.08)",
            borderWidth: 2,
            tension: 0.3,
            fill: true,
            pointRadius: 0,
            pointHoverRadius: 3,
          },
          {
            label: "沪深300基准",
            data: bmData,
            borderColor: "#5c6b82",
            borderWidth: 1.5,
            borderDash: [5, 4],
            tension: 0.3,
            fill: false,
            pointRadius: 0,
            pointHoverRadius: 3,
          },
        ],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        interaction: { mode: "index", intersect: false },
        plugins: {
          legend: {
            labels: { color: "#8b9bb4", boxWidth: 12, font: { size: 11 } },
          },
          tooltip: {
            backgroundColor: "#121826",
            titleColor: "#e8eef8",
            bodyColor: "#e8eef8",
            borderColor: "rgba(255,255,255,0.08)",
            borderWidth: 1,
          },
        },
        scales: {
          x: {
            ticks: { color: "#5c6b82", maxTicksLimit: 8, font: { size: 10 } },
            grid: { color: "rgba(255,255,255,0.04)" },
            border: { color: "rgba(255,255,255,0.06)" },
          },
          y: {
            ticks: { color: "#5c6b82", font: { size: 10 } },
            grid: { color: "rgba(255,255,255,0.04)" },
            border: { color: "rgba(255,255,255,0.06)" },
          },
        },
      },
    });
  }

  async function init() {
    const [portfolio, plan, morning] = await Promise.all([
      fetchJsonSafe("data/portfolio.json"),
      fetchJsonSafe("data/plan.json"),
      fetchJsonSafe("data/morning_check.json"),
    ]);

    state.portfolio = portfolio;
    state.plan = plan;
    state.morning = morning;

    const curve = (portfolio && portfolio.equity_curve) || [];
    if (curve.length > 0) {
      const lastDate = curve[curve.length - 1].date;
      const parts = String(lastDate).split("-");
      if (parts.length === 3) {
        state.viewYear = Number(parts[0]);
        state.viewMonth = Number(parts[1]) - 1;
        state.selectedDate = lastDate;
      }
    }

    renderAnnouncementBanner(plan, morning);
    renderAccountSummary(portfolio, plan);
    renderPlanCandidates(plan);
    renderStrategyGroups(plan);
    renderCalendar();
    renderEquityChart(portfolio);
  }

  document.getElementById("prevMonthBtn")?.addEventListener("click", () => {
    state.viewMonth -= 1;
    if (state.viewMonth < 0) {
      state.viewMonth = 11;
      state.viewYear -= 1;
    }
    renderCalendar();
  });

  document.getElementById("nextMonthBtn")?.addEventListener("click", () => {
    state.viewMonth += 1;
    if (state.viewMonth > 11) {
      state.viewMonth = 0;
      state.viewYear += 1;
    }
    renderCalendar();
  });

  document.getElementById("closeDayModalBtn")?.addEventListener("click", closeDayDetailModal);
  document.getElementById("dayDetailModal")?.addEventListener("click", (e) => {
    if (e.target && e.target.id === "dayDetailModal") {
      closeDayDetailModal();
    }
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      closeDayDetailModal();
    }
  });

  init();
})();