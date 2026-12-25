// The notice line under Needs you, and `act`: a POST the owner chose to make, shown as it came back.
import {api} from "./api.js";

let noticeTimer = null;

export function notice(text, bad) {
  const n = document.getElementById("notice");
  n.textContent = text;
  n.className = "notice" + (bad ? " bad" : "");
  n.hidden = !text;
  clearTimeout(noticeTimer);
  if (text) noticeTimer = setTimeout(() => { n.hidden = true; }, 20000);
}

// A POST the owner chose to make; a refusal (a gate, a claim) is shown as it came, not as an error page.
export async function act(path, body, done, refused) {
  try {
    const out = await api(path, "POST", body);
    notice(done || "Done.");
    return out;
  } catch (err) {
    notice(err.message, true);
    if (refused) refused(err);
    return null;
  }
}
