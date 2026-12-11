/**
 * Formulario de acceso. Vive en /public porque se ejecuta antes de que exista
 * una sesión: /static respondería 401. La CSP prohíbe scripts en línea, de ahí
 * que no esté dentro de login.html.
 */
(() => {
  const form = document.getElementById('login-form');
  const input = document.getElementById('api-key');
  const errorBox = document.getElementById('login-error');
  const button = document.getElementById('btn-login');

  fetch('/auth/session')
    .then((response) => response.json())
    .then((state) => {
      if (state.authenticated) location.replace('/dashboard');
    })
    .catch(() => {});

  // Solo en escritorio: en móvil el foco automático abre el teclado sin pedirlo.
  if (matchMedia('(pointer: fine)').matches) input.focus();

  function showError(message) {
    errorBox.textContent = message;
    input.setAttribute('aria-invalid', 'true');
    input.focus();
    input.select();
  }

  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    errorBox.textContent = '';
    input.removeAttribute('aria-invalid');

    if (!input.value.trim()) {
      showError('Escribe la clave de acceso.');
      return;
    }

    button.disabled = true;
    button.textContent = 'Comprobando…';

    try {
      const response = await fetch('/auth/login', {
        method: 'POST',
        headers: { 'X-API-Key': input.value },
      });

      if (response.ok) {
        input.value = ''; // descartar la clave antes de navegar
        location.replace('/dashboard');
        return;
      }

      if (response.status === 401) {
        showError('La clave no es correcta. Revisa que esté completa.');
      } else if (response.status === 429) {
        const wait = response.headers.get('Retry-After') || '60';
        showError(`Demasiados intentos. Espera ${wait} s y vuelve a probar.`);
      } else {
        showError(`El servidor respondió ${response.status}. Vuelve a intentarlo en un momento.`);
      }
    } catch {
      showError('No se pudo contactar con el servidor. Comprueba la conexión.');
    } finally {
      button.disabled = false;
      button.textContent = 'Entrar';
    }
  });
})();
