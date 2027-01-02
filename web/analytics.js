// Google Analytics 4. Loads only when SLC_CONFIG.gaMeasurementId is set, and never on the admin page
// or on localhost, so your own review work and local testing stay out of the numbers.
(function () {
  // Keep profile handles out of Google Analytics: take ?u=handle off the address before Analytics can
  // read it (as the page address or, later, the referrer). plans.js opens the profile from this value.
  const here = new URL(location.href);
  // An invite link (?invite=handle) holds a handle too; plans.js reads it from here the same way.
  const handle = here.searchParams.get("u");
  const invite = here.searchParams.get("invite");
  if (handle !== null) window.SLC_PROFILE = handle;
  if (invite !== null) window.SLC_INVITE = invite;
  if (handle !== null || invite !== null) {
    here.searchParams.delete("u");
    here.searchParams.delete("invite");
    history.replaceState(history.state, "", here);
  }

  // Our own visits stay out of the numbers. Opening the admin page marks this browser as ours, and
  // ?internal=1 does the same on any device (a phone, say); ?internal=0 undoes it.
  const KEY = "slc.internal";
  const flag = new URL(location.href).searchParams.get("internal");
  try {
    if (flag === "1" || /admin\.html$/.test(location.pathname)) localStorage.setItem(KEY, "1");
    else if (flag === "0") localStorage.removeItem(KEY);
  } catch { /* storage blocked: nothing to remember */ }
  if (flag !== null) {
    const clean = new URL(location.href);
    clean.searchParams.delete("internal");
    history.replaceState(history.state, "", clean);
  }
  let internal = false;
  try { internal = localStorage.getItem(KEY) === "1"; } catch { /* treat as a visitor */ }

  const id = (window.SLC_CONFIG || {}).gaMeasurementId;
  const local = /^(localhost|127\.0\.0\.1|\[::1\])$/.test(location.hostname);
  if (!id || local || internal || /admin\.html$/.test(location.pathname)) return;

  const s = document.createElement("script");
  s.async = true;
  s.src = `https://www.googletagmanager.com/gtag/js?id=${encodeURIComponent(id)}`;
  // A sign-in link lands with login details (including the email) in the address. Wait until the sign-in
  // library has cleared them before loading Analytics, and skip Analytics on this page if it never does.
  const signingIn = () => /(access_token|refresh_token)=/.test(location.hash);
  let tries = 0;
  (function load() {
    if (!signingIn()) document.head.appendChild(s);
    else if (tries++ < 75) setTimeout(load, 200);
  })();

  window.dataLayer = window.dataLayer || [];
  window.gtag = function () { window.dataLayer.push(arguments); };
  const installed = matchMedia("(display-mode: standalone)").matches || document.referrer.startsWith("android-app://")
    || /MusicInSLC-iOS/.test(navigator.userAgent);
  // The privacy page says ad personalization is off. It is also off in the Analytics property settings.
  // These must come before "config" so the first page view is covered too.
  gtag("consent", "default", { ad_personalization: "denied" });
  gtag("js", new Date());
  gtag("set", "allow_ad_personalization_signals", false);
  gtag("config", id, {
    allow_google_signals: false,
    allow_ad_personalization_signals: false,
    app_mode: installed ? "app" : "web",
  });

  // Events that show how people use the calendar.
  const showName = (el) => {
    const card = el.closest("article.show, article.showpage, dialog");
    const h = card && card.querySelector(".title, .sd-title");
    return h ? h.textContent.trim().slice(0, 100) : "";
  };
  document.addEventListener("click", (ev) => {
    const el = ev.target.closest("a, button");
    if (!el) return;
    if (el.matches("a[data-out]")) {
      // Every show link keeps the ticket_click name, so numbers from before the buttons were split still compare
      gtag("event", "ticket_click", { link_type: /ticket/i.test(el.textContent) ? "tickets" : "event_page", show_name: showName(el), link_url: el.href, page_path: location.pathname });
    } else if (el.dataset.rsvp) {
      gtag("event", "plan_mark", { plan: el.dataset.rsvp, show_id: el.dataset.id || "" });
    } else if (el.dataset.show && !("goReport" in el.dataset)) {
      gtag("event", "show_open", { show_id: el.dataset.show });
    } else if (el.dataset.when || el.dataset.area || el.dataset.genre || el.dataset.filter) {
      const d = el.dataset;
      gtag("event", "filter_use", { filter: d.when ? "when" : d.area ? "area" : d.genre ? "genre" : d.filter, value: d.when || d.area || d.genre || "" });
    } else if (el.dataset.friend) {
      gtag("event", "friend_action", { action: el.dataset.friend });
    }
  }, true);
})();
