/* KStock 看盘前端：无第三方依赖，K 线为 canvas 自绘。 */

const MARKET_LABEL = { us: '美股', futures: '期货', forex: '外汇', crypto: '加密' };
const DIR_LABEL = { long: '做多', short: '做空', none: '观望' };
const REGIME_LABEL = { trend_up: '上升趋势', trend_down: '下降趋势', range: '震荡', high_vol: '高波动' };
const PHASE_LABEL = { base: '箱体整理', breakout: '突破初期', trend: '趋势中段', extended: '趋势末段', none: '—' };
const DIR_COLOR = { long: '#26a69a', short: '#ef5350', none: '#7c8798' };
const CHART_TYPES = ['candle', 'ohlc', 'line'];
// 账本里存的是资产类别，界面市场分组的 key 与之不同，单独映射
const ASSET_LABEL = { equity: '美股', futures: '期货', forex: '外汇', crypto: '加密' };
const TF_LABEL = { '1d': '日线', '4h': '4 小时', '1h': '1 小时', '30m': '30 分钟', '15m': '15 分钟', '1wk': '周线', '1mo': '月线', '1y': '年线' };
// T+N 跟踪的单条结果状态
const TRACK_STATUS = {
  tp: { label: '止盈', cls: 'pct-up' },
  sl: { label: '止损', cls: 'pct-down' },
  timeout: { label: '未触发', cls: 'pct-flat' },
  open: { label: '进行中', cls: 'pct-flat' },
  pending: { label: '待跟踪', cls: 'pct-flat' },
  no_data: { label: '无行情', cls: 'pct-flat' },
  skip: { label: '跳过', cls: 'pct-flat' },
};
const TRACK_GROUP_LABEL = { phase_label: '阶段', direction: '方向', asset_class: '市场', timeframe: '周期' };
const TRACK_GROUP_VALUES = { direction: DIR_LABEL, asset_class: ASSET_LABEL, timeframe: TF_LABEL };

const state = {
  meta: null,
  market: 'all',
  timeframe: '1d',
  // 全市场分片：sliceSize 为 0 表示不分片（静态市场分组），sliceIndex 为第几片（从 0 开始）
  sliceSize: 0,
  sliceIndex: 0,
  job: null,
  timer: null,
  selected: null,
  chartData: null,
  // 表头排序：dir 为 -1 降序、1 升序、0 还原
  sort: { key: null, dir: 0 },
  chartType: CHART_TYPES.includes(localStorage.getItem('kstock.chartType'))
    ? localStorage.getItem('kstock.chartType')
    : 'candle',
  // 图表周期：auto = 跟随扫描周期；只影响右侧图表，不触发重新扫描
  chartTimeframe: 'auto',
  // 每个「市场|周期」的扫描结果缓存，切回来不用重扫
  jobCache: new Map(),
  // 条件筛选：expression 为空表示未筛选
  screen: { expression: '', symbols: null },
  // T+N 表现跟踪：data 为 /api/tracking 结果，horizon 为当前持有期
  track: { data: null, horizon: 5, group: 'phase_label', scope: 'all' },
  // 策略回测：job 为最近一次任务，result 为完成后解析出的统计
  bt: { job: null, timer: null, result: null },
};

const el = (id) => document.getElementById(id);

async function api(path, options = {}) {
  const res = await fetch(path, {
    headers: { 'Content-Type': 'application/json' },
    ...options,
  });
  if (!res.ok) {
    let detail = `${res.status} ${res.statusText}`;
    try {
      const body = await res.json();
      detail = body.detail || detail;
    } catch (e) { /* 非 JSON 响应 */ }
    throw new Error(detail);
  }
  return res.json();
}

function fmtNum(v, digits) {
  if (v === null || v === undefined || Number.isNaN(v)) return '—';
  const abs = Math.abs(v);
  if (digits !== undefined) return v.toFixed(digits);
  if (abs >= 1000) return v.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  if (abs >= 1) return v.toFixed(2);
  if (abs >= 0.01) return v.toFixed(4);
  return v.toFixed(6);
}

function effectiveTimeframe() {
  return state.chartTimeframe === 'auto' ? state.timeframe : state.chartTimeframe;
}

function fmtTime(ms) {
  const d = new Date(ms);
  const pad = (n) => String(n).padStart(2, '0');
  const date = `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
  if (['1d', '1wk', '1mo', '1y'].includes(effectiveTimeframe())) return date;
  return `${date.slice(5)} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

let toastTimer = null;
function toast(message) {
  const box = el('toast');
  box.textContent = message;
  box.classList.remove('hidden');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => box.classList.add('hidden'), 2600);
}

/* ------------------------------ 图表 ------------------------------ */

class KChart {
  constructor(canvas, tooltip, hint) {
    this.canvas = canvas;
    this.ctx = canvas.getContext('2d');
    this.tooltip = tooltip;
    this.hint = hint;
    this.data = null;
    this.bars = [];
    this.type = state.chartType;
    this.view = { count: 140, offset: 0 };
    this.hover = null;
    this.drag = null;
    this.geo = null;

    this.resize = this.resize.bind(this);
    new ResizeObserver(this.resize).observe(canvas.parentElement);
    canvas.addEventListener('mousemove', (e) => this.onMove(e));
    canvas.addEventListener('mouseleave', () => {
      this.hover = null;
      this.tooltip.classList.add('hidden');
      this.draw();
    });
    canvas.addEventListener('mousedown', (e) => {
      this.drag = { x: e.offsetX, offset: this.view.offset };
      this.canvas.style.cursor = 'grabbing';
    });
    window.addEventListener('mouseup', () => {
      this.drag = null;
      this.canvas.style.cursor = 'crosshair';
    });
    canvas.addEventListener('wheel', (e) => this.onWheel(e), { passive: false });
    canvas.addEventListener('dblclick', () => this.resetView());
    window.addEventListener('resize', this.resize);
    this.resize();
  }

  resetView() {
    if (!this.bars.length) return;
    this.view.count = Math.min(140, this.bars.length);
    this.view.offset = 0;
    this.draw();
  }

  setData(data) {
    this.data = data;
    this.bars = data.bars || [];
    this.resetView();
    this.hint.classList.toggle('hidden', this.bars.length > 0);
  }

  setType(type) {
    if (!CHART_TYPES.includes(type) || type === this.type) return;
    this.type = type;
    this.draw();
  }

  resize() {
    const box = this.canvas.parentElement.getBoundingClientRect();
    const dpr = window.devicePixelRatio || 1;
    this.w = Math.max(200, box.width);
    this.h = Math.max(180, box.height);
    this.canvas.width = Math.round(this.w * dpr);
    this.canvas.height = Math.round(this.h * dpr);
    this.ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    this.draw();
  }

  onWheel(event) {
    if (!this.bars.length) return;
    event.preventDefault();
    const factor = event.deltaY > 0 ? 1.12 : 1 / 1.12;
    const max = Math.max(20, Math.min(this.bars.length, 700));
    this.view.count = Math.min(max, Math.max(20, Math.round(this.view.count * factor)));
    this.clampView();
    this.draw();
  }

  clampView() {
    const n = Math.min(this.view.count, this.bars.length);
    this.view.offset = Math.min(Math.max(0, this.view.offset), Math.max(0, this.bars.length - n));
  }

  onMove(event) {
    if (!this.bars.length || !this.geo) return;
    const x = event.offsetX;
    const y = event.offsetY;

    if (this.drag) {
      const shift = (this.drag.x - x) / this.geo.barW;
      this.view.offset = Math.round(this.drag.offset + shift);
      this.clampView();
      this.draw();
      return;
    }

    const { start, end, barW, plotW, volTop, priceH, padT } = this.geo;
    if (x < 0 || x > plotW || y < padT - 4) {
      this.hover = null;
      this.tooltip.classList.add('hidden');
      this.draw();
      return;
    }
    let index = start + Math.floor(x / barW);
    index = Math.min(end - 1, Math.max(start, index));
    this.hover = { index, x, y };
    this.showTooltip(index, x, y, volTop);
    this.draw();
  }

