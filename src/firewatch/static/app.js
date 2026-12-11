/**
 * Mapa de focos de FireWatch.
 *
 * Un día a la vez: el calendario elige el día, el carril muestra su firma de
 * riesgo y la lista de focos, y el mapa los dibuja. El estado (día, nivel,
 * score mínimo) vive en la URL, así que un enlace copiado abre la misma vista.
 *
 * Capas:
 *   - Focos: puntos por nivel de riesgo, agrupados con markercluster.
 *   - Densidad: leaflet.heat ponderado por el score (desactivada por defecto).
 */

const EVENT_LIMIT = 1000;
const LAYER_PREFS_KEY = 'firewatch.layers';

class FireWatchApp {
  constructor() {
    this.map = null;
    this.clusterLayer = null;
    this.heatLayer = null;
    this.events = [];
    this.totalEvents = 0;
    this.selectedEvent = null;
    this.selectedDate = null;
    this.history = [];
    this.calYear = new Date().getUTCFullYear();
    this.calMonth = new Date().getUTCMonth();
    this.eventsRequest = 0;
    this.layers = this.readLayerPrefs();

    this.riskSelect = document.getElementById('filter-risk');
    this.scoreSlider = document.getElementById('filter-score');
    this.scoreOutput = document.getElementById('score-val');

    this.readUrlState();
    this.initMap();
    this.initEventListeners();
    this.loadData();
  }

  // ------------------------------------------------------------------
  // Estado en la URL y preferencias
  // ------------------------------------------------------------------

  readUrlState() {
    const params = new URLSearchParams(location.search);
    const date = params.get('date');
    if (date && /^\d{4}-\d{2}-\d{2}$/.test(date)) this.selectedDate = date;
    const risk = params.get('risk');
    if (risk && FW.RISK[risk]) this.riskSelect.value = risk;
    const min = Number(params.get('min'));
    if (Number.isFinite(min) && min > 0 && min <= 1) this.scoreSlider.value = String(min);
    this.scoreOutput.textContent = FW.score(this.scoreSlider.value);
  }

  writeUrlState() {
    const params = new URLSearchParams();
    if (this.selectedDate) params.set('date', this.selectedDate);
    if (this.riskSelect.value) params.set('risk', this.riskSelect.value);
    const min = Number(this.scoreSlider.value);
    if (min > 0) params.set('min', String(min));
    const query = params.toString();
    history.replaceState(null, '', query ? `?${query}` : location.pathname);
  }

  readLayerPrefs() {
    try {
      const saved = JSON.parse(localStorage.getItem(LAYER_PREFS_KEY) || '{}');
      return { points: saved.points !== false, heat: saved.heat === true };
    } catch {
      return { points: true, heat: false };
    }
  }

  saveLayerPrefs() {
    try {
      localStorage.setItem(LAYER_PREFS_KEY, JSON.stringify(this.layers));
    } catch {
      /* almacenamiento no disponible: la preferencia dura la sesión */
    }
  }

  // ------------------------------------------------------------------
  // Mapa
  // ------------------------------------------------------------------

  initMap() {
    this.map = FW.createMap('map');
    this.map.fitBounds([[35.9, -9.6], [43.9, 3.6]]);
    FW.addBaseLayer(this.map).catch((error) => {
      this.showMapStatus(`No se pudo cargar el mapa base: ${error.message}`);
    });

    this.clusterLayer = L.markerClusterGroup({
      showCoverageOnHover: false,
      maxClusterRadius: 40,
      disableClusteringAtZoom: 11,
      spiderfyOnMaxZoom: true,
      chunkedLoading: true,
      iconCreateFunction: (cluster) => this.clusterIcon(cluster),
    });
    if (this.layers.points) this.clusterLayer.addTo(this.map);

    FW.bindRegionPresets(this.map, '.map-panel [data-bbox]');
  }

