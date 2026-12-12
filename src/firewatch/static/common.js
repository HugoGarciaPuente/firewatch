/**
 * Código compartido por las cuatro páginas (mapa, estadísticas, pronóstico, fuentes).
 *
 * - Redirige al login ante cualquier 401 (sesión caducada o revocada). Con
 *   PUBLIC_ACCESS no hay 401 de lectura y el botón «Salir» no se muestra.
 * - Barra superior: estado del servicio (GET /api/v1/status) y frescura de los datos.
 * - Formato con Intl (es-ES, fechas en UTC: FIRMS fecha sus pasadas en UTC).
 * - Mapa base configurable desde el servidor (GET /api/v1/meta).
 */

(function installAuthRedirect() {
  const nativeFetch = window.fetch.bind(window);
  let redirecting = false;

  window.fetch = async (...args) => {
    const response = await nativeFetch(...args);
    if (response.status === 401 && !redirecting) {
      const url = String((args[0] && args[0].url) || args[0] || '');
      if (!url.includes('/auth/')) {
        redirecting = true;
        location.replace('/login');
      }
    }
    return response;
  };
})();

const FW = (() => {
  const LOCALE = 'es-ES';
  const numberFormat = new Intl.NumberFormat(LOCALE);
  const percentFormat = new Intl.NumberFormat(LOCALE, {
    style: 'percent',
    minimumFractionDigits: 1,
    maximumFractionDigits: 1,
  });
  // El score de un foco es una probabilidad: se muestra en porcentaje entero.
  const scoreFormat = new Intl.NumberFormat(LOCALE, {
    style: 'percent',
    maximumFractionDigits: 0,
  });

  const RISK = {
    extreme: { label: 'Extremo', color: '#e04a3a' },
    high: { label: 'Alto', color: '#ee8b2c' },
    moderate: { label: 'Moderado', color: '#e2c044' },
    low: { label: 'Bajo', color: '#6bb37d' },
  };
  const RISK_ORDER = ['extreme', 'high', 'moderate', 'low'];

  function escapeHtml(value) {
    return String(value ?? '').replace(/[&<>"']/g, (ch) => ({
      '&': '&amp;',
      '<': '&lt;',
      '>': '&gt;',
      '"': '&quot;',
      "'": '&#39;',
    })[ch]);
  }

  function level(value) {
    const key = String(value || '').toLowerCase();
    return RISK[key] ? key : 'low';
  }

  function riskBadge(value) {
    const key = level(value);
    return `<span class="risk-badge lvl-${key}">${RISK[key].label}</span>`;
  }

  function number(value) {
    return numberFormat.format(Number(value || 0));
  }

  const decimalFormats = new Map();
  /** Número con ``digits`` decimales fijos en formato español ("15,7"). */
  function decimal(value, digits = 1) {
    if (value == null || !Number.isFinite(Number(value))) return null;
    if (!decimalFormats.has(digits)) {
      decimalFormats.set(
        digits,
        new Intl.NumberFormat(LOCALE, { minimumFractionDigits: digits, maximumFractionDigits: digits })
      );
    }
    return decimalFormats.get(digits).format(Number(value));
  }

  function score(value) {
    return scoreFormat.format(Number(value || 0));
  }

  function percent(value) {
    const probability = Number(value);
    if (!Number.isFinite(probability) || probability <= 0) return percentFormat.format(0);
    if (probability < 0.001) return '<0,1 %';
    return percentFormat.format(probability);
  }

  /** YYYY-MM-DD -> Date a medianoche UTC. */
  function parseDay(iso) {
    return new Date(`${iso}T00:00:00Z`);
  }

  function isoDay(date) {
    return date.toISOString().slice(0, 10);
  }

  function shiftDay(iso, days) {
    const date = parseDay(iso);
    date.setUTCDate(date.getUTCDate() + days);
    return isoDay(date);
  }

  const dayFormats = {
    long: new Intl.DateTimeFormat(LOCALE, {
      timeZone: 'UTC', weekday: 'long', day: 'numeric', month: 'long',
    }),
    longYear: new Intl.DateTimeFormat(LOCALE, {
      timeZone: 'UTC', weekday: 'long', day: 'numeric', month: 'long', year: 'numeric',
    }),
    short: new Intl.DateTimeFormat(LOCALE, { timeZone: 'UTC', day: 'numeric', month: 'short' }),
    shortYear: new Intl.DateTimeFormat(LOCALE, {
      timeZone: 'UTC', day: 'numeric', month: 'short', year: 'numeric',
    }),
    numeric: new Intl.DateTimeFormat(LOCALE, {
      timeZone: 'UTC', day: '2-digit', month: '2-digit', year: 'numeric',
    }),
    month: new Intl.DateTimeFormat(LOCALE, { timeZone: 'UTC', month: 'long', year: 'numeric' }),
  };

  function formatDay(iso, style = 'short') {
    if (!iso) return '—';
    return dayFormats[style].format(parseDay(iso));
  }

  /** Mayúscula inicial ("lunes, 2 de noviembre" -> "Lunes, 2 de noviembre"). */
  function capitalize(text) {
    const value = String(text || '');
    return value.charAt(0).toLocaleUpperCase(LOCALE) + value.slice(1);
  }

  /** Nombre del satélite a partir del código de FIRMS. */
  const SATELLITES = {
    N: 'Suomi NPP',
    N20: 'NOAA-20',
    N21: 'NOAA-21',
    '1': 'NOAA-20',
    '2': 'NOAA-21',
    T: 'Terra',
    A: 'Aqua',
    Terra: 'Terra',
    Aqua: 'Aqua',
  };

  function satelliteName(code) {
    if (!code) return null;
    return SATELLITES[code] || code;
  }

  const CONFIDENCE = { low: 'Baja', nominal: 'Normal', high: 'Alta' };

  function confidenceLabel(value) {
    return CONFIDENCE[value] || null;
  }

  const dateTimeFormat = new Intl.DateTimeFormat(LOCALE, {
    timeZone: 'Europe/Madrid',
    day: 'numeric',
    month: 'short',
    hour: '2-digit',
    minute: '2-digit',
  });

  /** Instante ISO -> "11 dic, 18:42" en hora peninsular. */
  function formatDateTime(iso) {
    if (!iso) return '—';
    return dateTimeFormat.format(new Date(iso));
  }

  function formatMonth(year, month) {
    return dayFormats.month.format(new Date(Date.UTC(year, month, 1)));
  }

  async function fetchJson(url, options = {}) {
    const response = await fetch(url, {
      ...options,
      headers: { Accept: 'application/json', ...(options.headers || {}) },
    });
    if (response.status === 401) {
      throw new Error('La sesión ha caducado');
    }
    if (!response.ok) {
      let detail = `HTTP ${response.status}`;
      try {
        const body = await response.json();
        if (body && typeof body.detail === 'string') detail = body.detail;
      } catch {
        /* cuerpo no JSON: se queda el código */
      }
      const error = new Error(detail);
      error.status = response.status;
      throw error;
    }
    return { data: await response.json(), headers: response.headers };
  }

  async function getJson(url) {
    return (await fetchJson(url)).data;
  }

  let metaPromise = null;
  function meta() {
    if (!metaPromise) {
      metaPromise = getJson('/api/v1/meta').catch((error) => {
        metaPromise = null;
        throw error;
      });
    }
    return metaPromise;
  }

  /**
   * Añade el mapa base configurado en el servidor (MAP_TILE_URL) y, si existe,
   * la capa de topónimos en un panel propio: por encima del mapa base y por
   * debajo de los datos, sin capturar clics.
   */
  async function addBaseLayer(map) {
    const { tiles } = await meta();
    map.setMaxZoom(tiles.max_zoom);
    L.tileLayer(tiles.url, {
      attribution: tiles.attribution,
      maxZoom: tiles.max_zoom,
    }).addTo(map);

    if (tiles.labels_url) {
      if (!map.getPane('labels')) {
        const pane = map.createPane('labels');
        pane.style.zIndex = '450';
        pane.style.pointerEvents = 'none';
      }
      L.tileLayer(tiles.labels_url, { pane: 'labels', maxZoom: tiles.max_zoom }).addTo(map);
    }
  }

  /**
   * Mapa Leaflet con los valores comunes. ``maxZoom`` se fija aquí y no al
   * cargar las teselas: markercluster lo exige en cuanto se añade al mapa, y
   * la configuración de teselas llega después, de forma asíncrona.
   */
  function createMap(elementId, options = {}) {
    const map = L.map(elementId, {
      center: [39.8, -3.8],
      zoom: 6,
      minZoom: 4,
      maxZoom: 16,
      zoomControl: true,
      preferCanvas: true,
      ...options,
    });
    map.attributionControl.setPrefix(
      '<a href="https://leafletjs.com" target="_blank" rel="noopener">Leaflet</a>'
    );
    return map;
  }

  /** Botones de vista (Península, Baleares, Canarias, España). */
  function bindRegionPresets(map, selector = '[data-bbox]') {
    const buttons = document.querySelectorAll(selector);
    buttons.forEach((button) => {
      button.addEventListener('click', () => {
        buttons.forEach((item) => item.setAttribute('aria-pressed', 'false'));
        button.setAttribute('aria-pressed', 'true');
        const [south, west, north, east] = button.dataset.bbox.split(',').map(Number);
        map.fitBounds([[south, west], [north, east]], { padding: [16, 16] });
      });
    });
  }

  /**
   * Estado del servicio. Lo comparten la barra superior y /sources; una sola
   * petición por minuto como mucho, aunque lo pidan varios sitios.
   */
  let statusCache = null;
  function serviceStatus({ fresh = false } = {}) {
    const stale = !statusCache || Date.now() - statusCache.at > 55000;
    if (fresh || stale) {
      const promise = getJson('/api/v1/status');
      statusCache = { at: Date.now(), promise };
      promise.catch(() => {
        statusCache = null;
      });
    }
    return statusCache.promise;
  }

  async function updateStatusBadge() {
    const badge = document.getElementById('system-status');
    const freshness = document.getElementById('freshness');
    if (!badge) return;
    const dot = badge.querySelector('.status-dot');
    const text = badge.querySelector('.status-text');
    try {
      const status = await serviceStatus();
      const ok = status.status === 'ok';
      dot.className = `status-dot ${ok ? 'online' : 'warning'}`;
      text.textContent = ok ? 'Al día' : 'Con retraso';
      badge.title = ok
        ? `Última actualización: ${formatDateTime(status.last_ingest_at)}`
        : status.issues.join('. ');
      if (freshness) {
        freshness.innerHTML = status.last_detection_date
          ? `Focos hasta el <strong>${escapeHtml(formatDay(status.last_detection_date, 'shortYear'))}</strong>`
          : 'Sin focos almacenados';
      }
    } catch (error) {
      const offline = !error.status;
      dot.className = 'status-dot offline';
      text.textContent = offline ? 'Sin conexión' : 'Servicio no disponible';
      badge.title = offline
        ? 'No se puede contactar con el servidor'
        : 'El servidor responde, pero la base de datos no';
    }
  }

  async function applyAccessMode() {
    const logout = document.getElementById('btn-logout');
    if (!logout) return;
    try {
      const { authenticated } = await meta();
      logout.hidden = !authenticated;
    } catch {
      /* sin meta, se deja como está */
    }
  }

  function initShell() {
    document.getElementById('btn-logout')?.addEventListener('click', async (event) => {
      event.currentTarget.disabled = true;
      try {
        await fetch('/auth/logout', { method: 'POST' });
      } finally {
        location.replace('/login');
      }
    });

    applyAccessMode();
    updateStatusBadge();
    setInterval(() => {
      if (!document.hidden) updateStatusBadge();
    }, 60000);
    document.addEventListener('visibilitychange', () => {
      if (!document.hidden) updateStatusBadge();
    });
  }

  return {
    RISK,
    RISK_ORDER,
    escapeHtml,
    level,
    riskBadge,
    number,
    decimal,
    score,
    percent,
    parseDay,
    isoDay,
    shiftDay,
    formatDay,
    formatDateTime,
    formatMonth,
    satelliteName,
    confidenceLabel,
    serviceStatus,
    capitalize,
    fetchJson,
    getJson,
    meta,
    addBaseLayer,
    createMap,
    bindRegionPresets,
    initShell,
  };
})();

document.addEventListener('DOMContentLoaded', () => FW.initShell());