  showTooltip(index, x, y, volTop) {
    const bar = this.bars[index];
    const prev = this.bars[index - 1];
    const up = bar.c >= bar.o;
    const change = prev ? ((bar.c - prev.c) / prev.c) * 100 : 0;
    const color = bar.c >= bar.o ? 'up' : 'down';
    const ind = this.data.indicators || {};
    const rows = [`<div style="color:#7c8798">${fmtTime(bar.t)}</div>`];
    rows.push(`<div class="${color}">开 ${fmtNum(bar.o)}　高 ${fmtNum(bar.h)}</div>`);
    rows.push(`<div class="${color}">低 ${fmtNum(bar.l)}　收 ${fmtNum(bar.c)}</div>`);
    rows.push(`<div class="${color}">涨跌 ${change >= 0 ? '+' : ''}${change.toFixed(2)}%　量 ${fmtNum(bar.v)}</div>`);
    Object.entries(ind).forEach(([key, series]) => {
      const value = series[index];
      if (value !== null && value !== undefined) {
        rows.push(`<div style="color:#7c8798">${key.toUpperCase()} ${fmtNum(value)}</div>`);
      }
    });
    this.tooltip.innerHTML = rows.join('');
    this.tooltip.classList.remove('hidden');
    const boxW = this.tooltip.offsetWidth || 140;
    const left = x + 16 + boxW > this.w ? x - boxW - 12 : x + 16;
    this.tooltip.style.left = `${left}px`;
    this.tooltip.style.top = `${Math.max(6, Math.min(y - 10, this.h - 140))}px`;
  }

  draw() {
    const ctx = this.ctx;
    const W = this.w;
    const H = this.h;
    ctx.clearRect(0, 0, W, H);
    if (!this.bars.length) {
      this.geo = null;
      return;
    }

    const padR = 66;
    const padT = 12;
    const padB = 20;
    const plotW = W - padR;
    const totalH = H - padT - padB;
    const volH = Math.max(36, totalH * 0.18);
    const priceH = totalH - volH - 10;
    const volTop = padT + priceH + 10;

    const n = Math.min(this.view.count, this.bars.length);
    this.clampView();
    const end = this.bars.length - this.view.offset;
    const start = Math.max(0, end - n);
    const barW = plotW / Math.max(1, end - start);
    const slice = this.bars.slice(start, end);

    let low = Infinity;
    let high = -Infinity;
    let maxVol = 0;
    slice.forEach((b) => {
      low = Math.min(low, b.l);
      high = Math.max(high, b.h);
      maxVol = Math.max(maxVol, b.v || 0);
    });

    const ind = this.data.indicators || {};
    const seriesKeys = Object.keys(ind);
    seriesKeys.forEach((key) => {
      const series = ind[key];
      for (let i = start; i < end; i += 1) {
        const value = series[i];
        if (value === null || value === undefined) continue;
        if (value < low) low = value;
        if (value > high) high = value;
      }
    });

    const signal = this.data.signal;
    if (signal && signal.direction !== 'none') {
      low = Math.min(low, signal.stop_loss);
      high = Math.max(high, signal.take_profit);
    }

    const padding = (high - low) * 0.08 || Math.abs(high) * 0.01 || 1;
    low -= padding;
    high += padding;

    const yPrice = (p) => padT + ((high - p) / (high - low)) * priceH;
    const xOf = (i) => (i - start) * barW + barW / 2;
    const yVol = (v) => volTop + volH - (maxVol > 0 ? (v / maxVol) * volH : 0);

    this.geo = { start, end, barW, plotW, volTop, priceH, padT, low, high };

    // 网格与价格轴
    ctx.font = '10px "Microsoft YaHei", sans-serif';
    ctx.textBaseline = 'middle';
    ctx.strokeStyle = '#1b222d';
    ctx.fillStyle = '#7c8798';
    ctx.lineWidth = 1;
    for (let i = 0; i <= 4; i += 1) {
      const price = low + ((high - low) * i) / 4;
      const y = Math.round(yPrice(price)) + 0.5;
      ctx.beginPath();
      ctx.moveTo(0, y);
      ctx.lineTo(plotW, y);
      ctx.stroke();
      ctx.fillText(fmtNum(price), plotW + 8, y);
    }

    // 时间轴
    const ticks = 5;
    for (let i = 0; i <= ticks; i += 1) {
      const index = Math.round(start + ((end - 1 - start) * i) / ticks);
      const label = fmtTime(this.bars[index].t);
      const x = xOf(index);
      ctx.textAlign = 'center';
      ctx.fillText(label, Math.min(plotW - 26, Math.max(26, x)), H - padB / 2);
      ctx.textAlign = 'left';
    }

    ctx.save();
    ctx.beginPath();
    ctx.rect(0, padT, plotW, priceH);
    ctx.clip();

    // 主图：按工具栏选择的图表类型绘制（蜡烛 / 美国线 / 收盘线）
    const bodyW = Math.max(1, barW * 0.66);
    if (this.type === 'candle') {
      slice.forEach((b, offset) => {
        const index = start + offset;
        const up = b.c >= b.o;
        const color = up ? '#26a69a' : '#ef5350';
        const x = xOf(index);
        ctx.strokeStyle = color;
        ctx.fillStyle = color;
        ctx.beginPath();
        ctx.moveTo(x, yPrice(b.h));
        ctx.lineTo(x, yPrice(b.l));
        ctx.stroke();
        const top = yPrice(Math.max(b.o, b.c));
        const bottom = yPrice(Math.min(b.o, b.c));
        ctx.fillRect(x - bodyW / 2, top, bodyW, Math.max(1, bottom - top));
      });
    } else if (this.type === 'ohlc') {
      // 美国线：竖线表示高低，左横线开、右横线收
      const tick = Math.max(1.5, barW * 0.38);
      slice.forEach((b, offset) => {
        const index = start + offset;
        const x = xOf(index);
        ctx.strokeStyle = b.c >= b.o ? '#26a69a' : '#ef5350';
        ctx.beginPath();
        ctx.moveTo(x, yPrice(b.h));
        ctx.lineTo(x, yPrice(b.l));
        ctx.moveTo(x - tick, yPrice(b.o));
        ctx.lineTo(x, yPrice(b.o));
        ctx.moveTo(x, yPrice(b.c));
        ctx.lineTo(x + tick, yPrice(b.c));
        ctx.stroke();
      });
    } else {
      // 收盘线 + 淡色面积
      ctx.beginPath();
      slice.forEach((b, offset) => {
        const x = xOf(start + offset);
        const y = yPrice(b.c);
        if (offset === 0) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
      });
      ctx.strokeStyle = '#4f9dff';
      ctx.lineWidth = 1.4;
      ctx.stroke();
      ctx.lineTo(xOf(end - 1), padT + priceH);
      ctx.lineTo(xOf(start), padT + priceH);
      ctx.closePath();
      ctx.fillStyle = 'rgba(79,157,255,.10)';
      ctx.fill();
      ctx.lineWidth = 1;
    }

    // 指标线
    const style = {
      donchian_upper: { color: '#5b6b80', width: 1, dash: [4, 3] },
      donchian_lower: { color: '#5b6b80', width: 1, dash: [4, 3] },
    };
    const palette = ['#f6c343', '#4f9dff', '#b07cff'];
    let emaIndex = 0;
    seriesKeys.forEach((key) => {
      let config = style[key];
      if (!config) {
        config = { color: palette[emaIndex % palette.length], width: 1.2, dash: [] };
        if (key.startsWith('ema')) emaIndex += 1;
      }
      ctx.strokeStyle = config.color;
      ctx.lineWidth = config.width;
      ctx.setLineDash(config.dash || []);
      ctx.beginPath();
      let started = false;
      for (let i = start; i < end; i += 1) {
        const value = ind[key][i];
        if (value === null || value === undefined) {
          started = false;
          continue;
        }
        const x = xOf(i);
        const y = yPrice(value);
        if (!started) {
          ctx.moveTo(x, y);
          started = true;
        } else {
          ctx.lineTo(x, y);
        }
      }
      ctx.stroke();
      ctx.setLineDash([]);
    });

    // 止损 / 止盈 / 现价
    if (signal && signal.direction !== 'none') {
      const lines = [
        { price: signal.take_profit, color: '#26a69a', label: `止盈 ${fmtNum(signal.take_profit)}` },
        { price: signal.stop_loss, color: '#ef5350', label: `止损 ${fmtNum(signal.stop_loss)}` },
        { price: signal.price, color: '#c9d1d9', label: `现价 ${fmtNum(signal.price)}` },
      ];
      lines.forEach((line) => {
        const y = yPrice(line.price);
        if (y < padT || y > padT + priceH) return;
        ctx.strokeStyle = line.color;
        ctx.globalAlpha = 0.75;
        ctx.setLineDash([5, 4]);
        ctx.beginPath();
        ctx.moveTo(0, y);
        ctx.lineTo(plotW, y);
        ctx.stroke();
        ctx.setLineDash([]);
        ctx.globalAlpha = 1;
        ctx.fillStyle = line.color;
        ctx.fillText(line.label, 4, y - 7);
      });
    }

    // 成交量
    slice.forEach((b, offset) => {
      const index = start + offset;
      const x = xOf(index);
      ctx.fillStyle = b.c >= b.o ? 'rgba(38,166,154,.45)' : 'rgba(239,83,80,.45)';
      const y = yVol(b.v || 0);
      ctx.fillRect(x - bodyW / 2, y, bodyW, volTop + volH - y);
    });
    if (maxVol <= 0) {
      ctx.fillStyle = '#4a5566';
      ctx.fillText('该标的无成交量数据（外汇/指数常见）', 6, volTop + volH / 2);
    }    ctx.restore();

    // 成交量区上边界
    ctx.strokeStyle = '#1b222d';
    ctx.beginPath();
    ctx.moveTo(0, volTop - 0.5);
    ctx.lineTo(plotW, volTop - 0.5);
    ctx.stroke();

    // 十字光标
    if (this.hover) {
      const x = xOf(this.hover.index);
      const y = Math.min(this.hover.y, H - padB);
      ctx.strokeStyle = 'rgba(120,140,165,.55)';
      ctx.setLineDash([3, 3]);
      ctx.beginPath();
      ctx.moveTo(x, padT);
      ctx.lineTo(x, volTop + volH);
      ctx.moveTo(0, y);
      ctx.lineTo(plotW, y);
      ctx.stroke();
      ctx.setLineDash([]);
    }
  }
}

