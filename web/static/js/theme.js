/* Theme: remembers your choice, otherwise follows the OS.
   Loaded in <head> before paint so there is no flash of the wrong theme. */
(function () {
  const KEY = "coldmm-theme";

  function system() {
    return window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches
      ? "dark" : "light";
  }

  function stored() {
    try { return localStorage.getItem(KEY); } catch (e) { return null; }
  }

  function apply(theme) {
    document.documentElement.setAttribute("data-theme", theme);
    document.documentElement.style.colorScheme = theme;
  }

  apply(stored() || system());

  window.toggleTheme = function () {
    const next = document.documentElement.getAttribute("data-theme") === "light"
      ? "dark" : "light";
    apply(next);
    try { localStorage.setItem(KEY, next); } catch (e) {}
  };

  // Follow the OS until the visitor picks a side themselves.
  if (window.matchMedia) {
    const query = window.matchMedia("(prefers-color-scheme: dark)");
    const onChange = () => { if (!stored()) apply(system()); };
    if (query.addEventListener) query.addEventListener("change", onChange);
  }

  // The icons come from the page's sprite (web/partials/icons.html).
  window.themeButton = function () {
    return `<button class="theme-toggle" onclick="toggleTheme()" title="Light / dark"
              aria-label="Toggle light or dark theme">
      <svg class="i sun" aria-hidden="true"><use href="#i-sun"></use></svg>
      <svg class="i moon" aria-hidden="true"><use href="#i-moon"></use></svg>
    </button>`;
  };
})();
