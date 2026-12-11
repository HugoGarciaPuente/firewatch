/**
 * Sección de estadísticas de FireWatch.
 *
 * Consume GET /api/v1/fire/locality-stats, que agrega en SQL por provincia y
 * municipio. Sin librería de gráficos: la serie diaria es SVG y los rankings
 * son barras CSS. Los filtros se reflejan en la URL para poder compartir la vista.
 */

const PERIOD_DAYS = {
  'last-day': 1,
  'last-week': 7,
  'last-month': 30,
  'last-year': 365,
};

class StatsPage {
  constructor() {
    this.form = document.getElementById('stats-filters');
    this.provinceSelect = document.getElementById('stats-province');
    this.periodSelect = document.getElementById('stats-period');
    this.singleDate = document.getElementById('stats-single-date');
    this.startDate = document.getElementById('stats-start');
    this.endDate = document.getElementById('stats-end');
    this.singleField = document.getElementById('stats-single-field');
    this.rangeField = document.getElementById('stats-range-field');
    this.scope = document.getElementById('stats-scope');
    this.latestDate = null;
    this.firstDate = null;
    this.requestId = 0;
    this.pendingProvince = null;
  }

  async init() {
    this.form.addEventListener('submit', (event) => event.preventDefault());
    this.provinceSelect.addEventListener('change', () => this.loadStats());
    this.periodSelect.addEventListener('change', () => this.onPeriodChange());
    this.singleDate.addEventListener('change', () => this.loadStats());
    this.startDate.addEventListener('change', () => this.loadStats());
    this.endDate.addEventListener('change', () => this.loadStats());

    this.readUrlState();
    await Promise.all([this.loadProvinces(), this.loadLatest()]);
    this.applyPendingProvince();
    this.onPeriodChange();
  }

  // ------------------------------------------------------------------
  // Estado en la URL
  // ------------------------------------------------------------------

  readUrlState() {
    const params = new URLSearchParams(location.search);
    const period = params.get('period');
    if (period && [...this.periodSelect.options].some((o) => o.value === period)) {
      this.periodSelect.value = period;
    }
    const isoDate = /^\d{4}-\d{2}-\d{2}$/;
    if (isoDate.test(params.get('date') || '')) this.singleDate.value = params.get('date');
    if (isoDate.test(params.get('start') || '')) this.startDate.value = params.get('start');
    if (isoDate.test(params.get('end') || '')) this.endDate.value = params.get('end');
    this.pendingProvince = params.get('province');
  }

  writeUrlState() {
    const params = new URLSearchParams();
    const period = this.periodSelect.value;
    if (period !== 'all') params.set('period', period);
    if (period === 'single' && this.singleDate.value) params.set('date', this.singleDate.value);
    if (period === 'custom') {
      if (this.startDate.value) params.set('start', this.startDate.value);
      if (this.endDate.value) params.set('end', this.endDate.value);
    }
    if (this.provinceSelect.value) params.set('province', this.provinceSelect.value);
    const query = params.toString();
    history.replaceState(null, '', query ? `?${query}` : location.pathname);
  }

  applyPendingProvince() {
    if (!this.pendingProvince) return;
    if ([...this.provinceSelect.options].some((o) => o.value === this.pendingProvince)) {
      this.provinceSelect.value = this.pendingProvince;
    }
    this.pendingProvince = null;
  }

  // ------------------------------------------------------------------
  // Datos
  // ------------------------------------------------------------------

  async loadProvinces() {
    try {
      const provinces = await FW.getJson('/api/v1/fire/provinces');
      provinces.sort((a, b) => a.province.localeCompare(b.province, 'es'));
      for (const item of provinces) {
        const option = document.createElement('option');
        option.value = item.province;
        const foreign = item.country && item.country !== 'España';
        option.textContent = foreign ? `${item.province} (${item.country})` : item.province;
        this.provinceSelect.appendChild(option);
      }
    } catch (error) {
      console.warn('No se pudieron cargar las provincias:', error);
    }
  }