/* ------------------------------ 列表渲染 ------------------------------ */

function directionTag(direction) {
  return `<span class="tag ${direction}">${DIR_LABEL[direction] || direction}</span>`;
}

function sortValue(signal, key) {
  if (key === 'phase') return signal.phase_score || 0;
  if (key === 'asset_class') return MARKET_LABEL[signal.asset_class] || signal.asset_class;
  return signal[key];
}

function sortedRows(signals) {
  const list = [...signals];
  const { key, dir } = state.sort;
  if (!key || !dir) return list;
  list.sort((a, b) => {
    const va = sortValue(a, key);
    const vb = sortValue(b, key);
    if (typeof va === 'number' && typeof vb === 'number') return (va - vb) * dir;
    return String(va).localeCompare(String(vb), 'zh-CN') * dir;
  });
  return list;
}

function updateSortMarks() {
  document.querySelectorAll('#signalTable thead th[data-key]').forEach((th) => {
    if (!th.dataset.label) th.dataset.label = th.textContent.trim();
    const active = state.sort.key === th.dataset.key && state.sort.dir !== 0;
    const mark = active ? (state.sort.dir === 1 ? '▲' : '▼') : '';
    th.innerHTML = `${th.dataset.label}${mark ? `<span class="arrow">${mark}</span>` : ''}`;
  });
}

function renderTable(signals) {
  const tbody = el('signalTable').querySelector('tbody');
  const onlyActionable = el('onlyActionable').checked;
  const onlyEarly = el('onlyEarly').checked;
  const screenSet = state.screen.symbols;
  const filtered = (signals || []).filter((s) => {
    if (screenSet && !screenSet.has(s.symbol)) return false;
    if (onlyActionable && s.direction === 'none') return false;
    if (onlyEarly && !['base', 'breakout'].includes(s.phase)) return false;
    return true;
  });
  const rows = sortedRows(filtered);
  tbody.innerHTML = '';

  rows.forEach((s) => {
    const tr = document.createElement('tr');
    if (state.selected === s.symbol) tr.classList.add('active');
    tr.dataset.symbol = s.symbol;
    const color = DIR_COLOR[s.direction] || '#7c8798';
    const phaseLabel = s.phase_label || PHASE_LABEL[s.phase] || '—';
    const phaseScore = Math.round(s.phase_score || 0);
    const phaseTitle = `${s.phase_note || ''}${phaseScore ? `（阶段分 ${phaseScore}）` : ''}`;
    tr.innerHTML = `
      <td><strong>${s.symbol}</strong></td>
      <td>${s.name}</td>
      <td class="muted">${MARKET_LABEL[s.asset_class] || s.asset_class}</td>
      <td>${directionTag(s.direction)}</td>
      <td class="num"><span class="score-bar"><i style="width:${Math.max(2, s.score * 0.28)}px;background:${color}"></i>${s.score.toFixed(1)}</span></td>
      <td><span class="tag phase-${s.phase || 'none'}" title="${phaseTitle}">${phaseLabel}</span></td>
      <td class="regime">${REGIME_LABEL[s.regime] || s.regime}</td>
      <td class="num">${fmtNum(s.price)}</td>
      <td class="num" style="color:#ef5350">${s.direction === 'none' ? '—' : fmtNum(s.stop_loss)}</td>
      <td class="num" style="color:#26a69a">${s.direction === 'none' ? '—' : fmtNum(s.take_profit)}</td>
      <td class="num">${s.direction === 'none' ? '—' : s.risk_reward.toFixed(2)}</td>
    `;
    tr.addEventListener('click', () => selectSignal(s));
    tbody.appendChild(tr);
  });

  const hint = el('emptyHint');
  if (rows.length) {
    hint.classList.add('hidden');
  } else {
    if (screenSet) hint.textContent = '没有符合条件筛选的标的，试试放宽条件或清除筛选。';
    else if (state.job) hint.textContent = '没有符合条件的信号，试试降低最低分或换周期。';
    else hint.textContent = '尚未扫描，点击「开始扫描」。';
    hint.classList.remove('hidden');
  }

  const actionable = (signals || []).filter((s) => s.direction !== 'none').length;
  el('tableMeta').textContent = state.job
    ? `共 ${signals.length} 条 · 可交易 ${actionable} · ${state.job.timeframe}`
    : '—';
}

function renderErrors(errors) {
  const box = el('errors');
  box.innerHTML = '';
  (errors || []).forEach((e) => {
    const div = document.createElement('div');
    div.textContent = `! ${e.symbol}: ${e.error}`;
    box.appendChild(div);
  });
}

