"use strict";
document.getElementById("login").onsubmit = async (e) => {
  e.preventDefault();
  const err = document.getElementById("err");
  err.textContent = "";
  const body = { username: document.getElementById("username").value, password: document.getElementById("password").value };
  const r = await fetch("/api/login", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  if (r.ok) { location.href = "/ui/"; return; }
  err.textContent = r.status === 401 ? "Wrong user name or password." : "Sign-in is not available right now. Try again later.";
};
