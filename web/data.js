// Shared data layer: config, Supabase REST calls, genres, sample data and date formatting.
(function () {
  const cfg = window.SLC_CONFIG || {};
  const TZ = "America/Denver";
  const live = Boolean(cfg.supabaseUrl && cfg.supabaseAnonKey);

  // Weekly email signup, and everything that points to it, stays hidden until it is switched on in config.js
  if (cfg.weeklyEmail) document.querySelectorAll("[data-weekly-email]").forEach((el) => { el.hidden = false; });

  const store = {
    get(key, fallback) {
      try { const v = localStorage.getItem(key); return v ? JSON.parse(v) : fallback; } catch { return fallback; }
    },
    set(key, value) {
      try { localStorage.setItem(key, JSON.stringify(value)); } catch { /* storage blocked: keep in memory only */ }
      window.SLCDB?.put(key, value); // copy the service worker can read
    },
    remove(key) { try { localStorage.removeItem(key); } catch { /* ignore */ } window.SLCDB?.remove(key); },
  };

  function rest(path, opts = {}) {
    return fetch(`${cfg.supabaseUrl}/rest/v1/${path}`, {
      ...opts,
      headers: {
        apikey: cfg.supabaseAnonKey,
        Authorization: `Bearer ${opts.token || cfg.supabaseAnonKey}`,
        "Content-Type": "application/json",
        ...(opts.headers || {}),
      },
    });
  }

  let genresPromise;
  function loadGenres() {
    // A failed read isn't kept, so the next call tries again
    genresPromise ||= fetch("genres.json").then((r) => r.json()).then((d) => d.genres)
      .catch((err) => { genresPromise = null; throw err; });
    return genresPromise;
  }

  // Runs a load, and once more if it fails or takes too long, as on a weak phone signal
  async function withRetry(load, ms = 20000) {
    const attempt = () => {
      let timer;
      const late = new Promise((_, reject) => {
        timer = setTimeout(() => reject(new Error("The connection is slow or dropped.")), ms);
      });
      return Promise.race([load(), late]).finally(() => clearTimeout(timer));
    };
    try { return await attempt(); } catch { return attempt(); }
  }

  // Extras such as band links: use them if they come in time, and carry on without them if not
  function within(promise, fallback, ms = 8000) {
    return Promise.race([promise.catch(() => fallback), new Promise((resolve) => setTimeout(() => resolve(fallback), ms))]);
  }

  async function loadEvents() {
    if (!live) return sampleEvents();
    const since = new Date(Date.now() - 6 * 3600e3).toISOString();
    let cols = "id,title,artists,venue_name,city,starts_at,doors_at,price_min,price_max,is_free," +
      "age_restriction,genres,ticket_url,image_url,image_kind,status,description,last_seen_at,sources";
    const all = [];
    for (let offset = 0; offset < 6000; offset += 1000) {
      const get = () => rest(`events?select=${cols}&status=in.(published,cancelled)&starts_at=gte.${since}` +
        `&order=starts_at.asc,id.asc&limit=1000&offset=${offset}`);
      let r = await get();
      if (r.status === 400 && cols.includes("image_kind")) {
        cols = cols.replace(",image_kind", ""); // database not migrated yet
        r = await get();
      }
      if (!r.ok) throw new Error(`Couldn't load shows (${r.status}). Please try again in a minute.`);
      const saved = r.headers.get("x-slc-saved-at"); // set when the app served its offline copy
      if (offset === 0) window.dispatchEvent(new CustomEvent("slc:saved-data", { detail: saved }));
      const page = await r.json();
      all.push(...page);
      if (page.length < 1000) break;
    }
    // The calendar is never really empty, so an empty answer is a failed load, not "no shows"
    const shows = current([...new Map(all.map((e) => [e.id, e])).values()]);
    if (!shows.length) throw new Error("No shows came back. Please try again in a minute.");
    return shows;
  }

  // The one rule for which shows are still on the calendar, used by every page and count.
  // Saved copies and pages left open can hold shows that have since passed.
  function current(events) {
    const since = Date.now() - 6 * 3600e3;
    return events.filter((e) => new Date(e.starts_at).getTime() >= since);
  }

  // Only a copy of the site with no database shows this, so it is added here and never sits in the pages
  function sampleNote() {
    if (live) return;
    const p = Object.assign(document.createElement("p"), { className: "demo-note",
      textContent: "These are sample listings with made-up band names at real venues." });
    document.querySelector("main")?.prepend(p);
  }

  // Today's date and when the listings were last checked against their sources
  function showFreshness(el, events) {
    if (!el) return;
    const seen = Math.max(0, ...events.map((e) => (e.last_seen_at ? new Date(e.last_seen_at).getTime() : 0)));
    el.hidden = !live || !seen;
    if (el.hidden) return;
    const day = dayKey(seen), today = dayKey(Date.now());
    const when = day === today ? `today at ${timeLabel(seen)}`
      : day === addDays(today, -1) ? `yesterday at ${timeLabel(seen)}` : `${monFmt.format(seen)} ${numFmt.format(seen)}`;
    const old = Date.now() - seen > 36 * 3600e3;
    el.classList.toggle("old", old);
    el.textContent = `Today is ${longFmt.format(Date.now())}. Listings last updated ${when}.` +
      (old ? " Check with the venue before you go." : "");
  }

  // Keeps an open page current: redraws when the date changes, and loads again when someone
  // comes back to a page that has been open a while. A failed reload keeps what is on screen.
  function keepFresh({ reload, redraw }) {
    let day = dayKey(Date.now()), loadedAt = Date.now(), busy = false;
    async function check() {
      if (document.hidden || busy) return;
      const today = dayKey(Date.now()), newDay = today !== day;
      if (newDay) { day = today; redraw(); }
      if (!newDay && Date.now() - loadedAt < 30 * 60e3) return;
      busy = true;
      loadedAt = Date.now(); // a failed try waits its turn too
      try { await reload(); } catch { /* keep the shows already here */ } finally { busy = false; }
    }
    setInterval(check, 60e3);
    document.addEventListener("visibilitychange", check);
    window.addEventListener("pageshow", check);
    window.addEventListener("online", () => { loadedAt = 0; check(); });
  }

  // ---------- band links ----------
  // Same rules as ingest/slclive/links.py, so names match the artists table
  function artistKey(name) {
    return String(name || "").normalize("NFKD").replace(/[\u0300-\u036f]/g, "").toLowerCase().trim()
      .replace(/^the\s+/, "").replace(/[^a-z0-9]+/g, "").slice(0, 60);
  }
  const LINK_LABELS = {
    homepage: "Website", bandcamp: "Bandcamp", instagram: "Instagram", spotify: "Spotify", youtube: "YouTube",
    soundcloud: "SoundCloud", tiktok: "TikTok", facebook: "Facebook", twitter: "X", linktree: "Links",
  };
  const LINK_ORDER = Object.keys(LINK_LABELS);
  const HOST_KINDS = [["bandcamp.com", "bandcamp"], ["instagram.com", "instagram"], ["open.spotify.com", "spotify"],
    ["youtube.com", "youtube"], ["youtu.be", "youtube"], ["soundcloud.com", "soundcloud"], ["tiktok.com", "tiktok"],
    ["facebook.com", "facebook"], ["fb.com", "facebook"], ["twitter.com", "twitter"], ["x.com", "twitter"], ["linktr.ee", "linktree"]];
  function linkKind(url) {
    const u = safeUrl(url);
    if (!u) return null;
    const host = new URL(u).hostname.replace(/^www\./, "");
    const hit = HOST_KINDS.find(([d]) => host === d || host.endsWith(`.${d}`));
    return hit ? hit[1] : "homepage";
  }

  let artistsPromise;
  function loadArtists() {
    artistsPromise ||= (async () => {
      if (!live) return sampleArtists();
      const map = new Map();
      let query = "artists?select=key,name,homepage,links,utah&or=(homepage.not.is.null,links.neq.{},utah.is.true)";
      for (let offset = 0; offset < 20000; offset += 1000) {
        const page_ = () => rest(`${query}&order=key.asc&limit=1000&offset=${offset}`);
        let r = await page_();
        if (r.status === 400 && query.includes("utah")) {
          query = "artists?select=key,name,homepage,links&or=(homepage.not.is.null,links.neq.{})"; // database not migrated yet
          r = await page_();
        }
        if (!r.ok) break; // no artists table yet: shows simply have no band links
        const page = await r.json();
        for (const a of page) map.set(a.key, a);
        if (page.length < 1000) break;
      }
      return map;
    })().catch(() => new Map());
    return artistsPromise;
  }

  // [{kind, label, url}] for one artist, in display order
  function bandLinks(artists, name) {
    const a = artists && artists.get(artistKey(name));
    if (!a) return [];
    const all = { ...(a.links || {}), ...(a.homepage ? { homepage: a.homepage } : {}) };
    return LINK_ORDER.filter((k) => all[k] && safeUrl(all[k])).map((k) => ({ kind: k, label: LINK_LABELS[k], url: safeUrl(all[k]) }));
  }

  // ---------- Utah bands (marked by an admin) ----------
  // The acts on a show's bill that are from Utah
  function utahActs(e, artists) {
    const names = e.artists && e.artists.length ? e.artists : [e.title];
    return names.filter((n) => artists && artists.get(artistKey(n))?.utah);
  }
  // An outline of Utah, with its notched northeast corner, that says LOCAL
  function utahBadge(names) {
    const label = `Local Utah band${names && names.length ? `: ${names.join(", ")}` : ""}`;
    return `<svg class="utah-badge" viewBox="0 0 44 56" role="img" aria-label="${esc(label)}"><title>${esc(label)}</title>` +
      `<path d="M2 2H28V13H42V54H2Z"/><text x="22" y="38" text-anchor="middle" textLength="35" lengthAdjust="spacingAndGlyphs">LOCAL</text></svg>`;
  }

  // ---------- last confirmed: the last time a source still listed the show ----------
  function confirmedLabel(e) {
    // A show only ever sent through the form hasn't been seen by a source since
    const sources = e.sources || [];
    if (!e.last_seen_at || !sources.some((s) => s !== "submission")) return "";
    const day = dayKey(e.last_seen_at), today = dayKey(Date.now());
    const when = day === today ? "today" : day === addDays(today, -1) ? "yesterday"
      : `${monFmt.format(new Date(e.last_seen_at))} ${numFmt.format(new Date(e.last_seen_at))}`;
    return `Last confirmed ${when}`;
  }

  // ---------- the venue directory, for following a venue under any of its names ----------
  const venueNorm = (s) => String(s || "").toLowerCase().replace(/^the\s+/, "").replace(/[^a-z0-9]+/g, "");
  let directoryPromise, directoryNow = null;
  // The town for a card. Ticket sites file some Park City shows under Salt Lake City, so the venue's
  // own town settles those, and fills in a show that came without one.
  function cityLabel(e) {
    const own = town(e.city);
    const v = !own || own === "salt lake city" ? directoryNow?.find(e.venue_name) : null;
    return String(v?.city || e.city || "").replace(/,?\s*\b(ut|utah)\.?\s*$/i, "").trim();
  }
  function loadVenueDirectory() {
    directoryPromise ||= fetch("venues.json").then((r) => (r.ok ? r.json() : { venues: [] })).then((d) => {
      const byName = new Map(), bySlug = new Map();
      for (const v of d.venues || []) {
        bySlug.set(v.slug, v);
        for (const n of [v.name, ...(v.aliases || [])]) if (!byName.has(venueNorm(n))) byName.set(venueNorm(n), v);
      }
      return (directoryNow = { bySlug, find: (name) => byName.get(venueNorm(name)) || null });
    }).catch(() => ({ bySlug: new Map(), find: () => null }));
    return directoryPromise;
  }

  // "with A, B +3 more": the acts the title doesn't already name
  function supportLabel(e, max = 3) {
    const title = e.title.toLowerCase();
    const acts = (e.artists || []).slice(1).filter((a) => a && !title.includes(a.toLowerCase()));
    if (!acts.length) return "";
    const more = acts.length - max;
    return `with ${acts.slice(0, max).join(", ")}${more > 0 ? ` +${more} more` : ""}`;
  }

  // ---------- areas ----------
  // Same towns as REGIONS in ingest/slclive/settings.py. Everywhere else covered is Salt Lake County.
  const AREAS = [["slc", "SLC"], ["ogden", "Ogden"], ["park_city", "Park City"], ["utah_county", "Utah County"]];
  const AREA_TOWNS = {
    ogden: ["ogden", "north ogden", "south ogden"],
    park_city: ["park city", "snyderville", "kimball junction", "jeremy ranch", "pinebrook", "summit park",
      "deer valley", "canyons village"],
    utah_county: ["provo", "orem", "lehi", "american fork", "pleasant grove", "lindon", "vineyard", "springville",
      "spanish fork", "mapleton", "payson", "salem", "santaquin", "saratoga springs", "eagle mountain",
      "alpine", "highland", "cedar hills", "elk ridge", "woodland hills", "genola", "goshen",
      "cedar fort", "fairfield", "sundance", "provo canyon"],
  };
  const town = (city) => String(city || "").toLowerCase().replace(/,?\s*\b(ut|utah)\.?\s*$/, "").trim();
  function areaOfCity(city) {
    const t = town(city);
    return Object.keys(AREA_TOWNS).find((a) => AREA_TOWNS[a].includes(t)) || "slc";
  }
  // Ticket sites file Park City shows under Salt Lake City, so the venue's own city settles those
  function areaOf(e, directory) {
    const t = town(e.city);
    if (t && t !== "salt lake city") return areaOfCity(t);
    const v = directory && directory.find(e.venue_name);
    const area = v ? areaOfCity(v.city) : "slc";
    return !t || area === "park_city" ? area : "slc";
  }
  // Area buttons, any number on at once. `state.areas` holds the ones that are on.
  function areaChips(box, state, onChange) {
    const known = AREAS.map(([id]) => id);
    state.areas = (Array.isArray(state.areas) ? state.areas : []).filter((a) => known.includes(a));
    box.innerHTML = AREAS.map(([id, label]) =>
      `<button class="chip" type="button" data-area="${id}" aria-pressed="false">${label}</button>`).join("");
    const sync = () => box.querySelectorAll("[data-area]").forEach((b) =>
      b.setAttribute("aria-pressed", String(state.areas.includes(b.dataset.area))));
    box.querySelectorAll("[data-area]").forEach((b) => b.onclick = () => {
      const a = b.dataset.area;
      state.areas = state.areas.includes(a) ? state.areas.filter((x) => x !== a) : [...state.areas, a];
      sync(); onChange();
    });
    sync();
    return sync;
  }

  // A stand-in tile for shows without a flyer: the headliner's initials on a color picked from the name
  const TILE_COLORS = ["#6A2BD9", "#A3127A", "#0B6F80", "#3B1E8A", "#8A1FB0", "#1D4FA8"];
  // A small LED level meter: how busy a night is, one segment per show up to six
  function meter(n) {
    const segs = [];
    for (let i = 5; i >= 0; i--) segs.push(`<i class="${i < n ? "on " : ""}${i < 3 ? "lv-v" : i < 5 ? "lv-m" : "lv-c"}"></i>`);
    return `<span class="meter" role="img" aria-label="${n} show${n === 1 ? "" : "s"}">${segs.join("")}</span>`;
  }
  function tileStyle(name) {
    let h = 0;
    for (const c of String(name || "")) h = (h * 31 + c.charCodeAt(0)) >>> 0;
    return `--tile:${TILE_COLORS[h % TILE_COLORS.length]}`;
  }
  function initials(name) {
    const words = String(name || "").replace(/^the\s+/i, "").split(/[\s&/+-]+/).filter((w) => /[a-z0-9]/i.test(w));
    return (words.slice(0, 2).map((w) => w.match(/[a-z0-9]/i)[0]).join("") || "♪").toUpperCase();
  }

  async function loadVenues() {
    if (!live) return [...new Set(sampleEvents().map((e) => e.venue_name))].sort().map((name) => ({ name }));
    const r = await rest("venues?select=name,city,address,age_policy&order=name.asc");
    return r.ok ? r.json() : [];
  }

  async function submitShow(row) {
    if (!live) return { ok: true, demo: true };
    const r = await rest("events", { method: "POST", body: JSON.stringify(row), headers: { Prefer: "return=minimal" } });
    if (r.ok) return { ok: true };
    const text = await r.text();
    return { ok: false, error: text };
  }

  // Lists, venues, special events and questions from the submit page
  async function submitRequest(row) {
    if (!live) return { ok: true, demo: true };
    const r = await rest("requests", { method: "POST", body: JSON.stringify(row), headers: { Prefer: "return=minimal" } });
    return { ok: r.ok };
  }

  // ---------- dates, always shown in Mountain time ----------
  const fmt = (opts) => new Intl.DateTimeFormat("en-US", { timeZone: TZ, ...opts });
  const dayKeyFmt = fmt({ year: "numeric", month: "2-digit", day: "2-digit" });
  function dayKey(d) {
    const p = Object.fromEntries(dayKeyFmt.formatToParts(new Date(d)).map((x) => [x.type, x.value]));
    return `${p.year}-${p.month}-${p.day}`;
  }
  const timeFmt = fmt({ hour: "numeric", minute: "2-digit" });
  function timeLabel(d) { return d ? timeFmt.format(new Date(d)).replace(":00", "").replace(" ", "").toLowerCase() : ""; }
  const dowFmt = fmt({ weekday: "short" }), monFmt = fmt({ month: "short" }), numFmt = fmt({ day: "numeric" });
  const longFmt = fmt({ weekday: "long", month: "long", day: "numeric" });

  function addDays(key, n) {
    const [y, m, d] = key.split("-").map(Number);
    const t = new Date(Date.UTC(y, m - 1, d + n));
    return t.toISOString().slice(0, 10);
  }

  function priceLabel(e) {
    if (e.is_free || e.price_min === 0) return "Free";
    if (e.price_min == null) return "";
    const lo = `$${Math.round(e.price_min)}`;
    return e.price_max && e.price_max > e.price_min ? `${lo}–${Math.round(e.price_max)}` : lo;
  }
  const AGE = { all_ages: "All ages", "18_plus": "18+", "21_plus": "21+" };

  function esc(s) {
    return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  }
  function safeUrl(u) {
    try { const x = new URL(u); return ["http:", "https:"].includes(x.protocol) ? x.href : null; } catch { return null; }
  }

  // ---------- where a show's link goes (same rules as link_label() in ingest/build_pages.py) ----------
  const SELLERS = ["ticketmaster.com", "livenation.com", "axs.com", "24tix.com", "eventbrite.com", "seatgeek.com",
    "ticketsauce.com", "tixr.com", "etix.com", "dice.fm", "seetickets.us", "ticketweb.com", "showclix.com",
    "tickettailor.com", "ticketleap.com", "holdmyticket.com", "universe.com", "prekindle.com", "stubhub.com"];
  function linkLabel(url) {
    const u = new URL(url), host = u.hostname.replace(/^www\./, "");
    const sells = SELLERS.some((d) => host === d || host.endsWith(`.${d}`)) || /^(tickets|tix)\./.test(host) || /\/(tickets|buy-tickets)\b/i.test(u.pathname);
    return sells ? "Tickets" : "Event page";
  }

  // A wall-clock time in Salt Lake as a Date, whichever of MST/MDT applies that day.
  const hourFmt = fmt({ hour: "numeric", hourCycle: "h23" });
  function mountainTime(day, hh, mm) {
    const pad = (n) => String(n).padStart(2, "0");
    for (const off of ["-06:00", "-07:00"]) {
      const d = new Date(`${day}T${pad(hh)}:${pad(mm)}:00${off}`);
      if (Number(hourFmt.format(d)) === hh) return d;
    }
    return new Date(`${day}T${pad(hh)}:${pad(mm)}:00-07:00`);
  }

  // ---------- sample listings (fictional bands, real venues), dated from today ----------
  function sampleEvents() {
    const today = dayKey(Date.now());
    const rows = [
      [0, "20:00", "Sun Valley Static", ["Paper Kites Local", "Junebug"], "Kilby Court", "Salt Lake City", 15, null, "all_ages", ["indie", "local"]],
      [0, "21:00", "Bonneville Drift", ["Rhea Vance"], "The Urban Lounge", "Salt Lake City", 18, null, "21_plus", ["indie", "rock"]],
      [0, "19:30", "Wasatch Jazz Collective", [], "The State Room", "Salt Lake City", 25, 35, "21_plus", ["jazz"]],
      [1, "19:00", "Marrow Saints", ["Grave Lattice", "Sulfur Bloom"], "Metro Music Hall", "Salt Lake City", 20, null, "all_ages", ["metal", "punk"]],
      [1, "18:00", "Sunday Porch Sessions", ["The Alder Twins"], "Gallivan Center", "Salt Lake City", 0, null, "all_ages", ["folk", "bluegrass"]],
      [2, "20:00", "Lo Velo", ["Copper Coast"], "Soundwell", "Salt Lake City", 22, 30, "21_plus", ["electronic"]],
      [3, "19:00", "Utah Symphony: Rachmaninoff 2", [], "Abravanel Hall", "Salt Lake City", 29, 95, "all_ages", ["classical"]],
      [4, "20:00", "Mesa Mile", ["Hollow Oak"], "The Commonwealth Room", "South Salt Lake", 28, null, "21_plus", ["country"]],
      [4, "19:00", "Tidepool Kids", ["Minor Saint", "Lake Effect"], "Kilby Court", "Salt Lake City", 14, null, "all_ages", ["punk", "local"]],
      [5, "20:00", "Copper Cathedral", ["The Valley Bells"], "The Depot", "Salt Lake City", 35, 55, "all_ages", ["indie", "pop"]],
      [5, "21:00", "Northbound 89", ["DJ Halite"], "The Union Event Center", "Salt Lake City", 40, 60, "all_ages", ["hiphop"]],
      [5, "21:30", "Grid City Soul Revue", [], "The State Room", "Salt Lake City", 20, null, "21_plus", ["rnb"]],
      [6, "19:00", "Los Cerros", ["Banda Azul del Valle"], "Maverik Center", "West Valley City", 45, 120, "all_ages", ["latin"]],
      [6, "20:00", "Bitter Creek Ramblers", [], "The Royal", "Murray", 12, null, "21_plus", ["bluegrass", "country"]],
      [7, "20:00", "Velvet Inversion", ["Mirror Lake"], "The Urban Lounge", "Salt Lake City", 16, null, "21_plus", ["indie", "experimental"]],
      [8, "19:00", "Hollow Season", ["Ashgrove", "Pale Signal"], "Murray Theater", "Murray", 24, null, "all_ages", ["metal"]],
      [9, "20:00", "Rhea Vance", ["Junebug"], "Kilby Court", "Salt Lake City", 15, null, "all_ages", ["folk", "indie"]],
      [10, "19:30", "Salt Flats Big Band", [], "Eccles Theater", "Salt Lake City", 30, 70, "all_ages", ["jazz"]],
      [11, "21:00", "Parley's Canyon Sound System", [], "Soundwell", "Salt Lake City", 25, null, "21_plus", ["electronic", "world"]],
      [12, "20:00", "Copper Coast", ["Bonneville Drift"], "Metro Music Hall", "Salt Lake City", 18, null, "all_ages", ["rock", "indie"]],
      [12, "19:00", "Open Mic & Songwriter Night", [], "The Beehive", "Salt Lake City", 0, null, "21_plus", ["local", "folk"]],
      [13, "19:30", "Aurora Pike", ["Lake Effect"], "Delta Center", "Salt Lake City", 59, 189, "all_ages", ["pop"]],
      [14, "20:00", "Dust Choir", [], "The Commonwealth Room", "South Salt Lake", 22, null, "21_plus", ["blues", "rock"]],
      [16, "20:00", "Minor Saint", ["Tidepool Kids"], "Kilby Court", "Salt Lake City", 12, null, "all_ages", ["punk"]],
      [18, "19:00", "Neon Basin", ["Lo Velo"], "The Complex", "Salt Lake City", 30, 45, "all_ages", ["electronic", "pop"]],
      [20, "20:00", "Emigration Canyon String Band", [], "Red Butte Garden Amphitheatre", "Salt Lake City", 32, null, "all_ages", ["bluegrass", "folk"]],
      [23, "20:00", "The Alder Twins", ["Hollow Oak"], "The State Room", "Salt Lake City", 26, null, "21_plus", ["folk", "country"]],
      [26, "19:00", "Sulfur Bloom", ["Marrow Saints"], "Metro Music Hall", "Salt Lake City", 15, null, "all_ages", ["punk", "metal"]],
    ];
    return rows.map(([d, t, title, support, venue, city, lo, hi, age, genres], i) => {
      const [hh, mm] = t.split(":").map(Number);
      const day = addDays(today, d);
      const starts = mountainTime(addDays(today, d), hh, mm);
      return {
        id: `sample-${i}`, title, artists: [title.split(":")[0], ...support], venue_name: venue, city,
        starts_at: starts.toISOString(), doors_at: new Date(starts - 3600e3).toISOString(),
        price_min: lo, price_max: hi, is_free: lo === 0, age_restriction: age, genres,
        last_seen_at: new Date().toISOString(), sources: ["sample"],
        ticket_url: null, status: "published", sample: true,
        ...(i % 3 !== 2 ? { image_url: samplePoster(title, venue, day, i), image_kind: "flyer" } : {}),
      };
    });
  }

  // Made-up gig posters for the sample listings, drawn as SVG so the demo needs no image files
  function samplePoster(title, venue, day, i) {
    const palettes = [["#0E1A2B", "#FF6B35", "#F4EDE1"], ["#2b1240", "#f0c419", "#fbf3dc"], ["#0d3b3a", "#ff8fab", "#e1f3f1"],
      ["#3a0d0d", "#ffd166", "#fff4e0"], ["#14213d", "#8ecae6", "#ffffff"]];
    const [bg, accent, ink] = palettes[i % palettes.length];
    const words = title.toUpperCase().split(/\s+/);
    const lines = [];
    for (const w of words) {
      const last = lines[lines.length - 1];
      if (last && (last + " " + w).length <= 11) lines[lines.length - 1] = `${last} ${w}`; else lines.push(w);
    }
    const x = (t) => t.replace(/[&<>]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;" }[c]));
    const date = new Date(`${day}T19:00:00Z`).toLocaleDateString("en-US", { month: "short", day: "numeric", timeZone: "UTC" }).toUpperCase();
    const svg = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 400 560"><rect width="400" height="560" fill="${bg}"/>` +
      `<circle cx="${120 + (i * 53) % 200}" cy="${150 + (i * 37) % 120}" r="${110 + (i * 17) % 60}" fill="${accent}" opacity=".9"/>` +
      `<g font-family="Arial Narrow, Arial, sans-serif" font-weight="800" fill="${ink}">` +
      lines.slice(0, 4).map((l, n) => `<text x="28" y="${330 + n * 52}" font-size="50">${x(l)}</text>`).join("") +
      `<text x="28" y="520" font-size="22" fill="${accent}">${x(date)} · ${x(venue.toUpperCase())}</text></g></svg>`;
    return `data:image/svg+xml;charset=utf-8,${encodeURIComponent(svg)}`;
  }

  // Sample band links for the demo, pointing at example.com
  function sampleArtists() {
    const map = new Map();
    for (const name of ["Sun Valley Static", "Rhea Vance", "Marrow Saints", "Lo Velo", "Copper Cathedral", "Bonneville Drift"]) {
      const slug = name.toLowerCase().replace(/[^a-z0-9]+/g, "");
      map.set(artistKey(name), { key: artistKey(name), name, utah: name === "Sun Valley Static" || name === "Lo Velo", homepage: `https://example.com/${slug}`,
        links: { bandcamp: `https://example.com/${slug}/music`, instagram: `https://example.com/${slug}/photos` } });
    }
    return map;
  }

  window.SLC = {
    cfg, live, TZ, store, mountainTime, rest, loadGenres, loadEvents, current, sampleNote, showFreshness, keepFresh, withRetry, within, loadVenues, submitShow, submitRequest,
    loadArtists, artistKey, utahActs, utahBadge, confirmedLabel, loadVenueDirectory, areaOfCity, areaOf, cityLabel, supportLabel, linkLabel, areaChips, linkKind, bandLinks, LINK_LABELS, LINK_ORDER, tileStyle, initials, meter,
    dayKey, addDays, timeLabel, priceLabel, AGE, esc, safeUrl,
    fmtDow: (d) => dowFmt.format(new Date(d)), fmtMon: (d) => monFmt.format(new Date(d)),
    fmtNum: (d) => numFmt.format(new Date(d)), fmtLong: (d) => longFmt.format(new Date(d)),
  };
})();
