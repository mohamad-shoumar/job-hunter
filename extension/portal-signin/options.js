const $ = (id) => document.getElementById(id);

// 16 characters, at least one of each kind job sites ask for, no quotes, spaces or angle brackets
// (some old sites refuse them).
function strongPassword() {
  const sets = ["ABCDEFGHJKLMNPQRSTUVWXYZ", "abcdefghijkmnpqrstuvwxyz", "23456789", "!@#$%&*?-_+="];
  const all = sets.join("");
  const pick = (chars) => chars[crypto.getRandomValues(new Uint32Array(1))[0] % chars.length];
  const chars = sets.map(pick);
  while (chars.length < 16) chars.push(pick(all));
  for (let i = chars.length - 1; i > 0; i--) {
    const j = crypto.getRandomValues(new Uint32Array(1))[0] % (i + 1);
    [chars[i], chars[j]] = [chars[j], chars[i]];
  }
  return chars.join("");
}

function meetsRules(p) {
  return p.length >= 8 && /[A-Z]/.test(p) && /[a-z]/.test(p) && /\d/.test(p) && /[^A-Za-z0-9]/.test(p);
}

chrome.storage.local.get(["email", "password"]).then(({ email, password }) => {
  $("email").value = email || "";
  $("password").value = password || "";
  $("status").textContent = password ? "A portal password is saved." : "No portal password saved yet.";
});

$("generate").onclick = () => {
  $("password").value = strongPassword();
  $("password").type = "text";
  $("show").textContent = "Hide";
  $("status").textContent = "Made one. Copy it to your password manager, then press Save.";
};

$("show").onclick = () => {
  const hidden = $("password").type === "password";
  $("password").type = hidden ? "text" : "password";
  $("show").textContent = hidden ? "Hide" : "Show";
};

$("save").onclick = async () => {
  const email = $("email").value.trim();
  const password = $("password").value;
  if (!/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(email)) { $("status").textContent = "That email does not look right."; return; }
  if (!meetsRules(password)) {
    $("status").textContent = "Use 8+ characters with upper and lower case, a number and a symbol.";
    return;
  }
  await chrome.storage.local.set({ email, password });
  $("password").type = "password";
  $("show").textContent = "Show";
  $("status").textContent = "Saved. Open (or reload) a job site's sign-in page to see it fill.";
};
