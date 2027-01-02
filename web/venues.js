// Venues: a directory of every room on the calendar, with what's coming up at each.
(async function () {
  const S = window.SLC, P = window.SLCPlans;
  const $ = (id) => document.getElementById(id);
  const PREFS = "slc.venues.v1";
  const state = Object.assign({ q: "", areas: [], kind: "", sort: "name", allAges: false, active: false }, S.store.get(PREFS, {}));
  let venues = [];
  let onlyFollowing = false;
  const followedSlugs = () => new Set(P.followedVenues().map((v) => v.slug));
  let events = null;            // null until the shows load, so a failed load is never shown as "no shows"
  let upcoming = new Map();     // venue name -> shows on the calendar, soonest first

  $("inbox-addr").textContent = S.cfg.inboxAddress || "hello@musicinslc.com";

  const AGE = { all_ages: "All ages", "21_plus": "21+", "18_plus": "18+", varies: "Age varies by show" };
  // Kinds grouped into a few filters people actually think in
  const GROUPS = [
    ["Clubs", ["Club", "All-ages club", "Music hall"]],
    ["Bars & pubs", ["Bar", "Pub", "Lounge"]],
    ["Breweries & food halls", ["Brewery", "Food hall", "Market", "Restaurant", "Coffee shop", "Cafe"]],
    ["Theaters & halls", ["Theater", "Concert hall", "Concert complex", "Event hall"]],
    ["Arenas & outdoors", ["Arena", "Amphitheater", "Stadium", "Outdoor plaza", "Fairgrounds"]],
  ];
  const groupOf = (kind) => (GROUPS.find(([, kinds]) => kinds.includes(kind)) || ["Other"])[0];

  const norm = (s) => String(s || "").toLowerCase().replace(/^the\s+/, "").replace(/[^a-z0-9]+/g, "");
  const capLabel = (n) => (n >= 10000 ? `${Math.round(n / 1000)},000` : n.toLocaleString("en-US"));
  const sizeWord = (n) => (!n ? "" : n < 300 ? "Small room" : n < 1500 ? "Mid-size" : n < 6000 ? "Large" : "Arena-size");
  const weekEnd = () => S.addDays(S.dayKey(Date.now()), 6);
  const dateFmt = new Intl.DateTimeFormat("en-US", { timeZone: S.TZ, weekday: "short", month: "short", day: "numeric" });

  function showsFor(v) {
    const keys = new Set([v.name, ...(v.aliases || [])].map(norm));
    const out = [];
    for (const [name, list] of upcoming) if (keys.has(norm(name))) out.push(...list);
    return out.sort((a, b) => a.starts_at.localeCompare(b.starts_at));
  }

  function keep(v) {
    if (state.areas.length && !state.areas.includes(S.areaOfCity(v.city))) return false;
    if (state.kind && groupOf(v.kind) !== state.kind) return false;
    if (onlyFollowing && !followedSlugs().has(v.slug)) return false;
    if (state.allAges && v.age_policy !== "all_ages") return false;
    if (state.active && events && !v.shows.some((e) => S.dayKey(e.starts_at) <= weekEnd())) return false;
    if (state.q) {
      const hay = `${v.name} ${(v.aliases || []).join(" ")} ${v.kind || ""} ${v.address || ""} ${v.city || ""}`.toLowerCase();
      if (!state.q.toLowerCase().split(/\s+/).filter(Boolean).every((w) => hay.includes(w))) return false;
    }
    return true;
  }

  const sorters = {
    name: (a, b) => a.name.replace(/^the\s+/i, "").localeCompare(b.name.replace(/^the\s+/i, "")),
    shows: (a, b) => b.shows.length - a.shows.length || sorters.name(a, b),
    big: (a, b) => (b.capacity || -1) - (a.capacity || -1) || sorters.name(a, b),
    small: (a, b) => (a.capacity || 1e9) - (b.capacity || 1e9) || sorters.name(a, b),
  };

  function picture(v) {
    const img = S.safeUrl(v.image);
    const fallback = `<span class="vpic-fallback" style="${S.tileStyle(v.name)}" aria-hidden="true">${S.esc(S.initials(v.name))}</span>`;
    if (!img) return fallback;
    return `<img src="${S.esc(img)}" alt="" loading="lazy" decoding="async" referrerpolicy="no-referrer">${fallback}`;
  }

  // Where to look when we have nothing: the venue's calendar, then its website, then its social page
  function emptyBox(v) {
    const url = S.safeUrl(v.listings) || S.safeUrl(v.website) || S.safeUrl(v.social);
    return `<div class="vempty"><p>No shows listed right now</p>${url
      ? `<a href="${S.esc(url)}" target="_blank" rel="noopener">Check their listings ↗</a>`
      : `<a href="submit.html">Know where they post shows? Tell us</a>`}</div>`;
  }
  const ICON = {
    site: '<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3c5 5.5 5 12.500 0 18M12 3c-5 5.500-5 12.500 0 18"/></svg>',
    map: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 21s7-6.300 7-11.500A7 7 0 0 0 5 9.500C5 14.700 12 21 12 21Z"/><circle cx="12" cy="9.500" r="2.500"/></svg>',
  };

  function nextLine(v) {
    if (!events) return failed ? `<p class="vnext none">Show times didn't load. <a href="venue/${encodeURIComponent(v.slug)}.html">See this venue's page</a></p>`
      : `<p class="vnext none">Loading shows…</p>`;
    if (!v.shows.length) return emptyBox(v);
    const now = Date.now();
    const e = v.shows.find((x) => new Date(x.starts_at).getTime() >= now) || v.shows[0];
    const n = v.shows.length;
    return `<p class="vnext"><span class="vnext-label">Next</span> ${S.esc(dateFmt.format(new Date(e.starts_at)))}, ${S.esc(S.timeLabel(e.starts_at))}: ${S.esc(e.title)}</p>
      <a class="vshows" href="./?venue=${encodeURIComponent(e.venue_name)}">${n} upcoming show${n === 1 ? "" : "s"} →</a>`;
  }

  function card(v) {
    const where = [v.address, v.city].filter(Boolean).join(", ");
    const facts = [v.kind, v.capacity ? `Holds about ${capLabel(v.capacity)}` : "", AGE[v.age_policy] || ""].filter(Boolean);
    const site = S.safeUrl(v.website);
    const map = S.safeUrl(v.map);
    return `<article class="vcard">
      <div class="vpic">${picture(v)}${v.capacity ? `<span class="vsize">${S.esc(sizeWord(v.capacity))}</span>` : ""}</div>
      <div class="vbody">
        <h2 class="vname"><a href="venue/${encodeURIComponent(v.slug)}.html">${S.esc(v.name)}</a></h2>
        <p class="vfacts">${facts.map(S.esc).join(" · ")}</p>
        ${where ? `<p class="vwhere">${map ? `<a href="${S.esc(map)}" target="_blank" rel="noopener">${S.esc(where)}</a>` : S.esc(where)}</p>` : ""}
        ${nextLine(v)}
        <div class="vfollow" data-venue-slot="${S.esc(v.slug)}">${P.venueButton(v.slug)}</div>
        <div class="vlinks">
          ${site ? `<a href="${S.esc(site)}" target="_blank" rel="noopener">${ICON.site}Website</a>` : ""}
          ${map ? `<a href="${S.esc(map)}" target="_blank" rel="noopener">${ICON.map}Map</a>` : ""}
        </div>
      </div>
    </article>`;
  }

  function render() {
    S.store.set(PREFS, { sort: state.sort, areas: state.areas, allAges: state.allAges, kind: state.kind });
    document.querySelectorAll("[data-kind]").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.kind === state.kind)));
    $("v-allages").setAttribute("aria-pressed", String(state.allAges));
    $("v-active").disabled = !events;
    $("v-active").setAttribute("aria-pressed", String(state.active));
    $("v-following").hidden = !followedSlugs().size && !onlyFollowing;
    $("v-following").setAttribute("aria-pressed", String(onlyFollowing));
    const list = venues.filter(keep).sort(sorters[state.sort] || sorters.name);
    $("vcount").textContent = `${list.length} venue${list.length === 1 ? "" : "s"}`;
    $("venues").innerHTML = list.length ? list.map(card).join("")
      : `<div class="empty"><strong>No venues match</strong>Try a different search or filter.</div>`;
    // A picture that loads shows; one that fails leaves the venue's initials underneath
    $("venues").querySelectorAll(".vpic img").forEach((img) => {
      const done = () => img.classList.add(img.naturalWidth > 1 ? "loaded" : "failed");
      if (img.complete) done(); else { img.addEventListener("load", done); img.addEventListener("error", () => img.classList.add("failed")); }
    });
  }

  S.areaChips($("areas"), state, render);
  $("vq").value = state.q;
  $("vsort").value = state.sort;
  $("vq").addEventListener("input", (ev) => { state.q = ev.target.value; render(); });
  $("vsort").addEventListener("change", (ev) => { state.sort = ev.target.value; render(); });
  $("v-allages").onclick = () => { state.allAges = !state.allAges; render(); };
  $("v-active").onclick = () => { state.active = !state.active; render(); };
  $("v-following").onclick = () => { onlyFollowing = !onlyFollowing; render(); };
  P.onChange(() => {
    // Redraw only when the filtered list changes, so the button just tapped keeps its focus
    if (onlyFollowing) render(); else $("v-following").hidden = !followedSlugs().size;
  });

  const PLACES = "Salt Lake County, Park City, Utah County and Ogden";
  let failed = false;

  // Counts every show on the calendar, including those at rooms not in this directory,
  // so this number and the calendar's own count agree
  function useEvents(list) {
    events = S.current(list);
    upcoming = new Map();
    for (const e of events) {
      if (e.status === "cancelled") continue;
      if (!upcoming.has(e.venue_name)) upcoming.set(e.venue_name, []);
      upcoming.get(e.venue_name).push(e);
    }
    venues = venues.map((v) => ({ ...v, shows: showsFor(v) }));
    const total = [...upcoming.values()].reduce((n, l) => n + l.length, 0);
    $("venue-sub").textContent = `${venues.length} rooms in ${PLACES} · ${total.toLocaleString("en-US")} shows on the calendar`;
    S.showFreshness($("freshness"), events);
    render();
  }

  async function loadShows() {
    failed = false;
    try {
      useEvents(await S.withRetry(S.loadEvents));
    } catch (err) {
      console.error(err);
      failed = true;
      $("venue-sub").innerHTML = `${venues.length} rooms in ${PLACES}. Show times didn't load. <button class="btn" type="button" id="retry-shows">Try again</button>`;
      $("retry-shows").onclick = () => { $("retry-shows").disabled = true; loadShows(); };
      render();
    }
  }

  try {
    const data = await S.withRetry(() => fetch("venues.json").then((r) => {
      if (!r.ok) throw new Error(`The venue list isn't available (${r.status}).`);
      return r.json();
    }));
    venues = data.venues.map((v) => ({ ...v, shows: [] }));
    $("venue-sub").textContent = `${venues.length} rooms in ${PLACES}`;
    const present = new Set(venues.map((v) => groupOf(v.kind)));
    $("vkinds").innerHTML = `<button class="chip" type="button" data-kind="">All</button>` +
      GROUPS.filter(([g]) => present.has(g)).map(([g]) => `<button class="chip" type="button" data-kind="${S.esc(g)}">${S.esc(g)}</button>`).join("");
    document.querySelectorAll("[data-kind]").forEach((b) => b.onclick = () => { state.kind = b.dataset.kind; render(); });
    render();
    await loadShows();
    S.keepFresh({
      redraw: () => { if (events) useEvents(events); },
      reload: async () => { const list = await S.withRetry(S.loadEvents); failed = false; useEvents(list); },
    });
    await P.start().catch((err) => console.error(err));
    render();
  } catch (err) {
    $("venues").innerHTML = `<div class="empty"><strong>Venues didn't load</strong>${S.esc(err.message)}</div>`;
  }
})();
