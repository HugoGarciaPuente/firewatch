/**
 * Mapa provincial del pronóstico a 24 h.
 *
 * Consume GET /api/v1/fire/forecast y el GeoJSON administrativo de las 52
 * provincias (/static/data/spain-provinces.geojson). El color representa la
 * probabilidad calibrada; la lista ordena por score crudo, que es el que mejor
 * rankea. Los polígonos son límites administrativos, nunca perímetros de incendio.
 */

// Escala secuencial fría -> cálida. Debe coincidir con .scale-bar en style.css.
const FORECAST_COLOR_STOPS = [
  { p: 0.0, rgb: [46, 74, 110] },
  { p: 0.02, rgb: [52, 128, 150] },
  { p: 0.05, rgb: [226, 192, 68] },
  { p: 0.1, rgb: [238, 139, 44] },
  { p: 0.15, rgb: [224, 74, 58] },
  { p: 0.2, rgb: [140, 30, 30] },
];

const NO_DATA_COLOR = '#2d3d47';

function colorForProbability(value) {
  const probability = Number(value);
  const stops = FORECAST_COLOR_STOPS;
  if (!Number.isFinite(probability) || probability <= stops[0].p) {
    return `rgb(${stops[0].rgb.join(',')})`;
  }
  if (probability >= stops[stops.length - 1].p) {
    return `rgb(${stops[stops.length - 1].rgb.join(',')})`;
  }
  for (let index = 1; index < stops.length; index += 1) {
    const previous = stops[index - 1];
    const next = stops[index];
    if (probability <= next.p) {
      const ratio = (probability - previous.p) / (next.p - previous.p);
      const rgb = previous.rgb.map((channel, channelIndex) => (
        Math.round(channel + (next.rgb[channelIndex] - channel) * ratio)
      ));
      return `rgb(${rgb.join(',')})`;
    }
  }
  return `rgb(${stops[stops.length - 1].rgb.join(',')})`;
}

class ForecastPage {
  constructor() {
    this.map = null;
    this.forecast = null;
    this.forecastByCode = new Map();
    this.provinceLayer = null;
    this.layersByCode = new Map();
    this.selectedCode = null;
  }

  async init() {
    this.initMap();
    await Promise.all([this.loadProvinces(), this.loadForecast()]);
    this.applyForecast();
  }

  initMap() {
    this.map = FW.createMap('forecast-map', { preferCanvas: false });
    this.map.fitBounds([[35.9, -9.6], [43.9, 3.6]], { padding: [16, 16] });
    FW.addBaseLayer(this.map).catch((error) => console.error(error));
    FW.bindRegionPresets(this.map, '.map-panel [data-bbox]');
  }

  async loadProvinces() {
    const status = document.getElementById('forecast-map-status');
    try {
      const geojson = await FW.getJson('/static/data/spain-provinces.geojson');
      this.provinceLayer = L.geoJSON(geojson, {
        style: (feature) => this.styleFor(feature),
        onEachFeature: (feature, layer) => {
          const code = feature.properties.province_code;
          this.layersByCode.set(code, layer);
          layer.bindTooltip(this.tooltipFor(feature), {
            sticky: true,
            direction: 'top',
            className: 'forecast-tooltip',
          });
          layer.on({
            mouseover: () => {
              layer.setStyle({ weight: 2.5, color: '#e4eaec' });
              layer.bringToFront();
            },
            mouseout: () => {
              layer.setStyle(this.styleFor(feature, this.selectedCode === code));
            },
            click: () => this.selectProvince(code, { scroll: true }),
          });
        },
      }).addTo(this.map);
      status.hidden = true;
    } catch (error) {
      status.hidden = false;
      status.textContent = `No se pudieron cargar los límites provinciales: ${error.message}`;
      console.error(error);
    }
  }

  async loadForecast() {
    const meta = document.getElementById('forecast-meta');
    const list = document.getElementById('forecast-list');

    try {
      this.forecast = await FW.getJson('/api/v1/fire/forecast');
      this.forecastByCode = new Map(
        this.forecast.provinces.map((province) => [province.province_code, province])
      );
      const generated = this.forecast.generated_at
        ? new Intl.DateTimeFormat('es-ES', {
          day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit',
        }).format(new Date(this.forecast.generated_at))
        : null;
      meta.innerHTML = `
        <strong>${FW.escapeHtml(FW.capitalize(FW.formatDay(this.forecast.target_date, 'longYear')))}</strong>
        Día objetivo (UTC)${generated ? ` · calculado el ${FW.escapeHtml(generated)}` : ''}`;
    } catch (error) {
      this.forecast = null;
      this.forecastByCode.clear();
      if (error.status === 404) {
        meta.innerHTML = '<strong>Sin pronóstico</strong>';
        list.innerHTML =
          '<div class="placeholder">Todavía no hay pronóstico guardado. El servicio <code>forecast</code> lo calcula cada 3 horas; también puedes lanzar <code>python -m firewatch.runner forecast</code>.</div>';
      } else {
        meta.innerHTML = '<strong>Pronóstico no disponible</strong>';
        list.innerHTML =
          `<div class="placeholder error">No se pudo cargar el pronóstico: ${FW.escapeHtml(error.message)}. Prueba a recargar la página.</div>`;
      }
    }
  }

