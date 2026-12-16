let firstRunToken = '';
function captureSetupFragment() {
  if (!location.hash.startsWith('#setup=')) return false;
  firstRunToken = new URLSearchParams(location.hash.slice(1)).get('setup') || '';
  history.replaceState(history.state, '', location.pathname + location.search);
  return true;
}
let enteredWithSetupLink = captureSetupFragment();
window.addEventListener('hashchange', () => {
  if (captureSetupFragment()) {
    enteredWithSetupLink = true;
    window.dispatchEvent(new Event('cinema-setup-link'));
  }
});
try { document.documentElement.dataset.cinemaTheme = localStorage.getItem('cinema-theme') === 'dark' ? 'dark' : 'light'; } catch { document.documentElement.dataset.cinemaTheme = 'light'; }
