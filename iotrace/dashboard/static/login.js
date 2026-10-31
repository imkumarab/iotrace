"use strict";
(function () {
  const $ = id => document.getElementById(id);
  const form = $("form"), msg = $("msg"), btn = $("submit");
  const params = new URLSearchParams(location.search);

  // Only same-site relative paths, never "//evil.example".
  function nextUrl() {
    const n = params.get("next") || "/";
    return n.startsWith("/") && !n.startsWith("//") ? n : "/";
  }
  function say(text, kind) { msg.textContent = text || ""; msg.className = "msg " + (kind || ""); }

  if (params.get("signedout")) say("You have been signed out.", "ok");
  if (params.get("expired")) say("Your session expired. Please sign in again.", "");

  $("show").addEventListener("click", e => {
    const pw = $("password"), on = pw.type === "password";
    pw.type = on ? "text" : "password";
    e.currentTarget.textContent = on ? "Hide" : "Show";
    e.currentTarget.setAttribute("aria-pressed", String(on));
  });

  form.addEventListener("submit", async e => {
    e.preventDefault();
    const username = $("username").value.trim(), password = $("password").value;
    if (!username || !password) { say("Enter your username and password.", "err"); return; }
    btn.disabled = true; btn.textContent = "Signing in…"; say("");
    try {
      const r = await fetch("/auth/login", {
        method: "POST", credentials: "same-origin",
        headers: { "Content-Type": "application/json", "X-IOTrace": "1" },
        body: JSON.stringify({ username, password }),
      });
      if (r.ok) { location.replace(nextUrl()); return; }
      const body = await r.json().catch(() => ({}));
      say(body.detail || `Sign-in failed (${r.status}).`, "err");
      $("password").select();
    } catch (err) {
      say("Cannot reach the IOTrace server.", "err");
    }
    btn.disabled = false; btn.textContent = "Sign in";
  });
})();
