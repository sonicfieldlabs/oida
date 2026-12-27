"use strict";

const OWNER_CHANGED = "Oída owner changed. Check the workspace and reload before continuing.";

function createOwnerSession(onChange) {
  let pinned = null;
  let pending = null;
  let changed = false;

  function refuse() {
    changed = true;
    onChange();
    throw new Error(OWNER_CHANGED);
  }

  // One pin per page. A restart may change the PID, never the workspace, generation or data root.
  async function check() {
    if (changed) throw new Error(OWNER_CHANGED);
    if (pending) return pending;
    pending = (async () => {
      const response = await fetch(new URL("owner/identity", window.location.href).pathname, {
        cache: "no-store", redirect: "error", mode: "same-origin",
      });
      if (!response.ok) throw new Error("Cannot verify the Oída owner.");
      const owner = await response.json();
      const valid = (s) => typeof s === "string" && /^[!-~]+$/.test(s);
      const standalone = owner?.mode === "legacy" && owner.workspace_id == null && owner.generation == null;
      const workspace = owner?.mode === "workspace" && valid(owner.workspace_id) && valid(owner.generation);
      if (owner?.contract !== "centaur/owner-identity/v1" || owner.owner !== "oida" ||
          typeof owner.binding !== "string" || !/^[a-f0-9]{64}$/.test(owner.binding) || !(standalone || workspace) ||
          (pinned && ["mode", "workspace_id", "generation", "binding"].some((k) => pinned[k] !== owner[k]))) {
        refuse();
      }
      pinned = owner;
      return owner;
    })();
    try { return await pending; }
    finally { pending = null; }
  }

  async function request(url, options = {}) {
    if (new URL(url, window.location.href).origin !== window.location.origin) {
      throw new Error("Oída requests must stay on the connected owner.");
    }
    const owner = await check();
    const headers = new Headers(options.headers);
    if (owner.mode === "workspace" && !["GET", "HEAD", "OPTIONS"].includes((options.method || "GET").toUpperCase())) {
      headers.set("X-Khipu-Workspace", owner.workspace_id);
      headers.set("X-Khipu-Generation", owner.generation);
      headers.set("X-Khipu-Binding", owner.binding);
    }
    const response = await fetch(url, { ...options, headers, cache: "no-store", redirect: "error", mode: "same-origin" });
    if (changed) throw new Error(OWNER_CHANGED);
    if (response.status === 409 && /workspace binding/i.test(await response.clone().text())) refuse();
    return response;
  }

  return {check, request, get current() { return pinned; }, get changed() { return changed; }};
}