function renderSignalCard(data) {
  const card = el('signalCard');
  const s = data.signal;
  if (!s) {
    card.classList.add('hidden');
    card.innerHTML = '';
    return;
  }
  const color = DIR_COLOR[s.direction] || '#7c8798';
  const reasons = (s.reasons || []).map((r) => `<li>${r}</li>`).join('');
  const phaseLabel = s.phase_label || PHASE_LABEL[s.phase] || '—';
  const phaseTag = s.phase && s.phase !== 'none'
    ? `<span class="tag phase-${s.phase}" title="${s.phase_note || ''}">${phaseLabel} · 阶段分 ${Math.round(s.phase_score || 0)}</span>`
    : '';
  card.innerHTML = `
    <div class="sc-top">
      <span class="sc-title">${data.name} ${data.symbol}</span>
      ${directionTag(s.direction)}
      <span class="sc-score" style="color:${color}">${s.score.toFixed(1)}</span>
      ${phaseTag}
      <span class="regime">${REGIME_LABEL[s.regime] || s.regime} · ADX ${s.adx.toFixed(1)} · ATR ${(s.atr_pct * 100).toFixed(2)}%</span>
      <span class="muted">${MARKET_LABEL[data.asset_class] || data.asset_class} · ${data.timeframe} · ${data.source}</span>
    </div>
    <div class="sc-grid">
      <span>现价 <b>${fmtNum(s.price)}</b></span>
      <span>止损 <b style="color:#ef5350">${s.direction === 'none' ? '—' : fmtNum(s.stop_loss)}</b></span>
      <span>止盈 <b style="color:#26a69a">${s.direction === 'none' ? '—' : fmtNum(s.take_profit)}</b></span>
      <span>盈亏比 <b>${s.direction === 'none' ? '—' : s.risk_reward.toFixed(2)}</b></span>
      <span>RSI <b>${s.rsi.toFixed(1)}</b></span>
      <span>量比 <b>${s.volume_ratio.toFixed(2)}</b></span>
    </div>
    ${s.phase_note ? `<div class="sc-warn" style="color:#8fa3bd">${s.phase_note}</div>` : ''}
    <ul class="sc-reasons">${reasons}</ul>
    ${data.warning ? `<div class="sc-warn">${data.warning}</div>` : ''}
  `;
  card.classList.remove('hidden');
}

/* ------------------------------ 数据加载 ------------------------------ */

async function selectSignal(signal) {
  state.selected = signal.symbol;
  document.querySelectorAll('#signalTable tbody tr').forEach((tr) => {
    tr.classList.toggle('active', tr.dataset.symbol === signal.symbol);
  });
  await loadCandles(signal.symbol);
}

async function loadCandles(symbol) {
  const timeframe = effectiveTimeframe();
  el('chartTitle').textContent = `${symbol} 加载中…`;
  el('chartMeta').textContent = timeframe;
  try {
    const data = await api(`/api/candles?symbol=${encodeURIComponent(symbol)}&timeframe=${timeframe}&limit=260`);
    state.chartData = data;
    el('chartTitle').textContent = `${data.name} · ${data.symbol}`;
    const bars = data.bars || [];
    const last = bars[bars.length - 1];
    const prev = bars[bars.length - 2];
    if (last && prev) {
      const change = ((last.c - prev.c) / prev.c) * 100;
      const color = change >= 0 ? '#26a69a' : '#ef5350';
      el('chartMeta').innerHTML = `<span style="color:${color}">${fmtNum(last.c)}　${change >= 0 ? '+' : ''}${change.toFixed(2)}%</span>　${data.timeframe}`;
    } else {
      el('chartMeta').textContent = data.timeframe;
    }
    renderSignalCard(data);
    chart.setData(data);
    renderLegend(data);
  } catch (err) {
    el('chartTitle').textContent = symbol;
    el('chartMeta').textContent = '加载失败';
    toast(`K 线加载失败：${err.message}`);
  }
}

function renderLegend(data) {
  const ind = data.indicators || {};
  const palette = ['#f6c343', '#4f9dff', '#b07cff'];
  let emaIndex = 0;
  const parts = [];
  Object.keys(ind).forEach((key) => {
    if (key.startsWith('donchian')) {
      parts.push(`<span style="color:#5b6b80">唐奇安通道</span>`);
    } else {
      parts.push(`<span style="color:${palette[emaIndex % palette.length]}">${key.toUpperCase()}</span>`);
      emaIndex += 1;
    }
  });
  parts.push('<span style="color:#c9d1d9">现价 / 止损 / 止盈</span>');
  parts.push('<span style="color:#7c8798">滚轮缩放 · 拖动平移 · 双击复位</span>');
  el('legend').innerHTML = [...new Set(parts)].join('');
}

/* ------------------------------ 扫描流程 ------------------------------ */

/* ------------------------------ 全市场分片 ------------------------------ */

// 每片 100 个：一片大约几十秒，扫完就能看，不会一次把界面拖死
const SLICE_SIZE = 100;

function marketMeta(key) {
  return ((state.meta && state.meta.markets) || []).find((m) => m.key === key) || null;
}

function jobCacheKey(market, timeframe, sliceSize, sliceIndex) {
  const offset = sliceSize ? sliceIndex * sliceSize : 0;
  return `${market}|${timeframe}|${sliceSize ? offset : '-'}`;
}

// totalOverride 用于首次扫描后拿到真实总数，重新生成分片下拉
function syncSliceControls(totalOverride) {
  const meta = marketMeta(state.market);
  const dynamic = !!(meta && meta.dynamic);
  el('sliceWrap').classList.toggle('hidden', !dynamic);
  el('btnNextSlice').classList.toggle('hidden', !dynamic);
  const select = el('sliceIndex');
  select.innerHTML = '';
  if (!dynamic) {
    state.sliceSize = 0;
    state.sliceIndex = 0;
    return;
  }

  state.sliceSize = SLICE_SIZE;
  const total = totalOverride || meta.count || 0;
  el('sliceWrap').title = meta.note || '全市场按片扫描';
  if (!total) {
    // 清单还没缓存：第一次扫描会先下载清单，拿到总数后再生成完整分片
    const option = document.createElement('option');
    option.value = '0';
    option.textContent = '第 1 片（首次扫描先拉清单）';
    select.appendChild(option);
    select.disabled = true;
    state.sliceIndex = 0;
    return;
  }

  select.disabled = false;
  const pages = Math.max(1, Math.ceil(total / state.sliceSize));
  state.sliceIndex = Math.min(state.sliceIndex, pages - 1);
  for (let i = 0; i < pages; i += 1) {
    const start = i * state.sliceSize + 1;
    const end = Math.min(total, (i + 1) * state.sliceSize);
    const option = document.createElement('option');
    option.value = String(i);
    option.textContent = `第 ${i + 1}/${pages} 片（${start}-${end} / 共 ${total}）`;
    select.appendChild(option);
  }
  select.value = String(state.sliceIndex);
}

