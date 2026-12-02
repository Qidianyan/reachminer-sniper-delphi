(function () {
  "use strict";

  const PALETTE = {
    inkBlack: "#141413",
    obsidian: "#1c1917",
    tungsten: "#2e2a27",
    amber: "#d97706",
    amberBright: "#f59e0b",
    amberFill: "rgba(217, 119, 6, 0.13)",
    signalGreen: "#16a34a",
    parchment: "#f5f2eb",
    stone: "#a8a29e",
    crimson: "#dc2626",
  };

  let currentSnapshot = null;
  let activeMarketFilter = "all";

  function escapeHtml(raw) {
    return String(raw ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function shortAddr(addr) {
    if (!addr || addr.length < 12) return addr || "--";
    return addr.slice(0, 8) + "..." + addr.slice(-6);
  }

  async function loadDashboardData() {
    try {
      const resp = await fetch("/api/dashboard", { cache: "no-store" });
      if (resp.ok) {
        const liveData = await resp.json();
        return { data: liveData, viaApi: true };
      }
    } catch (_err) {
      // Fallback seamlessly to SQLite-exported snapshot when opened via file://
    }
    if (window.__REACHMINER_LEDGER_SNAPSHOT__) {
      return { data: window.__REACHMINER_LEDGER_SNAPSHOT__, viaApi: false };
    }
    throw new Error("No ledger data available");
  }

  function renderTopKpis(data, viaApi) {
    const wg = data.wallet_guard || {};
    const qual = data.qualification || {};
    const totals = data.totals || {};
    const limits = data.account_limits || {};
    const statusMode = data.telemetry_status || "LIVE_MAINNET_DRY_RUN_VERIFIED";

    const connText = document.getElementById("ledger-source-text");
    connText.textContent =
      statusMode === "LIVE_SUBMITTED_TELEMETRY"
        ? (viaApi ? "LIVE MAINNET TELEMETRY (API)" : "LIVE MAINNET TELEMETRY (SNAPSHOT)")
        : "LIVE MAINNET DRY-RUN VERIFIED (PRE-SUBMISSION)";

    const lockEl = document.getElementById("wallet-lock-badge");
    const cfgLabel = wg.is_live_configured ? "PROFILE LOCKED" : "DRY-RUN LOCAL (AWAITING DELPHI_PROFILE_WALLET)";
    const extSuffix = wg.separate_external_signer && wg.external_wallet
      ? " | EXT EOA: " + shortAddr(wg.external_wallet)
      : "";
    lockEl.textContent =
      cfgLabel + ": " + shortAddr(wg.canonical_wallet) + extSuffix;

    const mCount = qual.distinct_judged_markets || 0;
    const sCount = qual.total_judged_submissions || 0;
    document.getElementById("kpi-qualification").textContent =
      sCount + " Live / " + mCount + " Mkts";

    const pct = Math.min(
      100,
      Math.round(
        Math.min(mCount / (qual.min_markets_required || 3), 1) * 50 +
          Math.min(sCount / (qual.min_judged_required || 10), 1) * 50
      )
    );
    document.getElementById("kpi-qual-bar").style.width = pct + "%";
    document.getElementById("kpi-qual-sub").textContent = qual.is_qualified
      ? "QUALIFIED FOR DORAHACKS PRIZE POOL (>=3 Mkts, >=10 Judged)"
      : "Dry-Run Ready: " +
        (qual.dry_run_ready_packets || 0) +
        " packets across " +
        (qual.dry_run_ready_markets || 0) +
        " real open markets (Awaiting API Key)";

    document.getElementById("kpi-total-usdc").textContent =
      "$" + Number(totals.combined_usdc || 0).toFixed(2) + " USDC";
    document.getElementById("kpi-usdc-breakdown").textContent =
      "Live Stage-1: $" +
      Number(totals.stage1_reward_usdc || 0).toFixed(2) +
      " + Settlement: $" +
      Number(totals.stage2_settlement_usdc || 0).toFixed(2);

    const liveSubs = Number(totals.live_submitted_count || 0);
    const dryReady = Number(totals.dry_run_ready_count || 0);
    document.getElementById("kpi-acceptance-rate").textContent =
      liveSubs > 0 ? liveSubs + " LIVE" : dryReady + " DRY-RUN READY";
    document.getElementById("kpi-blocked-sub").textContent =
      (totals.blocked_bad_shots || 0) +
      " Invalid/Duplicate/Netting Shots Blocked";

    const tier = String(limits.standing_tier || "standard").toUpperCase();
    const perMkt = limits.submissions_per_market ?? 3;
    document.getElementById("kpi-standing-tier").textContent =
      tier + " (" + perMkt + "/Mkt)";
    document.getElementById("kpi-standing-sub").textContent =
      "Hourly Left: " +
      (limits.submits_left_this_hour ?? 12) +
      "/" +
      (limits.submits_per_hour ?? 12) +
      " | 24h Dup Refunds: " +
      (limits.duplicate_refunds_24h ?? 0) +
      "/10";
  }

  function renderMagazineHtml(bulletsUsed, maxBullets, eligible, lockedDir) {
    const slots = [];
    const cap = Math.max(1, maxBullets || 3);
    for (let i = 1; i <= cap; i++) {
      if (!eligible) {
        slots.push('<span class="bullet-slot locked">LOCK</span>');
      } else if (i <= bulletsUsed) {
        slots.push('<span class="bullet-slot fired">#' + i + " PKT</span>");
      } else {
        slots.push('<span class="bullet-slot armed">#' + i + " RDY</span>");
      }
    }
    const rem = Math.max(0, cap - bulletsUsed);
    const dirLabel =
      lockedDir === 1 ? " | Side: YES" : lockedDir === -1 ? " | Side: NO" : "";
    const caption = eligible
      ? rem + "/" + cap + " Slots Free" + dirLabel
      : "0 Allocated (Filtered)";
    return (
      '<div class="magazine-box">' +
      '<div class="magazine-slots">' +
      slots.join("") +
      "</div>" +
      '<span class="magazine-caption">' +
      escapeHtml(caption) +
      "</span>" +
      "</div>"
    );
  }

  function renderMarketFunnel(data) {
    const container = document.getElementById("market-list-container");
    const quotaMap = new Map();
    (data.markets || []).forEach((m) => quotaMap.set(m.market_id, m));
    const defaultCap = (data.account_limits && data.account_limits.submissions_per_market) || 3;

    const rankings =
      data.market_rankings && data.market_rankings.length > 0
        ? data.market_rankings
        : [];

    const filtered = rankings.filter((r) => {
      if (activeMarketFilter === "eligible") return r.eligible;
      if (activeMarketFilter === "rejected") return !r.eligible;
      return true;
    });

    container.innerHTML = filtered
      .map((entry) => {
        const qState = quotaMap.get(entry.market_id);
        const used = qState ? qState.bullets_used : 0;
        const cap = qState ? qState.max_bullets : defaultCap;
        const lockedDir = qState ? qState.locked_direction : null;
        const currP = qState ? qState.current_probability : entry.prior_p;
        const sweetBadge = entry.in_entropy_sweet_spot
          ? '<span class="meta-tag meta-sweet">SWEET SPOT H=' +
            Number(entry.shannon_entropy_bits).toFixed(2) +
            "b</span>"
          : '<span class="meta-tag">H=' +
            Number(entry.shannon_entropy_bits).toFixed(2) +
            "b</span>";
        const statusTag = entry.eligible
          ? '<span class="meta-tag">Score: ' +
            Number(entry.priority_score).toFixed(2) +
            "</span>"
          : '<span class="pill-badge pill-crimson">' +
            escapeHtml(entry.rejection_reason) +
            "</span>";

        return (
          '<div class="market-row ' +
          (entry.eligible ? "" : "ineligible") +
          '">' +
          "<div>" +
          '<div class="market-question">' +
          escapeHtml(entry.question) +
          "</div>" +
          '<div class="market-meta">' +
          '<span class="meta-tag">' +
          escapeHtml(shortAddr(entry.market_id)) +
          "</span>" +
          '<span class="meta-tag">' +
          escapeHtml(entry.category) +
          "</span>" +
          '<span class="meta-tag">Cutoff: ' +
          escapeHtml(entry.evidence_cutoff_at_utc || entry.resolution_time_utc) +
          "</span>" +
          '<span class="meta-tag">Odds YES: ' +
          (Number(currP) * 100).toFixed(1) +
          "%</span>" +
          sweetBadge +
          statusTag +
          "</div>" +
          "</div>" +
          renderMagazineHtml(used, cap, entry.eligible, lockedDir) +
          "</div>"
        );
      })
      .join("");
  }

  function renderLmsrSvgChart(data) {
    const points = data.lmsr_curve || [];
    const container = document.getElementById("lmsr-svg-container");
    if (points.length === 0) {
      container.textContent = "No LMSR curve data.";
      return;
    }

    const width = 520;
    const height = 270;
    const padL = 44;
    const padR = 20;
    const padT = 18;
    const padB = 34;
    const plotW = width - padL - padR;
    const plotH = height - padT - padB;

    const maxPayoff = Math.max(
      ...points.map((pt) => Number(pt.expected_payoff_usdc)),
      1.0
    );

    const xOfP = (p) => padL + ((p - 0.05) / 0.9) * plotW;
    const yOfPayoff = (val) => padT + plotH - (val / (maxPayoff * 1.12)) * plotH;
    const yOfEntropy = (h) => padT + plotH - h * plotH * 0.88;

    const payoffPath = points
      .map(
        (pt, idx) =>
          (idx === 0 ? "M" : "L") +
          xOfP(pt.p).toFixed(1) +
          "," +
          yOfPayoff(pt.expected_payoff_usdc).toFixed(1)
      )
      .join(" ");

    const entropyPath = points
      .map(
        (pt, idx) =>
          (idx === 0 ? "M" : "L") +
          xOfP(pt.p).toFixed(1) +
          "," +
          yOfEntropy(pt.entropy_bits).toFixed(1)
      )
      .join(" ");

    const sweetX1 = xOfP(0.2);
    const sweetX2 = xOfP(0.8);

    const activeDots = (data.markets || [])
      .slice(0, 20)
      .map((m) => {
        const cx = xOfP(Math.min(Math.max(m.current_probability, 0.05), 0.95));
        const h =
          -(
            m.current_probability * Math.log2(m.current_probability) +
            (1 - m.current_probability) * Math.log2(1 - m.current_probability)
          ) || 0.5;
        const cy = yOfEntropy(h);
        return (
          '<circle cx="' +
          cx.toFixed(1) +
          '" cy="' +
          cy.toFixed(1) +
          '" r="4.5" fill="' +
          PALETTE.signalGreen +
          '" stroke="' +
          PALETTE.inkBlack +
          '" stroke-width="1.3" />'
        );
      })
      .join("");

    container.innerHTML =
      '<svg viewBox="0 0 ' +
      width +
      " " +
      height +
      '" width="100%" height="260" role="img" aria-label="LMSR Information Gain Curve">' +
      '<rect x="' +
      sweetX1.toFixed(1) +
      '" y="' +
      padT +
      '" width="' +
      (sweetX2 - sweetX1).toFixed(1) +
      '" height="' +
      plotH +
      '" fill="' +
      PALETTE.amberFill +
      '" />' +
      '<line x1="' +
      padL +
      '" y1="' +
      (padT + plotH) +
      '" x2="' +
      (width - padR) +
      '" y2="' +
      (padT + plotH) +
      '" stroke="' +
      PALETTE.tungsten +
      '" stroke-width="1" />' +
      '<line x1="' +
      sweetX1.toFixed(1) +
      '" y1="' +
      padT +
      '" x2="' +
      sweetX1.toFixed(1) +
      '" y2="' +
      (padT + plotH) +
      '" stroke="' +
      PALETTE.amber +
      '" stroke-dasharray="3 3" stroke-width="1" />' +
      '<line x1="' +
      sweetX2.toFixed(1) +
      '" y1="' +
      padT +
      '" x2="' +
      sweetX2.toFixed(1) +
      '" y2="' +
      (padT + plotH) +
      '" stroke="' +
      PALETTE.amber +
      '" stroke-dasharray="3 3" stroke-width="1" />' +
      '<path d="' +
      entropyPath +
      '" fill="none" stroke="' +
      PALETTE.parchment +
      '" stroke-width="1.6" stroke-dasharray="4 3" opacity="0.7" />' +
      '<path d="' +
      payoffPath +
      '" fill="none" stroke="' +
      PALETTE.amber +
      '" stroke-width="2.6" />' +
      activeDots +
      '<text x="' +
      ((sweetX1 + sweetX2) / 2).toFixed(1) +
      '" y="' +
      (padT + 14) +
      '" text-anchor="middle" fill="' +
      PALETTE.amberBright +
      '" font-size="10" font-family="monospace">SWEET SPOT (20% - 80% ODDS)</text>' +
      '<text x="' +
      xOfP(0.05).toFixed(1) +
      '" y="' +
      (height - 10) +
      '" fill="' +
      PALETTE.stone +
      '" font-size="10" font-family="monospace">p=0.05</text>' +
      '<text x="' +
      xOfP(0.5).toFixed(1) +
      '" y="' +
      (height - 10) +
      '" text-anchor="middle" fill="' +
      PALETTE.stone +
      '" font-size="10" font-family="monospace">p=0.50 (Max Entropy 1.0b)</text>' +
      '<text x="' +
      xOfP(0.95).toFixed(1) +
      '" y="' +
      (height - 10) +
      '" text-anchor="end" fill="' +
      PALETTE.stone +
      '" font-size="10" font-family="monospace">p=0.95</text>' +
      "</svg>";
  }

  function renderEvidencePackets(data) {
    const subs = data.submissions || [];
    const container = document.getElementById("packet-list-container");
    if (subs.length === 0) {
      container.innerHTML =
        '<div class="blocked-item">No packets recorded yet. Run PYTHONPATH=code python3 -m reach_miner to probe live markets.</div>';
      return;
    }
    container.innerHTML = subs
      .map((sub) => {
        const sideLabel = Number(sub.direction) >= 0 ? "YES" : "NO";
        const attHtml = (sub.attachments || [])
          .map(
            (a) =>
              '<span class="attachment-chip">' +
              escapeHtml(a.filename) +
              " · sha256:" +
              escapeHtml(String(a.sha256_hex).slice(0, 10)) +
              " (" +
              a.size_bytes +
              "B)</span>"
          )
          .join("");
        const modeTag = sub.execution_mode === "live_mainnet" ? "LIVE" : "DRY-RUN";

        return (
          '<article class="packet-card">' +
          '<div class="packet-top">' +
          "<div>" +
          '<span class="pill-badge pill-green">' +
          escapeHtml(sub.verdict) +
          " · " +
          modeTag +
          " · SLOT " +
          sub.bullet_slot +
          "</span> " +
          '<span class="meta-tag">' +
          escapeHtml(shortAddr(sub.market_id)) +
          "</span> " +
          '<span class="meta-tag">Items: ' +
          (sub.total_items || 3) +
          "/3 · Side: " +
          sideLabel +
          " · Odds: " +
          (sub.p_before * 100).toFixed(1) +
          "% (Est: " +
          (sub.shadow_p_after * 100).toFixed(1) +
          "%)</span>" +
          "</div>" +
          '<div class="pill-badge pill-amber">$' +
          (sub.stage1_reward_usdc + sub.stage2_settlement_usdc).toFixed(2) +
          " USDC · " +
          sub.api_latency_ms +
          "ms</div>" +
          "</div>" +
          '<div class="packet-note">' +
          escapeHtml(sub.explanatory_note) +
          "</div>" +
          '<div class="attachment-strip">' +
          attHtml +
          "</div>" +
          "</article>"
        );
      })
      .join("");
  }

  function renderBlockedAttempts(data) {
    const blocked = data.blocked_attempts || [];
    const container = document.getElementById("blocked-list-container");
    if (blocked.length === 0) {
      container.innerHTML =
        '<div class="blocked-item">0 wasteful or invalid attempts encountered in this live dry-run cycle. Guardrails active (CiteCheck boundary, Yes/No netting, standing quota, anti-inducement).</div>';
      return;
    }
    container.innerHTML = blocked
      .map(
        (b) =>
          '<div class="blocked-item">' +
          "<div><strong>" +
          escapeHtml(b.signal_id) +
          "</strong> · " +
          escapeHtml(shortAddr(b.market_id)) +
          " · " +
          escapeHtml(b.attempted_at_utc) +
          "</div>" +
          '<div class="blocked-reason">BLOCKED -> ' +
          escapeHtml(b.rejection_reason) +
          "</div>" +
          "</div>"
      )
      .join("");
  }

  function bindFilterTabs() {
    const buttons = document.querySelectorAll(".tab-btn");
    buttons.forEach((btn) => {
      btn.addEventListener("click", () => {
        buttons.forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        activeMarketFilter = btn.getAttribute("data-filter") || "all";
        if (currentSnapshot) {
          renderMarketFunnel(currentSnapshot);
        }
      });
    });
  }

  async function init() {
    bindFilterTabs();
    const res = await loadDashboardData();
    currentSnapshot = res.data;
    renderTopKpis(currentSnapshot, res.viaApi);
    renderMarketFunnel(currentSnapshot);
    renderLmsrSvgChart(currentSnapshot);
    renderEvidencePackets(currentSnapshot);
    renderBlockedAttempts(currentSnapshot);
  }

  init();
})();
