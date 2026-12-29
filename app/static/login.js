const loginForm = document.getElementById("login-form");
const loginError = document.getElementById("login-error");
const loginStatus = document.getElementById("login-status");
const loginButton = document.getElementById("login-btn");
const password = document.getElementById("password");
const passwordToggle = document.querySelector(".login-pw-toggle");

function showPanel(panelId) {
  document.querySelectorAll(".login-card > form").forEach((form) => {
    form.hidden = form.id !== panelId;
  });
  document.querySelectorAll(".login-card > h1, .login-card > .login-lede").forEach((node) => {
    node.hidden = panelId !== "login-form";
  });
}

function feedback(form, message, error = false) {
  const status = form.querySelector(".login-status");
  const errorBox = form.querySelector(".login-error");
  status.hidden = true;
  errorBox.hidden = true;
  status.textContent = "";
  errorBox.textContent = "";
  const target = error ? errorBox : status;
  target.textContent = message;
  target.hidden = false;
}

async function postJson(path, data) {
  const response = await fetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    credentials: "same-origin",
    body: JSON.stringify(data),
  });
  const result = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(result.detail || "The request could not be completed.");
  return result;
}

passwordToggle.addEventListener("click", () => {
  const show = password.type === "password";
  password.type = show ? "text" : "password";
  passwordToggle.textContent = show ? "Hide" : "Show";
  passwordToggle.setAttribute("aria-label", show ? "Hide password" : "Show password");
  passwordToggle.setAttribute("aria-pressed", String(show));
});

document.querySelectorAll("[data-show-panel]").forEach((button) => {
  button.addEventListener("click", () => showPanel(button.dataset.showPanel));
});

loginForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  loginError.hidden = true;
  loginStatus.hidden = true;
  loginStatus.textContent = "";
  loginButton.disabled = true;
  loginButton.textContent = "Signing in…";
  loginButton.setAttribute("aria-busy", "true");
  const slowNotice = window.setTimeout(() => {
    loginStatus.textContent = "The server is taking longer than usual. Leave this page open while it responds.";
    loginStatus.hidden = false;
  }, 4000);
  try {
    await postJson("/api/auth/login", {
      username: document.getElementById("username").value.trim(),
      password: password.value,
    });
    window.location.href = "/";
  } catch (error) {
    loginError.textContent = error instanceof TypeError
      ? "Could not reach the sign-in server. Check your connection or PythonAnywhere app status."
      : error.message || "Sign in failed.";
    loginError.hidden = false;
  } finally {
    window.clearTimeout(slowNotice);
    loginButton.disabled = false;
    loginButton.textContent = "Sign in";
    loginButton.removeAttribute("aria-busy");
    loginStatus.hidden = true;
  }
});

const registerForm = document.getElementById("register-panel");
registerForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const data = Object.fromEntries(new FormData(form));
  if (data.password !== data.password_confirm) {
    feedback(form, "Passwords do not match.", true);
    return;
  }
  try {
    const result = await postJson("/api/auth/register", {
      name: data.name.trim(),
      email: data.email.trim(),
      password: data.password,
    });
    feedback(form, result.message);
    form.reset();
  } catch (error) {
    feedback(form, error.message, true);
  }
});

document.getElementById("resend-verification").addEventListener("click", async () => {
  const form = document.getElementById("register-panel");
  const email = form.elements.email.value.trim();
  if (!email) {
    feedback(form, "Enter your approved company email first.", true);
    form.elements.email.focus();
    return;
  }
  try {
    const result = await postJson("/api/auth/resend-verification", { email });
    feedback(form, result.message);
  } catch (error) {
    feedback(form, error.message, true);
  }
});

const forgotForm = document.getElementById("forgot-panel");
forgotForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  try {
    const result = await postJson("/api/auth/forgot-password", {
      email: new FormData(forgotForm).get("email").trim(),
    });
    feedback(forgotForm, result.message);
  } catch (error) {
    feedback(forgotForm, error.message, true);
  }
});

const resetForm = document.getElementById("reset-panel");
resetForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const data = Object.fromEntries(new FormData(resetForm));
  if (data.password !== data.password_confirm) {
    feedback(resetForm, "Passwords do not match.", true);
    return;
  }
  try {
    const result = await postJson("/api/auth/reset-password", {
      token: data.token,
      password: data.password,
    });
    feedback(resetForm, result.message);
    resetForm.reset();
    window.setTimeout(() => showPanel("login-form"), 1200);
  } catch (error) {
    feedback(resetForm, error.message, true);
  }
});

const query = new URLSearchParams(window.location.search);
const verifyToken = query.get("verify");
const resetToken = query.get("reset");
if (verifyToken) {
  showPanel("login-form");
  window.history.replaceState({}, "", "/login");
  postJson("/api/auth/verify-email", { token: verifyToken })
    .then((result) => feedback(loginForm, result.message))
    .catch((error) => feedback(loginForm, error.message, true));
} else if (resetToken) {
  resetForm.elements.token.value = resetToken;
  showPanel("reset-panel");
  window.history.replaceState({}, "", "/login");
} else {
  showPanel("login-form");
}