function applyJob(job, cachedAt) {
  state.job = job;
  const done = job.done || 0;
  const total = job.total || 0;
  const percent = total > 0 ? Math.round((done / total) * 100) : 0;
  el('progressBar').style.width = `${percent}%`;

  const statusText = {
    idle: '尚未扫描',
    running: `扫描中 ${done}/${total}`,
    done: `完成 ${done}/${total}`,
    error: '扫描失败',
  }[job.status] || job.status;
  let meta = `${statusText} · ${job.timeframe}${job.elapsed ? ` · ${job.elapsed}s` : ''}`;
  if (job.slice_size > 0) {
    const pages = job.slice_count || 1;
    const index = Math.floor(job.offset / job.slice_size) + 1;
    const end = job.offset + job.slice_size;
    meta += ` · 第 ${index}/${pages} 片（${job.offset + 1}-${end} / 共 ${job.universe_total}）`;
    // 首次扫描会顺带拉到清单，这里把总数补回市场元信息，分片下拉才能建全
    const marketInfo = marketMeta(job.market);
    if (marketInfo && job.universe_total) {
      marketInfo.count = job.universe_total;
      if (!marketInfo.note || marketInfo.note.indexOf('尚未') === 0) {
        marketInfo.note = `清单已缓存 ${job.universe_total} 个标的`;
      }
    }
    state.sliceIndex = Math.floor(job.offset / job.slice_size);
    syncSliceControls(job.universe_total);
  }
  if (cachedAt) {
    const time = new Date(cachedAt).toLocaleTimeString('zh-CN', { hour12: false }).slice(0, 5);
    meta += ` · 缓存结果 ${time}（点「开始扫描」更新）`;
  }
  el('scanMeta').textContent = meta;

  renderTable(job.signals || []);
  renderErrors(job.errors || []);

  const running = job.status === 'running';
  el('btnScan').disabled = running;
  el('btnRefresh').disabled = running;
  if (job.slice_size > 0) {
    el('btnNextSlice').disabled = running;
    el('btnNextSlice').title = job.has_more ? '继续扫全市场的下一片' : '已经是最后一片';
  }

  if (job.status === 'done' && !cachedAt) {
    const key = jobCacheKey(job.market, job.timeframe, job.slice_size, Math.floor((job.offset || 0) / (job.slice_size || 1)));
    state.jobCache.set(key, { ...job, cachedAt: Date.now() });
  }
}

function restoreCachedJob() {
  const key = jobCacheKey(state.market, state.timeframe, state.sliceSize, state.sliceIndex);
  const cached = state.jobCache.get(key);
  if (!cached) return false;
  applyJob(cached, cached.cachedAt);
  return true;
}

function stopPoll() {
  if (state.timer) {
    clearInterval(state.timer);
    state.timer = null;
  }
}

function pollScan() {
  stopPoll();
  state.timer = setInterval(async () => {
    try {
      const job = await api('/api/scan/status');
      applyJob(job);
      if (job.status !== 'running') {
        stopPoll();
        if (job.status === 'error') toast(job.message || '扫描失败');
        else {
          autoSelectFirst();
          if (state.screen.expression) runScreen();
        }
      }
    } catch (err) { /* 网络抖动继续轮询 */ }
  }, 1200);
}

function autoSelectFirst() {
  if (state.selected) return;
  const first = document.querySelector('#signalTable tbody tr');
  if (!first) return;
  const signal = (state.job.signals || []).find((s) => s.symbol === first.dataset.symbol);
  if (signal) selectSignal(signal);
}

async function startScan(refresh) {
  el('btnScan').disabled = true;
  el('btnRefresh').disabled = true;
  try {
    const job = await api('/api/scan', {
      method: 'POST',
      body: JSON.stringify({
        market: state.market,
        timeframe: state.timeframe,
        min_score: parseFloat(el('minScore').value) || null,
        refresh,
        offset: state.sliceSize ? state.sliceIndex * state.sliceSize : 0,
        slice_size: state.sliceSize || 0,
      }),
    });
    applyJob(job);
    if (job.status === 'running') {
      pollScan();
    } else if (job.status === 'done') {
      autoSelectFirst();
      if (state.screen.expression) runScreen();
    } else if (job.status === 'error') {
      toast(job.message || '扫描失败');
    }
  } catch (err) {
    el('btnScan').disabled = false;
    el('btnRefresh').disabled = false;
    toast(`扫描请求失败：${err.message}`);
  }
}

function onScopeChange() {
  const previous = state.selected;
  // 有缓存就直接展示，绝不因为换市场/周期而自动重扫
  if (!restoreCachedJob()) startScan(false);
  if (state.screen.expression) runScreen();
  if (previous) {
    state.selected = previous;
    document.querySelectorAll('#signalTable tbody tr').forEach((tr) => {
      tr.classList.toggle('active', tr.dataset.symbol === previous);
    });
    loadCandles(previous);
  }
}

/* ------------------------------ 条件筛选 ------------------------------ */

async function runScreen() {
  const expression = el('screenExpr').value.trim();
  if (!expression) {
    clearScreen();
    return;
  }
  if (!state.job || state.job.status !== 'done') {
    toast('先等扫描完成再筛选');
    return;
  }
  try {
    const result = await api('/api/screener', {
      method: 'POST',
      body: JSON.stringify({ expression }),
    });
    state.screen = { expression, symbols: new Set(result.symbols) };
    el('screenMeta').textContent = `命中 ${result.count} 条`;
    renderTable(state.job.signals || []);
  } catch (err) {
    toast(`筛选失败：${err.message}`);
  }
}

function clearScreen() {
  state.screen = { expression: '', symbols: null };
  el('screenExpr').value = '';
  el('screenMeta').textContent = '';
  renderTable((state.job && state.job.signals) || []);
}

async function openFields() {
  const dialog = el('fieldsDialog');
  if (!dialog.dataset.loaded) {
    try {
      const { fields } = await api('/api/fields');
      const tbody = el('fieldsTable').querySelector('tbody');
      tbody.innerHTML = fields
        .map((f) => `<tr><td><code>${f.name}</code></td><td>${f.desc}</td></tr>`)
        .join('');
      dialog.dataset.loaded = '1';
    } catch (err) {
      toast(`字段说明加载失败：${err.message}`);
      return;
    }
  }
  dialog.showModal();
}

/* ------------------------------ 账本 ------------------------------ */

async function openJournal() {
  el('drawer').classList.remove('hidden');
  try {
    const { dates } = await api('/api/journal/dates');
    const select = el('journalDate');
    select.innerHTML = dates.map((d) => `<option value="${d}">${d}</option>`).join('');
    fillTrackScope(dates);
    if (!dates.length) {
      renderJournal([]);
      el('journalMeta').textContent = '还没有账本记录';
      return;
    }
    await loadJournal(dates[0]);
  } catch (err) {
    toast(`账本读取失败：${err.message}`);
  }
}

function fillTrackScope(dates) {
  const select = el('trackScope');
  const current = select.value || state.track.scope;
  select.innerHTML = '<option value="all">全部账本</option>'
    + dates.map((d) => `<option value="${d}">${d}</option>`).join('');
  select.value = dates.includes(current) || current === 'all' ? current : 'all';
  state.track.scope = select.value;
}

async function loadJournal(date) {
  try {
    const data = await api(`/api/journal?date=${encodeURIComponent(date)}`);
    renderJournal(data.records || []);
    el('journalMeta').textContent = `${data.date} · ${data.records.length} 条`;
  } catch (err) {
    toast(`账本读取失败：${err.message}`);
  }
}

function renderJournal(records) {
  const tbody = el('journalTable').querySelector('tbody');
  tbody.innerHTML = '';
  records.forEach((r) => {
    const tr = document.createElement('tr');
    tr.innerHTML = `
      <td><strong>${r.symbol}</strong> <span class="muted">${r.name || ''}</span></td>
      <td>${directionTag(r.direction)}</td>
      <td class="num">${Number(r.score).toFixed(1)}</td>
      <td class="num">${fmtNum(r.price)}</td>
      <td class="num" style="color:#ef5350">${fmtNum(r.stop_loss)}</td>
      <td class="num" style="color:#26a69a">${fmtNum(r.take_profit)}</td>
      <td class="muted">${(r.created_at || '').replace('T', ' ').slice(0, 16)}</td>
    `;
    tbody.appendChild(tr);
  });
  el('journalEmpty').classList.toggle('hidden', records.length > 0);
}

/* --------------------------- T+N 表现跟踪 --------------------------- */

function switchDrawerTab(pane) {
  document.querySelectorAll('.drawer-tabs .tab').forEach((btn) => {
    btn.classList.toggle('active', btn.dataset.pane === pane);
  });
  el('journalPane').classList.toggle('hidden', pane !== 'journal');
  el('trackPane').classList.toggle('hidden', pane !== 'track');
  if (pane === 'track' && !state.track.data) loadTracking(false);
}