  /** Grupo de focos: el borde toma el nivel de riesgo más alto que contiene. */
  clusterIcon(cluster) {
    const children = cluster.getAllChildMarkers();
    const rank = (key) => FW.RISK_ORDER.indexOf(key);
    let worst = 'low';
    for (const marker of children) {
      const key = marker.options.riskKey || 'low';
      if (rank(key) < rank(worst)) worst = key;
      if (worst === 'extreme') break;
    }
    const count = children.length;
    const size = count < 10 ? 30 : count < 100 ? 36 : 44;
    return L.divIcon({
      html: `<span>${count}</span>`,
      className: `fw-cluster lvl-${worst}`,
      iconSize: L.point(size, size),
    });
  }

  showMapStatus(message) {
    const status = document.getElementById('map-status');
    status.textContent = message;
    status.hidden = !message;
  }

  initEventListeners() {
    this.riskSelect.addEventListener('change', () => this.onFiltersChanged());
    this.scoreSlider.addEventListener('input', () => {
      this.scoreOutput.textContent = FW.score(this.scoreSlider.value);
    });
    this.scoreSlider.addEventListener('change', () => this.onFiltersChanged());

    document.getElementById('cal-prev-month').addEventListener('click', () => this.shiftMonth(-1));
    document.getElementById('cal-next-month').addEventListener('click', () => this.shiftMonth(1));
    document.getElementById('btn-day-last').addEventListener('click', () => {
      if (this.history.length) this.selectDay(this.history[0].date);
    });

    document.getElementById('btn-close-inspector').addEventListener('click', () => {
      this.closeInspector();
    });

    const pointsToggle = document.getElementById('layer-points');
    const heatToggle = document.getElementById('layer-heat');
    pointsToggle.setAttribute('aria-pressed', String(this.layers.points));
    heatToggle.setAttribute('aria-pressed', String(this.layers.heat));
    pointsToggle.addEventListener('click', () => this.toggleLayer('points', pointsToggle));
    heatToggle.addEventListener('click', () => this.toggleLayer('heat', heatToggle));

    document.addEventListener('keydown', (event) => {
      if (event.key === 'Escape' && this.selectedEvent) this.closeInspector();
    });
  }

  toggleLayer(name, button) {
    this.layers[name] = !this.layers[name];
    button.setAttribute('aria-pressed', String(this.layers[name]));
    this.saveLayerPrefs();
    if (name === 'points') {
      if (this.layers.points) this.clusterLayer.addTo(this.map);
      else this.map.removeLayer(this.clusterLayer);
    } else {
      this.updateHeatmap();
    }
  }

  onFiltersChanged() {
    this.writeUrlState();
    this.loadEvents();
  }

  // ------------------------------------------------------------------
  // Datos
  // ------------------------------------------------------------------

  async loadData() {
    await this.loadAvailableDates();
    await Promise.all([this.loadStats(), this.loadEvents()]);
  }

  async loadAvailableDates() {
    try {
      this.history = await FW.getJson('/api/v1/fire/dates');
    } catch (error) {
      document.getElementById('calendar-grid').innerHTML =
        `<div class="placeholder error" style="grid-column: 1 / -1">No se pudo cargar el histórico: ${FW.escapeHtml(error.message)}</div>`;
      return;
    }

    if (!this.history.length) {
      this.selectedDate = null;
      document.getElementById('calendar-grid').innerHTML =
        '<div class="placeholder" style="grid-column: 1 / -1">Aún no hay focos. El servicio <code>refresh</code> los descarga cada 30 minutos.</div>';
      this.renderSignature(null);
      return;
    }

    // Un día de la URL que ya no existe (o ninguno) abre el último día con datos.
    if (!this.selectedDate || !this.history.some((d) => d.date === this.selectedDate)) {
      this.selectedDate = this.history[0].date;
    }
    this.writeUrlState();
    this.calYear = Number(this.selectedDate.slice(0, 4));
    this.calMonth = Number(this.selectedDate.slice(5, 7)) - 1;
    this.renderCalendar();
  }

