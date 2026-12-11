/**
 * Mapa de focos de FireWatch.
 *
 * Un día a la vez: el calendario (o las flechas, o ← y →) elige el día, el
 * carril muestra su firma de riesgo y la lista de focos, y el mapa los dibuja.
 * El estado vive en la URL (?date=&risk=&focus=lat,lon), así que un enlace
 * copiado abre la misma vista y, si lleva ``focus``, el mismo foco.
 *
 * Los focos se agrupan con markercluster; el borde de cada grupo toma el
 * riesgo más alto que contiene. No hay capa de "densidad": FIRMS da centros de
 * píxel, y un mapa de calor sobre puntos aislados sugiere un área afectada que
 * nadie ha medido.
 */

const EVENT_LIMIT = 1000;
const FOCUS_PRECISION = 5;

class FireWatchApp {
  constructor() {
    this.map = null;
    this.clusterLayer = null;
    this.events = [];
    this.totalEvents = 0;
    this.selectedEvent = null;
    this.selectedDate = null;
    this.pendingFocus = null;
    this.history = [];
    this.calYear = new Date().getUTCFullYear();
    this.calMonth = new Date().getUTCMonth();
    this.eventsRequest = 0;

    this.riskSelect = document.getElementById('filter-risk');

    this.readUrlState();
    this.initMap();
    this.initEventListeners();
    this.loadData();
  }

  // ------------------------------------------------------------------
  // Estado en la URL
  // ------------------------------------------------------------------

  readUrlState() {
    const params = new URLSearchParams(location.search);
    const date = params.get('date');
    if (date && /^\d{4}-\d{2}-\d{2}$/.test(date)) this.selectedDate = date;
    const risk = params.get('risk');
    if (risk && FW.RISK[risk]) this.riskSelect.value = risk;
    const focus = (params.get('focus') || '').split(',').map(Number);
    if (focus.length === 2 && focus.every(Number.isFinite)) this.pendingFocus = focus;
  }

  writeUrlState() {
    const params = new URLSearchParams();
    if (this.selectedDate) params.set('date', this.selectedDate);
    if (this.riskSelect.value) params.set('risk', this.riskSelect.value);
    if (this.selectedEvent) params.set('focus', this.focusKey(this.selectedEvent));
    const query = params.toString();
    history.replaceState(null, '', query ? `?${query}` : location.pathname);
    this.updateCsvLink();
  }

  focusKey(evt) {
    return `${evt.latitude.toFixed(FOCUS_PRECISION)},${evt.longitude.toFixed(FOCUS_PRECISION)}`;
  }

