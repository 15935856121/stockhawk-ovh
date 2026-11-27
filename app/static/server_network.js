(() => {
  const dateLabel = new Intl.DateTimeFormat(document.documentElement.lang || undefined, {
    month: "numeric", day: "numeric", hour: "numeric", minute: "2-digit",
  });
  const compact = new Intl.NumberFormat(document.documentElement.lang || undefined, {
    notation: "compact", maximumFractionDigits: 1,
  });

  for (const section of document.querySelectorAll("[data-network]")) {
    const canvas = section.querySelector("canvas");
    if (!canvas) continue;
    const {down, up} = JSON.parse(section.querySelector('script[type="application/json"]').textContent);
    const points = [...down, ...up];
    const start = Math.min(...points.map(([time]) => time));
    const end = Math.max(...points.map(([time]) => time));
    const ceiling = Math.max(1, ...points.map(([, rate]) => rate));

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
      const left = 70, right = width - 12, top = 14, bottom = height - 27;
      const x = (time) => left + (time - start) / Math.max(1, end - start) * (right - left);
      const y = (rate) => bottom - rate / ceiling * (bottom - top);
      ctx.font = `11px ${style.fontFamily}`;
      ctx.fillStyle = style.getPropertyValue("--muted");
      ctx.strokeStyle = style.getPropertyValue("--border");
      ctx.textBaseline = "middle";
      for (const ratio of [0, 0.5, 1]) {
        const value = ceiling * ratio;
        const tick = y(value);
        ctx.fillText(`${compact.format(value)} bps`, 0, tick);
        ctx.beginPath();
        ctx.moveTo(left, tick);
        ctx.lineTo(right, tick);
        ctx.stroke();
      }
      ctx.fillText(dateLabel.format(start * 1000), left, height - 9);
      if (end !== start) {
        ctx.textAlign = "right";
        ctx.fillText(dateLabel.format(end * 1000), right, height - 9);
      }

      for (const [series, color] of [[down, "--blue"], [up, "--green"]]) {
        ctx.strokeStyle = ctx.fillStyle = style.getPropertyValue(color);
        ctx.lineWidth = 1.8;
        ctx.beginPath();
        for (const [index, [time, rate]] of series.entries()) {
          if (index) ctx.lineTo(x(time), y(rate));
          else ctx.moveTo(x(time), y(rate));
        }
        ctx.stroke();
        if (series.length === 1) {
          ctx.beginPath();
          ctx.arc(x(series[0][0]), y(series[0][1]), 2.5, 0, Math.PI * 2);
          ctx.fill();
        }
      }
    }

    new ResizeObserver(draw).observe(canvas);
    new MutationObserver(draw).observe(document.documentElement, {attributes: true, attributeFilter: ["data-theme"]});
  }
})();
