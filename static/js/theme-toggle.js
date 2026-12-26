/**
 * Light or dark theme. Follows the system until the user picks one.
 * Loaded in <head> so the page never flashes the wrong colours.
 */
(() => {
  const system = window.matchMedia('(prefers-color-scheme: dark)');
  const chosen = () => {
    const theme = localStorage.getItem('theme');
    return theme === 'light' || theme === 'dark' ? theme : null;
  };

  const apply = () => {
    const theme = chosen() ?? (system.matches ? 'dark' : 'light');
    document.documentElement.dataset.bsTheme = theme;
    const icon = document.querySelector('#themeToggle i');
    if (icon) icon.className = `bi ${theme === 'dark' ? 'bi-sun' : 'bi-moon-stars'}`;
    document.dispatchEvent(new CustomEvent('themechange', { detail: theme }));
  };

  apply();
  system.addEventListener('change', apply);
  document.addEventListener('DOMContentLoaded', () => {
    apply();
    document.getElementById('themeToggle')?.addEventListener('click', () => {
      localStorage.setItem('theme', document.documentElement.dataset.bsTheme === 'dark' ? 'light' : 'dark');
      apply();
    });
  });
})();