  async loadLatest() {
    try {
      const stats = await FW.getJson('/api/v1/fire/stats');
      this.latestDate = stats.last_date;
      this.firstDate = stats.first_date;
    } catch (error) {
      console.warn('No se pudo obtener el último día con datos:', error);
    }
    if (!this.latestDate) return;

    if (!this.singleDate.value) this.singleDate.value = this.latestDate;
    if (!this.endDate.value) this.endDate.value = this.latestDate;
    if (!this.startDate.value) this.startDate.value = FW.shiftDay(this.latestDate, -6);

    for (const input of [this.singleDate, this.startDate, this.endDate]) {
      if (this.firstDate) input.min = this.firstDate;
      input.max = this.latestDate;
    }
  }

  onPeriodChange() {
    const period = this.periodSelect.value;
    this.singleField.hidden = period !== 'single';
    this.rangeField.hidden = period !== 'custom';
    this.loadStats();
  }

  currentRange() {
    const period = this.periodSelect.value;

    if (period === 'all') return {};

    if (period === 'single') {
      return this.singleDate.value ? { date: this.singleDate.value } : null;
    }

    if (period === 'custom') {
      let start = this.startDate.value;
      let end = this.endDate.value;
      if (!start && !end) return null;
      if (start && end && start > end) {
        [start, end] = [end, start];
        this.startDate.value = start;
        this.endDate.value = end;
      }
      const range = {};
      if (start) range.start_date = start;
      if (end) range.end_date = end;
      return range;
    }

    if (!this.latestDate) return null;
    const days = PERIOD_DAYS[period];
    if (!days) return {};
    return {
      start_date: FW.shiftDay(this.latestDate, -(days - 1)),
      end_date: this.latestDate,
    };
  }

  async loadStats() {
    // Cambiar provincia y periodo seguidos lanza dos fetches. Sin este guardia,
    // la respuesta lenta del filtro anterior puede sobrescribir la nueva.
    this.requestId += 1;
    const requestId = this.requestId;
    const range = this.currentRange();

    if (!range) {
      this.scope.textContent = this.latestDate ? 'Elige una fecha' : 'Todavía no hay focos';
      return;
    }

    this.writeUrlState();
    const query = new URLSearchParams({ limit: '15', ...range });
    if (this.provinceSelect.value) query.set('province', this.provinceSelect.value);

    this.scope.textContent = 'Cargando…';
    document.getElementById('main').setAttribute('aria-busy', 'true');

    try {
      const data = await FW.getJson(`/api/v1/fire/locality-stats?${query}`);
      if (requestId !== this.requestId) {
        return;
      }
      this.render(data, range);
      this.scope.textContent = this.describeScope(range, data);
    } catch (error) {
      if (requestId !== this.requestId) {
        return;
      }
      this.scope.textContent = `No se pudieron cargar las estadísticas (${error.message}).`;
      console.error(error);
    } finally {
      if (requestId === this.requestId) document.getElementById('main').removeAttribute('aria-busy');
    }
  }

  describeScope(range, data) {
    let period;
    if (range.date) {
      period = FW.formatDay(range.date, 'shortYear');
    } else if (range.start_date || range.end_date) {
      const start = range.start_date ? FW.formatDay(range.start_date, 'shortYear') : '…';
      const end = range.end_date ? FW.formatDay(range.end_date, 'shortYear') : '…';
      period = start === end ? start : `${start} – ${end}`;
    } else {
      period = 'Todo el histórico';
    }
    const province = this.provinceSelect.value
      ? this.provinceSelect.selectedOptions[0].textContent
      : 'todas las provincias';
    const empty = data.totals.events === 0 ? ', sin focos' : '';
    return `${period}, ${province}${empty}`;
  }

  // ------------------------------------------------------------------
  // Render
  // ------------------------------------------------------------------

  render(data, range) {
    const { totals, by_risk_level: levels, provinces, municipalities, daily } = data;

    document.getElementById('stat-total').textContent = FW.number(totals.events);
    document.getElementById('stat-municipalities').textContent = FW.number(totals.municipalities);
    document.getElementById('stat-provinces').textContent = FW.number(totals.provinces);
    document.getElementById('stat-days').textContent = FW.number(totals.days);
    document.getElementById('stat-high').textContent =
      FW.number((levels.high || 0) + (levels.extreme || 0));

    this.renderRisk(levels);
    this.renderProvinces(provinces);
    this.renderMunicipalities(municipalities);
    this.renderDaily(daily, range, totals);
  }