  selectDay(iso) {
    if (this.selectedDate === iso) return;
    this.selectedDate = iso;
    this.calYear = Number(iso.slice(0, 4));
    this.calMonth = Number(iso.slice(5, 7)) - 1;
    this.writeUrlState();
    this.closeInspector();
    this.renderCalendar();
    this.loadStats();
    this.loadEvents();
  }

  async loadStats() {
    if (!this.selectedDate) return;
    try {
      const stats = await FW.getJson(`/api/v1/fire/stats?date=${this.selectedDate}`);
      this.renderSignature(stats);
    } catch (error) {
      document.getElementById('signature-day').textContent = 'Resumen no disponible';
      console.error(error);
    }
  }

  async loadEvents() {
    const requestId = ++this.eventsRequest;
    const params = new URLSearchParams({ limit: String(EVENT_LIMIT) });
    if (this.riskSelect.value) params.set('risk_level', this.riskSelect.value);
    const minScore = Number(this.scoreSlider.value);
    if (minScore > 0) params.set('min_risk_score', String(minScore));
    if (this.selectedDate) params.set('date', this.selectedDate);

    const list = document.getElementById('events-list');
    list.setAttribute('aria-busy', 'true');

    try {
      const { data, headers } = await FW.fetchJson(`/api/v1/fire/events?${params}`);
      if (requestId !== this.eventsRequest) return; // llegó tarde: ya hay otra petición
      this.events = data;
      this.totalEvents = Number(headers.get('X-Total-Count') || data.length);
      this.renderEventsList();
      this.updateClusters();
      this.updateHeatmap();
    } catch (error) {
      if (requestId !== this.eventsRequest) return;
      list.innerHTML = `<div class="placeholder error">No se pudieron cargar los focos: ${FW.escapeHtml(error.message)}. Prueba a recargar la página.</div>`;
    } finally {
      if (requestId === this.eventsRequest) list.removeAttribute('aria-busy');
    }
  }

  // ------------------------------------------------------------------
  // Firma de riesgo del día
  // ------------------------------------------------------------------

  renderSignature(stats) {
    const dayEl = document.getElementById('signature-day');
    const maxEl = document.getElementById('signature-max');
    const bar = document.getElementById('signature-bar');

    if (!stats || !this.selectedDate) {
      dayEl.textContent = 'Sin datos';
      maxEl.textContent = '';
      document.getElementById('kpi-total').textContent = '0';
      bar.innerHTML = '';
      return;
    }

    const counts = stats.by_risk_level || {};
    dayEl.textContent = FW.capitalize(FW.formatDay(this.selectedDate, 'long'));
    maxEl.textContent = stats.total ? `máx. ${FW.score(stats.max_risk_score)}` : '';
    document.getElementById('kpi-total').textContent = FW.number(stats.total);
    document.getElementById('signature-unit').textContent = stats.total === 1 ? 'foco' : 'focos';

    const parts = [];
    for (const key of FW.RISK_ORDER) {
      const count = counts[key] || 0;
      document.getElementById(`kpi-${key}`).textContent = FW.number(count);
      if (count) parts.push(`<span class="lvl-${key}" style="flex-grow:${count}"></span>`);
    }
    bar.innerHTML = parts.join('');
    bar.setAttribute(
      'aria-label',
      FW.RISK_ORDER.map((key) => `${FW.RISK[key].label}: ${counts[key] || 0}`).join(', ')
    );
  }

  // ------------------------------------------------------------------
  // Calendario
  // ------------------------------------------------------------------

  shiftMonth(delta) {
    const date = new Date(Date.UTC(this.calYear, this.calMonth + delta, 1));
    this.calYear = date.getUTCFullYear();
    this.calMonth = date.getUTCMonth();
    this.renderCalendar();
  }

