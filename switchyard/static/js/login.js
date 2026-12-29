// A page without a token: the login code is exchanged for it (design 9.2).
import {TOKEN_KEY} from "./constants.js";

export function showLogin() {
  const form = document.getElementById("login");
  const input = /** @type {HTMLInputElement} */ (document.getElementById("login-code"));
  const note = document.getElementById("login-note");
  form.hidden = false;
  form.onsubmit = async e => {
    e.preventDefault();
    const code = input.value;
    input.value = "";
    note.textContent = "";
    try {
      const res = await fetch("/api/login", {method: "POST", headers: {"Content-Type": "application/json"}, cache: "no-store",
                                             body: JSON.stringify({code})});
      const body = await res.json().catch(() => ({}));
      if (res.ok && body.token) {
        localStorage.setItem(TOKEN_KEY, body.token);
        location.reload();
        return;
      }
      note.textContent = body.error || "HTTP " + res.status;
    } catch (err) { note.textContent = err.message; }
  };
}
