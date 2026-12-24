/* KStock 看盘前端：无第三方依赖，K 线为 canvas 自绘。 */

const MARKET_LABEL = { us: '美股', futures: '期货', forex: '外汇', crypto: '加密' };
const DIR_LABEL = { long: '做多', short: '做空', none: '观望' };
const REGIME_LABEL = { trend_up: '上升趋势', trend_down: '下降趋势', range: '震荡', high_vol: '高波动' };
const PHASE_LABEL = { base: '箱体整理', breakout: '突破初期', trend: '趋势中段', extended: '趋势末段', reversal: '潜在反转', none: '—' };
const DIR_COLOR = { long: '#26a69a', short: '#ef5350', none: '#8a8f98' };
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
  // 条件筛选：expression 为条件方块拼出来的表达式，symbols 为命中集合
  screen: { expression: '', symbols: null, conds: [] },
  // 筛选字段清单（/api/fields），用于输入框的智能提示
  fields: [],
  // T+N 表现跟踪：data 为 /api/tracking 结果，horizon 为当前持有期
  track: { data: null, horizon: 5, group: 'phase_label', scope: 'all' },
  // 策略回测：job 为最近一次任务，result 为完成后解析出的统计
  bt: { job: null, timer: null, result: null },
  // 设置弹窗数据（/api/settings）
  settings: null,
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
      // 桌面端习惯：按住往右拖 = 图表内容右移，露出更早的历史 K 线
      const shift = (x - this.drag.x) / this.geo.barW;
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
    const rows = [`<div style="color:#8a8f98">${fmtTime(bar.t)}</div>`];
    rows.push(`<div class="${color}">开 ${fmtNum(bar.o)}　高 ${fmtNum(bar.h)}</div>`);
    rows.push(`<div class="${color}">低 ${fmtNum(bar.l)}　收 ${fmtNum(bar.c)}</div>`);
    rows.push(`<div class="${color}">涨跌 ${change >= 0 ? '+' : ''}${change.toFixed(2)}%　量 ${fmtNum(bar.v)}</div>`);
    Object.entries(ind).forEach(([key, series]) => {
      const value = series[index];
      if (value !== null && value !== undefined) {
        rows.push(`<div style="color:#8a8f98">${key.toUpperCase()} ${fmtNum(value)}</div>`);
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
    ctx.strokeStyle = '#1a1e24';
    ctx.fillStyle = '#8a8f98';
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
    const bodyW = Math.max(this.type === 'candle' ? 2 : 1, barW * 0.66);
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
        // 外汇这类低波动品种单根实体常常不到 1px，画出来跟美国线没差别；
        // 给实体兜一个 2px 最小高度（上下居中），保证蜡烛图一眼能认出来
        const bodyH = Math.max(2, bottom - top);
        ctx.fillRect(x - bodyW / 2, top - (bodyH - (bottom - top)) / 2, bodyW, bodyH);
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
      ctx.strokeStyle = '#e8b34a';
      ctx.lineWidth = 1.4;
      ctx.stroke();
      ctx.lineTo(xOf(end - 1), padT + priceH);
      ctx.lineTo(xOf(start), padT + priceH);
      ctx.closePath();
      ctx.fillStyle = 'rgba(232,179,74,.10)';
      ctx.fill();
      ctx.lineWidth = 1;
    }

    // 指标线
    const style = {
      donchian_upper: { color: '#4d545c', width: 1, dash: [4, 3] },
      donchian_lower: { color: '#4d545c', width: 1, dash: [4, 3] },
    };
    const palette = ['#e8b34a', '#6d9bc3', '#9c86c4'];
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
        { price: signal.price, color: '#e8e6e1', label: `现价 ${fmtNum(signal.price)}` },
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
      ctx.fillStyle = '#3b4149';
      ctx.fillText('该标的无成交量数据（外汇/指数常见）', 6, volTop + volH / 2);
    }    ctx.restore();

    // 成交量区上边界
    ctx.strokeStyle = '#1a1e24';
    ctx.beginPath();
    ctx.moveTo(0, volTop - 0.5);
    ctx.lineTo(plotW, volTop - 0.5);
    ctx.stroke();

    // 十字光标
    if (this.hover) {
      const x = xOf(this.hover.index);
      const y = Math.min(this.hover.y, H - padB);
      ctx.strokeStyle = 'rgba(138,143,152,.45)';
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

// 高一级周期方向标签：日线看周线（周线由日线重采样），逆风时标橙色
function mtfTag(signal) {
  const dir = signal && signal.mtf_dir;
  if (!dir || dir === 'none') return '';
  const label = signal.mtf_label || '高周期';
  const word = dir === 'up' ? '多头' : '空头';
  const cls = signal.mtf_conflict ? 'mtf-bad' : 'mtf-ok';
  const suffix = signal.mtf_conflict ? '，与本单方向相反（逆风）' : '';
  const title = `${label} EMA20/50 ${word}排列${suffix}`;
  return `<span class="tag ${cls}" title="${title}">${label}${dir === 'up' ? '↑' : '↓'}</span>`;
}

// 同簇去重标签：本簇还有几只相关标的被合并掉了（龙头/波动最大见信号理由）
function clusterTag(signal) {
  const size = Number(signal && signal.cluster_size) || 0;
  if (size < 2) return '';
  const leader = signal.cluster_leader || '—';
  const volatile = signal.cluster_volatile || '—';
  const title = `同簇 ${size} 只（同方向高相关），只保留阶段分最高的一条；簇内成交额最大 ${leader}（龙头）、波动最大 ${volatile}`;
  return `<span class="tag mtf-ok" title="${title}">同簇×${size}</span>`;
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
    const color = DIR_COLOR[s.direction] || '#8a8f98';
    const phaseLabel = s.phase_label || PHASE_LABEL[s.phase] || '—';
    const phaseScore = Math.round(s.phase_score || 0);
    const phaseTitle = `${s.phase_note || ''}${phaseScore ? `（阶段分 ${phaseScore}）` : ''}`;
    tr.innerHTML = `
      <td><strong>${s.symbol}</strong></td>
      <td>${s.name}</td>
      <td class="muted">${MARKET_LABEL[s.asset_class] || s.asset_class}</td>
      <td>${directionTag(s.direction)}</td>
      <td class="num"><span class="score-bar"><i style="width:${Math.max(2, s.score * 0.28)}px;background:${color}"></i>${s.score.toFixed(1)}</span></td>
      <td><span class="tag phase-${s.phase || 'none'}" title="${phaseTitle}">${phaseLabel}</span>${mtfTag(s)}${clusterTag(s)}</td>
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
  const merged = (state.job && state.job.duplicates ? state.job.duplicates.length : 0);
  const mergedText = merged ? ` · 同簇合并 ${merged} 条` : '';
  el('tableMeta').textContent = state.job
    ? `共 ${signals.length} 条 · 可交易 ${actionable} · ${state.job.timeframe}${mergedText}`
    : '—';
}

// 拉取失败的分类（后端 DataUnavailable.kind）：区分「该重试」与「这个标的别要了」
const ERROR_KIND_LABEL = {
  rate_limit: '限流，稍后重试',
  upstream: '行情源异常',
  network: '网络异常',
  parse: '数据解析失败',
  not_found: '无数据 / 代码失效',
  unsupported: '周期不支持',
};

function renderErrors(errors) {
  const box = el('errors');
  box.innerHTML = '';
  (errors || []).forEach((e) => {
    const div = document.createElement('div');
    const kind = ERROR_KIND_LABEL[e.kind] || '';
    div.textContent = `! ${e.symbol}: ${e.error}${kind ? `（${kind}）` : ''}`;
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
  const color = DIR_COLOR[s.direction] || '#8a8f98';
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
      ${mtfTag(s)}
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
    ${s.phase_note ? `<div class="sc-warn">${s.phase_note}</div>` : ''}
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
  const palette = ['#e8b34a', '#6d9bc3', '#9c86c4'];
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
  parts.push('<span style="color:#e8e6e1">现价 / 止损 / 止盈</span>');
  parts.push('<span style="color:#8a8f98">滚轮缩放 · 拖动平移 · 双击复位</span>');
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

// 市场下拉：按 /api/markets 的分组重建（保存设置后市场开关变了也要能即时生效）
function fillMarketSelect(meta) {
  const marketSelect = el('market');
  const current = marketSelect.value || state.market;
  marketSelect.innerHTML = '';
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
  const keys = meta.markets.map((m) => m.key);
  marketSelect.value = keys.includes(current) ? current : 'all';
  state.market = marketSelect.value;
  syncSliceControls();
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
  // 缓存来源：前端命中（cachedAt）或后端命中（job.cached + cached_at）
  const cacheStamp = cachedAt || (job.cached && job.cached_at ? job.cached_at * 1000 : 0);
  if (cacheStamp) {
    const time = new Date(cacheStamp).toLocaleTimeString('zh-CN', { hour12: false }).slice(0, 5);
    meta += ` · 缓存结果 ${time}（点「开始扫描」强制更新）`;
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

  if (job.status === 'done') {
    const key = jobCacheKey(job.market, job.timeframe, job.slice_size, Math.floor((job.offset || 0) / (job.slice_size || 1)));
    state.jobCache.set(key, { ...job, cachedAt: cacheStamp || Date.now() });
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

// 条件方块：每个 {field, op, value} 加起来就是「字段 关系 数值 and ...」
function condExpression() {
  return state.screen.conds.map((c) => `${c.field} ${c.op} ${c.value}`).join(' and ');
}

function fieldNames() {
  return (state.fields || []).map((f) => f.name);
}

function renderChips() {
  const box = el('condChips');
  box.innerHTML = '';
  state.screen.conds.forEach((cond, index) => {
    const chip = document.createElement('span');
    chip.className = 'chip';
    chip.innerHTML = `<span>${cond.field} ${cond.op} ${cond.display}</span><i data-index="${index}" title="删除">×</i>`;
    chip.querySelector('i').addEventListener('click', () => {
      state.screen.conds.splice(index, 1);
      renderChips();
      if (state.screen.conds.length) runScreen();
      else clearScreen();
    });
    box.appendChild(chip);
  });
}

function pickField(name) {
  el('condField').value = name;
  el('fieldSuggest').classList.add('hidden');
  el('condValue').focus();
}

function renderSuggest() {
  const box = el('fieldSuggest');
  const token = el('condField').value.trim().toLowerCase();
  // 点开就看到全部字段（含说明），输入关键字按字段名/说明过滤
  const items = (state.fields || []).filter(
    (f) => !token || f.name.toLowerCase().includes(token) || (f.desc || '').includes(token),
  );
  if (!items.length) {
    box.classList.add('hidden');
    box.innerHTML = '';
    return;
  }
  box.classList.add('fields');
  box.innerHTML =
    `<div class="suggest-hint">点击选择字段 · 共 ${items.length} 个${token ? '（已按关键字过滤）' : '，也可以直接输入过滤'}</div>` +
    items
      .map(
        (f) =>
          `<div class="suggest-item" data-name="${f.name}"><b>${f.name}</b><span>${f.desc}</span></div>`,
      )
      .join('');
  box.classList.remove('hidden');
  box.querySelectorAll('.suggest-item').forEach((node) => {
    // mousedown 早于 blur，先选中再让输入框失焦
    node.addEventListener('mousedown', (event) => {
      event.preventDefault();
      pickField(node.dataset.name);
    });
  });
}

function addCondition() {
  const field = el('condField').value.trim();
  const op = el('condOp').value;
  const raw = el('condValue').value.trim();
  if (!field) {
    toast('先选一个字段，可以直接输入 k 从提示里挑');
    return;
  }
  if (!fieldNames().includes(field)) {
    toast(`没有这个字段：${field}，点「字段说明」看全部可用字段`);
    return;
  }
  if (!raw) {
    toast('填一个数值再添加');
    return;
  }
  // 数字按数值比较；文字（如 phase 的 breakout）自动加引号
  const isNumber = /^-?\d+(\.\d+)?$/.test(raw);
  const value = isNumber ? raw : `"${raw.replace(/"/g, '')}"`;
  state.screen.conds.push({ field, op, value, display: raw });
  el('condField').value = '';
  el('condValue').value = '';
  el('fieldSuggest').classList.add('hidden');
  renderChips();
  el('condField').focus();
}