async function loadTracking(refresh) {
  el('trackMeta').textContent = '核算中…';
  el('trackMeta').title = '';
  try {
    const data = await api(
      `/api/tracking?date=${encodeURIComponent(state.track.scope)}&refresh=${refresh ? 'true' : 'false'}`,
    );
    state.track.data = data;
    renderTracking();
  } catch (err) {
    el('trackMeta').textContent = '';
    toast(`跟踪核算失败：${err.message}`);
  }
}

function fmtPct(v) {
  if (v === null || v === undefined) return '—';
  const cls = v > 0 ? 'pct-up' : v < 0 ? 'pct-down' : 'pct-flat';
  return `<span class="${cls}">${v > 0 ? '+' : ''}${Number(v).toFixed(2)}%</span>`;
}

function renderTracking() {
  const data = state.track.data;
  const horizons = (data && data.horizons) || [5, 10, 20];
  const keep = horizons.includes(state.track.horizon) ? state.track.horizon : horizons[0];
  const select = el('trackHorizon');
  select.innerHTML = horizons.map((h) => `<option value="${h}">${h} 根</option>`).join('');
  select.value = String(keep);
  state.track.horizon = keep;

  if (data.message) {
    el('trackMeta').textContent = data.message;
  } else {
    const s = data.summary || {};
    const parts = [`共 ${s.records || 0} 条`];
    if (s.done) parts.push(`走完 ${s.done}`);
    if (s.running) parts.push(`进行中 ${s.running}`);
    if (s.pending) parts.push(`待跟踪 ${s.pending}`);
    if (s.no_data) parts.push(`无行情 ${s.no_data}`);
    el('trackMeta').textContent = parts.join(' · ');
    if (data.errors && data.errors.length) {
      el('trackMeta').title = data.errors.map((e) => `${e.symbol} ${e.timeframe}: ${e.error}`).join('\n');
    }
  }
  renderTrackDetail(data, keep);
  renderTrackStats(data, keep, state.track.group);
}

function renderTrackDetail(data, horizon) {
  const tbody = el('trackTable').querySelector('tbody');
  tbody.innerHTML = '';
  const rows = (data.records || []).slice().sort((a, b) => (b.score || 0) - (a.score || 0));
  rows.forEach((rec) => {
    const result = (rec.results || []).find((r) => r.horizon === horizon)
      || { status: 'pending', bars: 0 };
    const meta = TRACK_STATUS[result.status] || TRACK_STATUS.pending;
    const progress = ['open', 'pending'].includes(result.status)
      ? ` <span class="muted">${result.bars || 0}/${horizon}</span>`
      : '';
    const tr = document.createElement('tr');
    tr.innerHTML = `
      <td><strong>${rec.symbol}</strong> <span class="muted">${rec.name || ''}</span></td>
      <td>${directionTag(rec.direction)}</td>
      <td><span class="tag phase-${rec.phase || 'none'}">${rec.phase_label || PHASE_LABEL[rec.phase] || '—'}</span></td>
      <td class="muted">${TF_LABEL[rec.timeframe] || rec.timeframe}</td>
      <td class="muted">${(rec.entry_time || rec.created_at || '').replace('T', ' ').slice(0, 16)}</td>
      <td class="num">${fmtNum(rec.entry_price)}</td>
      <td class="${meta.cls}">${meta.label}${progress}</td>
      <td class="num">${fmtPct(result.return_pct)}</td>
      <td class="num">${fmtPct(result.mfe_pct)}</td>
      <td class="num">${fmtPct(result.mae_pct)}</td>
    `;
    if (result.same_bar) tr.title = '同根 K 线同时触及止盈与止损，按先止损计';
    tbody.appendChild(tr);
  });
  const empty = el('trackEmpty');
  empty.textContent = rows.length
    ? ''
    : '暂无跟踪数据：先扫描并「写入账本」，等行情走出后续 K 线后再看。';
  empty.classList.toggle('hidden', rows.length > 0);
}

function renderTrackStats(data, horizon, group) {
  el('trackGroupLabel').textContent = TRACK_GROUP_LABEL[group] || group;
  const table = (data.stats || []).find((t) => t.horizon === horizon);
  const tbody = el('trackStatsTable').querySelector('tbody');
  tbody.innerHTML = '';
  const labels = TRACK_GROUP_VALUES[group] || {};
  const groups = (table && table.groups && table.groups[group]) || [];
  const rows = table ? [{ key: '整体', ...table.overall }] : [];
  groups.forEach((g) => rows.push({ ...g, key: labels[g.key] || g.key }));

  rows.forEach((row) => {
    const tpRate = row.tp_rate;
    const tpCls = tpRate === null || tpRate === undefined
      ? 'pct-flat'
      : tpRate >= 50 ? 'pct-up' : 'pct-down';
    const tr = document.createElement('tr');
    tr.innerHTML = `
      <td>${row.key}</td>
      <td class="num">${row.evaluated || 0}</td>
      <td class="num">${row.tp || 0}</td>
      <td class="num">${row.sl || 0}</td>
      <td class="num"><span class="${tpCls}">${tpRate === null || tpRate === undefined ? '—' : `${Number(tpRate).toFixed(1)}%`}</span></td>
      <td class="num">${fmtPct(row.avg_return)}</td>
      <td class="num">${fmtPct(row.avg_mfe)}</td>
      <td class="num">${fmtPct(row.avg_mae)}</td>
    `;
    tbody.appendChild(tr);
  });
  const evaluated = table && table.overall ? table.overall.evaluated : 0;
  el('trackStatsEmpty').classList.toggle('hidden', evaluated > 0);
}

/* ------------------------------ 邮件告警 ------------------------------ */

async function openAlerts() {
  const dialog = el('alertsDialog');
  el('alertsStatus').textContent = '加载中…';
  try {
    renderAlerts(await api('/api/alerts'));
  } catch (err) {
    el('alertsStatus').textContent = `告警配置读取失败：${err.message}`;
  }
  dialog.showModal();
}

function renderAlerts(info) {
  const email = (info.channels || []).find((c) => c.name === 'email');
  const rows = [
    `总开关 <b class="${info.enabled ? 'ok' : 'bad'}">${info.enabled ? '已启用' : '未启用'}</b>`,
    `分数门槛 <b>${Number(info.min_score).toFixed(0)}</b>　去重窗口 <b>${info.dedupe_hours}</b> 小时　单封上限 <b>${info.max_per_message}</b> 条`,
  ];
  if (email) {
    rows.push(`SMTP <b>${email.host}:${email.port}</b>（${email.use_ssl ? 'SSL' : 'STARTTLS'}）`);
    rows.push(`发件人 <b>${email.from || '—'}</b>　收件人 <b>${(email.to || []).join(', ') || '—'}</b>`);
    rows.push(`配置状态 <b class="${email.configured ? 'ok' : 'bad'}">${email.configured ? '完整' : '不完整'}</b>`);
  } else {
    rows.push('<b class="bad">没有已启用的渠道</b>：在 config/default.yaml 的 alerts.email 里填写 SMTP 并设 enabled: true');
  }
  el('alertsStatus').innerHTML = rows.join('<br />');
}

async function sendAlert(kind) {
  const path = kind === 'test' ? '/api/alerts/test' : '/api/alerts/push';
  el('alertMeta').textContent = '发送中…';
  try {
    const result = await api(path, { method: 'POST' });
    el('alertMeta').textContent = '';
    toast(result.message);
    if (result.sent > 0) renderAlerts(await api('/api/alerts'));
  } catch (err) {
    el('alertMeta').textContent = '';
    toast(`${kind === 'test' ? '测试' : '推送'}失败：${err.message}`);
  }
}