  updateMonthButtons() {
    const index = (iso) => Number(iso.slice(0, 4)) * 12 + Number(iso.slice(5, 7)) - 1;
    const current = this.calYear * 12 + this.calMonth;
    const oldest = this.history.length ? index(this.history[this.history.length - 1].date) : current;
    const newest = this.history.length ? index(this.history[0].date) : current;
    document.getElementById('cal-prev-month').disabled = current <= oldest;
    document.getElementById('cal-next-month').disabled = current >= newest;
  }

  renderCalendar() {
    const grid = document.getElementById('calendar-grid');
    document.getElementById('cal-month-label').textContent = FW.capitalize(
      FW.formatMonth(this.calYear, this.calMonth).replace(' de ', ' ')
    );
    this.updateMonthButtons();

    const byDate = new Map(this.history.map((day) => [day.date, day]));
    const first = new Date(Date.UTC(this.calYear, this.calMonth, 1));
    const daysInMonth = new Date(Date.UTC(this.calYear, this.calMonth + 1, 0)).getUTCDate();
    const leading = (first.getUTCDay() + 6) % 7; // lunes = 0
    const today = FW.isoDay(new Date());

    const fragment = document.createDocumentFragment();
    for (let i = 0; i < leading; i += 1) {
      const empty = document.createElement('span');
      empty.className = 'cal-day empty';
      fragment.appendChild(empty);
    }

    for (let day = 1; day <= daysInMonth; day += 1) {
      const iso = `${this.calYear}-${String(this.calMonth + 1).padStart(2, '0')}-${String(day).padStart(2, '0')}`;
      const info = byDate.get(iso);
      const cell = document.createElement('button');
      cell.type = 'button';
      cell.className = 'cal-day';
      cell.textContent = String(day);
      if (iso === today) cell.classList.add('today');

      if (!info) {
        cell.classList.add('no-data');
        cell.disabled = true;
        cell.setAttribute('aria-label', `${FW.formatDay(iso, 'long')}: sin focos`);
      } else {
        const worst = this.worstLevel(info.by_risk_level);
        const selected = this.selectedDate === iso;
        cell.classList.add('has-data', `lvl-${worst}`);
        if (selected) cell.classList.add('selected');
        cell.setAttribute('aria-pressed', String(selected));
        const counts = info.by_risk_level;
        cell.title =
          `${FW.formatDay(iso, 'long')} · ${FW.number(info.total)} focos\n` +
          FW.RISK_ORDER.map((key) => `${FW.RISK[key].label} ${counts[key] || 0}`).join(' · ');
        cell.setAttribute(
          'aria-label',
          `${FW.formatDay(iso, 'long')}: ${info.total} focos, riesgo máximo ${FW.RISK[worst].label.toLowerCase()}`
        );
        cell.addEventListener('click', () => this.selectDay(iso));
      }
      fragment.appendChild(cell);
    }

    grid.replaceChildren(fragment);
    const lastButton = document.getElementById('btn-day-last');
    const onLatest = this.history.length && this.selectedDate === this.history[0].date;
    lastButton.setAttribute('aria-pressed', String(Boolean(onLatest)));
  }

  worstLevel(byLevel = {}) {
    return FW.RISK_ORDER.find((key) => byLevel[key]) || 'low';
  }

  // ------------------------------------------------------------------
  // Capas del mapa
  // ------------------------------------------------------------------

  updateClusters() {
    this.clusterLayer.clearLayers();
    const markers = this.events.map((evt) => {
      const key = FW.level(evt.risk_level);
      const marker = L.circleMarker([evt.latitude, evt.longitude], {
        radius: 6 + (evt.risk_score || 0) * 6,
        fillColor: FW.RISK[key].color,
        color: '#141c21',
        weight: 1.5,
        fillOpacity: 0.9,
        riskKey: key,
      });
      marker.bindPopup(() => this.buildPopupHtml(evt), { maxWidth: 280 });
      marker.on('click', () => this.selectEvent(evt, { fromMap: true }));
      evt._marker = marker;
      return marker;
    });
    this.clusterLayer.addLayers(markers);
  }

