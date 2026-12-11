/**
 * /sources: estado del servicio (GET /api/v1/status) y contacto del despliegue.
 *
 * El resto de la página es texto estático. El estado se pide al abrirla, sin
 * caché, para que lo que se lee aquí sea lo que hay ahora.
 */

(function initSourcesPage() {
  const panel = document.getElementById('status-panel');

  function row(label, value, tone = '') {
    return `<div class="${tone}"><dt>${label}</dt><dd>${FW.escapeHtml(value)}</dd></div>`;
  }

  function hoursLabel(hours) {
    if (hours == null) return '—';
    if (hours < 1) return 'hace menos de una hora';
    if (hours < 48) return `hace ${Math.round(hours)} h`;
    return `hace ${Math.round(hours / 24)} días`;
  }

  async function renderStatus() {
    try {
      const status = await FW.serviceStatus({ fresh: true });
      const ok = status.status === 'ok';
      const issues = status.issues.length
        ? `<ul class="status-issues">${status.issues.map((issue) => `<li>${FW.escapeHtml(issue)}</li>`).join('')}</ul>`
        : '';
      panel.innerHTML = `
        <p class="status-headline ${ok ? 'ok' : 'warn'}">
          <span class="status-dot ${ok ? 'online' : 'warning'}" aria-hidden="true"></span>
          ${ok ? 'Todo funciona con normalidad' : 'Hay partes del servicio con retraso'}
        </p>
        ${issues}
        <dl class="facts status-facts">
          ${row('Último día con focos', FW.formatDay(status.last_detection_date, 'longYear'))}
          ${row('Última actualización', `${FW.formatDateTime(status.last_ingest_at)} (${hoursLabel(status.ingest_lag_hours)})`, status.ingest_lag_hours > 6 ? 'warn' : '')}
          ${row('Focos almacenados', FW.number(status.events_total))}
          ${row('Pendientes de localizar', FW.number(status.pending_geocoding))}
          ${row('Pronóstico vigente', status.forecast_target_date ? FW.formatDay(status.forecast_target_date, 'longYear') : 'Sin pronóstico')}
          ${row('Pronóstico calculado', FW.formatDateTime(status.forecast_generated_at))}
        </dl>
        <p class="hint">Horas en horario peninsular. Comprobado ${FW.escapeHtml(FW.formatDateTime(status.checked_at))}.</p>`;
    } catch (error) {
      panel.innerHTML = `<p class="placeholder error">No se pudo consultar el estado${error.status ? '' : ': sin conexión con el servidor'}.</p>`;
    }
  }

  async function renderContact() {
    try {
      const { contact_email: email } = await FW.meta();
      if (!email) return;
      const contact = document.getElementById('contact');
      const safe = FW.escapeHtml(email);
      contact.innerHTML = `Responsable de este despliegue: <a href="mailto:${safe}">${safe}</a>.`;
      contact.hidden = false;
    } catch {
      /* sin meta no hay contacto que mostrar */
    }
  }

  renderStatus();
  renderContact();
})();