  applyForecast() {
    if (this.provinceLayer) {
      this.provinceLayer.eachLayer((layer) => {
        const code = layer.feature.properties.province_code;
        layer.setStyle(this.styleFor(layer.feature, this.selectedCode === code));
        layer.setTooltipContent(this.tooltipFor(layer.feature));
      });
    }
    this.renderSummary();
    this.renderList();
  }

  styleFor(feature, selected = false) {
    const record = this.forecastByCode.get(feature.properties.province_code);
    const probability = record ? Number(record.probability_calibrated || 0) : null;
    return {
      fillColor: probability == null ? NO_DATA_COLOR : colorForProbability(probability),
      fillOpacity: probability == null ? 0.35 : (selected ? 0.9 : 0.72),
      color: selected ? '#e4eaec' : 'rgba(20, 28, 33, 0.85)',
      weight: selected ? 2.5 : 1,
      opacity: 1,
    };
  }

  tooltipFor(feature) {
    const record = this.forecastByCode.get(feature.properties.province_code);
    const name = FW.escapeHtml(record?.province_name || feature.properties.province_name);
    if (!record) {
      return `<strong>${name}</strong><br><span class="forecast-tooltip-muted">Sin pronóstico</span>`;
    }
    const calibrated = Number(record.probability_calibrated || 0);
    return `
      <strong>${name}</strong><br>
      <span class="forecast-tooltip-prob">${FW.percent(calibrated)}</span>
      <span class="forecast-tooltip-muted">de probabilidad</span><br>
      <span class="forecast-tooltip-muted">Score del modelo ${Number(record.probability || 0).toFixed(4)}</span>`;
  }

  renderSummary() {
    const summary = document.getElementById('forecast-summary');
    if (!this.forecast || !this.forecast.provinces.length) {
      summary.innerHTML = '';
      return;
    }

    const values = this.forecast.provinces.map((p) => Number(p.probability_calibrated || 0));
    const mean = values.reduce((total, value) => total + value, 0) / values.length;
    const top = this.forecast.provinces.reduce((best, province) => (
      Number(province.probability_calibrated || 0) > Number(best.probability_calibrated || 0)
        ? province
        : best
    ));
    const above10 = values.filter((value) => value >= 0.1).length;

    summary.innerHTML = `
      <div><dt>Máxima</dt><dd>${FW.percent(top.probability_calibrated)}</dd><small>${FW.escapeHtml(top.province_name)}</small></div>
      <div><dt>Media</dt><dd>${FW.percent(mean)}</dd><small>${this.forecast.count} provincias</small></div>
      <div><dt>≥ 10&nbsp;%</dt><dd>${above10}</dd><small>provincias</small></div>`;
  }

  renderList() {
    const list = document.getElementById('forecast-list');
    if (!this.forecast || !this.forecast.provinces.length) return;

    const fragment = document.createDocumentFragment();
    this.forecast.provinces.forEach((province, index) => {
      const calibrated = Number(province.probability_calibrated || 0);
      const raw = Number(province.probability || 0);
      const row = document.createElement('button');
      row.type = 'button';
      row.className = 'forecast-row';
      row.dataset.code = province.province_code;
      row.setAttribute(
        'aria-label',
        `${index + 1}. ${province.province_name}: ${FW.percent(calibrated)} de probabilidad`
      );
      row.innerHTML = `
        <span class="forecast-rank">${index + 1}</span>
        <span class="forecast-place">
          <span class="forecast-province">
            <span class="forecast-swatch" style="background:${colorForProbability(calibrated)}"></span>
            ${FW.escapeHtml(province.province_name)}
          </span>
          <span class="forecast-raw">${raw.toFixed(4)}</span>
        </span>
        <span class="forecast-prob">${FW.percent(calibrated)}</span>`;
      row.addEventListener('click', () => this.focusProvince(province.province_code));
      fragment.appendChild(row);
    });
    list.replaceChildren(fragment);

    if (this.selectedCode) this.highlightRow(this.selectedCode, false);
  }

  focusProvince(code) {
    const layer = this.layersByCode.get(code);
    if (layer) {
      this.map.fitBounds(layer.getBounds(), { padding: [30, 30], maxZoom: 9 });
    }
    this.selectProvince(code);
  }

  selectProvince(code, { scroll = false } = {}) {
    this.selectedCode = code;
    this.highlightRow(code, scroll);
    if (!this.provinceLayer) return;
    this.provinceLayer.eachLayer((layer) => {
      const featureCode = layer.feature.properties.province_code;
      layer.setStyle(this.styleFor(layer.feature, featureCode === code));
      if (featureCode === code) {
        layer.bringToFront();
        layer.openTooltip();
      }
    });
  }

  highlightRow(code, scroll) {
    document.querySelectorAll('.forecast-row').forEach((row) => {
      const selected = row.dataset.code === code;
      row.classList.toggle('selected', selected);
      if (selected) {
        row.setAttribute('aria-current', 'true');
        if (scroll) row.scrollIntoView({ block: 'nearest' });
      } else {
        row.removeAttribute('aria-current');
      }
    });
  }
}

document.addEventListener('DOMContentLoaded', () => {
  new ForecastPage().init().catch((error) => {
    const status = document.getElementById('forecast-map-status');
    if (status) {
      status.hidden = false;
      status.textContent = `Error al cargar el pronóstico: ${error.message}`;
    }
    console.error(error);
  });
});
