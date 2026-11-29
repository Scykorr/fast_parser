/* Offline trends charts on top of vendored uPlot. */
(function () {
  "use strict";

  var PALETTE = [
    "#7a2424", "#2f5d50", "#3b4f7a", "#8a5a1c", "#5c3d6e",
    "#1f6b6b", "#6b3f2a", "#4a5568", "#9b2c2c", "#276749"
  ];

  function ts(bucket) {
    // Treat YYYY-MM-DD as UTC noon to avoid TZ edge flips.
    return Date.parse(bucket + "T12:00:00Z") / 1000;
  }

  function seriesFrom(points, keys) {
    var xs = points.map(function (p) { return ts(p.bucket); });
    var ys = keys.map(function (key) {
      return points.map(function (p) { return Number((p.values || {})[key] || 0); });
    });
    return { xs: xs, ys: ys };
  }

  function baseOpts(target, series, colors) {
    var width = Math.max(320, target.clientWidth || target.parentElement.clientWidth || 640);
    return {
      width: width,
      height: 240,
      scales: { x: { time: true } },
      axes: [
        { stroke: "#5e584f", grid: { stroke: "#e2d8c8" } },
        { stroke: "#5e584f", grid: { stroke: "#eee6d8" } }
      ],
      legend: { show: true },
      cursor: {
        drag: { x: false, y: false }
      },
      series: [{ label: "дата" }].concat(series.map(function (s, i) {
        return {
          label: s,
          stroke: colors[i % colors.length],
          width: 2,
          fill: hexAlpha(colors[i % colors.length], 0.18)
        };
      }))
    };
  }

  function hexAlpha(hex, a) {
    var h = hex.replace("#", "");
    var r = parseInt(h.slice(0, 2), 16);
    var g = parseInt(h.slice(2, 4), 16);
    var b = parseInt(h.slice(4, 6), 16);
    return "rgba(" + r + "," + g + "," + b + "," + a + ")";
  }

  function mountLine(el, points, keys, labels, feedBase) {
    var Plot = window.uPlot || window.UPlot;
    if (!el) return null;
    if (!Plot) {
      el.innerHTML = "<p class=\"hint\">Библиотека графиков не загрузилась.</p>";
      return null;
    }
    if (!points || !points.length || !keys || !keys.length) {
      el.innerHTML = "<p class=\"hint\">Нет данных за выбранный период.</p>";
      return null;
    }
    el.innerHTML = "";
    var packed = seriesFrom(points, keys);
    var opts = baseOpts(el, labels || keys, PALETTE);
    var data = [packed.xs].concat(packed.ys);
    var plot = new Plot(opts, data, el);
    el.addEventListener("click", function () {
      var idx = plot.cursor && plot.cursor.idx;
      if (idx == null || idx < 0 || idx >= points.length) {
        // Fallback: nearest bucket by click X if cursor idx missing.
        return;
      }
      var bucket = points[idx].bucket;
      var url = feedLink(feedBase, {
        date_from: bucket,
        date_to: bucketEnd(bucket, el.dataset.grain)
      });
      window.location.href = url;
    });
    return plot;
  }

  function bucketEnd(bucket, grain) {
    if (grain === "week") {
      var d = new Date(bucket + "T12:00:00Z");
      d.setUTCDate(d.getUTCDate() + 6);
      return d.toISOString().slice(0, 10);
    }
    return bucket;
  }

  function feedLink(base, extra) {
    var params = new URLSearchParams(base || "");
    Object.keys(extra || {}).forEach(function (k) {
      if (extra[k] != null && extra[k] !== "") params.set(k, extra[k]);
    });
    // Drop paging when drilling into a day.
    params.delete("page");
    params.delete("offset");
    return "/?" + params.toString();
  }

  function renderHeat(table, heat, feedBase, grain) {
    if (!table || !heat || !heat.regions || !heat.regions.length) return;
    var regions = heat.regions;
    var buckets = heat.buckets || [];
    var matrix = heat.matrix || [];
    var max = 1;
    matrix.forEach(function (row) {
      row.forEach(function (v) { if (v > max) max = v; });
    });
    var thead = "<tr><th>Регион</th>" + buckets.map(function (b) {
      return "<th title=\"" + b + "\">" + b.slice(5) + "</th>";
    }).join("") + "</tr>";
    var body = regions.map(function (region, ri) {
      var cells = (matrix[ri] || []).map(function (v, ci) {
        var intensity = v / max;
        var bg = "rgba(122,36,36," + (0.08 + intensity * 0.72).toFixed(2) + ")";
        var bucket = buckets[ci];
        var href = feedLink(feedBase, {
          region: region,
          date_from: bucket,
          date_to: bucketEnd(bucket, grain)
        });
        return "<td style=\"background:" + bg + "\"><a href=\"" + href + "\">" + v + "</a></td>";
      }).join("");
      return "<tr><th>" + region + "</th>" + cells + "</tr>";
    }).join("");
    table.innerHTML = "<thead>" + thead + "</thead><tbody>" + body + "</tbody>";
  }

  function boot() {
    var root = document.getElementById("trends-data");
    if (!root) return;
    var payload = JSON.parse(root.textContent || "{}");
    var feedBase = root.dataset.query || "";
    var grain = payload.grain || "day";

    mountLine(
      document.getElementById("chart-sentiment"),
      payload.by_sentiment,
      ["positive", "neutral", "negative"],
      ["позитив", "нейтрал", "негатив"],
      feedBase
    );
    var chartSentiment = document.getElementById("chart-sentiment");
    if (chartSentiment) chartSentiment.dataset.grain = grain;

    mountLine(
      document.getElementById("chart-risk"),
      payload.by_risk,
      ["possible", "review"],
      ["возможно фейк", "требует проверки"],
      feedBase
    );
    var chartRisk = document.getElementById("chart-risk");
    if (chartRisk) chartRisk.dataset.grain = grain;

    mountLine(
      document.getElementById("chart-injection"),
      payload.by_injection,
      ["injections"],
      ["вбросы"],
      feedBase
    );
    var chartInj = document.getElementById("chart-injection");
    if (chartInj) chartInj.dataset.grain = grain;

    mountLine(
      document.getElementById("chart-events"),
      payload.by_events,
      ["events", "multi_source_events"],
      ["события", "≥2 источников"],
      feedBase
    );
    var chartEv = document.getElementById("chart-events");
    if (chartEv) chartEv.dataset.grain = grain;

    mountLine(
      document.getElementById("chart-category"),
      payload.by_category,
      payload.category_keys || [],
      payload.category_keys || [],
      feedBase
    );
    var chartCat = document.getElementById("chart-category");
    if (chartCat) chartCat.dataset.grain = grain;

    renderHeat(document.getElementById("heat-table"), payload.heat, feedBase, grain);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot);
  } else {
    boot();
  }
})();
