// Reusable view components.

import { esc } from "./util.js";

export function emptyState({ icon = "info", title, body = "", actions = "" }) {
  return `<div class="empty"><span data-icon="${icon}"></span><h3>${esc(title)}</h3>${body ? `<p>${body}</p>` : ""}${actions ? `<div style="display:flex;gap:8px;flex-wrap:wrap;justify-content:center">${actions}</div>` : ""}</div>`;
}
