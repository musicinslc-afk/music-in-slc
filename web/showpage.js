// A show's own page (show/<id>.html, written at publish time). The listing is already in the HTML;
// this adds Maybe and Going, sharing and add-to-calendar.
(function () {
  const S = window.SLC;
  let e;
  try { e = JSON.parse(document.getElementById("show-data").textContent); } catch { return; }
  const past = Date.parse(e.starts_at) < Date.now() - 6 * 3600e3;
  const slot = document.querySelector(".sp-plans");
  if (slot && window.SLCPlans && !past) slot.innerHTML = window.SLCPlans.html(e, "detail");
  const report = document.querySelector(".sp-report");
  if (report && window.SLCReport && !past) report.innerHTML = window.SLCReport.html(e);

  document.querySelector('[data-act="ics"]')?.addEventListener("click", () => window.SLCDetails.addToCalendar(e));
  document.querySelector('[data-act="share"]')?.addEventListener("click",
    () => window.SLCShare.show(e, window.SLCPlans ? window.SLCPlans.status(e.id) : null));

  S.loadGenres().then((genres) => {
    window.SLC_GENRE_LABELS = Object.fromEntries(genres.map((g) => [g.id, g.label]));
  }).catch(() => null);
  window.SLCPlans?.start({ find: (id) => (String(id) === String(e.id) ? e : null) });
})();
