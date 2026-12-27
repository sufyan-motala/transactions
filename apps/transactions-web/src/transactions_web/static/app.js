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

  // HTMX drops failed responses, so a failed sync, switch or link would seem to do nothing.
  // Loading more rows is left out: its loader stays and tries again.
  function showRequestError(event) {
    const { xhr, requestConfig } = event.detail;
    if (requestConfig.path.startsWith("/transactions?")) return;
    // The server answered by reloading the page or going to the login page.
    if (xhr.getResponseHeader("HX-Refresh") || xhr.getResponseHeader("HX-Redirect")) return;
    const template = document.getElementById("request-error-toasts").content;
    // A 404 for anything else is not about a removed item: a proxy may send one while the app is down.
    const gone = xhr.status === 404 && /^\/(links|connections|accounts)\//.test(requestConfig.path);
    const kind = xhr.status === 0 ? "offline" : gone ? "gone" : "failed";
    const toast = template.querySelector(`[data-request-error="${kind}"] #toast-container > div`);
    document.getElementById("toast-container").replaceChildren(toast.cloneNode(true));
    scheduleToasts();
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

  // Forms with data-submit-once ignore being submitted again with the same values while the first
  // is still being answered. The page isn't told if the user stops the first one, so changed values
  // are let through, and after a while the same ones are too.
  const SUBMIT_AGAIN_AFTER = 10_000;
  const submitted = new Map();
  document.addEventListener("submit", (event) => {
    if (!("submitOnce" in event.target.dataset)) return;
    const values = new URLSearchParams(new FormData(event.target)).toString();
    const last = submitted.get(event.target);
    if (last?.values === values && performance.now() - last.at < SUBMIT_AGAIN_AFTER) {
      event.preventDefault();
      return;
    }
    submitted.set(event.target, { values, at: performance.now() });
  });
  // Going back may restore the page as it was left.
  window.addEventListener("pageshow", () => submitted.clear());

  // Listened for on the element that asks, not on the document: another response may replace
  // it before its own request fails, and events from a detached element don't reach the document.
  // Adding the same listener again does nothing.
  document.addEventListener("htmx:beforeRequest", (event) => {
    event.detail.elt.addEventListener("htmx:responseError", showRequestError);
    event.detail.elt.addEventListener("htmx:sendError", showRequestError);
  });
  document.addEventListener("htmx:load", scheduleToasts);
  document.addEventListener("htmx:afterSettle", scheduleToasts);
  scheduleToasts();
})();
