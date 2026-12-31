// Weekly email signup on the My Plans page. Calls subscribe_weekly_email() (migration 013), which only adds
// an address and never says whether it was already on the list.
(function () {
  const form = document.getElementById("email-form");
  if (!form || !(window.SLC_CONFIG || {}).weeklyEmail) return;
  const input = document.getElementById("email-addr");
  const msg = document.getElementById("email-msg");
  const cfg = window.SLC_CONFIG || {};
  const button = form.querySelector("button");

  function say(text, ok) {
    msg.textContent = text;
    msg.className = `notice ${ok ? "ok" : "err"}`;
    msg.hidden = false;
  }

  // Signed-in visitors get their address filled in
  const signedIn = document.getElementById("acct-email");
  if (signedIn && !input.value) {
    const fill = () => { if (!input.value && signedIn.textContent.includes("@")) input.value = signedIn.textContent.trim(); };
    new MutationObserver(fill).observe(signedIn, { childList: true, characterData: true, subtree: true });
    fill();
  }

  form.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const email = input.value.trim();
    if (!/^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$/.test(email)) {
      say("That doesn't look like an email address.", false);
      input.focus();
      return;
    }
    if (!cfg.supabaseUrl || !cfg.supabaseAnonKey) {
      say("Signup works on the live site, not in this preview.", false);
      return;
    }
    button.disabled = true;
    try {
      const res = await fetch(`${cfg.supabaseUrl}/rest/v1/rpc/subscribe_weekly_email`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          apikey: cfg.supabaseAnonKey,
          Authorization: `Bearer ${cfg.supabaseAnonKey}`,
        },
        body: JSON.stringify({ p_email: email, p_source: "me" }),
      });
      if (res.ok) {
        say("You're on the list. The first email comes on a Thursday.", true);
        form.reset();
        if (window.gtag) window.gtag("event", "email_signup", { source: "me" });
      } else if (res.status === 404) {
        say("Signup isn't open yet. Please check back soon.", false);
      } else {
        const body = await res.json().catch(() => ({}));
        say(body.message || "Something went wrong. Please try again.", false);
      }
    } catch {
      say("Couldn't reach the server. Check your connection and try again.", false);
    } finally {
      button.disabled = false;
    }
  });

  if (location.hash === "#weekly-email") {
    requestAnimationFrame(() => document.getElementById("weekly-email").scrollIntoView({ block: "start" }));
  }
})();
