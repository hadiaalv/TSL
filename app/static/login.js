const form = document.getElementById("login-form");
const errEl = document.getElementById("login-error");
const statusEl = document.getElementById("login-status");
const btn = document.getElementById("login-btn");
const password = document.getElementById("password");
const passwordToggle = document.querySelector(".login-pw-toggle");
const signInLabel = btn.textContent;

passwordToggle.addEventListener("click", () => {
  const show = password.type === "password";
  password.type = show ? "text" : "password";
  passwordToggle.textContent = show ? "Hide" : "Show";
  passwordToggle.setAttribute("aria-label", show ? "Hide password" : "Show password");
  passwordToggle.setAttribute("aria-pressed", String(show));
});

form.addEventListener("submit", async (e) => {
  e.preventDefault();
  errEl.hidden = true;
  statusEl.hidden = true;
  statusEl.textContent = "";
  btn.disabled = true;
  btn.textContent = "Signing in…";
  btn.setAttribute("aria-busy", "true");
  const slowNotice = window.setTimeout(() => {
    statusEl.textContent = "The server is taking longer than usual. Leave this page open while it responds.";
    statusEl.hidden = false;
  }, 4000);
  try {
    const res = await fetch("/api/auth/login", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "ngrok-skip-browser-warning": "true",
      },
      body: JSON.stringify({
        username: document.getElementById("username").value.trim(),
        password: password.value,
      }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      throw new Error(data.detail || "Sign in failed");
    }
    window.location.href = "/";
  } catch (err) {
    errEl.textContent = err instanceof TypeError
      ? "Could not reach the sign-in server. Check your connection or PythonAnywhere app status."
      : err.message || "Sign in failed";
    errEl.hidden = false;
  } finally {
    window.clearTimeout(slowNotice);
    btn.disabled = false;
    btn.textContent = signInLabel;
    btn.removeAttribute("aria-busy");
    statusEl.hidden = true;
  }
});