  updateHeatmap() {
    if (this.heatLayer) {
      this.map.removeLayer(this.heatLayer);
      this.heatLayer = null;
    }
    if (!this.layers.heat || !this.events.length) return;

    const points = this.events.map((evt) => [evt.latitude, evt.longitude, (evt.risk_score || 0) + 0.15]);
    this.heatLayer = L.heatLayer(points, {
      radius: 26,
      blur: 20,
      maxZoom: 11,
      minOpacity: 0.3,
      gradient: { 0.2: '#6bb37d', 0.45: '#e2c044', 0.7: '#ee8b2c', 1.0: '#e04a3a' },
    }).addTo(this.map);
  }

  // ------------------------------------------------------------------
  // Texto de un foco
  // ------------------------------------------------------------------

  /**
   * Localidad reverse-geocodificada, escapada para innerHTML, o null.
   *
   * El ámbito es España y el procesador descarta los puntos de otros países,
   * pero la rama extranjera queda como red de seguridad para filas antiguas o
   * para un FIREWATCH_COUNTRY_CODES más amplio.
   */
  placeParts(evt) {
    const loc = evt.locality;
    if (!loc || (!loc.locality && !loc.display_name)) return null;
    const name = loc.locality || String(loc.display_name).split(',')[0];
    const province = loc.province && loc.province !== name ? loc.province : '';
    const foreign = loc.country_code && loc.country_code !== 'es' ? loc.country || '' : '';
    return { name, region: [province, foreign].filter(Boolean).join(', ') };
  }

  placeLabel(evt) {
    const parts = this.placeParts(evt);
    if (!parts) return 'Localidad sin resolver';
    return parts.region ? `${parts.name}, ${parts.region}` : parts.name;
  }

  coords(evt) {
    return `${evt.latitude.toFixed(4)}, ${evt.longitude.toFixed(4)}`;
  }

  buildPopupHtml(evt) {
    const f = evt.risk_factors || {};
    const rows = [
      ['Score', FW.score(evt.risk_score)],
      ['Brillo', evt.brightness ? `${evt.brightness.toFixed(1)} K` : 'N/D'],
      ['Coordenadas', this.coords(evt)],
    ];
    if (f.temperature_c != null) {
      rows.push(['Tiempo', `${f.temperature_c} °C · ${f.relative_humidity} % HR · ${f.wind_speed_kmh} km/h`]);
    }
    return `
      <div class="popup-title">
        <span>${FW.escapeHtml(this.placeLabel(evt))}</span>
        ${FW.riskBadge(evt.risk_level)}
      </div>
      <dl class="popup-rows">
        ${rows.map(([k, v]) => `<dt>${k}</dt><dd>${FW.escapeHtml(v)}</dd>`).join('')}
      </dl>`;
  }

  // ------------------------------------------------------------------
  // Lista e inspector
  // ------------------------------------------------------------------

  renderEventsList() {
    const container = document.getElementById('events-list');
    const count = document.getElementById('event-count');

    count.textContent =
      this.totalEvents > this.events.length
        ? `${FW.number(this.events.length)} de ${FW.number(this.totalEvents)}`
        : FW.number(this.events.length);

    if (!this.events.length) {
      const filtered = this.riskSelect.value || Number(this.scoreSlider.value) > 0;
      container.innerHTML = filtered
        ? '<div class="placeholder">Ningún foco cumple los filtros. Baja el score mínimo o elige «Todos los niveles».</div>'
        : '<div class="placeholder">No hay focos este día.</div>';
      return;
    }

    const fragment = document.createDocumentFragment();
    this.events.forEach((evt, index) => {
      const key = FW.level(evt.risk_level);
      const row = document.createElement('button');
      row.type = 'button';
      row.className = 'event-row';
      row.dataset.index = String(index);
      row.innerHTML = `
        <span class="tick lvl-${key}" aria-hidden="true"></span>
        <span class="event-place">${FW.escapeHtml(this.placeLabel(evt))}</span>
        <span class="event-score">${FW.score(evt.risk_score)}</span>
        <span class="event-sub">${FW.RISK[key].label} · ${evt.brightness ? `${evt.brightness.toFixed(0)} K` : 'sin brillo'} · ${this.coords(evt)}</span>`;
      row.addEventListener('click', () => this.selectEvent(evt, { fly: true }));
      fragment.appendChild(row);
    });
    container.replaceChildren(fragment);

    if (this.totalEvents > this.events.length) {
      const more = document.createElement('p');
      more.className = 'list-more';
      more.textContent = `Se muestran los ${FW.number(this.events.length)} focos de mayor score. Filtra por nivel para ver el resto.`;
      container.appendChild(more);
    }
  }

