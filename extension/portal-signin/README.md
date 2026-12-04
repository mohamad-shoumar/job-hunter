# Jobhunter portal sign-in (Chrome extension)

Many employers' application sites (Workday, SuccessFactors, Taleo, iCIMS...) want an account
before you can apply, one per employer. This extension keeps one email and one **portal password**
and fills them into those sites' sign-up and sign-in forms by itself. So the apply-job skill can
make the account and sign in without ever typing or seeing the password: it only presses
**Create Account** and opens the verify email's link (`jobhunter portal verify`).

## Set up (once)

1. Chrome → `chrome://extensions` → turn on **Developer mode** (top right) → **Load unpacked** →
   pick this folder (`extension/portal-signin`).
2. Click the extension's icon (pin it from the puzzle-piece menu) → type your email → **Make a strong
   one** → copy it into your password manager → **Save**. Use a password you use nowhere else:
   every job site you apply to keeps it.
3. Open any Workday job's Apply → Apply Manually → Create Account: a green note in the bottom-left
   corner says "Jobhunter filled the Workday sign-up form".

After changing a file here, press the reload arrow on the extension's card in `chrome://extensions`.

## What it does and doesn't do

- Fills only empty boxes: email (and "confirm email", "user name") and the password boxes.
- On a site that asks for the email alone first (iCIMS), fills that email box and says so ("email step").
- Never presses a button, never ticks a box, never fills a site's robot-trap box.
- Runs only on the sites in `sites.js` (and the hosts in `manifest.json`).
- The password lives in Chrome's storage for this extension only. Web pages can't read it, except the
  job site you are signing in to, once it is in its own form (as with any password).

## Adding a site

1. Add its host pattern to `content_scripts.matches` in `manifest.json`.
2. Add an entry to `SITES` in `sites.js`. `genericForm` handles most sites; write a `find` function only
   when it picks the wrong boxes.
3. If the site emails a link or a code after sign-up from an address the generic rule misses, add a
   `Portal` to `PORTALS` in `src/jobhunter/portal.py`.
