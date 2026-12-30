/**
 * Virtual Pipe Organ — Zero-Dependency Canvas Timeline Chart Renderer
 * - Strict CSP compliant: reads JSON from <script type="application/json"> only
 * - Responsive HiDPI scaling, interactive legend toggles, and hover tooltips
 * - Re-initializes automatically on DOMContentLoaded, vpo:page-loaded, and vpo:navigate
 */
(function () {
  "use strict";

  if (window.__vpoStatsChartsLoaded) {
    return;
  }
  window.__vpoStatsChartsLoaded = true;

  var DEFAULT_COLORS = ["#7c2d36", "#b4833e", "#1f6f50", "#4b5563"];
  var FONT_SANS =
    'system-ui, -apple-system, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif';
  var FONT_MONO =
    'ui-monospace, "SFMono-Regular", Menlo, Monaco, Consolas, monospace';

  var activeCharts = [];

  function parsePayload(canvas) {
    var sourceId = canvas.dataset.sourceId;
    if (!sourceId) return null;
    var el = document.getElementById(sourceId);
    if (!el) return null;
    try {
      var parsed = JSON.parse(el.textContent || "");
      if (Array.isArray(parsed)) {
        return {
          granularity: "day",
          series: [
            { key: "plays", label: "Plays", color: DEFAULT_COLORS[0] },
            { key: "reactions", label: "Reactions", color: DEFAULT_COLORS[1] },
            { key: "comments", label: "Comments", color: DEFAULT_COLORS[2] },
          ],
          buckets: parsed,
        };
      }
      if (parsed && typeof parsed === "object" && Array.isArray(parsed.buckets)) {
        return parsed;
      }
    } catch (_err) {
      return null;
    }
    return null;
  }

  function formatBucketLabel(raw, granularity) {
    if (!raw || typeof raw !== "string") return "";
    if (granularity === "month" || raw.length === 7) {
      return raw;
    }
    // YYYY-MM-DD -> MM-DD for compact axis labels
    if (raw.length === 10 && raw[4] === "-" && raw[7] === "-") {
      return raw.slice(5);
    }
    return raw;
  }

  function computeNiceMax(rawMax) {
    if (rawMax <= 0) return 4;
    if (rawMax <= 4) return 4;
    var magnitude = Math.pow(10, Math.floor(Math.log10(rawMax)));
    var normalized = rawMax / magnitude;
    var nice;
    if (normalized <= 1.2) nice = 1.2;
    else if (normalized <= 1.5) nice = 1.5;
    else if (normalized <= 2) nice = 2;
    else if (normalized <= 3) nice = 3;
    else if (normalized <= 4) nice = 4;
    else if (normalized <= 5) nice = 5;
    else if (normalized <= 8) nice = 8;
    else nice = 10;
    return Math.ceil(nice * magnitude);
  }

  function drawRoundedTopRect(ctx, x, y, w, h, r) {
    if (h <= 0 || w <= 0) return;
    var radius = Math.min(r, w / 2, h);
    ctx.beginPath();
    ctx.moveTo(x, y + h);
    ctx.lineTo(x, y + radius);
    ctx.quadraticCurveTo(x, y, x + radius, y);
    ctx.lineTo(x + w - radius, y);
    ctx.quadraticCurveTo(x + w, y, x + w, y + radius);
    ctx.lineTo(x + w, y + h);
    ctx.closePath();
    ctx.fill();
  }

  function createChart(canvas) {
    var payload = parsePayload(canvas);
    if (!payload) return null;

    var buckets = payload.buckets || [];
    var granularity = payload.granularity || "day";
    var series = (payload.series || []).map(function (s, idx) {
      return {
        key: s.key,
        label: s.label || s.key,
        color: s.color || DEFAULT_COLORS[idx % DEFAULT_COLORS.length],
        visible: true,
      };
    });

    if (series.length === 0) return null;

    var container = canvas.parentElement;
    if (container && getComputedStyle(container).position === "static") {
      container.style.position = "relative";
    }

    // Create or find tooltip inside container
    var tooltip = container ? container.querySelector(".vpo-stats-tooltip") : null;
    if (!tooltip && container) {
      tooltip = document.createElement("div");
      tooltip.className = "vpo-stats-tooltip";
      tooltip.setAttribute("role", "status");
      tooltip.style.position = "absolute";
      tooltip.style.pointerEvents = "none";
      tooltip.style.display = "none";
      tooltip.style.zIndex = "20";
      tooltip.style.background = "#1c1917";
      tooltip.style.color = "#faf8f5";
      tooltip.style.padding = "0.5rem 0.7rem";
      tooltip.style.borderRadius = "8px";
      tooltip.style.fontSize = "0.78rem";
      tooltip.style.lineHeight = "1.45";
      tooltip.style.boxShadow = "0 8px 24px rgba(28, 25, 23, 0.24)";
      tooltip.style.border = "1px solid rgba(180, 131, 62, 0.4)";
      tooltip.style.whiteSpace = "nowrap";
      container.appendChild(tooltip);
    }

    var state = {
      canvas: canvas,
      container: container,
      tooltip: tooltip,
      buckets: buckets,
      granularity: granularity,
      series: series,
      hoverIndex: -1,
      plotRect: { left: 44, top: 16, right: 16, bottom: 34, width: 0, height: 0 },
    };

    // Build interactive legend toggles if a legend host exists
    var legendId = canvas.dataset.legendId;
    var legendEl = legendId ? document.getElementById(legendId) : null;
    if (legendEl) {
      legendEl.textContent = "";
      series.forEach(function (s) {
        var btn = document.createElement("button");
        btn.type = "button";
        btn.className = "vpo-btn vpo-btn-outline vpo-btn-xs";
        btn.setAttribute("aria-pressed", "true");
        btn.style.display = "inline-flex";
        btn.style.alignItems = "center";
        btn.style.gap = "0.4rem";

        var dot = document.createElement("span");
        dot.style.width = "10px";
        dot.style.height = "10px";
        dot.style.borderRadius = "999px";
        dot.style.background = s.color;
        dot.style.display = "inline-block";
        dot.style.flexShrink = "0";

        var txt = document.createElement("span");
        txt.textContent = s.label;

        btn.appendChild(dot);
        btn.appendChild(txt);

        btn.addEventListener("click", function () {
          var visibleCount = series.filter(function (item) {
            return item.visible;
          }).length;
          if (s.visible && visibleCount <= 1) {
            // Keep at least one series visible
            return;
          }
          s.visible = !s.visible;
          btn.setAttribute("aria-pressed", s.visible ? "true" : "false");
          btn.style.opacity = s.visible ? "1" : "0.45";
          renderChart(state);
        });

        legendEl.appendChild(btn);
      });
    }

    function updateTooltip(clientX, clientY) {
      if (!state.tooltip || !state.container || state.buckets.length === 0) return;
      var rect = canvas.getBoundingClientRect();
      var x = clientX - rect.left;
      var plot = state.plotRect;
      if (x < plot.left || x > plot.left + plot.width) {
        if (state.hoverIndex !== -1) {
          state.hoverIndex = -1;
          state.tooltip.style.display = "none";
          renderChart(state);
        }
        return;
      }

      var ratio = (x - plot.left) / Math.max(plot.width, 1);
      var idx = Math.floor(ratio * state.buckets.length);
      if (idx < 0) idx = 0;
      if (idx >= state.buckets.length) idx = state.buckets.length - 1;

      if (state.hoverIndex !== idx) {
        state.hoverIndex = idx;
        renderChart(state);
      }

      var bucket = state.buckets[idx];
      state.tooltip.textContent = "";

      var header = document.createElement("div");
      header.style.fontWeight = "700";
      header.style.fontFamily = FONT_MONO;
      header.style.marginBottom = "0.25rem";
      header.style.color = "#e8c78f";
      header.textContent = String(bucket.bucket || "");
      state.tooltip.appendChild(header);

      state.series.forEach(function (s) {
        if (!s.visible) return;
        var row = document.createElement("div");
        row.style.display = "flex";
        row.style.alignItems = "center";
        row.style.justifyContent = "space-between";
        row.style.gap = "0.85rem";

        var left = document.createElement("span");
        left.style.display = "inline-flex";
        left.style.alignItems = "center";
        left.style.gap = "0.35rem";

        var swatch = document.createElement("span");
        swatch.style.width = "8px";
        swatch.style.height = "8px";
        swatch.style.borderRadius = "999px";
        swatch.style.background = s.color;
        swatch.style.display = "inline-block";

        var labelSpan = document.createElement("span");
        labelSpan.textContent = s.label;

        left.appendChild(swatch);
        left.appendChild(labelSpan);

        var valSpan = document.createElement("strong");
        valSpan.style.fontFamily = FONT_MONO;
        valSpan.textContent = String(Number(bucket[s.key]) || 0);

        row.appendChild(left);
        row.appendChild(valSpan);
        state.tooltip.appendChild(row);
      });

      state.tooltip.style.display = "block";
      var containerRect = state.container.getBoundingClientRect();
      var tipW = state.tooltip.offsetWidth || 150;
      var tipH = state.tooltip.offsetHeight || 72;
      var localX = clientX - containerRect.left;
      var localY = clientY - containerRect.top;

      var leftPos = localX + 14;
      if (leftPos + tipW > containerRect.width - 8) {
        leftPos = Math.max(8, localX - tipW - 14);
      }
      var topPos = Math.max(8, localY - tipH - 12);
      if (topPos < 8) {
        topPos = Math.min(containerRect.height - tipH - 8, localY + 14);
      }
      state.tooltip.style.left = leftPos + "px";
      state.tooltip.style.top = topPos + "px";
    }

    canvas.addEventListener("mousemove", function (e) {
      updateTooltip(e.clientX, e.clientY);
    });

    canvas.addEventListener(
      "touchstart",
      function (e) {
        if (e.touches && e.touches.length > 0) {
          updateTooltip(e.touches[0].clientX, e.touches[0].clientY);
        }
      },
      { passive: true }
    );

    canvas.addEventListener("mouseleave", function () {
      if (state.hoverIndex !== -1) {
        state.hoverIndex = -1;
        renderChart(state);
      }
      if (state.tooltip) {
        state.tooltip.style.display = "none";
      }
    });

    renderChart(state);
    return state;
  }

  function renderChart(state) {
    var canvas = state.canvas;
    if (!canvas || !document.body.contains(canvas)) return;

    var rect = canvas.getBoundingClientRect();
    var cssWidth = Math.max(260, Math.floor(rect.width || canvas.parentElement.clientWidth || 640));
    var cssHeight = parseInt(canvas.dataset.height || "270", 10) || 270;
    var dpr = Math.min(window.devicePixelRatio || 1, 2);

    if (canvas.width !== Math.floor(cssWidth * dpr) || canvas.height !== Math.floor(cssHeight * dpr)) {
      canvas.width = Math.floor(cssWidth * dpr);
      canvas.height = Math.floor(cssHeight * dpr);
    }
    canvas.style.height = cssHeight + "px";

    var ctx = canvas.getContext("2d");
    if (!ctx) return;

    ctx.save();
    ctx.scale(dpr, dpr);
    ctx.clearRect(0, 0, cssWidth, cssHeight);

    var visibleSeries = state.series.filter(function (s) {
      return s.visible;
    });
    var buckets = state.buckets;

    var padLeft = 44;
    var padRight = 16;
    var padTop = 18;
    var padBottom = 34;
    var plotW = Math.max(10, cssWidth - padLeft - padRight);
    var plotH = Math.max(10, cssHeight - padTop - padBottom);
    state.plotRect = {
      left: padLeft,
      top: padTop,
      right: padRight,
      bottom: padBottom,
      width: plotW,
      height: plotH,
    };

    // Determine Y scale maximum across visible series
    var maxVal = 0;
    for (var i = 0; i < buckets.length; i++) {
      for (var j = 0; j < visibleSeries.length; j++) {
        var v = Number(buckets[i][visibleSeries[j].key]) || 0;
        if (v > maxVal) maxVal = v;
      }
    }
    var yMax = computeNiceMax(maxVal);
    var ySteps = 4;

    // Horizontal grid lines & Y labels
    ctx.font = "11px " + FONT_MONO;
    ctx.textAlign = "right";
    ctx.textBaseline = "middle";
    for (var step = 0; step <= ySteps; step++) {
      var val = Math.round((yMax / ySteps) * step);
      var yPos = padTop + plotH - (step / ySteps) * plotH;

      ctx.strokeStyle = step === 0 ? "#d4cbc0" : "#ece6dc";
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(padLeft, Math.round(yPos) + 0.5);
      ctx.lineTo(padLeft + plotW, Math.round(yPos) + 0.5);
      ctx.stroke();

      ctx.fillStyle = "#78716c";
      ctx.fillText(String(val), padLeft - 8, yPos);
    }

    var n = buckets.length;
    if (n === 0) {
      ctx.restore();
      return;
    }

    var slotW = plotW / n;

    // Highlight hovered bucket column
    if (state.hoverIndex >= 0 && state.hoverIndex < n) {
      var hx = padLeft + state.hoverIndex * slotW;
      ctx.fillStyle = "rgba(180, 131, 62, 0.11)";
      ctx.fillRect(hx, padTop, slotW, plotH);
    }

    // Decide grouped bars (<= 35 buckets) vs smooth multi-series lines + area (> 35 buckets)
    var useBars = n <= 35;

    if (useBars) {
      var sCount = visibleSeries.length;
      var groupGap = Math.max(2, Math.min(8, slotW * 0.22));
      var usableGroupW = Math.max(3, slotW - groupGap);
      var barGap = sCount > 1 ? Math.min(3, usableGroupW * 0.08) : 0;
      var barW = Math.max(2, (usableGroupW - barGap * (sCount - 1)) / sCount);

      for (var bi = 0; bi < n; bi++) {
        var groupStartX = padLeft + bi * slotW + (slotW - (barW * sCount + barGap * (sCount - 1))) / 2;
        for (var si = 0; si < sCount; si++) {
          var ser = visibleSeries[si];
          var num = Number(buckets[bi][ser.key]) || 0;
          if (num <= 0) continue;
          var barH = Math.max(2, (num / yMax) * plotH);
          var bx = groupStartX + si * (barW + barGap);
          var by = padTop + plotH - barH;
          ctx.fillStyle = ser.color;
          drawRoundedTopRect(ctx, bx, by, barW, barH, 3);
        }
      }
    } else {
      // Multi-series line chart with translucent area fill for 90d / long timelines
      for (var li = visibleSeries.length - 1; li >= 0; li--) {
        var lineSer = visibleSeries[li];
        ctx.beginPath();
        for (var pi = 0; pi < n; pi++) {
          var px = padLeft + (pi + 0.5) * slotW;
          var pVal = Number(buckets[pi][lineSer.key]) || 0;
          var py = padTop + plotH - (pVal / yMax) * plotH;
          if (pi === 0) ctx.moveTo(px, py);
          else ctx.lineTo(px, py);
        }
        ctx.strokeStyle = lineSer.color;
        ctx.lineWidth = 2;
        ctx.lineJoin = "round";
        ctx.lineCap = "round";
        ctx.stroke();

        // Subtle area fill beneath primary series
        if (li === 0) {
          ctx.lineTo(padLeft + (n - 0.5) * slotW, padTop + plotH);
          ctx.lineTo(padLeft + 0.5 * slotW, padTop + plotH);
          ctx.closePath();
          ctx.fillStyle = "rgba(124, 45, 54, 0.09)";
          ctx.fill();
        }
      }

      // Hover focus points
      if (state.hoverIndex >= 0 && state.hoverIndex < n) {
        var focusX = padLeft + (state.hoverIndex + 0.5) * slotW;
        visibleSeries.forEach(function (lineSer) {
          var fv = Number(buckets[state.hoverIndex][lineSer.key]) || 0;
          var fy = padTop + plotH - (fv / yMax) * plotH;
          ctx.beginPath();
          ctx.arc(focusX, fy, 4, 0, Math.PI * 2);
          ctx.fillStyle = lineSer.color;
          ctx.fill();
          ctx.strokeStyle = "#ffffff";
          ctx.lineWidth = 1.5;
          ctx.stroke();
        });
      }
    }

    // X-axis tick labels with smart thinning
    var maxLabels = Math.max(2, Math.floor(plotW / 68));
    var stride = Math.max(1, Math.ceil(n / maxLabels));
    ctx.fillStyle = "#57534e";
    ctx.font = "11px " + FONT_SANS;
    ctx.textAlign = "center";
    ctx.textBaseline = "top";

    for (var xi = 0; xi < n; xi += stride) {
      var lx = padLeft + (xi + 0.5) * slotW;
      var label = formatBucketLabel(buckets[xi].bucket, state.granularity);
      ctx.fillText(label, lx, padTop + plotH + 10);
    }
    // Always show the final bucket label if spaced sufficiently from the last drawn label
    var lastDrawn = Math.floor((n - 1) / stride) * stride;
    if (n > 1 && n - 1 - lastDrawn >= Math.max(1, Math.floor(stride * 0.6))) {
      var endX = padLeft + (n - 0.5) * slotW;
      ctx.textAlign = "right";
      ctx.fillText(
        formatBucketLabel(buckets[n - 1].bucket, state.granularity),
        Math.min(cssWidth - 4, endX + 12),
        padTop + plotH + 10
      );
    }

    ctx.restore();
  }

  function initAllCharts() {
    activeCharts = activeCharts.filter(function (st) {
      return st && st.canvas && document.body.contains(st.canvas);
    });

    var canvases = document.querySelectorAll("canvas.vpo-stats-canvas");
    canvases.forEach(function (canvas) {
      if (canvas.dataset.vpoChartInit === "1") return;
      canvas.dataset.vpoChartInit = "1";
      var chartState = createChart(canvas);
      if (chartState) {
        activeCharts.push(chartState);
      }
    });
  }

  var resizeTimer = null;
  window.addEventListener("resize", function () {
    if (resizeTimer) window.clearTimeout(resizeTimer);
    resizeTimer = window.setTimeout(function () {
      activeCharts.forEach(renderChart);
    }, 100);
  });

  document.addEventListener("DOMContentLoaded", initAllCharts);
  document.addEventListener("vpo:page-loaded", initAllCharts);
  document.addEventListener("vpo:navigate", initAllCharts);

  window.VPOStatsCharts = {
    initAll: initAllCharts,
  };

  if (document.readyState !== "loading") {
    initAllCharts();
  }
})();