  selectEvent(evt, { fly = false, fromMap = false } = {}) {
    this.selectedEvent = evt;
    document.querySelectorAll('.event-row').forEach((row) => {
      const selected = this.events[Number(row.dataset.index)] === evt;
      if (selected) {
        row.setAttribute('aria-current', 'true');
        if (fromMap) row.scrollIntoView({ block: 'nearest' });
      } else {
        row.removeAttribute('aria-current');
      }
    });
    this.renderInspector(evt);

    if (fly && evt._marker) {
      this.map.flyTo([evt.latitude, evt.longitude], Math.max(this.map.getZoom(), 10), {
        duration: matchMedia('(prefers-reduced-motion: reduce)').matches ? 0 : 0.8,
      });
      this.map.once('moveend', () => {
        this.clusterLayer.zoomToShowLayer(evt._marker, () => evt._marker.openPopup());
      });
    }
  }

  closeInspector() {
    this.selectedEvent = null;
    document.getElementById('inspector-panel').hidden = true;
    document.querySelectorAll('.event-row[aria-current]').forEach((row) => row.removeAttribute('aria-current'));
  }

  renderInspector(evt) {
    const key = FW.level(evt.risk_level);
    const f = evt.risk_factors || {};
    const parts = this.placeParts(evt);
    const value = (v, unit) => (v == null ? 'N/D' : `${v} ${unit}`);

    document.getElementById('inspector-title').innerHTML = parts
      ? `${FW.escapeHtml(parts.name)}${parts.region ? `<small>${FW.escapeHtml(parts.region)}</small>` : ''}`
      : 'Localidad sin resolver<small>Pendiente de geocodificar</small>';

    const dry = f.fuel_moisture_pct != null && f.fuel_moisture_pct < 10;
    document.getElementById('inspector-content').innerHTML = `
      <div class="inspector-score">
        <strong style="color:${FW.RISK[key].color}">${FW.score(evt.risk_score)}</strong>
        ${FW.riskBadge(key)}
      </div>
      <dl class="facts">
        <div><dt>Fecha (UTC)</dt><dd>${FW.escapeHtml(FW.formatDay(evt.acq_date, 'shortYear'))}</dd></div>
        <div><dt>Coordenadas</dt><dd>${this.coords(evt)}</dd></div>
        <div><dt>Brillo del píxel</dt><dd>${evt.brightness ? `${evt.brightness.toFixed(1)} K` : 'N/D'}</dd></div>
        <div><dt>Humedad del combustible</dt><dd class="${dry ? 'warn' : ''}">${value(f.fuel_moisture_pct, '%')}</dd></div>
        <div><dt>Temperatura (2 m)</dt><dd>${value(f.temperature_c, '°C')}</dd></div>
        <div><dt>Humedad relativa</dt><dd>${value(f.relative_humidity, '%')}</dd></div>
        <div><dt>Viento (10 m)</dt><dd>${value(f.wind_speed_kmh, 'km/h')}</dd></div>
        <div><dt>Índice de propagación</dt><dd>${FW.escapeHtml(f.spread_index ?? 'N/D')}</dd></div>
      </dl>`;
    document.getElementById('inspector-panel').hidden = false;
  }
}

document.addEventListener('DOMContentLoaded', () => {
  window.fireWatchApp = new FireWatchApp();
});
