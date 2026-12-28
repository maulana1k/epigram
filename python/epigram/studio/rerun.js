/* epigram Studio, taking a recorded request elsewhere: to the Playground, to a curl command or to a coding agent. `t` is
   the answer of GET /requests/{id}. */
import { tryRoute } from "./core.js";
import { copyItem } from "./ui.js";
import * as playground from "./pages/playground.js";

// Opens the Playground with the request filled in. It never sends it.
export function runAgain(t) {
  var body = t.again.body, r = t.record, text = { generate: "prompt", embed: "input" }[t.route.kind];
  if (!playground.openInPlayground) { tryRoute(r.route); return; }
  playground.openInPlayground({
    route: r.route, requestId: r.request_id, redacted: t.again.masked,
    messages: t.route.kind === "chat" ? body.messages : undefined, input: text ? body[text] : t.route.kind === "chat" ? undefined : body
  });
}
// The call with $EPIGRAM_KEY in place of a key. A body that is not stored is read from a file.
export function curlOf(t) {
  var r = t.record, body = t.again && t.again.body, lines = ["curl -N " + (r.method === "POST" ? "" : "-X " + r.method + " ") + quote(location.origin + r.route), '-H "Authorization: Bearer $EPIGRAM_KEY"'];
  if (r.method !== "GET" && r.method !== "DELETE") lines.push('-H "Content-Type: application/json"', "-d " + (body ? quote(JSON.stringify(body)) : "@body.json"));
  return lines.join(" \\\n  ");
}
function quote(text) { return "'" + text.replace(/'/g, "'\\''") + "'"; }
// Markdown for a coding agent, as the server built it, as an entry of a More menu. stored: how the text in it was stored.
export function agentItem(text, stored) {
  return copyItem("Copy for agent", text, stored === "full" ? "Copied. Text is stored in full, so it can hold personal data" : "Copied for a coding agent", "What happened, as Markdown for a coding agent");
}