/* ------------------------------ AI 复核 ------------------------------ */

async function openReview() {
  if (!state.selected) {
    toast('先从左侧选一个标的，再做 AI 复核');
    return;
  }
  const dialog = el('reviewDialog');
  el('reviewTitle').textContent = `AI 复核 · ${state.selected}`;
  el('reviewMeta').textContent = '';
  el('reviewBody').textContent = '正在复核…（首次调用模型通常需要几秒）';
  dialog.showModal();
  try {
    const data = await api('/api/review', {
      method: 'POST',
      body: JSON.stringify({ symbol: state.selected, timeframe: effectiveTimeframe() }),
    });
    const review = data.review || {};
    el('reviewTitle').textContent = `AI 复核 · ${data.name || data.symbol} · ${TF_LABEL[data.timeframe] || data.timeframe}`;
    el('reviewMeta').textContent = [
      `模型 ${review.model || '—'}`,
      review.cached ? '命中缓存' : '',
      review.tokens ? `${review.tokens} tokens` : '',
    ].filter(Boolean).join(' · ');
    el('reviewBody').textContent = review.text || '（模型没有返回内容）';
  } catch (err) {
    el('reviewMeta').textContent = '';
    el('reviewBody').textContent = `复核失败：${err.message}`;
  }
}

/* ------------------------------ 策略回测 ------------------------------ */

const BT_EXIT_LABEL = { tp: '止盈', sl: '止损', timeout: '到期', open: '未平仓' };

function pctText(v) {
  if (v === null || v === undefined) return '—';
  return `${v > 0 ? '+' : ''}${Number(v).toFixed(2)}%`;
}

function pctClass(v) {
  if (v === null || v === undefined) return 'pct-flat';
  if (v > 0) return 'pct-up';
  if (v < 0) return 'pct-down';
  return 'pct-flat';
}

function openBacktest() {
  const marketSelect = el('btMarket');
  const tfSelect = el('btTimeframe');
  if (!marketSelect.options.length && state.meta) {
    state.meta.markets.forEach((m) => {
      const option = document.createElement('option');
      option.value = m.key;
      option.textContent = m.dynamic ? `${m.label}（分片）` : m.label;
      marketSelect.appendChild(option);
    });
    state.meta.timeframes.forEach((tf) => {
      const option = document.createElement('option');
      option.value = tf.key;
      option.textContent = tf.label;
      tfSelect.appendChild(option);
    });
  }
  marketSelect.value = state.market;
  tfSelect.value = state.timeframe;
  el('btMinScore').value = el('minScore').value || 60;
  el('btMeta').textContent = state.sliceSize
    ? `第 ${state.sliceIndex + 1} 片（每片 ${state.sliceSize} 个标的）`
    : '当前市场全部标的';
  el('backtestDialog').showModal();
}

function applyBacktest(job) {
  state.bt.job = job;
  const done = job.done || 0;
  const total = job.total || 0;
  el('btProgress').style.width = `${total > 0 ? Math.round((done / total) * 100) : 0}%`;

  if (job.status === 'running') {
    el('btMeta').textContent = `回测中 ${done}/${total} · ${job.elapsed}s`;
    return;
  }
  el('btnRunBacktest').disabled = false;
  if (job.status === 'error') {
    el('btMeta').textContent = `回测失败：${job.message}`;
    return;
  }
  if (job.status === 'done') {
    el('btMeta').textContent = `完成 ${total} 个标的 · ${job.elapsed}s`;
    renderBacktest(job.result);
    return;
  }
  el('btMeta').textContent = '尚未回测';
}

function pollBacktest() {
  stopBacktestPoll();
  state.bt.timer = setInterval(async () => {
    try {
      const job = await api('/api/backtest/status');
      applyBacktest(job);
      if (job.status !== 'running') stopBacktestPoll();
    } catch (err) { /* 网络抖动继续轮询 */ }
  }, 1500);
}

function stopBacktestPoll() {
  if (state.bt.timer) {
    clearInterval(state.bt.timer);
    state.bt.timer = null;
  }
}

async function runBacktest() {
  const market = el('btMarket').value;
  const info = marketMeta(market);
  const dynamic = !!(info && info.dynamic);
  // 全市场不传分片会一次回放上万个标的，这里强制按当前分片（默认第 1 片 100 个）
  const sliceSize = dynamic ? (state.sliceSize || SLICE_SIZE) : 0;
  const offset = dynamic ? state.sliceIndex * sliceSize : 0;

  el('btnRunBacktest').disabled = true;
  el('btMeta').textContent = '回测中…（首次要拉历史行情，会慢一些）';
  try {
    const job = await api('/api/backtest', {
      method: 'POST',
      body: JSON.stringify({
        market,
        timeframe: el('btTimeframe').value,
        min_score: parseFloat(el('btMinScore').value) || null,
        bars: parseInt(el('btBars').value, 10) || 400,
        max_hold: parseInt(el('btHold').value, 10) || 20,
        step: parseInt(el('btStep').value, 10) || 1,
        offset,
        slice_size: sliceSize,
      }),
    });
    applyBacktest(job);
    if (job.status === 'running') pollBacktest();
  } catch (err) {
    el('btnRunBacktest').disabled = false;
    el('btMeta').textContent = `回测请求失败：${err.message}`;
  }
}

function renderBacktest(result) {
  if (!result) return;
  state.bt.result = result;
  const s = result.summary || {};
  const cards = [
    ['成交笔数', s.trades ?? 0, `已平仓 ${s.closed ?? 0}`, ''],
    ['止盈率', s.win_rate === null || s.win_rate === undefined ? '—' : `${s.win_rate}%`, `止盈 ${s.tp ?? 0} / 止损 ${s.sl ?? 0}`, ''],
    ['平均收益', pctText(s.avg_return), `盈亏比 ${s.profit_factor ?? '—'}`, pctClass(s.avg_return)],
    ['平均盈利', pctText(s.avg_win), '止盈单平均', pctClass(s.avg_win)],
    ['平均亏损', pctText(s.avg_loss), '止损单平均', pctClass(s.avg_loss)],
    ['最大回撤', s.max_drawdown === null || s.max_drawdown === undefined ? '—' : `-${s.max_drawdown}%`, '等额本金顺序累加', 'pct-down'],
    ['平均持有', s.avg_bars === null || s.avg_bars === undefined ? '—' : `${s.avg_bars} 根`, `上限 ${result.settings.max_hold} 根`, ''],
  ];
  el('btCards').innerHTML = cards
    .map(
      ([k, v, h, cls]) =>
        `<div class="bt-card"><div class="k">${k}</div><div class="v ${cls}">${v}</div><div class="h">${h}</div></div>`
    )
    .join('');
  renderBtGroups();
  renderBtTrades(result);
}

function renderBtGroups() {
  const result = state.bt.result;
  const tbody = el('btGroupTable').querySelector('tbody');
  tbody.innerHTML = '';
  const rows = (result && result.groups && result.groups[el('btGroup').value]) || [];
  el('btGroupEmpty').style.display = rows.length ? 'none' : '';
  rows.forEach((row) => {
    const tr = document.createElement('tr');
    tr.innerHTML = `
      <td>${row.group}</td>
      <td class="num">${row.trades}</td>
      <td class="num">${row.tp}</td>
      <td class="num">${row.sl}</td>
      <td class="num">${row.timeout}</td>
      <td class="num">${row.win_rate === null ? '—' : `${row.win_rate}%`}</td>
      <td class="num ${pctClass(row.avg_return)}">${pctText(row.avg_return)}</td>
      <td class="num">${row.max_drawdown === null ? '—' : `-${row.max_drawdown}%`}</td>`;
    tbody.appendChild(tr);
  });
}

