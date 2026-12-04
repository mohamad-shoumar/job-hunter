// Which job sites the extension fills, and how it finds their sign-up and sign-in forms.
//
// To add a site: add its pattern to "matches" in manifest.json, then an entry below. `host` (and
// `path`, when the vendor's domain also hosts things that are not job applications) must both match
// before anything is filled. `find` gets the page and returns the form to fill, or null:
//   { kind: "signup" | "signin", email: [inputs], password: [inputs] }
// Most sites need no code of their own: `genericForm` finds any visible password box and the email or
// user name box next to it. Write a `find` only for a site the generic one gets wrong, as Workday's below.
// The emails the site sends after sign-up are the Python side's: PORTALS in src/jobhunter/portal.py.

/* exported SITES, isVisible, genericForm */

const HONEYPOT = /bee ?catcher|honey ?pot|robots? only|leave (this )?(field )?(blank|empty)|^website$|^url$/i;
const EMAIL_WORDS = /e-?mail|user ?name|user ?id|login ?(id|name)|sign-?in ?name/i;
const NOT_EMAIL = /phone|first ?name|last ?name|full ?name|company|website|url|code|search/i;
const SIGNUP_WORDS = /create (an |your )?account|register|sign ?up|new (user|account)|verify (new )?password|confirm password|re-?enter password/i;
// A sign-in box often says "not registered yet? click New user": a Forgot link marks it as sign-in.
const SIGNIN_WORDS = /forgot|reset (your )?password/i;
// An email-only first step ("Enter your email to see if you have a profile", iCIMS).
const EMAIL_STEP_WORDS = /sign ?in|log ?in|get started|enter your e-?mail|returning|create (an |your )?(account|profile)/i;

function isVisible(el) {
  if (!el || el.disabled || el.readOnly || el.type === "hidden") return false;
  const r = el.getBoundingClientRect();
  if (r.width < 4 || r.height < 4) return false;
  if (r.bottom < -50 || r.right < -50 || r.left > window.innerWidth + 50) return false; // parked off screen
  const s = getComputedStyle(el);
  if (s.visibility === "hidden" || s.display === "none" || Number(s.opacity) < 0.1) return false;
  return !el.closest('[aria-hidden="true"]');
}

function describe(el) {
  const label = el.id ? document.querySelector(`label[for="${CSS.escape(el.id)}"]`) : null;
  return [el.name, el.id, el.getAttribute("aria-label"), el.placeholder, el.autocomplete,
          el.getAttribute("data-automation-id"), label && label.innerText,
          el.closest("label") && el.closest("label").innerText].filter(Boolean).join(" ");
}

function isEmailBox(el) {
  if (!isVisible(el) || HONEYPOT.test(describe(el))) return false;
  if (el.type === "email" || ["email", "username"].includes(el.autocomplete)) return true;
  if (!["text", "", "email"].includes(el.type)) return false;
  const words = describe(el);
  return EMAIL_WORDS.test(words) && !NOT_EMAIL.test(words.replace(EMAIL_WORDS, ""));
}

// The page asks for the email alone first and shows the password boxes on the next page: the email
// box is the only box to type in within its form, and the form talks about signing in.
function emailStep(doc) {
  const boxes = [...doc.querySelectorAll("input")].filter(isEmailBox);
  if (boxes.length !== 1) return null;
  const form = boxes[0].form || boxes[0].closest('[role="dialog"], section, main') || doc.body;
  const typed = [...form.querySelectorAll("input, textarea, select")]
    .filter((el) => isVisible(el) && !["checkbox", "radio", "submit", "button", "hidden"].includes(el.type));
  if (typed.length !== 1 || !EMAIL_STEP_WORDS.test((form.innerText || "").slice(0, 2000))) return null;
  return { kind: "email", email: boxes, password: [] };
}

function genericForm(doc) {
  const passwords = [...doc.querySelectorAll('input[type="password"]')]
    .filter((el) => isVisible(el) && !HONEYPOT.test(describe(el)));
  if (!passwords.length) return emailStep(doc);
  // The box holding the first password box and its neighbours: its form, else the dialog or section.
  const first = passwords[0];
  const box = first.form || first.closest('[role="dialog"], form, section, main, article') || doc.body;
  const password = passwords.filter((el) => box.contains(el));
  const email = [...box.querySelectorAll("input")].filter(isEmailBox);
  const text = (box.innerText || "").slice(0, 2000);
  const signup = password.length >= 2 || password.some((el) => el.autocomplete === "new-password") ||
    (SIGNUP_WORDS.test(text) && !SIGNIN_WORDS.test(text));
  return { kind: signup ? "signup" : "signin", email, password };
}

// Workday: data-automation-id names every box; "beecatcher" is its robot trap (never filled).
function workdayForm(doc) {
  const by = (root, id) => [...root.querySelectorAll(`input[data-automation-id="${id}"]`)].filter(isVisible);
  const password = by(doc, "password");
  if (!password.length) return null;
  const box = password[0].closest('form, [role="dialog"]') || doc.body;
  const verify = by(box, "verifyPassword");
  return { kind: verify.length ? "signup" : "signin", email: by(box, "email"), password: [...password, ...verify] };
}

const SITES = [
  { name: "Workday", host: /\.myworkday(jobs|site)\.com$/i, find: workdayForm },
  { name: "SuccessFactors", host: /^career\d*\.successfactors\.(com|eu)$/i, find: genericForm },
  { name: "Taleo", host: /\.taleo\.net$/i, path: /careersection/i, find: genericForm },
  { name: "iCIMS", host: /\.icims\.com$/i, path: /\/jobs\//i, find: genericForm },
  { name: "Avature", host: /\.avature\.net$/i, find: genericForm },
  { name: "Cornerstone", host: /\.csod\.com$/i, path: /careersite/i, find: genericForm },
  { name: "UKG", host: /^recruiting\d*\.ultipro\.com$/i, find: genericForm },
  // UKG's Apply sends you to its own sign-in site (/u/login, /u/signup).
  { name: "UKG", host: /^signin(-[a-z]+)?\.ultipro\.com$/i, path: /^\/u\//, find: genericForm },
  { name: "BrassRing", host: /\.brassring\.com$/i, find: genericForm },
  { name: "Dayforce", host: /^jobs\.dayforcehcm\.com$/i, find: genericForm },
  // Dayforce's Create account / Sign in live on Dayforce Identity.
  { name: "Dayforce", host: /^dfid\.dayforcehcm\.com$/i, find: genericForm },
];
