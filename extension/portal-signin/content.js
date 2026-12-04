// Fills the email and the portal password into a supported job site's sign-up or sign-in form, so
// whoever drives the browser (you, or Claude in apply-job) never types or sees the password. It only
// fills boxes that are empty, never presses a button, and runs only on the sites in sites.js.
// A small note in the page's corner says what it did; the page's <html> carries the same state in
// data-jh-portal ("signup-filled", "signin-filled", "email-filled", "no-password").

/* global SITES */

(async () => {
  const site = SITES.find((s) => s.host.test(location.hostname) && (!s.path || s.path.test(location.pathname)));
  if (!site) return;

  const setValue = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set;
  const filled = new WeakSet();
  let creds = await load();

  async function load() {
    const { email, password } = await chrome.storage.local.get(["email", "password"]);
    return email && password ? { email, password } : null;
  }

  // React and Angular pages keep their own copy of a box's value: set it the way typing does.
  function fill(el, value) {
    if (el.value) return; // something is there already (you, or Chrome's autofill): leave it
    el.focus();
    setValue.call(el, value);
    el.dispatchEvent(new Event("input", { bubbles: true }));
    el.dispatchEvent(new Event("change", { bubbles: true }));
    el.blur();
  }

  function note(state, text) {
    document.documentElement.dataset.jhPortal = state;
    let box = document.getElementById("jh-portal-note");
    if (!box) {
      box = document.createElement("div");
      box.id = "jh-portal-note";
      box.setAttribute("role", "status");
      box.style.cssText = "position:fixed;left:12px;bottom:12px;z-index:2147483647;max-width:360px;" +
        "padding:8px 12px;border-radius:8px;font:13px/1.35 system-ui,sans-serif;color:#fff;" +
        "box-shadow:0 2px 8px rgba(0,0,0,.25);pointer-events:none";
      document.documentElement.appendChild(box);
    }
    box.style.background = state === "no-password" ? "#b45309" : "#047857";
    box.textContent = text;
  }

  function scan() {
    const form = site.find(document);
    if (!form) return;
    const fresh = [...form.email, ...form.password].filter((el) => !filled.has(el));
    if (!fresh.length) return;
    if (!creds) {
      note("no-password", "Jobhunter: no portal password saved yet. Set it in the extension's options.");
      return;
    }
    form.email.forEach((el) => fill(el, creds.email));
    form.password.forEach((el) => fill(el, creds.password));
    fresh.forEach((el) => filled.add(el));
    if (form.kind === "email") {
      note("email-filled", `Jobhunter filled the ${site.name} email step (the password comes on the next page).`);
      return;
    }
    const what = form.kind === "signup" ? "sign-up" : "sign-in";
    note(`${form.kind}-filled`, `Jobhunter filled the ${site.name} ${what} form (email and portal password).`);
  }

  let timer = null;
  const soon = () => { clearTimeout(timer); timer = setTimeout(scan, 300); };
  new MutationObserver(soon).observe(document.documentElement, { childList: true, subtree: true });
  chrome.storage.onChanged.addListener(async () => { creds = await load(); soon(); });
  scan();
})();