function renderBtTrades(result) {
  const tbody = el('btTradeTable').querySelector('tbody');
  tbody.innerHTML = '';
  const trades = (result.trades || []).slice(0, 50);
  el('btTradeEmpty').style.display = trades.length ? 'none' : '';
  trades.forEach((trade) => {
    const tr = document.createElement('tr');
    const exit = BT_EXIT_LABEL[trade.exit_reason] || trade.exit_reason;
    tr.innerHTML = `
      <td>${trade.symbol}</td>
      <td class="${trade.direction === 'long' ? 'pct-up' : 'pct-down'}">${DIR_LABEL[trade.direction] || trade.direction}</td>
      <td>${trade.phase_label || '—'}</td>
      <td>${trade.entry_at || '—'}</td>
      <td class="num">${fmtNum(trade.entry_price)}</td>
      <td>${exit}</td>
      <td class="num ${pctClass(trade.return_pct)}">${pctText(trade.return_pct)}</td>
      <td class="num">${trade.bars_held}</td>`;
    tbody.appendChild(tr);
  });
}

/* ------------------------------ 初始化 ------------------------------ */

let chart = null;

async function init() {
  chart = new KChart(el('chart'), el('tooltip'), el('chartHint'));

  try {
    const health = await api('/api/health');
    el('healthDot').classList.add('ok');
    el('healthText').textContent = `在线 · v${health.version} · ${health.instruments} 个标的`;
  } catch (err) {
    el('healthDot').classList.add('bad');
    el('healthText').textContent = '接口不可用';
  }

  try {
    const meta = await api('/api/markets');
    state.meta = meta;
    state.timeframe = meta.default_timeframe;
    const marketSelect = el('market');
    meta.markets.forEach((m) => {
      const option = document.createElement('option');
      option.value = m.key;
      if (m.dynamic) {
        const count = m.count ? m.count.toLocaleString('zh-CN') : '未缓存';
        option.textContent = `${m.label}（${count} · 分片）`;
        option.title = m.note || '';
      } else {
        option.textContent = `${m.label}（${m.count}）`;
      }
      marketSelect.appendChild(option);
    });
    syncSliceControls();
    const tfSelect = el('timeframe');
    const chartTf = el('chartTimeframe');
    meta.timeframes.forEach((tf) => {
      const scanOption = document.createElement('option');
      scanOption.value = tf.key;
      scanOption.textContent = tf.label;
      if (tf.key === meta.default_timeframe) scanOption.selected = true;
      tfSelect.appendChild(scanOption);

      const chartOption = document.createElement('option');
      chartOption.value = tf.key;
      chartOption.textContent = tf.label;
      chartTf.appendChild(chartOption);
    });
    chartTf.value = 'auto';
    el('minScore').value = Math.round(meta.default_min_score);
  } catch (err) {
    toast(`加载配置失败：${err.message}`);
  }

  el('market').addEventListener('change', (e) => {
    state.market = e.target.value;
    state.sliceIndex = 0;
    syncSliceControls();
    onScopeChange();
  });
  el('sliceIndex').addEventListener('change', (e) => {
    state.sliceIndex = Number(e.target.value) || 0;
    if (!restoreCachedJob()) startScan(false);
  });
  el('btnNextSlice').addEventListener('click', () => {
    const job = state.job;
    if (!job || !job.slice_size) return;
    if (!job.has_more) {
      toast('已经是最后一片了，想看前面的分片用「分片」下拉切换');
      return;
    }
    state.sliceIndex = Math.floor(job.offset / job.slice_size) + 1;
    syncSliceControls(job.universe_total);
    if (!restoreCachedJob()) startScan(false);
  });
  el('timeframe').addEventListener('change', (e) => {
    state.timeframe = e.target.value;
    onScopeChange();
  });
  el('chartTimeframe').addEventListener('change', (e) => {
    state.chartTimeframe = e.target.value;
    if (state.selected) loadCandles(state.selected);
  });
  el('chartType').value = state.chartType;
  el('chartType').addEventListener('change', (e) => {
    state.chartType = e.target.value;
    localStorage.setItem('kstock.chartType', state.chartType);
    chart.setType(state.chartType);
  });
  el('onlyActionable').addEventListener('change', () => renderTable((state.job && state.job.signals) || []));
  el('onlyEarly').addEventListener('change', () => renderTable((state.job && state.job.signals) || []));

  // 条件筛选
  el('btnScreen').addEventListener('click', runScreen);
  el('btnScreenClear').addEventListener('click', clearScreen);
  el('screenExpr').addEventListener('keydown', (e) => {
    if (e.key === 'Enter') runScreen();
  });
  el('screenPreset').addEventListener('change', (e) => {
    if (!e.target.value) return;
    el('screenExpr').value = e.target.value;
    runScreen();
    e.target.value = '';
  });
  el('btnFields').addEventListener('click', openFields);
  el('btnCloseFields').addEventListener('click', () => el('fieldsDialog').close());

  // 邮件告警
  el('btnAlerts').addEventListener('click', openAlerts);
  el('btnCloseAlerts').addEventListener('click', () => el('alertsDialog').close());
  el('btnAlertTest').addEventListener('click', () => sendAlert('test'));
  el('btnAlertPush').addEventListener('click', () => sendAlert('push'));

  // AI 复核
  el('btnReview').addEventListener('click', openReview);
  el('btnCloseReview').addEventListener('click', () => el('reviewDialog').close());

  // 策略回测
  el('btnBacktest').addEventListener('click', openBacktest);
  el('btnCloseBacktest').addEventListener('click', () => el('backtestDialog').close());
  el('btnRunBacktest').addEventListener('click', runBacktest);
  el('btGroup').addEventListener('change', renderBtGroups);

  // 表头点击：降序 -> 升序 -> 还原
  document.querySelectorAll('#signalTable thead th[data-key]').forEach((th) => {
    th.addEventListener('click', () => {
      const key = th.dataset.key;
      if (state.sort.key !== key) state.sort = { key, dir: -1 };
      else if (state.sort.dir === -1) state.sort = { key, dir: 1 };
      else if (state.sort.dir === 1) state.sort = { key: null, dir: 0 };
      else state.sort = { key, dir: -1 };
      updateSortMarks();
      renderTable((state.job && state.job.signals) || []);
    });
  });
  updateSortMarks();

  el('btnScan').addEventListener('click', () => startScan(false));
  el('btnRefresh').addEventListener('click', () => startScan(true));
  el('btnSave').addEventListener('click', async () => {
    try {
      const result = await api('/api/journal/save', { method: 'POST' });
      state.track.data = null; // 账本变了，跟踪结果需要重算
      toast(result.message);
    } catch (err) {
      toast(`写入失败：${err.message}`);
    }
  });
  el('btnJournal').addEventListener('click', openJournal);
  el('btnCloseDrawer').addEventListener('click', () => el('drawer').classList.add('hidden'));
  el('journalDate').addEventListener('change', (e) => loadJournal(e.target.value));

  // 账本抽屉：信号列表 / T+N 表现跟踪
  document.querySelectorAll('.drawer-tabs .tab').forEach((btn) => {
    btn.addEventListener('click', () => switchDrawerTab(btn.dataset.pane));
  });
  el('trackHorizon').addEventListener('change', (e) => {
    state.track.horizon = Number(e.target.value);
    renderTracking();
  });
  el('trackGroup').addEventListener('change', (e) => {
    state.track.group = e.target.value;
    renderTracking();
  });
  el('trackScope').addEventListener('change', (e) => {
    state.track.scope = e.target.value;
    state.track.data = null;
    loadTracking(false);
  });
  el('btnTrackRefresh').addEventListener('click', () => loadTracking(true));

  startScan(false);
}

document.addEventListener('DOMContentLoaded', init);