  renderRisk(levels) {
    const stack = document.getElementById('risk-stack');
    const legend = document.getElementById('risk-legend');
    const total = FW.RISK_ORDER.reduce((sum, key) => sum + (levels[key] || 0), 0);

    const segments = [];
    const items = [];
    for (const key of FW.RISK_ORDER) {
      const meta = FW.RISK[key];
      const count = levels[key] || 0;
      const pct = total ? (count / total) * 100 : 0;
      if (count) {
        segments.push(
          `<div class="risk-segment" style="flex-grow:${count};background:${meta.color}" title="${meta.label}: ${FW.number(count)}"></div>`
        );
      }
      items.push(`
        <div class="risk-legend-item">
          <span class="label"><span class="swatch lvl-${key}"></span>${meta.label}</span>
          <strong>${FW.number(count)}</strong>
          <span>${pct.toLocaleString('es-ES', { maximumFractionDigits: 1 })} %</span>
        </div>`);
    }
    stack.innerHTML = segments.join('');
    stack.setAttribute(
      'aria-label',
      FW.RISK_ORDER.map((key) => `${FW.RISK[key].label}: ${levels[key] || 0}`).join(', ')
    );
    legend.innerHTML = items.join('');
  }

  renderProvinces(provinces) {
    const list = document.getElementById('provinces-list');
    if (!provinces.length) {
      list.innerHTML = '<div class="placeholder">Ningún foco con provincia en este periodo.</div>';
      return;
    }

    const max = Math.max(...provinces.map((province) => province.events), 1);
    list.innerHTML = provinces
      .map((province) => {
        let sub = '';
        if (province.country && province.country !== 'España') sub = province.country;
        else if (province.community && province.community !== province.province) sub = province.community;
        const high = Math.min(province.high, province.events);
        const rest = province.events - high;
        return `
          <div class="bar-row">
            <div class="bar-label">
              <span class="bar-name" title="${FW.escapeHtml(province.province)}">${FW.escapeHtml(province.province)}</span>
              <span class="bar-sub">${FW.escapeHtml(sub)}</span>
            </div>
            <div class="bar-track" title="${FW.number(province.events)} focos · ${FW.number(high)} alto o extremo · ${FW.number(province.municipalities)} municipios">
              <div class="bar-fill-high" style="width:${((high / max) * 100).toFixed(2)}%"></div>
              <div class="bar-fill" style="width:${((rest / max) * 100).toFixed(2)}%"></div>
            </div>
            <div class="bar-value">${FW.number(province.events)}</div>
          </div>`;
      })
      .join('');
  }

  renderMunicipalities(municipalities) {
    const body = document.getElementById('municipalities-body');
    if (!municipalities.length) {
      body.innerHTML =
        '<tr><td colspan="6" class="placeholder">Ningún foco con municipio en este periodo.</td></tr>';
      return;
    }

    body.innerHTML = municipalities
      .map((municipality, index) => `
        <tr>
          <td class="num muted">${index + 1}</td>
          <td class="name">${FW.escapeHtml(municipality.municipality)}</td>
          <td class="muted">${FW.escapeHtml(this.placeLabel(municipality))}</td>
          <td class="num">${FW.number(municipality.events)}</td>
          <td class="num">${FW.number(municipality.high)}</td>
          <td class="num">${FW.score(municipality.max_risk_score)}</td>
        </tr>`)
      .join('');
  }

  placeLabel(item) {
    const place = item.province || item.country || '';
    if (item.country && item.country !== 'España') {
      return place && place !== item.country ? `${place} (${item.country})` : item.country;
    }
    return place;
  }

