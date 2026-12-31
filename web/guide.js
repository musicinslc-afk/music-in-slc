// Show lists (Tonight, This weekend, Free, All ages, New Year's Eve) are written at publish time.
// Between publishes, hide shows that started a while ago, and say so if a dated list is from an earlier day.
(function () {
  const guide = document.querySelector(".guide");
  if (!guide) return;
  const GRACE = 3 * 60 * 60 * 1000;
  const now = Date.now();
  for (const li of guide.querySelectorAll("li[data-start]")) {
    const t = Date.parse(li.dataset.start);
    if (Number.isFinite(t) && t < now - GRACE) li.hidden = true;
  }
  for (const day of guide.querySelectorAll(".guide-day")) {
    if (!day.querySelector("li:not([hidden])")) day.hidden = true;
  }
  const today = new Intl.DateTimeFormat("en-CA", { timeZone: "America/Denver" }).format(new Date());
  if (guide.dataset.dated && guide.dataset.built !== today) {
    guide.querySelector(".guide-stale").hidden = false;
  }
})();
