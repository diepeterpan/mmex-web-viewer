(function () {
  "use strict";
  if (window.__mmexSnapshotListenerAttached) return;
  window.__mmexSnapshotListenerAttached = true;

  function isVisibleElement(el) {
    if (!el) return false;
    var cs = window.getComputedStyle(el);
    if (!cs || cs.display === "none" || cs.visibility === "hidden" || cs.opacity === "0") {
      return false;
    }
    var r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  }

  function svgToPngDataUrl(svgString, width, height) {
    return new Promise(function (resolve, reject) {
      var canvas = document.createElement("canvas");
      canvas.width = Math.max(1, Math.round(width));
      canvas.height = Math.max(1, Math.round(height));
      var ctx = canvas.getContext("2d");
      if (!ctx) {
        reject(new Error("Canvas 2D context unavailable"));
        return;
      }
      var img = new Image();
      img.onload = function () {
        try {
          ctx.drawImage(img, 0, 0, canvas.width, canvas.height);
          resolve(canvas.toDataURL("image/png"));
        } catch (err) {
          reject(err);
        }
      };
      img.onerror = function () {
        reject(new Error("Failed to load serialized SVG image"));
      };
      img.src = "data:image/svg+xml;charset=utf-8," + encodeURIComponent(svgString);
    });
  }

  function inlineSvgTextStyles(origSvg, cloneSvg) {
    var origNodes = origSvg.querySelectorAll("text, tspan");
    var cloneNodes = cloneSvg.querySelectorAll("text, tspan");
    for (var i = 0; i < origNodes.length && i < cloneNodes.length; i++) {
      var cs = window.getComputedStyle(origNodes[i]);
      if (!cs) continue;
      if (cs.fontFamily && !cloneNodes[i].getAttribute("font-family")) {
        cloneNodes[i].style.fontFamily = cs.fontFamily;
      }
      if (cs.fontSize && !cloneNodes[i].getAttribute("font-size")) {
        cloneNodes[i].style.fontSize = cs.fontSize;
      }
      if (cs.fontWeight) {
        cloneNodes[i].style.fontWeight = cs.fontWeight;
      }
      if (cs.fill && !cloneNodes[i].getAttribute("fill")) {
        cloneNodes[i].style.fill = cs.fill;
      }
    }
  }

  function prepareSvgClone(origSvg, width, height, opts) {
    var clone = origSvg.cloneNode(true);
    clone.setAttribute("xmlns", "http://www.w3.org/2000/svg");
    clone.setAttribute("xmlns:xlink", "http://www.w3.org/1999/xlink");
    clone.setAttribute("width", String(width));
    clone.setAttribute("height", String(height));
    if (!clone.getAttribute("viewBox")) {
      var vbW = origSvg.getAttribute("width") || width;
      var vbH = origSvg.getAttribute("height") || height;
      var numW = parseFloat(vbW) || width;
      var numH = parseFloat(vbH) || height;
      clone.setAttribute("viewBox", "0 0 " + numW + " " + numH);
    }
    if (opts && opts.stripSelectors) {
      opts.stripSelectors.forEach(function (sel) {
        clone.querySelectorAll(sel).forEach(function (n) {
          n.remove();
        });
      });
    }
    if (opts && opts.stripForeignObject) {
      clone.querySelectorAll("foreignObject").forEach(function (fo) {
        fo.remove();
      });
    }
    inlineSvgTextStyles(origSvg, clone);
    return new XMLSerializer().serializeToString(clone);
  }

  function drawApexLegendFallback(ctx, apexWrap, wrapRect) {
    var seriesItems = apexWrap.querySelectorAll(".apexcharts-legend-series");
    seriesItems.forEach(function (item) {
      if (!isVisibleElement(item)) return;
      var marker = item.querySelector(".apexcharts-legend-marker");
      var textEl = item.querySelector(".apexcharts-legend-text");
      if (marker) {
        var mr = marker.getBoundingClientRect();
        var mcs = window.getComputedStyle(marker);
        var mx = mr.left - wrapRect.left;
        var my = mr.top - wrapRect.top;
        var mw = Math.max(4, mr.width);
        var mh = Math.max(4, mr.height);
        ctx.save();
        ctx.fillStyle = mcs.backgroundColor || mcs.color || "#008FFB";
        var br = parseFloat(mcs.borderRadius) || 0;
        if (br >= Math.min(mw, mh) / 2 - 1) {
          ctx.beginPath();
          ctx.arc(mx + mw / 2, my + mh / 2, Math.min(mw, mh) / 2, 0, Math.PI * 2);
          ctx.fill();
        } else {
          ctx.fillRect(mx, my, mw, mh);
        }
        ctx.restore();
      }
      if (textEl) {
        var tr = textEl.getBoundingClientRect();
        var tcs = window.getComputedStyle(textEl);
        var txt = (textEl.textContent || "").replace(/\s+/g, " ").trim();
        if (txt) {
          ctx.save();
          ctx.fillStyle = tcs.color || "#373d3f";
          ctx.font = (tcs.fontWeight || "400") + " " + (tcs.fontSize || "12px") + " " + (tcs.fontFamily || "sans-serif");
          ctx.textBaseline = "middle";
          ctx.fillText(txt, tr.left - wrapRect.left, tr.top - wrapRect.top + tr.height / 2);
          ctx.restore();
        }
      }
    });
  }

  function findBackgroundColor(el) {
    var cur = el;
    while (cur && cur.nodeType === 1) {
      var bg = window.getComputedStyle(cur).backgroundColor;
      if (bg && bg !== "rgba(0, 0, 0, 0)" && bg !== "transparent") {
        return bg;
      }
      cur = cur.parentElement;
    }
    return "#ffffff";
  }

  async function captureApexChart(apexWrap) {
    var rect = apexWrap.getBoundingClientRect();
    var w = Math.max(1, Math.round(rect.width));
    var h = Math.max(1, Math.round(rect.height));
    var svg = apexWrap.querySelector("svg.apexcharts-svg");
    if (!svg) return null;

    var stripSelectors = [
      ".apexcharts-xcrosshairs",
      ".apexcharts-ycrosshairs",
      ".apexcharts-zoom-rect",
      ".apexcharts-selection-rect",
      ".apexcharts-tooltip",
      ".apexcharts-xaxistooltip",
      ".apexcharts-yaxistooltip"
    ];

    var svgRect = svg.getBoundingClientRect();
    var sw = Math.max(1, Math.round(svgRect.width || w));
    var sh = Math.max(1, Math.round(svgRect.height || h));

    var canvas = document.createElement("canvas");
    canvas.width = w;
    canvas.height = h;
    var ctx = canvas.getContext("2d");
    ctx.fillStyle = findBackgroundColor(apexWrap);
    ctx.fillRect(0, 0, w, h);

    // Try with foreignObject first (keeps HTML legend exact on Chrome/Firefox/Edge)
    var svgStr = prepareSvgClone(svg, sw, sh, {
      stripSelectors: stripSelectors,
      stripForeignObject: false
    });

    try {
      var dataUrl = await svgToPngDataUrl(svgStr, sw, sh);
      // Verify canvas isn't tainted and compose onto full wrapper canvas
      await new Promise(function (resolve, reject) {
        var im = new Image();
        im.onload = function () {
          try {
            ctx.drawImage(im, Math.round(svgRect.left - rect.left), Math.round(svgRect.top - rect.top), sw, sh);
            canvas.toDataURL("image/png");
            resolve();
          } catch (e) {
            reject(e);
          }
        };
        im.onerror = reject;
        im.src = dataUrl;
      });
      return { dataUrl: canvas.toDataURL("image/png"), width: w, height: h };
    } catch (_safariTaintErr) {
      // Safari/WebKit taints canvas if SVG contains <foreignObject>: re-render without foreignObject and draw legend directly
      ctx.fillStyle = findBackgroundColor(apexWrap);
      ctx.fillRect(0, 0, w, h);
      var cleanSvgStr = prepareSvgClone(svg, sw, sh, {
        stripSelectors: stripSelectors,
        stripForeignObject: true
      });
      var cleanUrl = await svgToPngDataUrl(cleanSvgStr, sw, sh);
      await new Promise(function (resolve, reject) {
        var im = new Image();
        im.onload = function () {
          ctx.drawImage(im, Math.round(svgRect.left - rect.left), Math.round(svgRect.top - rect.top), sw, sh);
          resolve();
        };
        im.onerror = reject;
        im.src = cleanUrl;
      });
      drawApexLegendFallback(ctx, apexWrap, rect);
      return { dataUrl: canvas.toDataURL("image/png"), width: w, height: h };
    }
  }

  async function captureGenericSvg(svg) {
    var rect = svg.getBoundingClientRect();
    var w = Math.max(1, Math.round(rect.width));
    var h = Math.max(1, Math.round(rect.height));
    var canvas = document.createElement("canvas");
    canvas.width = w;
    canvas.height = h;
    var ctx = canvas.getContext("2d");
    ctx.fillStyle = findBackgroundColor(svg);
    ctx.fillRect(0, 0, w, h);

    var svgStr = prepareSvgClone(svg, w, h, { stripForeignObject: true });
    var svgUrl = await svgToPngDataUrl(svgStr, w, h);
    await new Promise(function (resolve, reject) {
      var im = new Image();
      im.onload = function () {
        ctx.drawImage(im, 0, 0, w, h);
        resolve();
      };
      im.onerror = reject;
      im.src = svgUrl;
    });
    return { dataUrl: canvas.toDataURL("image/png"), width: w, height: h };
  }

  function captureCanvas(canvasEl) {
    var rect = canvasEl.getBoundingClientRect();
    var w = Math.max(1, Math.round(rect.width || canvasEl.width));
    var h = Math.max(1, Math.round(rect.height || canvasEl.height));
    var out = document.createElement("canvas");
    out.width = w;
    out.height = h;
    var ctx = out.getContext("2d");
    ctx.fillStyle = findBackgroundColor(canvasEl);
    ctx.fillRect(0, 0, w, h);
    ctx.drawImage(canvasEl, 0, 0, w, h);
    return { dataUrl: out.toDataURL("image/png"), width: w, height: h };
  }

  function markFrozenDomState() {
    // Freeze collapsed/hidden rows & elements before cloning so static output matches current expanded/collapsed view
    var marked = [];
    document.querySelectorAll("tr.toggle, tr.xtoggle").forEach(function (tr) {
      if (window.getComputedStyle(tr).display === "none") {
        tr.setAttribute("data-mmex-frozen-hidden", "1");
        marked.push(tr);
      }
    });
    return function cleanup() {
      marked.forEach(function (el) {
        el.removeAttribute("data-mmex-frozen-hidden");
      });
    };
  }

  function unwrapAnchorToText(a) {
    var span = document.createElement("span");
    while (a.firstChild) {
      span.appendChild(a.firstChild);
    }
    a.replaceWith(span);
  }

  async function buildSnapshot() {
    var captures = [];
    var errors = [];
    var tokenIdx = 0;
    var jobs = [];

    // 1. Tag all visible charts synchronously before any async canvas/SVG work
    var apexWraps = Array.from(document.querySelectorAll(".apexcharts-canvas"));
    for (var i = 0; i < apexWraps.length; i++) {
      var wrap = apexWraps[i];
      if (!isVisibleElement(wrap)) continue;
      var tok = "mmex-snap-" + (++tokenIdx);
      wrap.setAttribute("data-mmex-snap-id", tok);
      jobs.push({ kind: "apex", el: wrap, tok: tok });
    }

    var svgs = Array.from(document.querySelectorAll("svg"));
    for (var j = 0; j < svgs.length; j++) {
      var svg = svgs[j];
      if (svg.closest(".apexcharts-canvas")) continue;
      if (!isVisibleElement(svg)) continue;
      var r = svg.getBoundingClientRect();
      if (r.width < 80 || r.height < 60) continue;
      var tokS = "mmex-snap-" + (++tokenIdx);
      svg.setAttribute("data-mmex-snap-id", tokS);
      jobs.push({ kind: "svg", el: svg, tok: tokS });
    }

    var canvases = Array.from(document.querySelectorAll("canvas"));
    for (var k = 0; k < canvases.length; k++) {
      var cv = canvases[k];
      if (cv.closest(".apexcharts-canvas")) continue;
      if (!isVisibleElement(cv)) continue;
      var cr = cv.getBoundingClientRect();
      if (cr.width < 40 || cr.height < 40) continue;
      var tokC = "mmex-snap-" + (++tokenIdx);
      cv.setAttribute("data-mmex-snap-id", tokC);
      jobs.push({ kind: "canvas", el: cv, tok: tokC });
    }

    // Clone DOM synchronously while all tagged nodes and frozen visibility states are intact
    var cleanupFrozen = markFrozenDomState();
    var bodyClone = document.body.cloneNode(true);
    cleanupFrozen();

    // Remove temporary marker attributes from live DOM
    document.querySelectorAll("[data-mmex-snap-id]").forEach(function (el) {
      el.removeAttribute("data-mmex-snap-id");
    });

    // 2. Rasterize each tagged chart to 1x PNG
    for (var m = 0; m < jobs.length; m++) {
      var job = jobs[m];
      try {
        var res = null;
        if (job.kind === "apex") {
          res = await captureApexChart(job.el);
        } else if (job.kind === "svg") {
          res = await captureGenericSvg(job.el);
        } else if (job.kind === "canvas") {
          res = captureCanvas(job.el);
        }
        if (res) {
          captures.push({ tok: job.tok, dataUrl: res.dataUrl, width: res.width, height: res.height });
        }
      } catch (err) {
        errors.push(job.kind + ": " + (err && err.message ? err.message : String(err)));
      }
    }

    // Replace captured chart placeholders in the cloned DOM with 1x PNG <img> tags
    captures.forEach(function (cap) {
      var target = bodyClone.querySelector('[data-mmex-snap-id="' + cap.tok + '"]');
      if (!target) return;
      var img = document.createElement("img");
      img.className = "mmex-chart-img";
      img.src = cap.dataUrl;
      img.width = cap.width;
      img.height = cap.height;
      img.alt = "Report Chart";
      img.style.cssText = "display:block;width:" + cap.width + "px;height:" + cap.height + "px;margin:0 auto;";
      target.replaceWith(img);
    });

    // Remove Google Charts hidden accessibility tables left beside SVGs
    bodyClone.querySelectorAll('table[aria-label*="tabular representation"]').forEach(function (t) {
      t.remove();
    });

    // Apply frozen hidden state for collapsed tree rows
    bodyClone.querySelectorAll('[data-mmex-frozen-hidden="1"]').forEach(function (el) {
      el.style.display = "none";
      el.removeAttribute("data-mmex-frozen-hidden");
    });

    // Remove all interactive scripts, toggle bars, and error banners' close buttons
    bodyClone.querySelectorAll("script").forEach(function (s) { s.remove(); });
    bodyClone.querySelectorAll(".toggle-bar").forEach(function (b) { b.remove(); });
    bodyClone.querySelectorAll("table.sortable").forEach(function (t) { t.classList.remove("sortable"); });

    // Unwrap drill-down & toggle links to static text
    bodyClone.querySelectorAll("a.drill-link, tr.toggle td a").forEach(unwrapAnchorToText);

    // Collect inline <style> blocks
    var styles = [];
    document.querySelectorAll("style").forEach(function (st) {
      if (st.textContent) styles.push(st.textContent);
    });

    var bodyStyle = "";
    var csBody = window.getComputedStyle(document.body);
    if (csBody && csBody.fontSize) {
      bodyStyle = "font-size:" + csBody.fontSize + ";margin:" + (csBody.margin || "8px") + ";";
    }

    return {
      title: document.title || "MMEX Report",
      bodyHtml: bodyClone.innerHTML,
      styles: styles,
      bodyStyle: bodyStyle,
      chartCount: captures.length,
      errors: errors
    };
  }

  window.addEventListener("message", function (event) {
    if (!event.data || event.data.type !== "mmex-snapshot-request") return;
    if (event.source !== window.parent) return;
    var requestId = event.data.requestId;
    buildSnapshot()
      .then(function (result) {
        window.parent.postMessage(
          Object.assign({ type: "mmex-snapshot-result", requestId: requestId }, result),
          "*"
        );
      })
      .catch(function (err) {
        window.parent.postMessage(
          {
            type: "mmex-snapshot-result",
            requestId: requestId,
            error: err && err.message ? err.message : String(err)
          },
          "*"
        );
      });
  });
})();
