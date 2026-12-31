// Show cards and nights, shared by the calendar and the Me page.
(function () {
  const S = window.SLC;
  const D = window.SLCDetails;
  const P = () => window.SLCPlans;
  const T = () => window.SLCTaste;
  let artists = new Map();

  function relLabel(key) {
    const today = S.dayKey(Date.now());
    if (key === today) return "Tonight";
    if (key === S.addDays(today, 1)) return "Tomorrow";
    return "";
  }

  const CAL_ICON = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 6h16v14H4zM4 10h16M8 3v5M16 3v5M12 12.5v5M9.5 15h5"/></svg>';

  // Three zones: when (left), who and where (middle), tickets (right), with your plans along the bottom
  function showHtml(e) {
    const url = S.safeUrl(e.ticket_url);
    const cancelled = e.status === "cancelled";
    const id = S.esc(e.id);
    const price = S.priceLabel(e);
    const support = S.supportLabel(e, 2);
    const city = S.cityLabel(e);
    const local = S.utahActs(e, artists);
    const confirmed = S.confirmedLabel(e);
    const labels = window.SLC_GENRE_LABELS || {};
    const facts = [S.AGE[e.age_restriction], ...(e.genres || []).slice(0, 2).map((g) => labels[g] || g)].filter(Boolean);
    return `<article class="show${e._match ? " matched" : ""}${cancelled ? " cancelled" : ""}${P() ? P().cardClass(e) : ""}" data-card="${id}">
      <div class="show-rail">
        <div class="time">${S.esc(S.timeLabel(e.starts_at))}${e.doors_at ? `<small>doors ${S.esc(S.timeLabel(e.doors_at))}</small>` : ""}</div>
        <a class="thumb" href="#show-${id}" data-show="${id}" tabindex="-1" aria-hidden="true">${D.art(e, "thumb-img")}</a>
      </div>
      <div class="show-main">
        <h3 class="title"><a href="#show-${id}" data-show="${id}">${S.esc(e.title)}</a></h3>
        ${support ? `<div class="support">${S.esc(support)}</div>` : ""}
        <div class="where">${S.esc(e.venue_name)}${city ? ` <span>· ${S.esc(city)}</span>` : ""}</div>
        ${cancelled ? '<div class="tags"><span class="tag status">Cancelled</span></div>' : ""}
        ${facts.length ? `<div class="facts">${facts.map(S.esc).join(" · ")}</div>` : ""}
        ${local.length ? S.utahBadge(local) : ""}
        ${e._match ? `<div class="match">${S.esc(e._match.reason)}</div>` : ""}
        ${D.cardLinks(e, artists)}
      </div>
      <div class="show-side">
        ${url && !cancelled ? `<a class="btn primary" href="${S.esc(url)}" target="_blank" rel="noopener" data-out>${S.linkLabel(url)}</a>` : ""}
        ${price ? `<span class="price${price === "Free" ? " free" : ""}">${S.esc(price)}</span>` : ""}
      </div>
      <div class="show-foot">
        ${P() ? P().html(e, "card") : ""}
        ${cancelled ? "" : `<button type="button" class="foot-cal" data-ics="${id}" aria-label="Add ${S.esc(e.title)} to your calendar" title="Add to calendar">${CAL_ICON}</button>`}
        <span class="foot-note">${confirmed ? `<span class="confirmed">${S.esc(confirmed.replace("Last confirmed", "Confirmed"))}</span>` : ""}
          <a href="#show-${id}" data-show="${id}" data-go-report aria-label="Report a problem with ${S.esc(e.title)}">Report</a></span>
      </div>
    </article>`;
  }

  function dayHtml(k, shows) {
    // Matches float to the top of each night when a profile is connected
    if (T()?.profile) shows.sort((a, b) => (b._match?.score || 0) - (a._match?.score || 0) || a.starts_at.localeCompare(b.starts_at));
    const d = shows[0].starts_at;
    const rel = relLabel(k);
    return `<section class="day" aria-label="${S.esc(S.fmtLong(d))}">
        <div class="stub"><span class="dow">${S.esc(S.fmtDow(d))}</span><span class="num">${S.esc(S.fmtNum(d))}</span><span class="mon">${S.esc(S.fmtMon(d))}</span>${rel ? `<span class="rel">${rel}</span>` : ""}${S.meter(shows.length)}<span class="n">${shows.length} show${shows.length === 1 ? "" : "s"}</span><button type="button" class="next-night" data-next-night aria-label="Skip to the next night">Next<span class="lead">&nbsp;night</span> ↓</button></div>
        <div class="shows">${shows.map(showHtml).join("")}</div>
      </section>`;
  }

  // Skip from one night to the next
  document.addEventListener("click", (ev) => {
    const b = ev.target.closest("[data-next-night]");
    if (!b) return;
    const days = [...document.querySelectorAll("main .day")];
    const next = days[days.indexOf(b.closest(".day")) + 1];
    if (!next) return;
    next.scrollIntoView({ block: "start", behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth" });
    (next.querySelector("[data-next-night]") || next.querySelector(".title a"))?.focus({ preventScroll: true });
  });

  window.SLCCards = { showHtml, dayHtml, relLabel, setArtists: (m) => { artists = m; } };
})();