  /**
   * Barras por día, con los días sin focos rellenados a cero. La versión
   * anterior unía con una línea los días con datos, así que un hueco de
   * semanas se dibujaba como si fueran días consecutivos.
   */
  renderDaily(daily, range, totals) {
    const svg = document.getElementById('daily-chart');
    svg.replaceChildren();
    if (!daily.length) {
      svg.setAttribute('aria-label', 'Sin focos en este periodo');
      return;
    }

    const start = range.date || range.start_date || totals.first_date || daily[0].date;
    const end = range.date || range.end_date || totals.last_date || daily[daily.length - 1].date;
    const byDate = new Map(daily.map((day) => [day.date, day]));
    const days = [];
    for (let iso = start; iso <= end; iso = FW.shiftDay(iso, 1)) {
      days.push(byDate.get(iso) || { date: iso, events: 0, high: 0 });
      if (days.length > 4000) break; // guarda ante rangos absurdos
    }

    const width = 1200;
    const height = 240;
    const pad = { left: 44, right: 8, top: 12, bottom: 30 };
    const innerWidth = width - pad.left - pad.right;
    const innerHeight = height - pad.top - pad.bottom;
    const maxEvents = Math.max(...days.map((day) => day.events), 1);
    const step = innerWidth / days.length;
    const barWidth = Math.max(1, Math.min(28, step * 0.78));
    const y = (value) => pad.top + innerHeight - (value / maxEvents) * innerHeight;
    const baseline = pad.top + innerHeight;

    const ns = 'http://www.w3.org/2000/svg';
    const add = (tag, attrs, text, parent = svg) => {
      const node = document.createElementNS(ns, tag);
      for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, value);
      if (text !== undefined) node.textContent = text;
      parent.appendChild(node);
      return node;
    };

    for (const fraction of [0.5, 1]) {
      const value = Math.round(maxEvents * fraction);
      add('line', { class: 'grid', x1: pad.left, y1: y(value), x2: width - pad.right, y2: y(value) });
      add('text', { x: pad.left - 8, y: y(value) + 4, 'text-anchor': 'end' }, FW.number(value));
    }
    add('line', { class: 'baseline', x1: pad.left, y1: baseline, x2: width - pad.right, y2: baseline });
    add('text', { x: pad.left - 8, y: baseline + 4, 'text-anchor': 'end' }, '0');

    days.forEach((day, index) => {
      const x = pad.left + index * step + (step - barWidth) / 2;
      const group = add('g', {});
      if (day.events) {
        add('rect', {
          class: 'bar-all', x, y: y(day.events), width: barWidth,
          height: Math.max(baseline - y(day.events), 1),
        }, undefined, group);
      }
      if (day.high) {
        add('rect', {
          class: 'bar-high', x, y: y(day.high), width: barWidth,
          height: Math.max(baseline - y(day.high), 1),
        }, undefined, group);
      }
      const hit = add('rect', {
        class: 'hit', x: pad.left + index * step, y: pad.top, width: step, height: innerHeight,
      }, undefined, group);
      add('title', {}, `${FW.formatDay(day.date, 'shortYear')}: ${FW.number(day.events)} focos, ${FW.number(day.high)} alto o extremo`, hit);
    });

    const labelCount = Math.min(days.length, 6);
    const labelIndexes = new Set(
      Array.from({ length: labelCount }, (_, i) =>
        labelCount === 1 ? 0 : Math.round((i * (days.length - 1)) / (labelCount - 1))
      )
    );
    labelIndexes.forEach((index) => {
      const x = pad.left + index * step + step / 2;
      let anchor = 'middle';
      if (days.length > 1 && index === 0) anchor = 'start';
      if (days.length > 1 && index === days.length - 1) anchor = 'end';
      const xPos = anchor === 'start' ? pad.left : anchor === 'end' ? width - pad.right : x;
      add('text', { x: xPos, y: height - 8, 'text-anchor': anchor }, FW.formatDay(days[index].date, 'shortYear'));
    });

    svg.setAttribute(
      'aria-label',
      `Focos por día del ${FW.formatDay(start, 'shortYear')} al ${FW.formatDay(end, 'shortYear')}; máximo ${FW.number(maxEvents)} en un día`
    );
  }
}

document.addEventListener('DOMContentLoaded', () => new StatsPage().init());
