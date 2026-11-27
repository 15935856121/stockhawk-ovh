(() => {
  const dateLabel = new Intl.DateTimeFormat(document.documentElement.lang || undefined, {
    month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit",
  });

  function fmtRate(v) {
    if (v == null || !isFinite(v)) return "–";
    if (v < 1000) return `${Math.round(v)} bps`;
    if (v < 1e6) return `${(v / 1e3).toFixed(1)} Kbps`;
    if (v < 1e9) return `${(v / 1e6).toFixed(2)} Mbps`;
    return `${(v / 1e9).toFixed(2)} Gbps`;
  }

  function nearest(series, targetTime) {
    if (!series.length) return null;
    let lo = 0, hi = series.length - 1;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      if (series[mid][0] < targetTime) lo = mid + 1;
      else hi = mid;
    }
    if (lo > 0 && Math.abs(series[lo - 1][0] - targetTime) <= Math.abs(series[lo][0] - targetTime)) return series[lo - 1];
    return series[lo];
  }

  for (const section of document.querySelectorAll("[data-network]")) {
    const canvas = section.querySelector("canvas");
    const readout = section.querySelector("[data-readout]");
    if (!canvas) continue;
    const {down, up} = JSON.parse(section.querySelector('script[type="application/json"]').textContent);
    const points = [...down, ...up];
    if (!points.length) continue;
    const start = Math.min(...points.map(([time]) => time));
    const end = Math.max(...points.map(([time]) => time));
    const ceiling = Math.max(1, ...points.map(([, rate]) => rate)) * 1.08;
    let hoverTime = null;

    function draw() {
      const width = canvas.clientWidth;
      const height = canvas.clientHeight;
      if (!width || !height) return;
      const scale = window.devicePixelRatio || 1;
      canvas.width = Math.round(width * scale);
      canvas.height = Math.round(height * scale);
      const ctx = canvas.getContext("2d");
      if (!ctx) return;
      ctx.scale(scale, scale);
      const style = getComputedStyle(canvas);
      const left = 78, right = width - 14, top = 14, bottom = height - 28;
      const span = Math.max(1, end - start);
      const x = time => left + (time - start) / span * (right - left);
      const y = rate => bottom - (rate / ceiling) * (bottom - top);

      ctx.font = `11px ${style.fontFamily}`;
      const muted = style.getPropertyValue("--muted").trim() || "#888";
      const border = style.getPropertyValue("--border").trim() || "#ddd";
      const blue = style.getPropertyValue("--blue").trim() || "#1f5fbf";
      const green = style.getPropertyValue("--green").trim() || "#1a7f45";

      ctx.textBaseline = "middle";
      for (const ratio of [0, 0.333, 0.667, 1]) {
        const value = ceiling * ratio;
        const tick = y(value);
        ctx.fillStyle = muted;
        ctx.textAlign = "left";
        ctx.fillText(fmtRate(value), 0, tick);
        ctx.strokeStyle = border;
        ctx.lineWidth = 1;
        ctx.beginPath();
        ctx.moveTo(left, tick);
        ctx.lineTo(right, tick);
        ctx.stroke();
      }

      ctx.fillStyle = muted;
      ctx.textAlign = "left";
      ctx.fillText(dateLabel.format(start * 1000), left, height - 10);
      if (end !== start) {
        ctx.textAlign = "center";
        ctx.fillText(dateLabel.format(((start + end) / 2) * 1000), (left + right) / 2, height - 10);
        ctx.textAlign = "right";
        ctx.fillText(dateLabel.format(end * 1000), right, height - 10);
      }

      for (const [series, color] of [[down, blue], [up, green]]) {
        if (!series.length) continue;
        if (series.length > 1) {
          const grad = ctx.createLinearGradient(0, top, 0, bottom);
          grad.addColorStop(0, color);
          grad.addColorStop(1, "transparent");
          ctx.save();
          ctx.globalAlpha = 0.13;
          ctx.fillStyle = grad;
          ctx.beginPath();
          ctx.moveTo(x(series[0][0]), bottom);
          for (const [time, rate] of series) ctx.lineTo(x(time), y(rate));
          ctx.lineTo(x(series[series.length - 1][0]), bottom);
          ctx.closePath();
          ctx.fill();
          ctx.restore();
        }
        ctx.strokeStyle = color;
        ctx.fillStyle = color;
        ctx.lineWidth = 1.9;
        ctx.lineJoin = "round";
        ctx.beginPath();
        for (const [index, [time, rate]] of series.entries()) {
          if (index) ctx.lineTo(x(time), y(rate));
          else ctx.moveTo(x(time), y(rate));
        }
        ctx.stroke();
        if (series.length === 1) {
          ctx.beginPath();
          ctx.arc(x(series[0][0]), y(series[0][1]), 3, 0, Math.PI * 2);
          ctx.fill();
        }
      }

      if (hoverTime != null) {
        const hx = Math.max(left, Math.min(right, x(hoverTime)));
        ctx.save();
        ctx.strokeStyle = muted;
        ctx.setLineDash([3, 3]);
        ctx.lineWidth = 1;
        ctx.beginPath();
        ctx.moveTo(hx, top);
        ctx.lineTo(hx, bottom);
        ctx.stroke();
        ctx.restore();
        for (const [series, color] of [[down, blue], [up, green]]) {
          const pt = nearest(series, hoverTime);
          if (!pt) continue;
          ctx.fillStyle = color;
          ctx.beginPath();
          ctx.arc(x(pt[0]), y(pt[1]), 3.5, 0, Math.PI * 2);
          ctx.fill();
        }
      }
    }

    canvas.addEventListener("mousemove", e => {
      const rect = canvas.getBoundingClientRect();
      const left = 78, right = rect.width - 14;
      if (right <= left) return;
      const ratio = Math.max(0, Math.min(1, (e.clientX - rect.left - left) / (right - left)));
      hoverTime = start + ratio * Math.max(0, end - start);
      const dPt = nearest(down, hoverTime), uPt = nearest(up, hoverTime);
      const ts = (dPt || uPt)?.[0] || hoverTime;
      if (readout) {
        readout.innerHTML = `<span>${esc(dateLabel.format(ts * 1000))}</span>` +
          `<span class="net-down">↓ ${esc(dPt ? fmtRate(dPt[1]) : "–")}</span>` +
          `<span class="net-up">↑ ${esc(uPt ? fmtRate(uPt[1]) : "–")}</span>`;
      }
      draw();
    });

    canvas.addEventListener("mouseleave", () => {
      hoverTime = null;
      if (readout) readout.textContent = T('移动鼠标查看任意时刻采样速率');
      draw();
    });

    new ResizeObserver(draw).observe(canvas);
    new MutationObserver(draw).observe(document.documentElement, {attributes: true, attributeFilter: ["data-theme"]});
  }
})();
