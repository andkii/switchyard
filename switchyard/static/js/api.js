// Calls to the server with the token; a refused token is forgotten so the page asks for a new link.
import {TOKEN_HEADER, TOKEN_KEY} from "./constants.js";
import {state} from "./state.js";

// A 401 means the token was rotated; only the printed URL gives the new one. Another tab may already hold it in
// localStorage (shared by every tab of the origin), so remove only the token this tab sent.
export function forgetToken() {
  if (localStorage.getItem(TOKEN_KEY) === state.token) localStorage.removeItem(TOKEN_KEY);
}

/**
 * @param {string} path
 * @param {string} [method] GET unless given
 * @param {any} [payload] sent as JSON
 * @returns {Promise<any>} the parsed body; a refusal or an HTTP error throws an Error with `status` and `body`
 */
export async function api(path, method, payload) {
  const headers = {[TOKEN_HEADER]: state.token};
  if (payload !== undefined) headers["Content-Type"] = "application/json";
  const res = await fetch(path, {method: method || "GET", headers, cache: "no-store",
                                 body: payload === undefined ? undefined : JSON.stringify(payload)});
  const body = await res.json().catch(() => ({}));
  if (res.status === 401) forgetToken();
  if (!res.ok) {
    const err = /** @type {Error & {status: number, body: any}} */ (new Error(body.error || (body.refused ? `refused at the ${body.refused} gate: ${body.message}` : "HTTP " + res.status)));
    err.status = res.status;
    err.body = body;
    throw err;
  }
  return body;
}