  updateCsvLink() {
    const params = new URLSearchParams();
    if (this.selectedDate) params.set('date', this.selectedDate);
    if (this.riskSelect.value) params.set('risk_level', this.riskSelect.value);
    const link = document.getElementById('btn-csv');
    link.href = `/api/v1/fire/events.csv?${params}`;
    link.setAttribute(
      'aria-label',
      `Descargar en CSV los focos del ${FW.formatDay(this.selectedDate, 'long')}`
    );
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
      // Un día grande se monta por tandas; el foco de un enlace compartido se
      // abre cuando ya están todos los marcadores. Al añadirse al mapa, el
      // grupo avisa con 0 de 0: eso no es "cargado" y no debe gastar el foco.
      chunkProgress: (done, total) => {
        if (total > 0 && done >= total) this.applyPendingFocus();
      },
      iconCreateFunction: (cluster) => this.clusterIcon(cluster),
    }).addTo(this.map);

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
    this.riskSelect.addEventListener('change', () => {
      this.closeInspector({ silent: true });
      this.writeUrlState();
      this.loadEvents();
    });

    document.getElementById('cal-prev-month').addEventListener('click', () => this.shiftMonth(-1));
    document.getElementById('cal-next-month').addEventListener('click', () => this.shiftMonth(1));
    document.getElementById('btn-day-last').addEventListener('click', () => {
      if (this.history.length) this.selectDay(this.history[0].date);
    });
    document.getElementById('day-prev').addEventListener('click', () => this.stepDay(1));
    document.getElementById('day-next').addEventListener('click', () => this.stepDay(-1));

    document.getElementById('btn-close-inspector').addEventListener('click', () => {
      this.closeInspector();
    });

    document.addEventListener('keydown', (event) => {
      if (event.key === 'Escape' && this.selectedEvent) {
        this.closeInspector();
        return;
      }
      if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
      const target = event.target;
      const typing = target.closest?.('input, select, textarea, [contenteditable="true"], .leaflet-container');
      if (typing) return;
      if (event.key === 'ArrowLeft') {
        event.preventDefault();
        this.stepDay(1);
      } else if (event.key === 'ArrowRight') {
        event.preventDefault();
        this.stepDay(-1);
      }
    });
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
        '<div class="placeholder" style="grid-column: 1 / -1">Todavía no hay focos. Los primeros llegan en menos de una hora desde que arranca el servicio.</div>';
      this.renderSignature(null);
      return;
    }

    // Un día de la URL que ya no existe (o ninguno) abre el último día con datos.
    if (!this.selectedDate || !this.history.some((d) => d.date === this.selectedDate)) {
      this.selectedDate = this.history[0].date;
      this.pendingFocus = null;
    }
    this.writeUrlState();
    this.calYear = Number(this.selectedDate.slice(0, 4));
    this.calMonth = Number(this.selectedDate.slice(5, 7)) - 1;
    this.renderCalendar();
  }

  /** Índice del día seleccionado en ``history`` (0 = el más reciente). */
  dayIndex() {
    return this.history.findIndex((day) => day.date === this.selectedDate);
  }

  /** +1 = un día con datos más antiguo; -1 = uno más reciente. */
  stepDay(direction) {
    const index = this.dayIndex();
    const next = this.history[index + direction];
    if (index >= 0 && next) this.selectDay(next.date);
  }

  updateDayNav() {
    const index = this.dayIndex();
    document.getElementById('day-prev').disabled = index < 0 || index >= this.history.length - 1;
    document.getElementById('day-next').disabled = index <= 0;
  }

  selectDay(iso) {
    if (this.selectedDate === iso) return;
    this.selectedDate = iso;
    this.calYear = Number(iso.slice(0, 4));
    this.calMonth = Number(iso.slice(5, 7)) - 1;
    this.closeInspector({ silent: true });
    this.writeUrlState();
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
    if (!this.selectedDate) return;
    const requestId = ++this.eventsRequest;
    const params = new URLSearchParams({ limit: String(EVENT_LIMIT), date: this.selectedDate });
    if (this.riskSelect.value) params.set('risk_level', this.riskSelect.value);

    const list = document.getElementById('events-list');
    list.setAttribute('aria-busy', 'true');

    try {
      const { data, headers } = await FW.fetchJson(`/api/v1/fire/events?${params}`);
      if (requestId !== this.eventsRequest) return; // llegó tarde: ya hay otra petición
      this.events = data;
      this.totalEvents = Number(headers.get('X-Total-Count') || data.length);
      this.renderEventsList();
      this.updateClusters();
    } catch (error) {
      if (requestId !== this.eventsRequest) return;
      list.innerHTML = `<div class="placeholder error">No se pudieron cargar los focos: ${FW.escapeHtml(error.message)}. Prueba a recargar la página.</div>`;
    } finally {
      if (requestId === this.eventsRequest) list.removeAttribute('aria-busy');
    }
  }

  /** Abre el foco de un enlace compartido (?focus=lat,lon) una vez cargado el día. */
  applyPendingFocus() {
    if (!this.pendingFocus || !this.events.length) return;
    const [lat, lon] = this.pendingFocus;
    this.pendingFocus = null;
    const close = (a, b) => Math.abs(a - b) < 10 ** -FOCUS_PRECISION;
    const evt = this.events.find((e) => close(e.latitude, lat) && close(e.longitude, lon));
    if (evt) this.selectEvent(evt, { fly: true, instant: true });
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
    maxEl.textContent = stats.total ? `score máx. ${FW.score(stats.max_risk_score)}` : '';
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
    this.updateDayNav();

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
  // Capa de focos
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
    if (!markers.length) this.pendingFocus = null;
  }

  // ------------------------------------------------------------------
  // Texto de un foco
  // ------------------------------------------------------------------

  /**
   * Localidad reverse-geocodificada, o null.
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

  /** "14:21 UTC · noche", o null si FIRMS no dio la hora. */
  passLabel(evt) {
    if (!evt.acq_time) return null;
    const period = evt.daynight === 'N' ? ' · noche' : evt.daynight === 'D' ? ' · día' : '';
    return `${evt.acq_time} UTC${period}`;
  }

  buildPopupHtml(evt) {
    const f = evt.risk_factors || {};
    const rows = [['Score', FW.score(evt.risk_score)]];
    const pass = this.passLabel(evt);
    if (pass) rows.push(['Paso', pass]);
    if (evt.frp != null) rows.push(['Potencia', `${FW.decimal(evt.frp)} MW`]);
    if (f.temperature_c != null) {
      rows.push([
        'Tiempo',
        `${FW.decimal(f.temperature_c)} °C · ${FW.decimal(f.relative_humidity, 0)} % HR · ${FW.decimal(f.wind_speed_kmh, 0)} km/h`,
      ]);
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
      container.innerHTML = this.riskSelect.value
        ? '<div class="placeholder">Ningún foco de este nivel. Elige «Todos» para ver el resto.</div>'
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
      const details = [FW.RISK[key].label];
      if (evt.acq_time) details.push(`${evt.acq_time} UTC`);
      if (evt.frp != null) details.push(`${FW.decimal(evt.frp)} MW`);
      else if (evt.brightness) details.push(`${evt.brightness.toFixed(0)} K`);
      row.innerHTML = `
        <span class="tick lvl-${key}" aria-hidden="true"></span>
        <span class="event-place">${FW.escapeHtml(this.placeLabel(evt))}</span>
        <span class="event-score">${FW.score(evt.risk_score)}</span>
        <span class="event-sub">${FW.escapeHtml(details.join(' · '))}</span>`;
      row.addEventListener('click', () => this.selectEvent(evt, { fly: true }));
      fragment.appendChild(row);
    });
    container.replaceChildren(fragment);

    if (this.totalEvents > this.events.length) {
      const more = document.createElement('p');
      more.className = 'list-more';
      more.textContent = `Se muestran los ${FW.number(this.events.length)} focos de mayor score. El CSV los incluye todos.`;
      container.appendChild(more);
    }
  }

  selectEvent(evt, { fly = false, fromMap = false, instant = false } = {}) {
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
    this.writeUrlState();

    if (fly && evt._marker) {
      const reveal = () => {
        this.clusterLayer.zoomToShowLayer(evt._marker, () => evt._marker.openPopup());
      };
      // Un enlace compartido salta sin animación: al cargar, la capa de focos
      // aún se está montando y un vuelo animado se interrumpía a medias.
      const still = instant || matchMedia('(prefers-reduced-motion: reduce)').matches;
      if (still) {
        this.map.setView([evt.latitude, evt.longitude], Math.max(this.map.getZoom(), 11), {
          animate: false,
        });
        reveal();
      } else {
        this.map.once('moveend', reveal);
        this.map.flyTo([evt.latitude, evt.longitude], Math.max(this.map.getZoom(), 10), {
          duration: 0.8,
        });
      }
    }
  }

  closeInspector({ silent = false } = {}) {
    if (!this.selectedEvent && document.getElementById('inspector-panel').hidden) return;
    this.selectedEvent = null;
    document.getElementById('inspector-panel').hidden = true;
    document.querySelectorAll('.event-row[aria-current]').forEach((row) => row.removeAttribute('aria-current'));
    this.map.closePopup();
    if (!silent) this.writeUrlState();
  }

  renderInspector(evt) {
    const key = FW.level(evt.risk_level);
    const f = evt.risk_factors || {};
    const parts = this.placeParts(evt);
    const value = (v, unit, digits = 1) => (v == null ? 'N/D' : `${FW.decimal(v, digits)} ${unit}`);
    const fact = (label, content, extra = '') =>
      `<div${extra}><dt>${label}</dt><dd>${FW.escapeHtml(content)}</dd></div>`;

    document.getElementById('inspector-title').innerHTML = parts
      ? `${FW.escapeHtml(parts.name)}${parts.region ? `<small>${FW.escapeHtml(parts.region)}</small>` : ''}`
      : 'Localidad sin resolver<small>Pendiente de geocodificar</small>';

    const dry = f.fuel_moisture_pct != null && f.fuel_moisture_pct < 10;
    const pass = this.passLabel(evt);
    const satellite = FW.satelliteName(evt.satellite);
    const confidence = FW.confidenceLabel(evt.confidence);
    const osm = `https://www.openstreetmap.org/?mlat=${evt.latitude}&mlon=${evt.longitude}#map=13/${evt.latitude}/${evt.longitude}`;

    document.getElementById('inspector-content').innerHTML = `
      <div class="inspector-score">
        <strong style="color:${FW.RISK[key].color}">${FW.score(evt.risk_score)}</strong>
        ${FW.riskBadge(key)}
      </div>
      <h3 class="facts-title">Detección</h3>
      <dl class="facts">
        ${fact('Fecha', FW.formatDay(evt.acq_date, 'shortYear'))}
        ${fact('Paso del satélite', pass || 'N/D')}
        ${fact('Potencia radiativa', value(evt.frp, 'MW'))}
        ${fact('Brillo del píxel', value(evt.brightness, 'K'))}
        ${fact('Satélite', satellite || 'N/D')}
        ${fact('Confianza', confidence || 'N/D')}
        ${fact('Coordenadas', this.coords(evt), ' class="wide"')}
      </dl>
      <h3 class="facts-title">Meteorología en el paso</h3>
      <dl class="facts">
        <div><dt>Humedad del combustible</dt><dd class="${dry ? 'warn' : ''}">${FW.escapeHtml(value(f.fuel_moisture_pct, '%'))}</dd></div>
        ${fact('Temperatura (2 m)', value(f.temperature_c, '°C'))}
        ${fact('Humedad relativa', value(f.relative_humidity, '%', 0))}
        ${fact('Viento (10 m)', value(f.wind_speed_kmh, 'km/h', 0))}
      </dl>
      <div class="inspector-actions">
        <button type="button" class="btn btn-small" id="btn-copy-link">Copiar enlace</button>
        <a class="btn btn-small" href="${osm}" target="_blank" rel="noopener">Abrir en OpenStreetMap</a>
      </div>
      <p class="inspector-note" id="copy-feedback" role="status"></p>`;

    document.getElementById('btn-copy-link').addEventListener('click', () => this.copyLink());
    document.getElementById('inspector-panel').hidden = false;
  }

  async copyLink() {
    const feedback = document.getElementById('copy-feedback');
    try {
      await navigator.clipboard.writeText(location.href);
      feedback.textContent = 'Enlace copiado. Abre este foco en este mismo día.';
    } catch {
      feedback.textContent = 'No se pudo copiar. Copia la dirección de la barra del navegador.';
    }
  }
}

document.addEventListener('DOMContentLoaded', () => {
  window.fireWatchApp = new FireWatchApp();
});
