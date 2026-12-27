// 以服务端时钟为准。上界计入导航耗时和设备休眠，宁早提示重查也不延长有效期。
(() => {
  const panel = document.querySelector('[data-official-panel]');
  if (!panel) return;
  const served = Date.parse(panel.dataset.served);
  const checked = Date.parse(panel.dataset.checked);
  const expires = Date.parse(panel.dataset.expires);
  const live = panel.querySelector('[data-official-live]');
  const stale = panel.querySelector('[data-official-stale]');
  const history = document.querySelector('[data-alert-history]');
  const rows = Array.from(panel.querySelectorAll('[data-official-row]'));
  const expired = document.querySelector('[data-weather-expired]');
  const weather = Array.from(document.querySelectorAll('[data-weather-current]'));
  const weatherUntil = expired && Date.parse(expired.dataset.weatherUntil);
  function expireWeather() {
    if (expired) expired.hidden = false;
    weather.forEach(section => { section.hidden = true; });
  }
  const started = performance.now();
  const wall = Date.now();
  const day = 86400000;
  const localMidnight = (Math.floor((served + 8 * 3600000) / day) + 1) * day - 8 * 3600000;
  let timer;
  let last = served;

  function refresh() {
    clearTimeout(timer);
    const elapsed = Math.max(performance.now() - started, Date.now() - wall, 0);
    // 页面休眠或设备校时可能改变墙钟，不能只依据墙钟提前宣布生效。
    const earliest = served + Math.max(0, performance.now() - started);
    const latest = Math.max(last, served + elapsed + started);
    last = latest;
    if (history && !(latest < localMidnight)) history.hidden = true;
    let next = history && !history.hidden ? localMidnight - latest : Infinity;
    if (expired && expired.hidden) {
      if (!(latest < weatherUntil)) expireWeather();
      else next = Math.min(next, weatherUntil - latest);
    }
    if (live && !live.hidden) {
      let valid = checked <= served && latest < expires && expires - checked <= 1200000;
      if (valid) {
        next = Math.min(next, expires - latest);
        for (const row of rows) {
          const start = Date.parse(row.dataset.start);
          const end = Date.parse(row.dataset.end);
          if (!(start < end && latest < end)) {
            row.hidden = true;
            continue;
          }
          next = Math.min(next, end - latest);
          if (row.dataset.phase === 'upcoming') {
            if (earliest >= start) {
              row.querySelector('[data-official-phase]').textContent = '已到预警生效时间，请重新核对';
              row.dataset.phase = 'active';
            } else {
              next = Math.min(next, start - earliest);
            }
          }
        }
        if (rows.length && rows.every(row => row.hidden)) valid = false;
      }
      if (!valid) {
        live.hidden = true;
        stale.hidden = false;
      }
    }
    if (Number.isFinite(next) && next > 0) timer = setTimeout(refresh, Math.ceil(next));
  }

  refresh();
  window.addEventListener('pageshow', event => {
    // 返回旧页面时不能恢复用户已经在下一页看到撤销的预警。
    if (event.persisted) {
      if (live) {
        live.hidden = true;
        stale.hidden = false;
      }
      if (history) history.hidden = true;
      expireWeather();
    }
    refresh();
  });
  document.addEventListener('visibilitychange', refresh);
})();
