// Moderation: approve or reject submissions and emailed shows, watch scraper health.
(async function () {
  const S = window.SLC;
  const $ = (id) => document.getElementById(id);
  // Visits from a browser that opened the admin page stay out of Google Analytics (see analytics.js)
  try { localStorage.setItem("slc.internal", "1"); } catch { /* storage blocked */ }
  if (!S.live) { $("not-live").hidden = false; return; }

  const sb = window.supabase.createClient(S.cfg.supabaseUrl, S.cfg.supabaseAnonKey);
  const genres = await S.loadGenres();
  const LABEL = Object.fromEntries(genres.map((g) => [g.id, g.label]));
  let venues = [];
  let adminEmail = "";

  // Same fingerprint rules as ingest/slclive/normalize.py, so approved shows merge with later scrapes
  const ascii = (s) => s.normalize("NFKD").replace(/[̀-ͯ]/g, "");
  const slugify = (s) => ascii(s).toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "");
  const venueKey = (n) => ascii(n).toLowerCase().replace(/\b(salt lake city|slc|utah|ut)\b/g, " ").trim()
    .replace(/^the\s+/, "").replace(/[^a-z0-9]+/g, "");
  function venueFor(name) {
    const k = venueKey(name || "");
    return venues.find((v) => [v.name, ...(v.aliases || [])].some((n) => venueKey(n) === k));
  }
  function fingerprint(row) {
    const v = venueFor(row.venue_name);
    const venuePart = v ? v.slug : (slugify(row.venue_name).slice(0, 40) || "unknown-venue");
    const head = ascii((row.artists?.[0] || row.title)).toLowerCase().replace(/^the\s+/, "").replace(/[^a-z0-9]+/g, "").slice(0, 40) || "show";
    return `${venuePart}|${S.dayKey(row.starts_at)}|${head}`;
  }

  // ---------- auth ----------
  $("login").onsubmit = async (ev) => {
    ev.preventDefault();
    const { error } = await sb.auth.signInWithOtp({ email: $("login-email").value.trim(), options: { emailRedirectTo: location.href } });
    const msg = $("login-msg");
    msg.hidden = false;
    msg.className = `notice ${error ? "err" : "ok"}`;
    msg.textContent = error ? error.message : "Check your email for the sign-in link.";
  };
  $("sign-out").onclick = async (ev) => { ev.preventDefault(); await sb.auth.signOut(); location.reload(); };

  async function start(session) {
    if (!session) { $("login").hidden = false; return; }
    $("sign-out").hidden = false;
    const { data: admin } = await sb.from("admins").select("user_id").eq("user_id", session.user.id).maybeSingle();
    if (!admin) { $("who").textContent = session.user.email; $("not-admin").hidden = false; return; }
    $("admin").hidden = false;
    adminEmail = session.user.email || "";
    venues = (await sb.from("venues").select("id,slug,name,aliases,city")).data || [];
    await loadArtistRows();
    await Promise.all([loadQueue(), loadPeopleReports(), loadReports(), loadRequests(), loadPasted(), loadHealth(), loadRecent(), loadBandNames()]);
    listUtah();
  }

  // ---------- queue ----------
  const localInput = (iso) => {
    const d = new Date(iso);
    const day = S.dayKey(d);
    const t = new Intl.DateTimeFormat("en-US", { timeZone: S.TZ, hour: "2-digit", minute: "2-digit", hourCycle: "h23" }).format(d);
    return { day, t };
  };

  let artistRows = new Map();
  let utahReady = false; // false until migration 009 adds the column
  async function loadArtistRows() {
    // The API returns at most 1,000 rows at a time
    let cols = "key,name,homepage,links,source,locked,utah";
    const rows = [];
    utahReady = true;
    for (let from = 0; from < 20000; from += 1000) {
      const page = () => sb.from("artists").select(cols).order("key").range(from, from + 999);
      let { data, error } = await page();
      if (error && utahReady) {
        utahReady = false;
        cols = "key,name,homepage,links,source,locked";
        ({ data, error } = await page());
      }
      if (error || !data) break;
      rows.push(...data);
      if (data.length < 1000) break;
    }
    artistRows = new Map(rows.map((a) => [a.key, a]));
  }
  function mainLink(name) {
    const a = artistRows.get(S.artistKey(name));
    if (!a) return "";
    return a.homepage || Object.values(a.links || {})[0] || "";
  }

  // Save one link for a band, keeping the others; admin-saved bands are locked
  async function saveBandLink(name, url) {
    const key = S.artistKey(name);
    if (!key || !url) return null;
    const { utah, ...cur } = artistRows.get(key) || { key, name, homepage: null, links: {} };
    const kind = S.linkKind(url);
    if (!kind) return "That link doesn't look like a web address.";
    const row = { key, name: cur.name || name, homepage: cur.homepage, links: { ...(cur.links || {}) }, source: "admin", locked: true };
    if (kind === "homepage") row.homepage = url; else row.links[kind] = url;
    const { error } = await sb.from("artists").upsert(row);
    if (error) return error.message;
    artistRows.set(key, { ...row, utah });
    return null;
  }

  const REJECT_REASONS = [
    ["not_music", "Not music (sports, comedy, talks)"], ["outside_county", "Outside the area"],
    ["duplicate", "Already listed"], ["wrong_details", "Wrong or missing details"],
    ["private", "Private event"], ["spam", "Spam or promo"], ["other", "Other"],
  ];
  const queueRows = new Map();
  const sameList = (a, b) => JSON.stringify([...(a || [])].sort()) === JSON.stringify([...(b || [])].sort());

  // What the reviewer changed before publishing, so the sources that get details wrong stand out
  function editsMade(e, u, linkChanged) {
    const out = [];
    if (u.title !== e.title) out.push("title");
    if (JSON.stringify(u.artists) !== JSON.stringify(e.artists || [])) out.push("artists");
    if (new Date(u.starts_at).getTime() !== new Date(e.starts_at).getTime()) out.push("date_time");
    if (u.venue_name !== e.venue_name) out.push("venue");
    if ((u.city || null) !== (e.city || null) && e.city) out.push("city");
    if ((u.price_min ?? null) !== (e.price_min ?? null)) out.push("price");
    if ((u.age_restriction || null) !== (e.age_restriction || null)) out.push("ages");
    if (!sameList(u.genres, e.genres)) out.push("genres");
    if ((u.ticket_url || null) !== (S.safeUrl(e.ticket_url || "") || null)) out.push("ticket_link");
    if ((u.image_url || null) !== (S.safeUrl(e.image_url || "") || null)) out.push("flyer");
    if (linkChanged) out.push("band_link");
    return out;
  }

  // Shows sent through the site's Submit page go after everything else in the queue
  const isSubmitted = (e) => e.source === "submission";
  function sentBy(e) {
    if (isSubmitted(e)) return `Submitted by ${e.submitter_name || "?"} (${e.submitter_email || "no email"})`;
    if (e.source === "email") return `Email from ${e.submitter_email || "unknown"}`;
    if (e.source === "pasted") return "Pasted list";
    return `Found by ${e.source}`;
  }

  // What the card shows before it is opened. Read from the form, so edits show here too.
  function glanceHtml(f) {
    const city = f.city && !f.venue.includes(f.city) ? `, ${f.city}` : "";
    const starts = f.date && f.time ? S.mountainTime(f.date, ...f.time.split(":").map(Number)) : null;
    const names = f.artists.split(",").map((s) => s.trim()).filter(Boolean);
    const acts = names.filter((n) => n.toLowerCase() !== f.title.trim().toLowerCase()).join(", ");
    const facts = [f.price === "" ? "No price" : Number(f.price) ? `$${Number(f.price).toFixed(2).replace(".00", "")}` : "Free", S.AGE[f.age] || "Ages not set",
      ...(f.genres.length ? f.genres.map((g) => LABEL[g] || g) : ["No genre"])];
    return `<p class="q-when">${starts ? `${S.esc(S.fmtLong(starts))}, ${S.esc(S.timeLabel(starts))}` : "Date or time missing"}</p>
      <h3 class="q-title">${S.esc(f.title)}</h3>
      <p class="q-where">${S.esc(f.venue)}${S.esc(city)}</p>
      ${acts ? `<p class="q-acts">${S.esc(acts)}</p>` : ""}
      <p class="tags">${facts.map((t) => `<span class="tag">${S.esc(t)}</span>`).join("")}</p>`;
  }
  const readForm = (form) => ({ ...Object.fromEntries(new FormData(form)),
    genres: [...form.querySelectorAll('input[name="genre"]:checked')].map((b) => b.value) });

  function itemHtml(e) {
    queueRows.set(String(e.id), e);
    const { day, t } = localInput(e.starts_at);
    const head = (e.artists || [])[0] || e.title;
    const offered = e.artist_url || "";
    const known = mainLink(head);
    const flyer = S.safeUrl(e.image_url);
    const source = S.safeUrl(e.ticket_url) || S.safeUrl(e.source_url);
    const glance = glanceHtml({ title: e.title, date: day, time: t, venue: e.venue_name, city: e.city || "",
      artists: (e.artists || []).join(", "), price: e.price_min ?? "", age: e.age_restriction || "", genres: e.genres || [] });
    return `<form class="card queue-item review" data-id="${e.id}" data-group="${isSubmitted(e) ? "submitted" : "other"}" data-image="${S.esc(e.image_url || "")}">
      <div class="q-top">
        <div class="q-glance">${glance}</div>
        ${flyer ? `<a class="q-flyer" href="${S.esc(flyer)}" target="_blank" rel="noopener noreferrer"><img src="${S.esc(flyer)}" alt="Open the flyer for ${S.esc(e.title)}" loading="lazy" referrerpolicy="no-referrer"></a>` : ""}
      </div>
      <p class="meta">${S.esc(sentBy(e))}${e.submitter_notes ? ` · ${S.esc(e.submitter_notes)}` : ""}</p>
      ${e.description ? `<p class="meta q-desc">${S.esc(e.description)}</p>` : ""}
      ${source ? `<a class="q-source" href="${S.esc(source)}" target="_blank" rel="noopener noreferrer">Check the event page</a>` : ""}
      <details class="q-edit">
        <summary>Edit details</summary>
        <div class="q-fields">
          <div class="grid-2">
            <div class="field"><label for="t-${e.id}">Title</label><input id="t-${e.id}" name="title" value="${S.esc(e.title)}" required></div>
            <div class="field"><label for="a-${e.id}">Artists, headliner first</label><input id="a-${e.id}" name="artists" value="${S.esc((e.artists || []).join(", "))}"></div>
          </div>
          <div class="grid-3">
            <div class="field"><label for="d-${e.id}">Date</label><input id="d-${e.id}" name="date" type="date" value="${day}" required></div>
            <div class="field"><label for="s-${e.id}">Show time</label><input id="s-${e.id}" name="time" type="time" value="${t}" required></div>
            <div class="field"><label for="p-${e.id}">Cover $</label><input id="p-${e.id}" name="price" type="number" inputmode="decimal" step="any" min="0" value="${e.price_min ?? ""}"></div>
          </div>
          <div class="grid-3">
            <div class="field"><label for="v-${e.id}">Venue</label><input id="v-${e.id}" name="venue" value="${S.esc(e.venue_name)}" list="venue-names" required></div>
            <div class="field"><label for="c-${e.id}">City</label><input id="c-${e.id}" name="city" value="${S.esc(e.city || "")}"></div>
            <div class="field"><label for="g-${e.id}">Ages</label><select id="g-${e.id}" name="age">
              ${[["", "Not sure"], ["all_ages", "All ages"], ["18_plus", "18+"], ["21_plus", "21+"]].map(([v, l]) => `<option value="${v}"${e.age_restriction === v ? " selected" : ""}>${l}</option>`).join("")}
            </select></div>
          </div>
          <div class="field"><span class="label">Genres</span><div class="checks">${genres.map((g) =>
            `<label><input type="checkbox" name="genre" value="${g.id}"${(e.genres || []).includes(g.id) ? " checked" : ""}> ${S.esc(g.label)}</label>`).join("")}</div></div>
          <div class="field"><label for="u-${e.id}">Ticket link</label><input id="u-${e.id}" name="ticket" type="url" value="${S.esc(e.ticket_url || "")}"></div>
          <div class="grid-2">
            <div class="field"><label for="l-${e.id}">Headliner's link <span class="opt">${offered && offered !== known ? "(offered by the sender, check it)" : known ? "(already on file)" : "(optional)"}</span></label>
              <input id="l-${e.id}" name="artist_link" type="url" value="${S.esc(offered || known)}" data-known="${S.esc(known)}"></div>
            <div class="field"><label for="i-${e.id}">Flyer image link <span class="opt">(optional)</span></label>
              <input id="i-${e.id}" name="image" type="url" value="${S.esc(flyer || "")}"></div>
          </div>
          <div class="field"><label for="n-${e.id}">Note <span class="opt">(optional, for you later)</span></label>
            <input id="n-${e.id}" name="note" maxlength="500" placeholder="Anything worth remembering about this one"></div>
        </div>
      </details>
      <div class="q-reject" hidden>
        <div class="field" role="radiogroup" aria-labelledby="r-${e.id}"><span class="label" id="r-${e.id}">Why reject it?</span><div class="pills">${REJECT_REASONS.map(([v, l]) =>
          `<label><input type="radio" name="reason" value="${v}"><span>${S.esc(l)}</span></label>`).join("")}</div></div>
        <div class="field"><label for="m-${e.id}">Note <span class="opt">(optional)</span></label>
          <input id="m-${e.id}" name="reject_note" maxlength="500"></div>
      </div>
      <div class="notice err" role="alert" hidden></div>
      <div class="q-actions" data-step="decide">
        <button class="btn primary" type="submit" value="publish">Publish</button>
        <button class="btn" type="button" data-open-reject>Reject</button>
      </div>
      <div class="q-actions" data-step="reject" hidden>
        <button class="btn danger" type="submit" value="reject" formnovalidate>Reject show</button>
        <button class="btn" type="button" data-cancel-reject>Cancel</button>
      </div>
    </form>`;
  }

  function wireItem(form) {
    const err = form.querySelector(".notice.err");
    const step = (rejecting) => {
      form.querySelector(".q-reject").hidden = !rejecting;
      form.querySelector('[data-step="decide"]').hidden = rejecting;
      form.querySelector('[data-step="reject"]').hidden = !rejecting;
      err.hidden = true;
    };
    form.addEventListener("submit", onDecision);
    form.querySelector("[data-open-reject]").onclick = () => { step(true); form.querySelector('[name="reason"]').focus(); };
    form.querySelector("[data-cancel-reject]").onclick = () => { step(false); form.querySelector("[data-open-reject]").focus(); };
    form.querySelector(".q-edit").addEventListener("change", () => { form.querySelector(".q-glance").innerHTML = glanceHtml(readForm(form)); });
    // A field that needs fixing can't be seen while the details are folded, so open them
    form.addEventListener("invalid", () => { form.querySelector(".q-edit").open = true; }, true);
  }

  const showCount = (n) => `${n} show${n === 1 ? "" : "s"}`;
  function countQueue() {
    const left = document.querySelectorAll(".review").length;
    $("queue-summary").textContent = (left ? `${showCount(left)} waiting for review.` : "Nothing waiting. Nice.")
      + ($("queue-summary").dataset.warn ? " Reasons aren't being saved yet: run supabase/migrations/004_review_reasons.sql." : "");
    document.querySelectorAll(".q-group").forEach((h) => {
      const n = document.querySelectorAll(`.review[data-group="${h.dataset.for}"]`).length;
      h.hidden = !n;
      h.querySelector("span").textContent = n;
    });
  }

  async function loadQueue() {
    // Submitter details are private columns, so the queue comes from an admin-only function (migration 006)
    let { data, error } = await sb.rpc("admin_review_queue");
    if (error && error.code === "PGRST202") {
      ({ data, error } = await sb.from("events").select("*").eq("status", "pending").order("starts_at").limit(200));
    }
    if (error) { $("queue-summary").textContent = error.message; return; }
    // The hourly job deletes shows once their date is over (delete_past_pending in db.py). Until it runs, leave them out.
    const today = S.dayKey(Date.now());
    const rows = data.filter((e) => S.dayKey(e.starts_at) >= today);
    const group = (key, title, list) => `<h3 class="q-group" data-for="${key}">${title} <span></span></h3>${list.map(itemHtml).join("")}`;
    $("queue").innerHTML = `<datalist id="venue-names">${venues.map((v) => `<option value="${S.esc(v.name)}">`).join("")}</datalist>`
      + group("other", "Email, lists and venue sites", rows.filter((e) => !isSubmitted(e)))
      + group("submitted", "Submitted on the site", rows.filter(isSubmitted));
    document.querySelectorAll(".review").forEach(wireItem);
    countQueue();
  }

  async function onDecision(ev) {
    ev.preventDefault();
    const form = ev.currentTarget;
    const err = form.querySelector(".notice.err");
    err.hidden = true;
    const id = form.dataset.id;
    const f = Object.fromEntries(new FormData(form));
    const orig = queueRows.get(String(id)) || {};
    const rejecting = ev.submitter.value === "reject";
    const note = ((rejecting && f.reject_note) || f.note || "").trim() || null;
    let update, review;
    if (rejecting) {
      if (!f.reason) { err.hidden = false; err.textContent = "Pick a reason for rejecting, so the patterns add up over time."; return; }
      update = { status: "rejected" };
      review = { review_reason: f.reason, review_notes: note, review_edits: [], reviewed_at: new Date().toISOString() };
    } else {
      const [hh, mm] = f.time.split(":").map(Number);
      const artists = f.artists.split(",").map((s) => s.trim()).filter(Boolean);
      const v = venueFor(f.venue);
      update = {
        status: "published",
        title: f.title.trim(),
        artists: artists.length ? artists : [f.title.trim()],
        starts_at: S.mountainTime(f.date, hh, mm).toISOString(),
        venue_name: v ? v.name : f.venue.trim(),
        venue_id: v ? v.id : null,
        city: f.city.trim() || (v && v.city) || null,
        price_min: f.price === "" ? null : Number(f.price),
        is_free: f.price === "0",
        age_restriction: f.age || null,
        genres: [...form.querySelectorAll('input[name="genre"]:checked')].map((b) => b.value),
        ticket_url: S.safeUrl(f.ticket) || null,
        image_url: S.safeUrl(f.image) || null,
      };
      if (update.image_url && update.image_url !== S.safeUrl(form.dataset.image || "")) update.image_kind = "flyer";
      if (!update.image_url) update.image_kind = null;
      update.fingerprint = fingerprint(update);
      const link = S.safeUrl(f.artist_link || "");
      const known = form.querySelector('[name="artist_link"]').dataset.known;
      const offered = S.safeUrl(orig.artist_url || "") || known || "";
      if (link && link !== known) {
        const problem = await saveBandLink(update.artists[0], link);
        if (problem) { err.hidden = false; err.textContent = problem; return; }
      }
      const edits = editsMade(orig, update, (link || "") !== offered);
      review = { review_reason: edits.length ? "approved_edited" : "approved", review_edits: edits,
        review_notes: note, reviewed_at: new Date().toISOString() };
    }
    let { error } = await sb.from("events").update({ ...update, ...review }).eq("id", id);
    if (error && /review_reason|review_edits|reviewed_at/.test(error.message || "")) {
      // Migration 004 not run yet: still save the decision, and say how to keep the reasons
      ({ error } = await sb.from("events").update({ ...update, review_notes: note }).eq("id", id));
      if (!error) $("queue-summary").dataset.warn = "1";
    }
    if (error) {
      err.hidden = false;
      err.textContent = error.code === "23505"
        ? "This show is already on the calendar (same venue, date and headliner). Reject this copy."
        : error.message;
      return;
    }
    form.remove();
    countQueue();
    if (update.status === "published") loadRecent();
  }

  // ---------- lists, venues, special events and questions ----------
  const KINDS = { show_list: "List of shows", venue: "Venue", special_event: "Special event", question: "Question" };
  const cap = (s) => s.charAt(0).toUpperCase() + s.slice(1).replace(/_/g, " ");

  async function loadRequests() {
    let { data, error } = await sb.from("requests").select("*").eq("status", "open").order("created_at").limit(200);
    if (error) {
      $("request-summary").textContent = /requests/.test(error.message)
        ? "Run supabase/migrations/005_submission_requests.sql to turn this on." : error.message;
      return;
    }
    data = data.filter((r) => r.details?.pasted !== "yes"); // pasted lists show under Paste a list
    const count = (n) => n ? `${n} open.` : "Nothing open.";
    $("request-summary").textContent = count(data.length);
    $("requests").innerHTML = data.map((r) => `<div class="card queue-item" data-request="${r.id}">
      <header><strong>${S.esc(KINDS[r.kind] || r.kind)}${r.subject !== KINDS[r.kind] ? `: ${S.esc(r.subject)}` : ""}</strong>
        <span class="meta">${S.esc(cap(r.submitter_role))} · ${S.esc(r.name)} (${S.esc(r.email)})</span></header>
      ${Object.entries(r.details || {}).map(([k, v]) => `<p class="meta">${S.esc(cap(k))}: ${S.safeUrl(v) ? `<a href="${S.esc(S.safeUrl(v))}" target="_blank" rel="noopener noreferrer">${S.esc(v)}</a>` : S.esc(v)}</p>`).join("")}
      ${r.message ? `<p style="white-space:pre-wrap;overflow-wrap:anywhere">${S.esc(r.message)}</p>` : ""}
      <div class="notice err" hidden></div>
      <div class="form-actions">
        <a class="btn" href="mailto:${encodeURIComponent(r.email).replace("%40", "@")}?subject=${encodeURIComponent(`Music in SLC: ${r.subject}`)}">Reply</a>
        <button class="btn primary" type="button">Mark done</button>
      </div>
    </div>`).join("");
    $("requests").querySelectorAll("[data-request]").forEach((el) => {
      el.querySelector("button").onclick = async () => {
        const { error: err } = await sb.from("requests").update({ status: "done" }).eq("id", el.dataset.request);
        if (err) { const n = el.querySelector(".notice"); n.hidden = false; n.textContent = err.message; return; }
        el.remove();
        $("request-summary").textContent = count($("requests").children.length);
      };
    });
  }

  // ---------- paste a list ----------
  // A pasted list is saved as an open show_list request marked pasted. The inbox job (run_email.py)
  // reads it, puts each show in the review queue and closes it. Migration 011 lets the box start
  // that job right away; without it the list is read at the next hourly run.
  let pasteTimer = null;

  async function loadPasted() {
    const { data, error } = await sb.from("requests").select("id,name,status,details,message,created_at")
      .eq("kind", "show_list").eq("details->>pasted", "yes").order("created_at", { ascending: false }).limit(5);
    if (error) return false;
    const when = (iso) => new Intl.DateTimeFormat("en-US", { timeZone: S.TZ, month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }).format(new Date(iso));
    $("paste-recent").innerHTML = data.map((r) => {
      const d = r.details || {};
      const first = (r.message || "").split("\n").find((l) => l.trim()) || "";
      let state = "Waiting to be read";
      if (r.status === "done") {
        const n = d.shows_found || 0;
        state = n ? `${n} show${n === 1 ? "" : "s"} sent to the queue` : "No upcoming shows found";
        if (d.already_past) state += `, ${d.already_past} already past`;
        if (d.left_out) state += `, ${d.left_out} left out (outside the area or not a show)`;
      }
      return `<li>${S.esc(when(r.created_at))}${r.name && r.name !== "Admin" ? ` · ${S.esc(r.name)}` : ""} · ${S.esc(first.slice(0, 60))}: <strong>${S.esc(state)}</strong></li>`;
    }).join("");
    return data.some((r) => r.status === "open");
  }

  function watchPasted() {
    clearInterval(pasteTimer);
    let tries = 0;
    pasteTimer = setInterval(async () => {
      const waiting = await loadPasted();
      if (!waiting || ++tries > 40) {
        clearInterval(pasteTimer);
        if (!waiting) loadQueue();
      }
    }, 30000);
  }

  $("paste-form").onsubmit = async (ev) => {
    ev.preventDefault();
    const msg = $("paste-msg");
    const btn = ev.currentTarget.querySelector("button");
    const text = $("paste-text").value.trim();
    if (!text) return;
    btn.disabled = true;
    const from = $("paste-from").value.trim();
    const { error } = await sb.from("requests").insert({
      kind: "show_list",
      submitter_role: $("paste-role").value,
      name: from || "Admin",
      email: adminEmail || "musicinslc@gmail.com",
      subject: from ? `Pasted list from ${from}`.slice(0, 200) : "Pasted list",
      message: text,
      details: { pasted: "yes" },
    });
    btn.disabled = false;
    msg.hidden = false;
    if (error) {
      msg.className = "notice err";
      msg.textContent = error.message;
      return;
    }
    const { error: runErr } = await sb.rpc("admin_read_pasted_now");
    msg.className = "notice ok";
    msg.textContent = runErr
      ? "Saved. The shows will be read at the next hourly run and appear in the queue below."
      : "Saved. Reading the shows now; they'll appear in the queue below in a few minutes.";
    $("paste-text").value = "";
    $("paste-from").value = "";
    await loadPasted();
    watchPasted();
  };

  // ---------- problem reports ----------
  const REPORT_KINDS = { wrong_time: "Wrong time", cancelled: "Canceled", sold_out: "Sold out" };

  async function loadReports() {
    const { data, error } = await sb.from("show_reports")
      .select("id,event_id,kind,note,created_at,events(title,venue_name,starts_at,status,ticket_url)")
      .eq("status", "open").order("created_at").limit(200);
    if (error) {
      $("report-summary").textContent = /show_reports/.test(error.message)
        ? "Run supabase/migrations/009_reports_venue_follows_utah.sql to turn this on." : error.message;
      return;
    }
    // Several people reporting the same thing is one item to check
    const groups = new Map();
    for (const r of data) {
      const k = `${r.event_id}|${r.kind}`;
      if (!groups.has(k)) groups.set(k, []);
      groups.get(k).push(r);
    }
    const count = (n) => (n ? `${n} to check.` : "Nothing reported.");
    $("report-summary").textContent = count(groups.size);
    $("reports").innerHTML = [...groups.values()].map((rows) => {
      const r = rows[0], e = r.events || {};
      const ticket = S.safeUrl(e.ticket_url);
      const notes = rows.map((x) => x.note).filter(Boolean);
      return `<div class="card queue-item" data-ids="${rows.map((x) => x.id).join(",")}" data-event="${S.esc(r.event_id)}" data-start="${S.esc(e.starts_at || "")}">
        <header><strong>${S.esc(REPORT_KINDS[r.kind] || r.kind)}: ${S.esc(e.title || "Show")}</strong>
          <span class="meta">${e.starts_at ? `${S.esc(S.fmtLong(e.starts_at))}, ${S.esc(S.timeLabel(e.starts_at))} · ` : ""}${S.esc(e.venue_name || "")} · ${rows.length} report${rows.length === 1 ? "" : "s"}</span></header>
        ${notes.map((n) => `<p style="overflow-wrap:anywhere">${S.esc(n)}</p>`).join("")}
        ${r.kind === "wrong_time" && e.starts_at ? `<div class="field"><label>Correct time (same day) <input type="time" value="${localInput(e.starts_at).t}"></label></div>
          <p class="hint">If the source still shows a time more than 90 minutes off, a second listing can appear. Hide that one.</p>` : ""}
        <div class="notice err" hidden></div>
        <div class="form-actions">
          ${ticket ? `<a class="btn" href="${S.esc(ticket)}" target="_blank" rel="noopener noreferrer">Check source</a>` : ""}
          ${r.kind === "wrong_time" ? '<button class="btn primary" type="button" data-do="time">Save time</button>' : ""}
          ${r.kind === "cancelled" ? '<button class="btn primary" type="button" data-do="hide">Hide show</button>' : ""}
          <button class="btn" type="button" data-do="done">Mark done</button>
        </div>
      </div>`;
    }).join("");
    $("reports").querySelectorAll("[data-do]").forEach((b) => b.onclick = async () => {
      const el = b.closest("[data-ids]");
      const fail = (m) => { const n = el.querySelector(".notice"); n.hidden = false; n.textContent = m; b.disabled = false; };
      b.disabled = true;
      let change = null;
      if (b.dataset.do === "hide") change = { status: "rejected", review_notes: "Hidden after a canceled report" };
      if (b.dataset.do === "time") {
        const value = el.querySelector('input[type="time"]').value;
        if (!value) return fail("Enter the correct time.");
        const [hh, mm] = value.split(":").map(Number);
        change = { starts_at: S.mountainTime(S.dayKey(el.dataset.start), hh, mm).toISOString() };
      }
      if (change) {
        const { error: err } = await sb.from("events").update(change).eq("id", el.dataset.event);
        if (err) return fail(err.message);
      }
      const { error: err } = await sb.from("show_reports").update({ status: "done" }).in("id", el.dataset.ids.split(","));
      if (err) return fail(err.message);
      el.remove();
      $("report-summary").textContent = count($("reports").children.length);
      if (b.dataset.do === "hide") loadRecent();
    });
  }

  // ---------- reports about people ----------
  const PERSON_REASONS = { name: "Offensive name or handle", harassment: "Harassment or threats", impersonation: "Pretending to be someone else",
    spam: "Spam or a fake account", child_safety: "Puts a child at risk", other: "Something else" };

  async function loadPeopleReports() {
    const [reports, hidden] = await Promise.all([
      sb.from("person_reports").select("id,reported,reporter,reason,note,handle,display_name,created_at,now:profiles!person_reports_reported_fkey(handle,display_name)")
        .eq("status", "open").order("created_at").limit(500),
      sb.from("hidden_people").select("user_id,profiles(handle,display_name)").order("created_at"),
    ]);
    if (reports.error) {
      $("people-summary").textContent = /person_reports/.test(reports.error.message)
        ? "Run supabase/migrations/014_report_and_block_people.sql to turn this on." : reports.error.message;
      return;
    }
    const hiddenIds = new Set((hidden.data || []).map((h) => h.user_id));
    const people = new Map();   // one card per person, however many reports
    for (const r of reports.data) {
      if (!people.has(r.reported)) people.set(r.reported, []);
      people.get(r.reported).push(r);
    }
    const urgent = (rows) => rows.some((r) => r.reason === "child_safety");
    const list = [...people.entries()].sort((a, b) => urgent(b[1]) - urgent(a[1]));
    $("people-summary").textContent = list.length ? `${list.length} ${list.length === 1 ? "person" : "people"} to check.` : "Nobody reported.";
    $("people-reports").innerHTML = list.map(([id, rows]) => {
      const cur = rows[0].now || rows[0];
      const was = [...new Set(rows.filter((r) => r.handle !== cur.handle || r.display_name !== cur.display_name).map((r) => `${r.display_name} (@${r.handle})`))];
      return `<div class="card queue-item" data-person="${S.esc(id)}" data-ids="${rows.map((r) => r.id).join(",")}">
        <header><strong>${S.esc(cur.display_name)}</strong><span class="meta">@${S.esc(cur.handle)} · ${rows.length} report${rows.length === 1 ? "" : "s"}${hiddenIds.has(id) ? " · Hidden" : ""}</span></header>
        ${was.length ? `<p class="meta">When reported: ${S.esc(was.join(", "))}</p>` : ""}
        ${rows.map((r) => `<p style="margin:0;overflow-wrap:anywhere"><strong>${S.esc(PERSON_REASONS[r.reason] || r.reason)}</strong>${r.note ? `: ${S.esc(r.note)}` : ""}
          <span class="meta">${S.esc(S.fmtMon(r.created_at))} ${S.esc(S.fmtNum(r.created_at))}, ${r.reporter ? "signed in" : "signed out"}</span></p>`).join("")}
        <div class="notice err" role="alert" hidden></div>
        <div class="q-actions">
          ${hiddenIds.has(id) ? "" : '<button class="btn danger" type="button" data-do="hide">Hide person</button>'}
          <button class="btn" type="button" data-do="done">${hiddenIds.has(id) ? "Mark done" : "No action needed"}</button>
        </div>
      </div>`;
    }).join("");
    $("people-reports").querySelectorAll("[data-do]").forEach((b) => b.onclick = async () => {
      const card = b.closest("[data-person]");
      b.disabled = true;
      let error = null;
      if (b.dataset.do === "hide") ({ error } = await sb.from("hidden_people").insert({ user_id: card.dataset.person }));
      if (error && error.code === "23505") error = null;   // already hidden
      if (!error) ({ error } = await sb.from("person_reports").update({ status: "done" }).in("id", card.dataset.ids.split(",")));
      if (error) { const n = card.querySelector(".notice"); n.hidden = false; n.textContent = error.message; b.disabled = false; return; }
      loadPeopleReports();
    });
    $("hidden-people").innerHTML = (hidden.data || []).length ? `<p class="hint" style="margin-top:14px">Hidden people. Their name, plans and page show only to them.</p>
      <ul class="you-people">${hidden.data.map((h) => `<li>${S.esc(h.profiles?.display_name || "")} <span class="mono">@${S.esc(h.profiles?.handle || "")}</span>
        <span class="you-row-actions"><button class="btn" type="button" data-show-person="${S.esc(h.user_id)}">Show again</button></span></li>`).join("")}</ul>` : "";
    $("hidden-people").querySelectorAll("[data-show-person]").forEach((b) => b.onclick = async () => {
      b.disabled = true;
      const { error } = await sb.from("hidden_people").delete().eq("user_id", b.dataset.showPerson);
      if (error) { b.disabled = false; b.textContent = "Try again"; return; }
      loadPeopleReports();
    });
  }

  // ---------- band links ----------
  const KIND_HINT = { homepage: "https://band.com", bandcamp: "https://band.bandcamp.com", instagram: "https://www.instagram.com/band",
    spotify: "https://open.spotify.com/artist/...", youtube: "https://www.youtube.com/@band", soundcloud: "https://soundcloud.com/band",
    tiktok: "https://www.tiktok.com/@band", facebook: "https://www.facebook.com/band", twitter: "https://x.com/band", linktree: "https://linktr.ee/band" };
  let bandKey = null;

  async function loadBandNames() {
    const { data } = await sb.from("events").select("artists").eq("status", "published")
      .gte("starts_at", new Date().toISOString()).limit(2000);
    const names = new Set();
    for (const e of data || []) for (const a of (e.artists || []).slice(0, 3)) names.add(a);
    $("band-names").innerHTML = [...names].sort((a, b) => a.localeCompare(b)).map((n) => `<option value="${S.esc(n)}">`).join("");
  }

  function showBand() {
    const name = $("band-name").value.trim();
    bandKey = S.artistKey(name);
    if (!bandKey) return;
    const a = artistRows.get(bandKey);
    const all = { ...((a && a.links) || {}), ...(a && a.homepage ? { homepage: a.homepage } : {}) };
    $("band-status").textContent = !a ? "No links on file yet."
      : a.locked ? "Saved by an admin; the robots leave this band alone."
      : `Filled in automatically from ${a.source || "an unknown source"}.`;
    $("band-inputs").innerHTML = S.LINK_ORDER.map((k) => `<div class="field"><label for="bl-${k}">${S.esc(S.LINK_LABELS[k] === "Links" ? "Linktree" : S.LINK_LABELS[k])}</label>
      <input id="bl-${k}" data-kind="${k}" type="url" value="${S.esc(all[k] || "")}" placeholder="${S.esc(KIND_HINT[k])}"></div>`).join("");
    $("band-unlock").hidden = !(a && a.locked);
    $("band-msg").hidden = true;
    $("band-fields").hidden = false;
    $("band-utah-row").hidden = !utahReady;
    $("band-utah").checked = Boolean(a?.utah);
  }

  function listUtah() {
    if (!utahReady) { $("utah-list").textContent = "Run supabase/migrations/009_reports_venue_follows_utah.sql to mark Utah bands."; return; }
    const names = [...artistRows.values()].filter((a) => a.utah).map((a) => a.name).sort((a, b) => a.localeCompare(b));
    $("utah-list").textContent = names.length ? `Marked as Utah bands (${names.length}): ${names.join(", ")}` : "No Utah bands marked yet.";
  }
  // Only the name and the mark are sent, so this never changes or locks a band's links
  $("band-utah").onchange = async (ev) => {
    const name = $("band-name").value.trim(), key = S.artistKey(name), utah = ev.target.checked;
    if (!key) return;
    const cur = artistRows.get(key);
    const { error } = await sb.from("artists").upsert({ key, name: cur?.name || name, utah });
    if (error) { ev.target.checked = !utah; return bandMsg(error.message, true); }
    artistRows.set(key, { homepage: null, links: {}, ...cur, key, name: cur?.name || name, utah });
    bandMsg(utah ? "Marked as a Utah band." : "Utah mark removed.", false);
    listUtah();
  };
  $("band-load").onclick = showBand;
  $("band-name").addEventListener("change", showBand);
  $("band-form").onsubmit = async (ev) => {
    ev.preventDefault();
    if (!bandKey) return showBand();
    const name = $("band-name").value.trim();
    const row = { key: bandKey, name: (artistRows.get(bandKey) || {}).name || name, homepage: null, links: {}, source: "admin", locked: true };
    for (const input of $("band-inputs").querySelectorAll("input")) {
      const url = S.safeUrl(input.value.trim());
      if (input.value.trim() && !url) { bandMsg(`The ${input.dataset.kind} link should start with https://`, true); return; }
      if (!url) continue;
      if (input.dataset.kind === "homepage") row.homepage = url; else row.links[input.dataset.kind] = url;
    }
    const { error } = await sb.from("artists").upsert(row);
    if (error) return bandMsg(error.message, true);
    artistRows.set(bandKey, { ...row, utah: artistRows.get(bandKey)?.utah });
    bandMsg(Object.keys(row.links).length || row.homepage ? "Saved." : "Saved with no links, so none will show.", false);
    $("band-unlock").hidden = false;
  };
  $("band-unlock").onclick = async () => {
    const cur = artistRows.get(bandKey);
    if (!cur) return;
    const { error } = await sb.from("artists").update({ locked: false, checked_at: null }).eq("key", bandKey);
    if (error) return bandMsg(error.message, true);
    artistRows.set(bandKey, { ...cur, locked: false });
    bandMsg("The robots can add to this band's links again.", false);
    $("band-unlock").hidden = true;
  };
  function bandMsg(text, bad) {
    const m = $("band-msg");
    m.hidden = false; m.className = `notice ${bad ? "err" : "ok"}`; m.textContent = text;
  }

  // ---------- health + recent ----------
  async function loadHealth() {
    const { data } = await sb.from("source_health").select("*").order("ok").order("source");
    $("health").innerHTML = (data || []).map((r) => `<tr>
      <td class="mono">${S.esc(r.source)}</td>
      <td><span class="pill ${r.ok ? "ok" : "bad"}">${r.ok ? "Working" : "Failing"}</span></td>
      <td>${S.esc(new Date(r.ran_at).toLocaleString("en-US", { timeZone: S.TZ, month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }))}</td>
      <td>${r.found ?? ""}</td><td>${r.inserted ?? ""}</td>
      <td class="err">${S.esc(r.error || "")}</td></tr>`).join("") || `<tr><td colspan="6">No runs yet. The first scheduled run fills this in.</td></tr>`;
  }

  // One published show as a table row with a Hide button (Recently added and Published shows)
  const showRow = (e) => `<tr data-id="${S.esc(e.id)}">
      <td>${S.esc(S.fmtDow(e.starts_at))} ${S.esc(S.fmtMon(e.starts_at))} ${S.esc(S.fmtNum(e.starts_at))}</td>
      <td>${S.esc(e.title)}</td><td>${S.esc(e.venue_name)}</td><td class="mono">${S.esc(e.source)}</td>
      <td><button class="btn ghost" type="button" data-hide="${S.esc(e.id)}">Hide</button></td></tr>`;

  // Hiding marks the show rejected. The scrapers load rejected rows too, so it never comes back.
  async function setShowStatus(id, status) {
    const { error } = await sb.from("events").update({ status }).eq("id", id);
    return error;
  }

  async function loadRecent() {
    const { data } = await sb.from("events").select("id,title,venue_name,starts_at,source,status")
      .eq("status", "published").order("created_at", { ascending: false }).limit(25);
    $("recent").innerHTML = (data || []).map(showRow).join("");
    $("recent").querySelectorAll("[data-hide]").forEach((b) => b.onclick = async () => {
      const error = await setShowStatus(b.dataset.hide, "rejected");
      if (!error) b.closest("tr").remove();
    });
  }

  // ---------- published shows: find any upcoming show and hide it ----------
  function findMsg(text, bad) {
    const m = $("find-msg");
    m.hidden = !text; m.className = `notice ${bad ? "err" : "ok"}`; m.textContent = text || "";
  }

  // Hide and Undo swap in place, so a slip is one tap to put back
  function hideButton(cell, id) {
    cell.innerHTML = `<button class="btn ghost" type="button">Hide</button>`;
    const b = cell.querySelector("button");
    b.onclick = async () => {
      b.disabled = true;
      const error = await setShowStatus(id, "rejected");
      if (error) { b.disabled = false; return findMsg(error.message, true); }
      findMsg("");
      undoButton(cell, id);
      loadRecent();
    };
  }
  function undoButton(cell, id) {
    cell.innerHTML = `<span class="meta">Hidden</span> <button class="btn ghost" type="button">Undo</button>`;
    const b = cell.querySelector("button");
    b.onclick = async () => {
      b.disabled = true;
      const error = await setShowStatus(id, "published");
      if (error) { b.disabled = false; return findMsg(error.message, true); }
      findMsg("");
      hideButton(cell, id);
      loadRecent();
    };
  }

  $("find-form").onsubmit = async (ev) => {
    ev.preventDefault();
    // Keep the words only: commas, brackets and quotes would break the search filter
    const term = $("find-q").value.replace(/[^\p{L}\p{N}\s&'-]/gu, " ").replace(/\s+/g, " ").trim();
    if (term.length < 2) return findMsg("Type at least two letters of a show or venue.", true);
    const since = new Date(Date.now() - 12 * 3600 * 1000).toISOString();   // tonight's shows still count
    const like = `*${term.split(" ").join("*")}*`;   // words in order, anything between: "hoard vine" finds "Hoard Nation: Vine"
    const { data, error } = await sb.from("events").select("id,title,venue_name,starts_at,source")
      .eq("status", "published").gte("starts_at", since)
      .or(`title.ilike.${like},venue_name.ilike.${like}`)
      .order("starts_at").limit(50);
    if (error) { $("find-results").hidden = true; return findMsg(error.message, true); }
    $("found").innerHTML = data.map(showRow).join("");
    $("found").querySelectorAll("[data-hide]").forEach((b) => hideButton(b.parentElement, b.dataset.hide));
    $("find-results").hidden = !data.length;
    findMsg(data.length ? (data.length === 50 ? "Showing the first 50. Add a word to narrow it down." : "")
      : `No upcoming published show matches "${term}".`, !data.length);
  };

  const { data: { session } } = await sb.auth.getSession();
  sb.auth.onAuthStateChange((event, s) => { if (event === "SIGNED_IN" && !session) location.reload(); });
  start(session);
})();
