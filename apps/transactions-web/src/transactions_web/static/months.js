// Collapsible months on the dashboard. A month's rows can arrive across several
// pages (infinite scroll) and are re-rendered by syncs, so collapsing is done with
// a generated stylesheet that matches rows by month name: rows hide the instant
// they are added, with no need to catch every update. Which months are collapsed
// is remembered on this device.
(() => {
  const STORAGE_KEY = "collapsed-months";
  const collapsed = new Set(load());
  const style = document.head.appendChild(document.createElement("style"));

  function load() {
    try {
      return JSON.parse(localStorage.getItem(STORAGE_KEY)) || [];
    } catch {
      return [];
    }
  }

  function save() {
    try {
      localStorage.setItem(STORAGE_KEY, JSON.stringify([...collapsed]));
    } catch {
      // Storage unavailable (e.g. private browsing): collapsing still works for this page.
    }
  }

  function render() {
    style.textContent = [...collapsed]
      .map((month) => {
        const name = CSS.escape(month);
        return (
          `[data-month-row="${name}"] { display: none !important; }\n` +
          `[data-month-toggle="${name}"] .month-chevron { transform: rotate(-90deg); }`
        );
      })
      .join("\n");
    updateExpanded();
  }

  // For assistive technology; the stylesheet already handles what is shown.
  function updateExpanded() {
    document.querySelectorAll("[data-month-toggle]").forEach((toggle) => {
      toggle.setAttribute("aria-expanded", String(!collapsed.has(toggle.dataset.monthToggle)));
    });
  }

  document.addEventListener("click", (event) => {
    const toggle = event.target.closest("[data-month-toggle]");
    if (!toggle) return;
    const month = toggle.dataset.monthToggle;
    if (collapsed.has(month)) {
      collapsed.delete(month);
    } else {
      collapsed.add(month);
    }
    save();
    render();
  });

  document.addEventListener("htmx:afterSwap", updateExpanded);
  render();
})();