async function runScreen() {
  const expression = condExpression();
  state.screen.expression = expression;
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
    state.screen.symbols = new Set(result.symbols);
    el('screenMeta').textContent = `命中 ${result.count} 条`;
    renderTable(state.job.signals || []);
  } catch (err) {
    toast(`筛选失败：${err.message}`);
  }
}

function clearScreen() {
  state.screen = { expression: '', symbols: null, conds: [] };
  renderChips();
  el('screenMeta').textContent = '';
  renderTable((state.job && state.job.signals) || []);
}

async function loadFields() {
  if (state.fields && state.fields.length) return state.fields;
  const { fields } = await api('/api/fields');
  state.fields = fields;
  return fields;
}

async function openFields() {
  const dialog = el('fieldsDialog');
  if (!dialog.dataset.loaded) {
    try {
      const fields = await loadFields();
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

const ALERT_PHASES = { base: 'Base', breakout: 'Breakout', trend: 'Trend', extended: 'Extended', reversal: 'Reversal' };
const ALERT_PHASE_NAMES = { base: '箱体整理', breakout: '突破初期', trend: '趋势中段', extended: '趋势末段', reversal: '潜在反转' };

// 期货品种分类：键与后端 catalog.FUTURES_CATEGORY 一致，值是复选框 id 后缀
const FUTURES_CATEGORIES = {
  index: 'Index', metals: 'Metals', energy: 'Energy', grains: 'Grains',
  softs: 'Softs', livestock: 'Livestock', rates: 'Rates', fx: 'Fx', other: 'Other',
};

function collectFuturesCategories() {
  // 勾「全部」或全勾 = 空数组（后端按全部处理）
  if (el('futCatAll').checked) return [];
  const picked = Object.entries(FUTURES_CATEGORIES)
    .filter(([, suffix]) => el(`futCat${suffix}`).checked)
    .map(([key]) => key);
  return picked.length === Object.keys(FUTURES_CATEGORIES).length ? [] : picked;
}

function bindFuturesCategoryPicks() {
  el('futCatAll').addEventListener('change', () => {
    if (!el('futCatAll').checked) return;
    Object.values(FUTURES_CATEGORIES).forEach((suffix) => {
      el(`futCat${suffix}`).checked = true;
    });
  });
  Object.values(FUTURES_CATEGORIES).forEach((suffix) => {
    el(`futCat${suffix}`).addEventListener('change', () => {
      const all = Object.values(FUTURES_CATEGORIES).every((s) => el(`futCat${s}`).checked);
      el('futCatAll').checked = all;
    });
  });
}

function collectAlertPhases() {
  // 勾「全部阶段」或一个都不勾 = 空数组（后端按全部处理）
  if (el('alertPhaseAll').checked) return [];
  return Object.entries(ALERT_PHASES)
    .filter(([, suffix]) => el(`alertPhase${suffix}`).checked)
    .map(([phase]) => phase);
}

function bindAlertPhasePicks() {
  el('alertPhaseAll').addEventListener('change', () => {
    if (!el('alertPhaseAll').checked) return;
    Object.values(ALERT_PHASES).forEach((suffix) => {
      el(`alertPhase${suffix}`).checked = false;
    });
  });
  Object.values(ALERT_PHASES).forEach((suffix) => {
    el(`alertPhase${suffix}`).addEventListener('change', () => {
      if (el(`alertPhase${suffix}`).checked) el('alertPhaseAll').checked = false;
    });
  });
}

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
    `推送阶段 <b>${(info.phases || []).length ? (info.phases || []).map((p) => ALERT_PHASE_NAMES[p] || p).join(' / ') : '全部'}</b>`,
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

function fmtDuration(seconds) {
  const total = Math.max(0, Math.round(Number(seconds) || 0));
  if (total >= 3600) {
    const hours = Math.floor(total / 3600);
    const minutes = Math.round((total % 3600) / 60);
    return minutes ? `${hours} 小时 ${minutes} 分` : `${hours} 小时`;
  }
  if (total >= 60) return `${Math.round(total / 60)} 分钟`;
  return `${total} 秒`;
}

function reviewChips(signal) {
  const chips = el('reviewChips');
  chips.innerHTML = '';
  const add = (text, cls) => {
    const span = document.createElement('span');
    span.className = `tag ${cls}`;
    span.textContent = text;
    chips.appendChild(span);
  };
  const dir = signal ? signal.direction : state.selectedSignal?.direction;
  if (dir) add({ long: '做多', short: '做空', none: '观望' }[dir] || dir, dir || 'none');
  if (signal?.phase) add(signal.phase_label || PHASE_LABEL[signal.phase] || signal.phase, `phase-${signal.phase}`);
  if (signal) add(`${Number(signal.score || 0).toFixed(1)} 分`, 'score');
}

async function openReview(refresh = false) {
  if (!state.selected) {
    toast('先从左侧选一个标的，再做 AI 复核');
    return;
  }
  const dialog = el('reviewDialog');
  const title = el('reviewTitle');
  const meta = el('reviewMeta');
  const body = el('reviewBody');
  const hint = el('reviewHint');
  const refreshBtn = el('btnReviewRefresh');

  if (!dialog.open) {
    title.textContent = `AI 复核 · ${state.selected}`;
    reviewChips(null);
    meta.innerHTML = '';
    body.textContent = '正在复核…（首次调用模型通常需要几秒）';
    hint.textContent = '同一信号在有效期内复用上次结果，不会重复调用模型。';
    dialog.showModal();
  }

  refreshBtn.disabled = true;
  refreshBtn.textContent = refresh ? '重新调用中…' : '复核中…';
  try {
    const data = await api('/api/review', {
      method: 'POST',
      body: JSON.stringify({
        symbol: state.selected,
        timeframe: effectiveTimeframe(),
        refresh: Boolean(refresh),
      }),
    });
    const review = data.review || {};
    title.textContent = `AI 复核 · ${data.name || data.symbol} · ${TF_LABEL[data.timeframe] || data.timeframe}`;
    reviewChips(data.signal);

    const metaRows = [
      ['模型', review.model || '—'],
      ['结果来源', review.cached ? '缓存复用（未调用模型）' : '本次新生成'],
      ['有效期', review.expires_in ? `还剩 ${fmtDuration(review.expires_in)}` : '不缓存'],
      ['消耗', review.tokens ? `${review.tokens} tokens（首次生成时）` : '—'],
      ['生成于', (review.generated_at || '').replace('T', ' ') || '—'],
    ];
    meta.innerHTML = metaRows
      .map(([key, value]) => `<div class="rv-k">${key}</div><div class="rv-v">${value}</div>`)
      .join('');

    body.textContent = review.text || '（模型没有返回内容）';
    hint.textContent = review.cached
      ? `已在有效期内，直接复用上次结果；需要最新判断可点「重新复核」。`
      : `结果会在有效期内复用（按周期设定），期间重复点击不再调用模型。`;
  } catch (err) {
    meta.innerHTML = '';
    body.textContent = `复核失败：${err.message}`;
    hint.textContent = '检查「设置 → AI 复核」里的地址、模型与密钥，或稍后重试。';
  } finally {
    refreshBtn.disabled = false;
    refreshBtn.textContent = '重新复核';
  }
}

/* ------------------------------ 策略回测 ------------------------------ */

const BT_EXIT_LABEL = { tp: '止盈', sl: '止损', trail: '跟踪止损', timeout: '到期', open: '未平仓' };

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

/* ------------------------------ 设置 ------------------------------ */

function numValue(id) {
  const raw = el(id).value.trim();
  if (raw === '') return null;
  const value = Number(raw);
  return Number.isNaN(value) ? null : value;
}

function linesValue(id) {
  return el(id)
    .value.split('\n')
    .map((line) => line.trim())
    .filter(Boolean);
}

function riskEntry(suffix) {
  return {
    sl_atr: numValue(`risk${suffix}Sl`),
    tp_atr: numValue(`risk${suffix}Tp`),
    score_bonus: numValue(`risk${suffix}Bonus`),
  };
}

function fillSettings(data) {
  state.settings = data;
  const scan = data.scan || {};
  const alerts = data.alerts || {};
  const email = alerts.email || {};
  const llm = data.llm || {};
  const universe = data.universe || {};

  const tfSelect = el('setTimeframe');
  if (!tfSelect.options.length && state.meta) {
    state.meta.timeframes.forEach((tf) => {
      const option = document.createElement('option');
      option.value = tf.key;
      option.textContent = tf.label;
      tfSelect.appendChild(option);
    });
  }
  tfSelect.value = scan.timeframe || '1d';

  el('setLookback').value = scan.lookback ?? 320;
  el('setMinScore').value = scan.min_score ?? 60;
  el('setMaxWorkers').value = scan.max_workers ?? 4;
  el('setInterval').value = scan.request_interval ?? 0.8;
  el('setSlAtr').value = scan.sl_atr ?? 1.5;
  el('setTpAtr').value = scan.tp_atr ?? 2.5;
  el('setTpStructure').checked = scan.tp_structure !== false;
  el('setTpStructureMinRr').value = scan.tp_structure_min_rr ?? 1.5;
  el('setTrailMode').value = scan.trail_mode || 'ema';
  el('setTrailTrigger').value = scan.trail_trigger_r ?? 1.0;
  el('setEnableFutures').checked = scan.enable_futures !== false;
  const pickedFutures = Array.isArray(scan.futures_categories) ? scan.futures_categories : [];
  Object.entries(FUTURES_CATEGORIES).forEach(([key, suffix]) => {
    el(`futCat${suffix}`).checked = pickedFutures.length === 0 || pickedFutures.includes(key);
  });
  el('futCatAll').checked = pickedFutures.length === 0;
  el('setBaseWindow').value = scan.base_window ?? 60;
  el('setBaseRange').value = scan.base_range_pct ?? 0.12;
  el('setBaseAtrMult').value = scan.base_atr_mult ?? 12;
  el('setBreakoutRecent').value = scan.breakout_recent ?? 5;
  el('setBreakoutStandalone').checked = scan.breakout_standalone !== false;
  el('setBreakoutVolume').value = scan.breakout_volume_ratio ?? 1.2;
  el('setExtendedAtr').value = scan.extended_atr ?? 6;
  el('setExtendedRsi').value = scan.extended_rsi ?? 78;
  el('setRangeWindow').value = scan.range_window ?? 120;
  el('setReversalPos').value = scan.reversal_range_pos ?? 0.2;
  el('setReversalBarConfirm').checked = !!scan.reversal_bar_confirm;
  el('setReversalBothSides').checked = !!scan.reversal_both_sides;
  el('setChaseBiasLimit').value = scan.chase_bias_limit ?? 0.1;
  el('setMtfFilter').value = scan.mtf_filter || 'off';
  el('setMtfPenalty').value = scan.mtf_penalty ?? 0.85;
  el('setDedupeCorrelated').checked = scan.dedupe_correlated !== false;
  el('setDedupeThreshold').value = scan.dedupe_corr_threshold ?? 0.8;
  el('setDedupeWindow').value = scan.dedupe_corr_window ?? 60;
  el('setCacheEnabled').checked = (data.cache || {}).enabled !== false;

  // 按阶段风控：五个阶段各自的止损/止盈倍数与分数加成
  const risk = data.phase_risk || {};
  const riskIds = {
    base: 'Base',
    breakout: 'Breakout',
    trend: 'Trend',
    extended: 'Extended',
    reversal: 'Reversal',
  };
  const riskDefaults = {
    Base: [1.5, 2.5],
    Breakout: [1.5, 2.5],
    Trend: [2.0, 4.0],
    Extended: [2.0, 4.0],
    Reversal: [2.0, 3.0],
  };
  Object.entries(riskIds).forEach(([phase, suffix]) => {
    const item = risk[phase] || {};
    const [sl, tp] = riskDefaults[suffix];
    el(`risk${suffix}Sl`).value = item.sl_atr ?? sl;
    el(`risk${suffix}Tp`).value = item.tp_atr ?? tp;
    el(`risk${suffix}Bonus`).value = item.score_bonus ?? 0;
  });

  el('setAlertsEnabled').checked = !!alerts.enabled;
  el('setAlertsAutoPush').checked = alerts.auto_push !== false;
  el('setAlertsMinScore').value = alerts.min_score ?? 70;
  el('setAlertsDedupe').value = alerts.dedupe_hours ?? 12;
  el('setAlertsMax').value = alerts.max_per_message ?? 20;
  el('setAlertsAttach').checked = alerts.attach_snapshot !== false;
  const pickedPhases = Array.isArray(alerts.phases) ? alerts.phases : [];
  Object.entries(ALERT_PHASES).forEach(([phase, suffix]) => {
    el(`alertPhase${suffix}`).checked = pickedPhases.includes(phase);
  });
  el('alertPhaseAll').checked = pickedPhases.length === 0;

  el('setEmailEnabled').checked = !!email.enabled;
  el('setSmtpHost').value = email.smtp_host || '';
  el('setSmtpPort').value = email.smtp_port ?? 465;
  el('setSmtpSsl').checked = !!email.use_ssl;
  el('setSmtpStarttls').checked = !!email.starttls;
  el('setSmtpUser').value = email.username || '';
  el('setSmtpFrom').value = email.from_addr || '';
  el('setSmtpTo').value = (email.to_addrs || []).join(', ');
  el('setSmtpPass').value = '';
  el('setSmtpPass').placeholder = email.has_password ? '已设置，留空不修改' : '未设置，填授权码';

  el('setLlmEnabled').checked = !!llm.enabled;
  el('setLlmBase').value = llm.base_url || '';
  el('setLlmModel').value = llm.model || '';
  el('setLlmTemp').value = llm.temperature ?? 0.2;
  el('setLlmMaxTokens').value = llm.max_tokens ?? 700;
  el('setLlmProxy').value = llm.proxy || '';
  el('setLlmKey').value = '';
  el('setLlmKey').placeholder = llm.has_api_key ? '已设置，留空不修改' : '未设置，填 API Key';

  el('setUniUs').value = (universe.us || []).join('\n');
  el('setUniFutures').value = (universe.futures || []).join('\n');
  el('setUniForex').value = (universe.forex || []).join('\n');
  el('setUniCrypto').value = (universe.crypto || []).join('\n');

  const savedAt = data.saved_at ? data.saved_at.replace('T', ' ') : '（还没有保存过）';
  el('settingsStatus').innerHTML =
    `保存位置 <b>${data.config_path}</b>　上次保存 <b>${savedAt}</b><br>` +
    '改完点「保存设置」<b>立即生效</b>，不用重启服务（看盘内存缓存会清空；本地 parquet 行情缓存只存原始 K 线、与阈值无关，会保留）。每次保存会留一份 .bak 备份。';
}

function collectSettings() {
  const email = {
    enabled: el('setEmailEnabled').checked,
    smtp_host: el('setSmtpHost').value.trim(),
    smtp_port: numValue('setSmtpPort'),
    use_ssl: el('setSmtpSsl').checked,
    starttls: el('setSmtpStarttls').checked,
    username: el('setSmtpUser').value.trim(),
    from_addr: el('setSmtpFrom').value.trim(),
    to_addrs: el('setSmtpTo')
      .value.split(',')
      .map((part) => part.trim())
      .filter(Boolean),
    password: el('setSmtpPass').value,
  };
  return {
    scan: {
      timeframe: el('setTimeframe').value,
      lookback: numValue('setLookback'),
      min_score: numValue('setMinScore'),
      max_workers: numValue('setMaxWorkers'),
      request_interval: numValue('setInterval'),
      sl_atr: numValue('setSlAtr'),
      tp_atr: numValue('setTpAtr'),
      base_window: numValue('setBaseWindow'),
      base_range_pct: numValue('setBaseRange'),
      base_atr_mult: numValue('setBaseAtrMult'),
      breakout_recent: numValue('setBreakoutRecent'),
      breakout_standalone: el('setBreakoutStandalone').checked,
      breakout_volume_ratio: numValue('setBreakoutVolume'),
      extended_atr: numValue('setExtendedAtr'),
      extended_rsi: numValue('setExtendedRsi'),
      range_window: numValue('setRangeWindow'),
      reversal_range_pos: numValue('setReversalPos'),
      reversal_bar_confirm: el('setReversalBarConfirm').checked,
      reversal_both_sides: el('setReversalBothSides').checked,
      chase_bias_limit: numValue('setChaseBiasLimit'),
      mtf_filter: el('setMtfFilter').value,
      mtf_penalty: numValue('setMtfPenalty'),
      dedupe_correlated: el('setDedupeCorrelated').checked,
      dedupe_corr_threshold: numValue('setDedupeThreshold'),
      dedupe_corr_window: numValue('setDedupeWindow'),
      tp_structure: el('setTpStructure').checked,
      tp_structure_min_rr: numValue('setTpStructureMinRr'),
      trail_mode: el('setTrailMode').value,
      trail_trigger_r: numValue('setTrailTrigger'),
      enable_futures: el('setEnableFutures').checked,
      futures_categories: collectFuturesCategories(),
    },
    phase_risk: {
      base: riskEntry('Base'),
      breakout: riskEntry('Breakout'),
      trend: riskEntry('Trend'),
      extended: riskEntry('Extended'),
      reversal: riskEntry('Reversal'),
    },
    cache: {
      enabled: el('setCacheEnabled').checked,
    },
    alerts: {
      enabled: el('setAlertsEnabled').checked,
      auto_push: el('setAlertsAutoPush').checked,
      min_score: numValue('setAlertsMinScore'),
      dedupe_hours: numValue('setAlertsDedupe'),
      max_per_message: numValue('setAlertsMax'),
      phases: collectAlertPhases(),
      attach_snapshot: el('setAlertsAttach').checked,
      email,
    },
    llm: {
      enabled: el('setLlmEnabled').checked,
      base_url: el('setLlmBase').value.trim(),
      model: el('setLlmModel').value.trim(),
      temperature: numValue('setLlmTemp'),
      max_tokens: numValue('setLlmMaxTokens'),
      proxy: el('setLlmProxy').value.trim(),
      api_key: el('setLlmKey').value,
    },
    universe: {
      us: linesValue('setUniUs'),
      futures: linesValue('setUniFutures'),
      forex: linesValue('setUniForex'),
      crypto: linesValue('setUniCrypto'),
    },
  };
}

/* 悬停提示：鼠标停在带 data-tip 的元素上（名字后面的 ? ）才弹出说明，移开即收起
   浮层挂在 dialog 里，否则 showModal 的顶层弹窗会把它盖住 */
function setupTips() {
  const tip = document.createElement('div');
  tip.className = 'tip-layer hidden';
  el('settingsDialog').appendChild(tip);
  let timer = null;

  const show = (target) => {
    const text = target.dataset.tip;
    if (!text) return;
    tip.textContent = text;
    tip.classList.remove('hidden');
    const rect = target.getBoundingClientRect();
    const box = tip.getBoundingClientRect();
    // 优先显示在问号右边，避免挡住下面的输入框；右边放不下才落到下方
    let left = rect.right + 10;
    let top = rect.top - 4;
    if (left + box.width > window.innerWidth - 8) {
      left = Math.max(8, Math.min(rect.left, window.innerWidth - box.width - 8));
      top = rect.bottom + 6;
    }
    if (top + box.height > window.innerHeight - 8) top = window.innerHeight - box.height - 8;
    tip.style.left = `${left}px`;
    tip.style.top = `${Math.max(8, top)}px`;
  };
  const hide = () => {
    clearTimeout(timer);
    tip.classList.add('hidden');
  };

  document.addEventListener('mouseover', (event) => {
    clearTimeout(timer);
    const target = event.target.closest('[data-tip]');
    if (!target) {
      hide();
      return;
    }
    timer = setTimeout(() => show(target), 260);
  });
  document.addEventListener('mouseout', (event) => {
    if (event.target.closest('[data-tip]')) hide();
  });
  document.addEventListener('mousedown', hide);
  window.addEventListener('scroll', hide, true);
}

/* 设置弹窗左侧分组导航：点一下就滚到对应分组，滚动时自动高亮当前分组 */
function setupSettingsNav() {
  const body = el('settingsBody');
  const items = Array.from(document.querySelectorAll('#settingsNav .set-nav-item'));
  const activate = (item) => items.forEach((other) => other.classList.toggle('active', other === item));
  items.forEach((item) => {
    item.addEventListener('click', () => {
      const section = el(item.dataset.target);
      if (!section) return;
      body.scrollTo({ top: Math.max(0, section.offsetTop - 8), behavior: 'smooth' });
      activate(item);
    });
  });
  body.addEventListener('scroll', () => {
    const mark = body.scrollTop + 24;
    let current = items[0];
    items.forEach((item) => {
      const section = el(item.dataset.target);
      if (section && section.offsetTop <= mark) current = item;
    });
    activate(current);
  });
}

async function openSettings() {
  el('settingsStatus').textContent = '加载中…';
  el('settingsMeta').textContent = '';
  try {
    fillSettings(await api('/api/settings'));
  } catch (err) {
    el('settingsStatus').textContent = `设置读取失败：${err.message}`;
  }
  el('settingsDialog').showModal();
  el('settingsBody').scrollTop = 0;
  // 打开时停在最上面的保存信息处，只把导航的第一项点亮
  document.querySelectorAll('#settingsNav .set-nav-item').forEach((item, index) => {
    item.classList.toggle('active', index === 0);
  });
}

async function saveSettings() {
  el('btnSaveSettings').disabled = true;
  el('settingsMeta').textContent = '保存中…';
  try {
    const result = await api('/api/settings', {
      method: 'POST',
      body: JSON.stringify(collectSettings()),
    });
    el('settingsMeta').textContent = result.message;
    // 改了扫描参数，旧结果不再可信：清掉前端缓存，下次扫描/切周期会拿新结果
    state.jobCache.clear();
    // 市场开关（如期货）会改变下拉内容，重新拉一次分组并重建下拉
    state.meta = await api('/api/markets');
    fillMarketSelect(state.meta);
    toast(result.message);
  } catch (err) {
    el('settingsMeta').textContent = `保存失败：${err.message}`;
  } finally {
    el('btnSaveSettings').disabled = false;
  }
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
    fillMarketSelect(meta);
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

  // 筛选字段先拉下来，输入框才能给智能提示
  try {
    await loadFields();
  } catch (err) { /* 字段提示不可用不影响主流程 */ }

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
  el('btnAddCond').addEventListener('click', addCondition);
  el('condField').addEventListener('input', renderSuggest);
  el('condField').addEventListener('focus', renderSuggest);
  el('condField').addEventListener('blur', () => el('fieldSuggest').classList.add('hidden'));
  el('condField').addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
      el('fieldSuggest').classList.add('hidden');
      return;
    }
    if (e.key !== 'Enter') return;
    const typed = el('condField').value.trim();
    const first = el('fieldSuggest').querySelector('.suggest-item');
    if (!fieldNames().includes(typed) && first) pickField(first.dataset.name);
    else el('condValue').focus();
  });
  el('condValue').addEventListener('keydown', (e) => {
    if (e.key === 'Enter') addCondition();
  });
  el('condOp').addEventListener('change', () => el('condValue').focus());
  el('screenPreset').addEventListener('change', (e) => {
    const raw = e.target.value;
    e.target.value = '';
    if (!raw) return;
    // 常用条件写成「字段|关系|值」，直接变成几个条件方块
    state.screen.conds = raw.split(',').map((part) => {
      const [field, op, value] = part.split('|');
      return { field, op, value, display: value.replace(/^"|"$/g, '') };
    });
    renderChips();
    runScreen();
  });
  el('btnFields').addEventListener('click', openFields);
  el('btnCloseFields').addEventListener('click', () => el('fieldsDialog').close());

  // 邮件告警
  el('btnAlerts').addEventListener('click', openAlerts);
  el('btnCloseAlerts').addEventListener('click', () => el('alertsDialog').close());
  el('btnAlertTest').addEventListener('click', () => sendAlert('test'));
  el('btnAlertPush').addEventListener('click', () => sendAlert('push'));
  bindAlertPhasePicks();
  bindFuturesCategoryPicks();

  // AI 复核
  el('btnReview').addEventListener('click', () => openReview(false));
  el('btnReviewRefresh').addEventListener('click', () => openReview(true));
  el('btnCloseReview').addEventListener('click', () => el('reviewDialog').close());

  // 设置
  el('btnSettings').addEventListener('click', openSettings);
  el('btnCloseSettings').addEventListener('click', () => el('settingsDialog').close());
  el('btnSaveSettings').addEventListener('click', saveSettings);
  setupTips();
  setupSettingsNav();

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

  el('btnScan').addEventListener('click', () => startScan(true));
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
