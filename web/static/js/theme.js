/* Theme: dark by default, light if the visitor chose it. Runs in <head>
   before first paint, so a reload never flashes the wrong theme. */
(function () {
  var KEY = "coldmm-theme";
  var theme = "dark";
  try { theme = localStorage.getItem(KEY) === "light" ? "light" : "dark"; } catch (e) { /* private mode */ }
  document.documentElement.setAttribute("data-theme", theme);

  window.setTheme = function (next) {
    document.documentElement.setAttribute("data-theme", next);
    try { localStorage.setItem(KEY, next); } catch (e) { /* not persisted */ }
    document.querySelectorAll("[data-theme-toggle] use").forEach(function (use) {
      use.setAttribute("href", next === "light" ? "#i-moon" : "#i-sun");
    });
  };
})();
