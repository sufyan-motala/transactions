// Behaviour shared by every page. It lives here rather than in inline scripts or
// on* attributes so the Content-Security-Policy can forbid inline script.
(() => {
  if ("serviceWorker" in navigator) {
    navigator.serviceWorker.register("/sw.js");
  }

  // Toasts dismiss themselves after a few seconds. They arrive with the page or
  // in HTMX swaps; each is scheduled once.
  function scheduleToasts() {
    document.querySelectorAll("#toast-container > div:not([data-toast-scheduled])").forEach((el) => {
      el.dataset.toastScheduled = "";
      setTimeout(() => {
        el.classList.add("opacity-0", "translate-x-full");
        setTimeout(() => el.remove(), 300);
      }, 5000);
    });
  }

  document.addEventListener("click", (event) => {
    const button = event.target.closest("[data-toast-dismiss]");
    if (button) button.parentElement.remove();
  });

  // Forms with data-confirm ask before submitting.
  document.addEventListener("submit", (event) => {
    const message = event.target.dataset?.confirm;
    if (message && !confirm(message)) event.preventDefault();
  });

  document.addEventListener("htmx:load", scheduleToasts);
  document.addEventListener("htmx:afterSettle", scheduleToasts);
  scheduleToasts();
})();
