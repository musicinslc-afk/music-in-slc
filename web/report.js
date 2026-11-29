// "Report a problem" on a show: wrong time, canceled or sold out, with an optional short note.
// No name or email is asked for. Reports go to the admin page.
(function () {
  const S = window.SLC;
  const KINDS = [["wrong_time", "Wrong time"], ["cancelled", "Canceled"], ["sold_out", "Sold out"]];
  const sent = new Set(); // show ids already reported from this page

  function html(e) {
    const id = S.esc(e.id);
    if (sent.has(String(e.id))) return `<p class="report-done" role="status">Thanks. We'll check this show.</p>`;
    return `<div class="report" data-report="${id}">
      <button type="button" class="linkish" data-report-open aria-expanded="false">Report a problem</button>
      <div class="report-panel" hidden>
        <fieldset><legend>What's wrong?</legend>${KINDS.map(([v, label]) =>
          `<label><input type="radio" name="report-${id}" value="${v}"> ${label}</label>`).join("")}</fieldset>
        <label class="report-note">Details <span class="opt">(optional, no personal information)</span>
          <input type="text" maxlength="300" autocomplete="off"></label>
        <button type="button" class="btn" data-report-send>Send report</button>
        <p class="report-msg" aria-live="polite"></p>
      </div>
    </div>`;
  }

  async function send(box, button) {
    const msg = box.querySelector(".report-msg");
    const kind = box.querySelector("input[type=radio]:checked")?.value;
    if (!kind) { msg.textContent = "Pick what's wrong."; return; }
    const note = box.querySelector(".report-note input").value.trim() || null;
    const id = box.dataset.report;
    button.disabled = true;
    msg.textContent = "Sending…";
    if (S.live) {
      let ok = false;
      try {
        ok = (await S.rest("show_reports", { method: "POST", headers: { Prefer: "return=minimal" },
          body: JSON.stringify({ event_id: id, kind, note }) })).ok;
      } catch { ok = false; }
      if (!ok) {
        button.disabled = false;
        msg.textContent = `That didn't send. Try again, or email ${S.cfg.inboxAddress || "musicinslc@gmail.com"}.`;
        return;
      }
    }
    sent.add(String(id));
    box.outerHTML = `<p class="report-done" role="status">${S.live ? "Thanks. We'll check this show." : "This is the sample site, so nothing was sent."}</p>`;
  }

  document.addEventListener("click", (ev) => {
    const opener = ev.target.closest("[data-report-open]");
    if (opener) {
      const panel = opener.nextElementSibling;
      panel.hidden = !panel.hidden;
      opener.setAttribute("aria-expanded", String(!panel.hidden));
      return;
    }
    const button = ev.target.closest("[data-report-send]");
    if (button) send(button.closest("[data-report]"), button);
  });

  window.SLCReport = { html };
})();
