// Maybe and Going, signing in, friends, and who can see your plans.
// Signed out, plans live in this browser. Signing in moves them to your account, where the people your
// profile allows (just you, friends, or everyone) can see them. Totals count everyone without naming anyone.
(function () {
  const S = window.SLC;
  const LOCAL = "slc.plans.v1";
  const PENDING_FRIEND = "slc.addfriend.v1";
  const VENUES = "slc.venuefollows.v1"; // followed venues while signed out: [slug]
  const QUEUE = "slc.plans.queue.v1"; // signed-in changes made offline: event id -> status or null
  const sb = S.live && window.supabase ? window.supabase.createClient(S.cfg.supabaseUrl, S.cfg.supabaseAnonKey) : null;
  const esc = S.esc;

  const st = {
    user: null,
    profile: null,
    mine: new Map(Object.entries(S.store.get(LOCAL, {}))), // event id -> "maybe" | "going"
    people: new Map(),   // event id -> [{ user_id, name, handle, status }]
    counts: new Map(),   // event id -> { going, maybe }
    out: new Set(),      // people you've added
    in: new Set(),       // people who've added you
    names: new Map(),    // user id -> { user_id, handle, display_name, visibility }
    social: Boolean(sb), // false when the database doesn't have these tables yet
    ready: false,
    venues: new Set(S.store.get(VENUES, [])), // followed venue slugs
    venueSync: false,    // true when followed venues are saved to the account
    directory: null,     // the venue directory, for matching a show's venue name
    blocked: new Map(),  // people you've blocked: user id -> { user_id, handle, display_name }
    safety: false,       // true when blocking is set up (migration 014)
    hidden: false,       // true when an admin has hidden your profile
    invite: null,        // { handle, eventId, user_id, name, done } from an invite link
  };
  let find = () => null;
  const listeners = new Set();
  const emit = () => listeners.forEach((f) => { try { f(); } catch (err) { console.error(err); } });
  const since = () => new Date(Date.now() - 6 * 3600e3).toISOString();

  function saveLocal() { S.store.set(LOCAL, Object.fromEntries(st.mine)); }
  const isFriend = (id) => st.out.has(id) && st.in.has(id);

  // ---------- loading ----------
  async function loadMine() {
    if (!st.user) return;
    const { data, error } = await sb.from("rsvps").select("event_id,status").eq("user_id", st.user.id);
    if (!error) st.mine = new Map((data || []).map((r) => [String(r.event_id), r.status]));
  }

  async function loadSocial() {
    if (!sb || !st.social) return;
    const [counts, rows] = await Promise.all([
      sb.rpc("rsvp_counts", { since: since() }),
      sb.from("rsvps").select("event_id,status,user_id,profiles(handle,display_name,visibility),events!inner(starts_at)")
        .gte("events.starts_at", since()).limit(5000),
    ]);
    if (counts.error && rows.error) { st.social = false; return; } // migration 003 not run yet
    st.counts = new Map((counts.data || []).map((r) => [String(r.event_id), { going: r.going, maybe: r.maybe }]));
    st.people = new Map();
    for (const r of rows.data || []) {
      if (!r.profiles || (st.user && r.user_id === st.user.id)) continue;
      const k = String(r.event_id);
      if (!st.people.has(k)) st.people.set(k, []);
      st.people.get(k).push({ user_id: r.user_id, name: r.profiles.display_name, handle: r.profiles.handle, status: r.status, public: r.profiles.visibility === "public" });
    }
  }

  async function loadFollows() {
    st.out = new Set(); st.in = new Set();
    if (!st.user) return;
    const me = st.user.id;
    const { data } = await sb.from("follows").select("follower,followee");
    for (const f of data || []) {
      if (f.follower === me) st.out.add(f.followee);
      if (f.followee === me) st.in.add(f.follower);
    }
    const ids = [...new Set([...st.out, ...st.in])];
    if (ids.length) {
      const { data: ps } = await sb.from("profiles").select("user_id,handle,display_name,visibility").in("user_id", ids);
      for (const p of ps || []) st.names.set(p.user_id, p);
    }
  }

  // ---------- blocked people ----------
  async function loadSafety() {
    st.blocked = new Map(); st.safety = false; st.hidden = false;
    if (!st.user) return;
    const [blocks, hidden] = await Promise.all([
      sb.rpc("my_blocks"),
      sb.from("hidden_people").select("user_id").eq("user_id", st.user.id).maybeSingle(),
    ]);
    if (blocks.error) return;
    st.safety = true;
    st.blocked = new Map((blocks.data || []).map((p) => [p.user_id, p]));
    st.hidden = Boolean(hidden.data);
  }
  // The database ends the friendship and hides each person from the other (migration 014)
  async function block(uid) {
    const { error } = await sb.from("blocks").insert({ blocker: st.user.id, blocked: uid });
    if (error && error.code !== "23505") { toast("That didn't go through. Try again."); return false; }
    await afterBlocking();
    return true;
  }
  async function unblock(uid) {
    const { error } = await sb.from("blocks").delete().eq("blocker", st.user.id).eq("blocked", uid);
    if (error) { toast("That didn't go through. Try again."); return false; }
    await afterBlocking();
    return true;
  }
  async function afterBlocking() {
    await loadSafety(); await loadFollows(); await loadSocial();
    if (st.invite && st.blocked.has(st.invite.user_id)) st.invite = null;
    refreshAll(); emit();
  }

  // ---------- followed venues ----------
  // Follows made before signing in move to the account. If the table isn't there yet they stay in the browser.
  async function loadVenueFollows() {
    st.venueSync = false;
    const local = S.store.get(VENUES, []);
    const got = await sb.from("venue_follows").select("venue_slug").eq("user_id", st.user.id);
    if (got.error) { st.venues = new Set(local); return; }
    const saved = new Set((got.data || []).map((r) => r.venue_slug));
    const extra = local.filter((slug) => !saved.has(slug));
    if (extra.length) {
      const { error } = await sb.from("venue_follows").insert(extra.map((venue_slug) => ({ user_id: st.user.id, venue_slug })));
      if (error) { st.venues = new Set([...saved, ...local]); return; }
      extra.forEach((slug) => saved.add(slug));
    }
    st.venueSync = true;
    st.venues = saved;
    S.store.remove(VENUES);
  }

  function venueButton(slug) {
    const v = st.directory?.bySlug.get(slug);
    if (!v) return "";
    const on = st.venues.has(slug);
    return `<button type="button" class="btn follow" data-venue="${esc(slug)}" aria-pressed="${on}" aria-label="${on ? "Unfollow" : "Follow"} ${esc(v.name)}">${on ? "Following venue" : "Follow venue"}</button>`;
  }
  function refreshVenues() {
    document.querySelectorAll("[data-venue]").forEach((b) => {
      const on = st.venues.has(b.dataset.venue);
      const name = st.directory?.bySlug.get(b.dataset.venue)?.name || "venue";
      b.setAttribute("aria-pressed", String(on));
      b.setAttribute("aria-label", `${on ? "Unfollow" : "Follow"} ${name}`);
      b.textContent = on ? "Following venue" : "Follow venue";
    });
    document.querySelectorAll("[data-venue-slot]").forEach((el) => {
      if (!el.firstElementChild) el.innerHTML = venueButton(el.dataset.venueSlot);
    });
  }
  async function toggleVenue(slug) {
    const on = !st.venues.has(slug);
    const apply = (yes) => { if (yes) st.venues.add(slug); else st.venues.delete(slug); refreshVenues(); emit(); };
    apply(on);
    if (st.user && st.profile && st.venueSync) {
      const { error } = on
        ? await sb.from("venue_follows").insert({ user_id: st.user.id, venue_slug: slug })
        : await sb.from("venue_follows").delete().eq("user_id", st.user.id).eq("venue_slug", slug);
      if (error && error.code !== "23505") { apply(!on); toast("That didn't save. Check your connection and try again."); }
    } else {
      S.store.set(VENUES, [...st.venues]);
    }
  }
  // Whether a show is at a followed venue, whichever of the venue's names it is listed under
  function atFollowed(e) {
    const v = st.directory?.find(e.venue_name);
    return Boolean(v && st.venues.has(v.slug));
  }

  // ---------- invites (?invite=handle on a show) ----------
  function inviteShowId() {
    const m = location.pathname.match(/\/show\/([A-Za-z0-9-]+)\.html$/) || location.hash.match(/^#show-([A-Za-z0-9-]+)$/);
    return m ? m[1] : null;
  }
  async function loadInvite(handle, eventId) {
    if (!sb || !st.social || !eventId || !/^[a-z0-9_]{3,24}$/.test(handle || "")) return;
    const { data } = await sb.rpc("profile_by_handle", { h: handle });
    const p = data && data[0];
    if (p && !st.blocked.has(p.user_id)) st.invite = { handle: p.handle, eventId, user_id: p.user_id, name: p.display_name, done: false };
  }

  function inviteBox(id, cancelled) {
    const v = st.invite;
    if (!v || v.eventId !== id || cancelled || (st.user && st.user.id === v.user_id)) return "";
    const name = esc(v.name), first = esc(v.name.split(" ")[0]);
    if (v.done) {
      const next = !st.user ? `<a href="me.html">Sign in on this device</a> to send ${first} a friend request.`
        : isFriend(v.user_id) ? `You and ${first} are friends.`
        : st.out.has(v.user_id) ? `${first} has your friend request.`
        : `The friend request didn't send. <a href="?u=${encodeURIComponent(v.handle)}" data-profile="${esc(v.handle)}">Add ${first} here</a>.`;
      return `<div class="invite-box" role="status"><strong>You're going.</strong> ${next}</div>`;
    }
    const what = !st.user ? `Tap to mark Going, then sign in to send ${first} a friend request.`
      : isFriend(v.user_id) || st.out.has(v.user_id) ? "Tap to mark yourself Going."
      : `This marks you Going and sends ${first} a friend request.`;
    return `<div class="invite-box"><p><strong><a href="?u=${encodeURIComponent(v.handle)}" data-profile="${esc(v.handle)}">${name}</a></strong> invited you to this show.</p>
      <button type="button" class="btn primary" data-accept-invite>I'm going</button><p class="plans-hint">${what}</p></div>`;
  }

  async function acceptInvite() {
    const v = st.invite;
    if (!v || v.done) return;
    if (status(v.eventId) !== "going") await set(v.eventId, "going");
    if (status(v.eventId) !== "going") return; // it didn't save
    if (st.user && st.profile) {
      if (!st.out.has(v.user_id)) await follow(v.user_id);
    } else if (!st.user) {
      S.store.set(PENDING_FRIEND, v.handle); // sent once they sign in
    }
    v.done = true;
    refresh(v.eventId);
  }

  async function invite(id) {
    const e = find(id);
    if (!e) return;
    if (!st.user || !st.profile) {
      toast("Sign in to invite friends.", { label: "Sign in", run: openYou });
      return;
    }
    const url = new URL(window.SLCShare ? await window.SLCShare.showUrl(e) : `./#show-${encodeURIComponent(id)}`, document.baseURI);
    url.searchParams.set("invite", st.profile.handle);
    const data = { title: `Come to ${e.title}`, text: `Come with me to ${e.title} at ${e.venue_name}, ${S.fmtLong(e.starts_at)}.`, url: url.href };
    try {
      if (navigator.share) { await navigator.share(data); return; }
      await navigator.clipboard.writeText(url.href);
      toast("Invite link copied.");
    } catch (err) {
      if (err && err.name === "AbortError") return;
      prompt("Copy your invite link", url.href);
    }
  }

  function nameFromEmail(email) {
    const local = String(email || "").split("@")[0];
    const words = local.replace(/[._+-]+/g, " ").replace(/\d+/g, " ").trim().split(/\s+/).filter(Boolean);
    return words.map((w) => w[0].toUpperCase() + w.slice(1)).join(" ").slice(0, 40) || "Music fan";
  }

  async function ensureProfile() {
    const u = st.user;
    const got = await sb.from("profiles").select("user_id,handle,display_name,visibility").eq("user_id", u.id).maybeSingle();
    if (got.error) { st.social = false; return; }
    let p = got.data;
    if (!p) {
      let base = String(u.email || "").split("@")[0].toLowerCase().replace(/[^a-z0-9_]/g, "").slice(0, 18);
      if (base.length < 3) base = `fan${base}`.slice(0, 18);
      for (let i = 0; i < 6 && !p; i++) {
        const handle = i ? `${base}${Math.floor(100 + Math.random() * 900)}` : base;
        const r = await sb.from("profiles").insert({ user_id: u.id, handle, display_name: nameFromEmail(u.email) })
          .select("user_id,handle,display_name,visibility").single();
        if (!r.error) p = r.data;
        else if (r.error.code !== "23505") break; // only retry when the handle is taken
      }
    }
    st.profile = p || null;
  }

  // Plans made before signing in move to the account; the account wins where both have a show.
  async function syncLocal() {
    const local = S.store.get(LOCAL, {});
    const rows = Object.entries(local).filter(([id]) => /^[0-9a-f-]{36}$/i.test(id))
      .map(([event_id, status]) => ({ user_id: st.user.id, event_id, status }));
    if (rows.length) {
      const { error } = await sb.from("rsvps").upsert(rows, { onConflict: "user_id,event_id", ignoreDuplicates: true });
      if (error) return;
    }
    S.store.remove(LOCAL);
  }

  // Send plans made offline once the connection is back.
  async function flushQueue() {
    if (!st.user || !st.profile) return;
    const queue = S.store.get(QUEUE, {});
    const ids = Object.keys(queue);
    if (!ids.length) return;
    for (const id of ids) {
      const status = queue[id];
      const { error } = status
        ? await sb.from("rsvps").upsert({ user_id: st.user.id, event_id: id, status }, { onConflict: "user_id,event_id" })
        : await sb.from("rsvps").delete().eq("user_id", st.user.id).eq("event_id", id);
      if (error) return; // still offline or failing: try again later
      delete queue[id];
      S.store.set(QUEUE, queue);
    }
    S.store.remove(QUEUE);
  }
  window.addEventListener("online", () => { flushQueue().catch(() => null); });

  async function setUser(user) {
    st.user = user || null;
    st.profile = null;
    if (st.user && sb) {
      await ensureProfile();
      if (st.profile) {
        await syncLocal();
        await flushQueue().catch(() => null);
        await loadMine();
        await loadFollows();
        await loadSafety();
        await loadVenueFollows();
        const pending = S.store.get(PENDING_FRIEND, null);
        if (pending) { S.store.remove(PENDING_FRIEND); await addFriendByHandle(pending); }
      }
    } else {
      st.mine = new Map(Object.entries(S.store.get(LOCAL, {})));
      st.out = new Set(); st.in = new Set();
      st.blocked = new Map(); st.safety = false; st.hidden = false;
      st.venueSync = false;
      st.venues = new Set(S.store.get(VENUES, []));
    }
    await loadSocial();
  }

  async function start(opts = {}) {
    if (opts.find) find = opts.find;
    // Read before anything changes the address
    const invitedBy = window.SLC_INVITE || new URLSearchParams(location.search).get("invite");
    const invitedTo = inviteShowId();
    st.directory = await S.loadVenueDirectory();
    if (sb) {
      try {
        const { data: { session } } = await sb.auth.getSession();
        await setUser(session?.user);
      } catch (err) { console.error(err); }
      sb.auth.onAuthStateChange((event, session) => {
        const id = session?.user?.id || null;
        if ((event === "SIGNED_IN" || event === "SIGNED_OUT") && id !== (st.user?.id || null)) {
          setUser(session?.user).then(() => { refreshAll(); refreshVenues(); emit(); });
        }
      });
    }
    if (invitedBy) await loadInvite(invitedBy, invitedTo).catch((err) => console.error(err));
    st.ready = true;
    refreshAll();
    refreshVenues();
    emit();
    // An invitation sits below the bill, so bring it into view
    if (st.invite) document.querySelector(".invite-box")?.scrollIntoView({ block: "center" });
    const h = window.SLC_PROFILE || new URLSearchParams(location.search).get("u");
    if (h) openProfile(h);
  }

  // ---------- your plans ----------
  function status(id) { return st.mine.get(String(id)) || null; }

  function bump(id, s, n) {
    if (!s) return;
    const c = st.counts.get(id) || { going: 0, maybe: 0 };
    c[s] = Math.max(0, (c[s] || 0) + n);
    st.counts.set(id, c);
  }

  async function set(id, wanted) {
    id = String(id);
    const prev = st.mine.get(id) || null;
    const next = prev === wanted ? null : wanted;
    const apply = (from, to) => {
      if (to) st.mine.set(id, to); else st.mine.delete(id);
      bump(id, from, -1); bump(id, to, 1);
      refresh(id); emit();
    };
    apply(prev, next);
    if (next === "going" && window.SLCShare && find(id)) {
      toast("You're going.", { label: "Share it", run: () => window.SLCShare.show(find(id), "going") });
    }
    if (st.user && st.profile) {
      const q = next
        ? sb.from("rsvps").upsert({ user_id: st.user.id, event_id: id, status: next }, { onConflict: "user_id,event_id" })
        : sb.from("rsvps").delete().eq("user_id", st.user.id).eq("event_id", id);
      const { error } = await q;
      if (error && navigator.onLine === false) {
        const queue = S.store.get(QUEUE, {});
        queue[id] = next;
        S.store.set(QUEUE, queue);
        toast("Saved on this phone. It will sync when you're back online.");
      } else if (error) { apply(next, prev); toast("That didn't save. Check your connection and try again."); }
    } else {
      saveLocal();
    }
  }

  // ---------- markup ----------
  function nameList(names) {
    if (names.length === 1) return names[0];
    return `${names.slice(0, -1).join(", ")} and ${names[names.length - 1]}`;
  }
  function personLink(p) {
    return `<a href="?u=${encodeURIComponent(p.handle)}" data-profile="${esc(p.handle)}">${esc(p.name)}</a>`;
  }
  function visiblePeople(id) {
    const list = (st.people.get(id) || []).slice();
    list.sort((a, b) => Number(isFriend(b.user_id)) - Number(isFriend(a.user_id)) || a.name.localeCompare(b.name));
    return list;
  }

  // One line for a card: who you know that's going, then the totals
  function socialLine(id) {
    const ppl = visiblePeople(id);
    const going = ppl.filter((p) => p.status === "going");
    const maybe = ppl.filter((p) => p.status === "maybe");
    const c = st.counts.get(id) || { going: 0, maybe: 0 };
    const bits = [];
    if (going.length) {
      const shown = going.slice(0, 2).map(personLink);
      const more = going.length - shown.length;
      bits.push(`<span class="who">${more ? `${shown.join(", ")} and ${more} more` : nameList(shown)} going</span>`);
    } else if (maybe.length) {
      bits.push(`<span class="who">${nameList(maybe.slice(0, 2).map(personLink))}${maybe.length > 2 ? ` and ${maybe.length - 2} more` : ""} interested</span>`);
    }
    // Totals only say something once someone besides you has picked the show
    const mine = status(id);
    const othersPicked = (c.going || 0) + (c.maybe || 0) - (mine ? 1 : 0) > 0;
    const tally = othersPicked ? [c.going ? `${c.going} going` : "", c.maybe ? `${c.maybe} maybe` : ""].filter(Boolean).join(" · ") : "";
    if (tally) bits.push(`<span class="tally">${tally}</span>`);
    return bits.length ? `<div class="plans-social">${bits.join("")}</div>` : "";
  }

  function buttons(e, id, mine) {
    const b = (s, label) => `<button type="button" class="rsvp rsvp-${s}" data-rsvp="${s}" data-id="${esc(id)}" aria-pressed="${mine === s}">${label}</button>`;
    return `<div class="rsvp-pair" role="group" aria-label="Your plans for ${esc(e.title)}">${b("maybe", "Maybe")}${b("going", "Going")}</div>`;
  }

  // kind: "card" for list and week cards, "detail" for the show view
  function html(e, kind = "card") {
    const id = String(e.id);
    const mine = status(id);
    const cancelled = e.status === "cancelled";
    let inner = "";
    if (kind === "detail") inner = detailInner(e, id, mine, cancelled);
    else inner = `${cancelled && !mine ? "" : buttons(e, id, mine)}${socialLine(id)}`;
    return `<div class="plans plans-${kind}" data-plans="${esc(id)}" data-kind="${kind}">${inner}</div>`;
  }

  function detailInner(e, id, mine, cancelled) {
    const ppl = visiblePeople(id);
    const c = st.counts.get(id) || { going: 0, maybe: 0 };
    const group = (s, label) => {
      const named = ppl.filter((p) => p.status === s);
      const total = Math.max(c[s] || 0, named.length + (mine === s ? 1 : 0));
      const others = total - named.length - (mine === s ? 1 : 0);
      if (!total) return "";
      const parts = [...(mine === s ? ["You"] : []), ...named.map(personLink)];
      if (others > 0) parts.push(parts.length ? `${others} other${others === 1 ? "" : "s"}` : `${others} ${others === 1 ? "person" : "people"}`);
      return `<p class="plans-group"><span class="plans-k">${label} · ${total}</span> ${nameList(parts)}</p>`;
    };
    const hint = !st.user && sb && st.social
      ? `<p class="plans-hint">Saved in this browser. <a href="me.html">Sign in under My Plans</a> to keep plans on every device and share them with friends.</p>`
      : st.profile ? `<p class="plans-hint">${visibilityNote()} <a href="me.html">Change</a></p>` : "";
    const v = st.directory?.find(e.venue_name);
    const over = Date.parse(e.starts_at) < Date.now() - 6 * 3600e3;
    const extras = [
      !cancelled && !over && sb && st.social ? `<button type="button" class="btn" data-invite="${esc(id)}">Invite a friend</button>` : "",
      v ? venueButton(v.slug) : "",
    ].join("");
    return `${inviteBox(id, cancelled || over)}<h3 class="sd-label">Your plans</h3>
      ${cancelled && !mine ? '<p class="plans-hint">This show was cancelled.</p>' : buttons(e, id, mine)}
      ${extras ? `<div class="plans-extras">${extras}</div>` : ""}
      ${group("going", "Going")}${group("maybe", "Maybe")}
      ${mine ? hint : ""}`;
  }

  function visibilityNote() {
    const v = st.profile?.visibility;
    return v === "public" ? "Anyone can see your plans." : v === "private" ? "Only you can see your plans." : "Your friends can see your plans.";
  }

  // Redraw every place a show's plans appear, keeping focus on the button that was pressed
  function refresh(id) {
    const active = document.activeElement;
    const refocus = active?.dataset?.rsvp && active.dataset.id === id ? active.dataset.rsvp : null;
    document.querySelectorAll(`[data-plans="${CSS.escape(id)}"]`).forEach((el) => {
      const e = find(id);
      if (!e) return;
      const wasActive = el.contains(active);
      const tmp = document.createElement("div");
      tmp.innerHTML = html(e, el.dataset.kind);
      const fresh = tmp.firstElementChild;
      el.replaceWith(fresh);
      if (wasActive && refocus) fresh.querySelector(`[data-rsvp="${refocus}"]`)?.focus();
    });
    const mine = status(id);
    document.querySelectorAll(`[data-card="${CSS.escape(id)}"]`).forEach((c) => {
      c.classList.toggle("is-going", mine === "going");
      c.classList.toggle("is-maybe", mine === "maybe");
    });
  }
  function refreshAll() {
    const ids = new Set([...document.querySelectorAll("[data-plans]")].map((el) => el.dataset.plans));
    ids.forEach(refresh);
  }
  function cardClass(e) {
    const s = status(e.id);
    return s === "going" ? " is-going" : s === "maybe" ? " is-maybe" : "";
  }

  document.addEventListener("click", (ev) => {
    const b = ev.target.closest("[data-rsvp]");
    if (b) { ev.preventDefault(); ev.stopPropagation(); set(b.dataset.id, b.dataset.rsvp); return; }
    const follower = ev.target.closest("[data-venue]");
    if (follower) { ev.preventDefault(); ev.stopPropagation(); toggleVenue(follower.dataset.venue); return; }
    const inviter = ev.target.closest("[data-invite]");
    if (inviter) { ev.preventDefault(); invite(inviter.dataset.invite); return; }
    if (ev.target.closest("[data-accept-invite]")) { ev.preventDefault(); acceptInvite(); return; }
    const p = ev.target.closest("[data-profile]");
    if (p && !ev.metaKey && !ev.ctrlKey) { ev.preventDefault(); openProfile(p.dataset.profile); }
  }, true);

  // ---------- account ----------
  async function signIn(email) {
    if (!sb) return { error: { message: "Sign-in needs the database." } };
    const back = new URL("me.html", document.baseURI);
    return sb.auth.signInWithOtp({ email, options: { emailRedirectTo: back.href } });
  }
  const verifyCode = (email, token) => sb.auth.verifyOtp({ email, token, type: "email" });
  async function signOut() { if (sb) await sb.auth.signOut(); }

  async function saveProfile(fields) {
    const clean = {
      display_name: String(fields.display_name || "").trim().slice(0, 40),
      handle: String(fields.handle || "").trim().toLowerCase().replace(/^@/, ""),
      visibility: fields.visibility,
    };
    if (!clean.display_name) return { error: "Add a name." };
    if (!/^[a-z0-9_]{3,24}$/.test(clean.handle)) return { error: "Handles are 3 to 24 letters, numbers or underscores." };
    const { data, error } = await sb.from("profiles").update(clean).eq("user_id", st.user.id)
      .select("user_id,handle,display_name,visibility").single();
    if (error) return { error: error.code === "23505" ? "Someone already has that handle." : error.message };
    st.profile = data;
    await loadSocial();
    refreshAll(); emit();
    return { ok: true };
  }

  function shareUrl(handle = st.profile?.handle) {
    const u = new URL("me.html", document.baseURI);
    u.searchParams.set("u", handle);
    return u.href;
  }

  async function follow(uid) {
    const { error } = await sb.from("follows").insert({ follower: st.user.id, followee: uid });
    if (error && error.code !== "23505") { toast("That didn't go through. Try again."); return; }
    await loadFollows(); await loadSocial(); refreshAll(); emit();
  }
  async function unfriend(uid) {
    await sb.from("follows").delete().eq("follower", st.user.id).eq("followee", uid);
    await sb.from("follows").delete().eq("follower", uid).eq("followee", st.user.id);
    await loadFollows(); await loadSocial(); refreshAll(); emit();
  }
  async function addFriendByHandle(handle) {
    const { data } = await sb.rpc("profile_by_handle", { h: handle });
    const p = data && data[0];
    if (p && p.user_id !== st.user.id) await sb.from("follows").insert({ follower: st.user.id, followee: p.user_id });
    await loadFollows();
  }

  function friends() {
    const by = (ids) => [...ids].map((id) => st.names.get(id)).filter(Boolean)
      .sort((a, b) => a.display_name.localeCompare(b.display_name));
    return {
      friends: by([...st.out].filter((id) => st.in.has(id))),
      requests: by([...st.in].filter((id) => !st.out.has(id))),
      waiting: by([...st.out].filter((id) => !st.in.has(id))),
      blocked: [...st.blocked.values()],
    };
  }

  // ---------- someone's page (?u=handle) ----------
  let dlg;
  function dialog() {
    if (dlg) return dlg;
    dlg = document.createElement("dialog");
    dlg.className = "show-dialog people-dialog";
    dlg.setAttribute("aria-labelledby", "pd-title");
    document.body.appendChild(dlg);
    dlg.addEventListener("click", (ev) => { if (ev.target === dlg) dlg.close(); });
    return dlg;
  }

  async function openProfile(handle) {
    const d = dialog();
    d.innerHTML = `<form method="dialog" class="sd-close-row"><button class="sd-close" aria-label="Close">×</button></form><div class="pd"><p class="plans-hint">Loading…</p></div>`;
    if (!d.open) d.showModal();
    await renderProfile(handle);
  }

  async function renderProfile(handle) {
    const d = dialog();
    const body = d.querySelector(".pd");
    if (!sb || !st.social) { body.innerHTML = `<p class="plans-hint">Profiles aren't switched on for this site yet.</p>`; return; }
    const { data } = await sb.rpc("profile_by_handle", { h: handle });
    const p = data && data[0];
    if (!p) { body.innerHTML = `<h2 class="pd-name" id="pd-title">Not found</h2><p class="plans-hint">No one on Music in SLC goes by @${esc(handle)}.</p>`; return; }
    const me = st.user && st.user.id === p.user_id;
    if (st.blocked.has(p.user_id)) {
      body.innerHTML = `<p class="sd-when">@${esc(p.handle)}</p>
        <h2 class="pd-name" id="pd-title">${esc(p.display_name)}</h2>
        <p class="plans-hint">You blocked ${esc(p.display_name)}. While you're both signed in, you don't see each other's name, plans or page.</p>
        <div class="pd-actions"><button class="btn" type="button" data-unblock>Unblock</button></div>${safetyHtml(p)}`;
      body.querySelector("[data-unblock]").onclick = async (ev) => {
        ev.currentTarget.disabled = true;
        await unblock(p.user_id);
        await renderProfile(handle);
      };
      wireSafety(body, p, handle);
      return;
    }
    const canSee = me || p.visibility === "public" || (p.visibility === "friends" && isFriend(p.user_id));
    let plans = [];
    if (canSee) {
      const { data: rows } = await sb.from("rsvps").select("event_id,status,events!inner(starts_at)")
        .eq("user_id", p.user_id).gte("events.starts_at", since());
      plans = (rows || []).map((r) => ({ e: find(String(r.event_id)), status: r.status })).filter((x) => x.e)
        .sort((a, b) => a.e.starts_at.localeCompare(b.e.starts_at));
    }
    const row = ({ e }) => `<li><a href="#show-${esc(e.id)}" data-show="${esc(e.id)}">
        <span class="pd-date">${esc(S.fmtDow(e.starts_at))} ${esc(S.fmtMon(e.starts_at))} ${esc(S.fmtNum(e.starts_at))}</span>
        <span class="pd-show">${esc(e.title)}</span><span class="pd-venue">${esc(e.venue_name)}</span></a></li>`;
    const list = (s, label) => {
      const items = plans.filter((x) => x.status === s);
      return items.length ? `<h3 class="sd-label">${label}</h3><ul class="pd-list">${items.map(row).join("")}</ul>` : "";
    };
    const first = p.display_name.split(" ")[0];
    let note = "";
    if (!canSee) {
      note = p.visibility === "private"
        ? `<p class="plans-hint">${esc(first)} keeps plans private.</p>`
        : `<p class="plans-hint">${esc(first)} shares plans with friends. Once you've both added each other, you'll see where ${esc(first)} is headed.</p>`;
    } else if (!plans.length) {
      note = `<p class="plans-hint">${me ? "You haven't" : `${esc(first)} hasn't`} marked any upcoming shows yet.</p>`;
    }
    body.innerHTML = `<p class="sd-when">@${esc(p.handle)}</p>
      <h2 class="pd-name" id="pd-title">${esc(p.display_name)}</h2>
      <div class="pd-actions">${friendButton(p, me)}</div>
      ${note}${list("going", "Going")}${list("maybe", "Maybe")}${me ? "" : safetyHtml(p)}`;
    if (!me) wireSafety(body, p, handle);
    body.querySelector("[data-friend]")?.addEventListener("click", async (ev) => {
      const act = ev.currentTarget.dataset.friend;
      ev.currentTarget.disabled = true;
      if (act === "add") await follow(p.user_id);
      else if (act === "remove") await unfriend(p.user_id);
      else if (act === "signin") {
        S.store.set(PENDING_FRIEND, p.handle);
        dialog().close();
        openYou();
        return;
      } else if (act === "share") { await shareLink(ev.currentTarget); ev.currentTarget.disabled = false; return; }
      await renderProfile(handle);
    });
  }

  // ---------- reporting and blocking ----------
  const PERSON_REASONS = [["name", "Offensive name or handle"], ["harassment", "Harassment or threats"],
    ["impersonation", "Pretending to be someone else"], ["spam", "Spam or a fake account"],
    ["child_safety", "Puts a child at risk"], ["other", "Something else"]];

  function safetyHtml(p) {
    const name = esc(p.display_name);
    const canBlock = st.safety && !st.blocked.has(p.user_id);
    return `<div class="pd-safety">
      <div class="pd-safety-row"><button type="button" class="linkish" data-open="report" aria-expanded="false">Report ${name}</button>
        ${canBlock ? `<button type="button" class="linkish" data-open="block" aria-expanded="false">Block ${name}</button>` : ""}</div>
      <form class="report-panel" data-panel="report" hidden>
        <fieldset><legend>What's wrong?</legend>${PERSON_REASONS.map(([v, label]) =>
          `<label><input type="radio" name="reason" value="${v}"> ${label}</label>`).join("")}</fieldset>
        <label class="report-note">Details <span class="opt">(optional)</span><input name="note" type="text" maxlength="500" autocomplete="off"></label>
        <p class="plans-hint">We review every report. ${name} isn't told who sent it. If someone is in danger, call 911.</p>
        <button type="submit" class="btn">Send report</button>
        <p class="report-msg" role="status"></p>
      </form>
      ${canBlock ? `<div class="report-panel" data-panel="block" hidden>
        <p class="plans-hint">While you're both signed in, you won't see each other's name, plans or page, and any friendship ends. ${name} isn't told. Plans set to Everyone can still be seen by anyone who is signed out.</p>
        <button type="button" class="btn danger" data-block>Block ${name}</button></div>` : ""}
    </div>`;
  }

  function wireSafety(body, p, handle) {
    const box = body.querySelector(".pd-safety");
    const openers = [...box.querySelectorAll("[data-open]")];
    openers.forEach((b) => { b.onclick = () => {
      const opening = b.getAttribute("aria-expanded") !== "true";
      openers.forEach((o) => {
        const on = o === b && opening;
        o.setAttribute("aria-expanded", String(on));
        const panel = box.querySelector(`[data-panel="${o.dataset.open}"]`);
        if (panel) panel.hidden = !on;
      });
      if (opening) box.querySelector(`[data-panel="${b.dataset.open}"]`)?.scrollIntoView({ block: "nearest" });
    }; });
    const form = box.querySelector("form");
    form.onsubmit = async (ev) => {
      ev.preventDefault();
      const f = new FormData(form), msg = form.querySelector(".report-msg"), send = form.querySelector("[type=submit]");
      if (!f.get("reason")) { msg.textContent = "Pick what's wrong."; return; }
      send.disabled = true;
      msg.textContent = "Sending…";
      const { error } = await sb.rpc("report_person", { p_handle: p.handle, p_reason: f.get("reason"), p_note: String(f.get("note") || "").trim() || null });
      if (error) {
        send.disabled = false;
        msg.textContent = `That didn't send. Try again, or email ${S.cfg.inboxAddress || "musicinslc@gmail.com"}.`;
        return;
      }
      form.outerHTML = `<p class="report-done" role="status">Thanks. We'll review this.</p>`;
      box.querySelector('[data-open="report"]').hidden = true;
    };
    box.querySelector("[data-block]")?.addEventListener("click", async (ev) => {
      ev.currentTarget.disabled = true;
      await block(p.user_id);
      await renderProfile(handle);
    });
  }

  function friendButton(p, me) {
    if (me) return `<button class="btn" type="button" data-friend="share">Share my page</button>`;
    if (!st.user) return `<button class="btn primary" type="button" data-friend="signin">Sign in to add ${esc(p.display_name.split(" ")[0])}</button>`;
    if (!st.profile) return "";
    const o = st.out.has(p.user_id), i = st.in.has(p.user_id);
    if (o && i) return `<span class="pd-status">Friends</span><button class="btn ghost" type="button" data-friend="remove">Remove friend</button>`;
    if (o) return `<span class="pd-status">Request sent</span><button class="btn ghost" type="button" data-friend="remove">Cancel</button>`;
    if (i) return `<button class="btn primary" type="button" data-friend="add">Add back</button><span class="pd-status">Added you</span>`;
    return `<button class="btn primary" type="button" data-friend="add">Add friend</button>`;
  }

  async function shareLink(button, handle) {
    const url = shareUrl(handle);
    const data = { title: `${st.profile?.display_name || "My"} on Music in SLC`, text: "See which shows I'm going to", url };
    try {
      if (navigator.share) { await navigator.share(data); return; }
      await navigator.clipboard.writeText(url);
      flash(button, "Link copied");
    } catch (err) {
      if (err && err.name === "AbortError") return;
      prompt("Copy your link", url);
    }
  }
  function flash(button, text) {
    if (!button) return;
    const was = button.textContent;
    button.textContent = text;
    setTimeout(() => { button.textContent = was; }, 1600);
  }

  // Signing in happens on the Me page
  function openYou() {
    if (window.SLCYou) window.SLCYou.focusSignIn();
    else location.href = "me.html";
  }

  let toastEl;
  function toast(msg, action) {
    toastEl ||= Object.assign(document.createElement("div"), { className: "toast", role: "status" });
    if (!toastEl.isConnected) document.body.appendChild(toastEl);
    toastEl.textContent = msg;
    if (action) {
      const b = Object.assign(document.createElement("button"), { type: "button", className: "toast-act", textContent: action.label });
      b.onclick = () => { toastEl.hidden = true; action.run(); };
      toastEl.append(" ", b);
    }
    toastEl.hidden = false;
    clearTimeout(toast.t);
    toast.t = setTimeout(() => { toastEl.hidden = true; }, action ? 6000 : 4000);
  }

  window.SLCPlans = {
    start, html, status, set, cardClass, refreshAll, venueButton, refreshVenues, toggleVenue, atFollowed,
    followedVenues: () => [...st.venues].map((slug) => st.directory?.bySlug.get(slug)).filter(Boolean)
      .sort((a, b) => a.name.localeCompare(b.name)),
    onChange: (f) => listeners.add(f),
    get hidden() { return st.hidden; },
    get user() { return st.user; }, get profile() { return st.profile; },
    get social() { return Boolean(sb) && st.social; }, get ready() { return st.ready; },
    // Upcoming shows your friends marked, soonest first: [{ e, people: [{ user_id, name, handle, status }] }]
    friendsShows: () => {
      const out = [];
      for (const [id, list] of st.people) {
        const e = find(id);
        const people = list.filter((p) => isFriend(p.user_id));
        if (e && people.length) out.push({ e, people });
      }
      return out.sort((a, b) => a.e.starts_at.localeCompare(b.e.starts_at));
    },
    // Upcoming shows anyone with public plans marked, soonest first: [{ e, people }]
    publicShows: () => {
      const out = [];
      for (const [id, list] of st.people) {
        const e = find(id);
        const people = list.filter((p) => p.public);
        if (e && people.length) out.push({ e, people });
      }
      return out.sort((a, b) => a.e.starts_at.localeCompare(b.e.starts_at));
    },
    friendCount: () => [...st.out].filter((id) => st.in.has(id)).length,
    mineCount: () => {
      const c = { going: 0, maybe: 0 };
      for (const [id, s] of st.mine) if (find(id)) c[s]++;
      return c;
    },
    signIn, verifyCode, signOut, saveProfile, shareUrl, shareLink, friends, follow, unfriend, unblock, openProfile, visibilityNote,
  };
})();
