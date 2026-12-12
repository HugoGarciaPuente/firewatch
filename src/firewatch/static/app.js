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
 *
 * Las noticias (``/api/v1/fire/news``) se enlazan a los focos por provincia y
 * municipio. Un foco con noticia local lleva un aro claro; el inspector enlaza
 * cada noticia en su medio. Una noticia no confirma un incendio, y su ausencia
 * no lo descarta: se presenta como contraste, no como verificación.
 */

const EVENT_LIMIT = 1000;
const FOCUS_PRECISION = 5;

class FireWatchApp {
  constructor() {
    this.map = null;
    this.clusterLayer = null;
    this.events = [];
    this.dayEvents = [];
    this.news = new Map();
    this.totalEvents = 0;
    this.selectedEvent = null;
    this.selectedDate = null;
    this.pendingFocus = null;
    this.history = [];
    this.calYear = new Date().getUTCFullYear();
    this.calMonth = new Date().getUTCMonth();
    this.eventsRequest = 0;

    this.riskSelect = document.getElementById('filter-risk');
    this.newsToggle = document.getElementById('filter-news');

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
    this.newsToggle.checked = params.get('news') === '1';
    const focus = (params.get('focus') || '').split(',').map(Number);
    if (focus.length === 2 && focus.every(Number.isFinite)) this.pendingFocus = focus;
  }

