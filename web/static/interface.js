const composer = document.querySelector('[data-composer]');
const messages = document.querySelector('[data-messages]');
const example = document.querySelector('[data-example]');

if (messages) messages.scrollTop = messages.scrollHeight;
if (composer) {
  composer.addEventListener('keydown', event => {
    if (event.key !== 'Enter' || event.shiftKey || event.isComposing) return;
    event.preventDefault();
    if (!event.repeat && composer.value.trim()) composer.form.requestSubmit();
  });
}
if (example && composer) {
  example.addEventListener('click', () => {
    composer.value = example.dataset.example;
    composer.focus();
  });
}

const workspace = document.querySelector('[data-revision]');
if (workspace) {
  const refresh = async () => {
    if (document.hidden || composer?.value.trim() || workspace.contains(document.activeElement)) return;
    try {
      const response = await fetch('/chat/version', {cache: 'no-store'});
      if (!response.ok) return;
      const state = await response.json();
      if (String(state.revision) !== workspace.dataset.revision || String(state.hold_expired) !== workspace.dataset.expired) {
        window.location.reload();
      }
    } catch {
      // Keep the current view available during a temporary connection loss.
    }
  };
  window.setInterval(refresh, 6000);
  document.addEventListener('visibilitychange', refresh);
}
