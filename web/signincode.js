// Signing in by typing the code from the email. An emailed link opens the phone's browser, which signs in
// the browser and not the iPhone app, so the email carries both. Off until SLC_CONFIG.emailCode is true.
window.SLCSignInCode = {
  on: Boolean((window.SLC_CONFIG || {}).emailCode),
  // Shows the code box after an element. verify(code) resolves to { error }.
  show(after, verify) {
    document.getElementById("code-form")?.remove();
    const form = document.createElement("form");
    form.className = "you-inline";
    form.id = "code-form";
    form.innerHTML = `<label class="sr-only" for="signin-code">Code from the email</label>
      <input id="signin-code" type="text" required inputmode="numeric" autocomplete="one-time-code" placeholder="Code from the email">
      <button class="btn primary" type="submit">Sign in</button>
      <p class="notice err" role="alert" hidden></p>`;
    after.after(form);
    const input = form.querySelector("input"), button = form.querySelector("button"), note = form.querySelector(".notice");
    form.onsubmit = async (ev) => {
      ev.preventDefault();
      const code = input.value.replace(/\s/g, "");
      note.hidden = true;
      button.disabled = true;
      let error = !/^\d{6,10}$/.test(code);
      if (!error) ({ error } = await verify(code).catch((err) => ({ error: err })));
      button.disabled = false;
      if (!error) { form.remove(); return; }
      note.textContent = "That code didn't work. Check the newest email, or ask for another.";
      note.hidden = false;
      input.focus();
    };
    input.focus();
  },
};