  writeUrlState() {
    const params = new URLSearchParams();
    if (this.selectedDate) params.set('date', this.selectedDate);
    if (this.riskSelect.value) params.set('risk', this.riskSelect.value);
    if (this.newsToggle.checked) params.set('news', '1');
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
    let news = false;
    for (const marker of children) {
      const key = marker.options.riskKey || 'low';
      if (rank(key) < rank(worst)) worst = key;
      news = news || Boolean(marker.options.hasNews);
    }
    const count = children.length;
    const size = count < 10 ? 30 : count < 100 ? 36 : 44;
    return L.divIcon({
      html: `<span>${count}</span>`,
      className: `fw-cluster lvl-${worst}${news ? ' has-news' : ''}`,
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

    this.newsToggle.addEventListener('change', () => {
      this.closeInspector({ silent: true });
      this.writeUrlState();
      this.applyNewsFilter();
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
      // Las noticias son un añadido: si fallan, el mapa de focos sigue.
      const [{ data, headers }, episodes] = await Promise.all([
        FW.fetchJson(`/api/v1/fire/events?${params}`),
        FW.getJson(`/api/v1/fire/news?date=${this.selectedDate}`).catch((error) => {
          console.error(error);
          return [];
        }),
      ]);
      if (requestId !== this.eventsRequest) return; // llegó tarde: ya hay otra petición
      this.indexNews(episodes);
      this.dayEvents = data;
      for (const evt of data) evt._news = this.news.get(this.newsKey(evt)) || null;
      this.totalEvents = Number(headers.get('X-Total-Count') || data.length);
      this.applyNewsFilter();
    } catch (error) {
      if (requestId !== this.eventsRequest) return;
      list.innerHTML = `<div class="placeholder error">No se pudieron cargar los focos: ${FW.escapeHtml(error.message)}. Prueba a recargar la página.</div>`;
    } finally {
      if (requestId === this.eventsRequest) list.removeAttribute('aria-busy');
    }
  }

  // ------------------------------------------------------------------
  // Noticias
  // ------------------------------------------------------------------

  newsKey(evt) {
    const municipality = evt.locality && evt.locality.locality;
    return evt.province_code && municipality ? `${evt.province_code}|${municipality}` : null;
  }

  /** Agrupa los episodios del día por provincia y municipio, sin repetir enlaces. */
  indexNews(episodes) {
    this.news = new Map();
    for (const episode of episodes) {
      const key = `${episode.province_code}|${episode.municipality}`;
      const entry = this.news.get(key) || { local: [], province: [], seen: new Set() };
      const bucket = episode.match_level === 'municipality' ? entry.local : entry.province;
      for (const article of episode.articles) {
        if (!/^https?:\/\//i.test(article.url) || entry.seen.has(article.url)) continue;
        entry.seen.add(article.url);
        bucket.push(article);
      }
      this.news.set(key, entry);
    }
  }

  hasLocalNews(evt) {
    return Boolean(evt._news && evt._news.local.length);
  }

  /** ``events`` es lo que se dibuja: todos los del día o solo los que tienen noticia. */
  applyNewsFilter() {
    this.events = this.newsToggle.checked
      ? this.dayEvents.filter((evt) => this.hasLocalNews(evt))
      : this.dayEvents;
    this.renderEventsList();
    this.updateClusters();
  }

  articleLink(article, className = '') {
    const meta = [article.source_name, FW.formatDay(article.published_at.slice(0, 10), 'short')]
      .filter(Boolean)
      .join(' · ');
    return `<a class="${className}" href="${FW.escapeHtml(article.url)}" target="_blank" rel="noopener noreferrer">${FW.escapeHtml(article.title)}</a>
      <span class="news-meta">${FW.escapeHtml(meta)}</span>`;
  }

  newsSection(evt) {
    const news = evt._news;
    if (!news || (!news.local.length && !news.province.length)) return '';
    const items = (articles) =>
      `<ul class="news-list">${articles.map((a) => `<li>${this.articleLink(a)}</li>`).join('')}</ul>`;
    if (news.local.length) {
      return `<h3 class="facts-title">En prensa <small>(noticias que nombran este municipio esos días)</small></h3>
        ${items(news.local)}
        <p class="news-note">Contraste automático con Google News. Una noticia no confirma que este foco sea ese incendio. Los enlaces pasan por Google, que la primera vez puede pedir consentimiento de cookies. <a href="/sources#noticias">Cómo se buscan</a></p>`;
    }
    return `<h3 class="facts-title">Prensa de la provincia <small>(no nombra este municipio)</small></h3>
      ${items(news.province)}
      <p class="news-note">Incendios publicados en la provincia esos días: contexto, no confirmación. <a href="/sources#noticias">Cómo se buscan</a></p>`;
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
      const news = this.hasLocalNews(evt);
      const marker = L.circleMarker([evt.latitude, evt.longitude], {
        radius: 6 + (evt.risk_score || 0) * 6,
        fillColor: FW.RISK[key].color,
        // Aro claro = hay noticias que nombran el municipio esos días.
        color: news ? '#f3ede0' : '#141c21',
        weight: news ? 2.5 : 1.5,
        fillOpacity: 0.9,
        riskKey: key,
        hasNews: news,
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
    const rows = [['Prob. incendio', FW.score(evt.risk_score)]];
    const pass = this.passLabel(evt);
    if (pass) rows.push(['Paso', pass]);
    if (evt.frp != null) rows.push(['Potencia', `${FW.decimal(evt.frp)} MW`]);
    if (f.temperature_c != null) {
      rows.push([
        'Tiempo',
        `${FW.decimal(f.temperature_c)} °C · ${FW.decimal(f.relative_humidity, 0)} % HR · ${FW.decimal(f.wind_speed_kmh, 0)} km/h`,
      ]);
    }
    const local = this.hasLocalNews(evt) ? evt._news.local : [];
    const more = local.length > 1 ? `<span class="news-meta">y ${local.length - 1} más en el panel</span>` : '';
    return `
      <div class="popup-title">
        <span>${FW.escapeHtml(this.placeLabel(evt))}</span>
        ${FW.riskBadge(evt.risk_level)}
      </div>
      <dl class="popup-rows">
        ${rows.map(([k, v]) => `<dt>${k}</dt><dd>${FW.escapeHtml(v)}</dd>`).join('')}
      </dl>
      ${local.length ? `<div class="popup-news"><span class="popup-news-label">En prensa</span>${this.articleLink(local[0])}${more}</div>` : ''}`;
  }

  // ------------------------------------------------------------------
  // Lista e inspector
  // ------------------------------------------------------------------

  renderEventsList() {
    const container = document.getElementById('events-list');
    const count = document.getElementById('event-count');

    const filtered = this.newsToggle.checked;
    count.textContent = filtered
      ? `${FW.number(this.events.length)} con noticia`
      : this.totalEvents > this.events.length
        ? `${FW.number(this.events.length)} de ${FW.number(this.totalEvents)}`
        : FW.number(this.events.length);

    if (!this.events.length) {
      container.innerHTML = filtered && this.dayEvents.length
        ? '<div class="placeholder">Ningún foco de este día tiene noticias que nombren su municipio.</div>'
        : this.riskSelect.value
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
      if (evt.persistent_days >= 10) details.push('fuente persistente');
      else if (evt.cluster_size > 1) details.push(`${evt.cluster_size} juntos`);
      if (this.hasLocalNews(evt)) details.push('en prensa');
      row.innerHTML = `
        <span class="tick lvl-${key}" aria-hidden="true"></span>
        <span class="event-place">${FW.escapeHtml(this.placeLabel(evt))}</span>
        <span class="event-score">${FW.score(evt.risk_score)}</span>
        <span class="event-sub">${FW.escapeHtml(details.join(' · '))}</span>`;
      row.addEventListener('click', () => this.selectEvent(evt, { fly: true }));
      fragment.appendChild(row);
    });
    container.replaceChildren(fragment);

    if (!filtered && this.totalEvents > this.events.length) {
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
    // Mismo umbral que el informe del modelo: con focos en 10 de los 60 días
    // previos, ninguno de 2026 resultó ser un incendio confirmado.
    const persistent = evt.persistent_days != null && evt.persistent_days >= 10;
    const count = (n, one, many) => (n == null ? 'N/D' : `${n} ${n === 1 ? one : many}`);
    const pass = this.passLabel(evt);
    const satellite = FW.satelliteName(evt.satellite);
    const confidence = FW.confidenceLabel(evt.confidence);
    const osm = `https://www.openstreetmap.org/?mlat=${evt.latitude}&mlon=${evt.longitude}#map=13/${evt.latitude}/${evt.longitude}`;

    document.getElementById('inspector-content').innerHTML = `
      <div class="inspector-score">
        <strong style="color:${FW.RISK[key].color}">${FW.score(evt.risk_score)}</strong>
        ${FW.riskBadge(key)}
      </div>
      <p class="inspector-caption">Probabilidad estimada de que forme parte de un incendio forestal
        confirmado de 10&nbsp;ha o más. <a href="/sources#riesgo">Cómo se calcula</a></p>
      ${persistent ? '<p class="inspector-flag">Fuente persistente: este punto arde casi a diario. Suele ser una industria, una antorcha o un vertedero, no un incendio.</p>' : ''}
      ${this.newsSection(evt)}
      <h3 class="facts-title">Detección</h3>
      <dl class="facts">
        ${fact('Fecha', FW.formatDay(evt.acq_date, 'shortYear'))}
        ${fact('Paso del satélite', pass || 'N/D')}
        ${fact('Potencia radiativa', value(evt.frp, 'MW'))}
        ${fact('Focos a menos de 2 km ese día', count(evt.cluster_size, 'foco', 'focos'))}
        <div><dt>Días con focos aquí (60 previos)</dt><dd class="${persistent ? 'warn' : ''}">${FW.escapeHtml(count(evt.persistent_days, 'día', 'días'))}</dd></div>
        ${fact('Brillo del píxel', value(evt.brightness, 'K'))}
        ${fact('Satélite', satellite || 'N/D')}
        ${fact('Confianza', confidence || 'N/D')}
        ${fact('Coordenadas', this.coords(evt), ' class="wide"')}
      </dl>
      <h3 class="facts-title">Meteorología en el paso <small>(contexto; no entra en el cálculo)</small></h3>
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
