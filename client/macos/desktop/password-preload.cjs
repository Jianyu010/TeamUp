const {ipcRenderer} = require("electron");

window.addEventListener("DOMContentLoaded", () => {
  const form = document.querySelector("form");
  const cancel = form.querySelector("button[type=button]");
  const submit = form.querySelector("button[type=submit]");
  const error = document.getElementById("error");
  const current = document.getElementById("current");
  const next = document.getElementById("next");
  const confirmation = document.getElementById("confirm");
  const messages = {
    wrong_credentials: "Check your current password and try again.",
    invalid_request: "Choose a different password with 12–128 characters.",
    sign_in_required: "Sign in again before changing your password.",
    rate_limited: "Too many attempts. Try again later.",
    not_found: "Update your TeamUp Client and Server to change your password.",
    unavailable: "Could not confirm the change. Check your connection and try signing in with the new password.",
  };
  cancel.onclick = () => window.close();
  window.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && !submit.disabled) window.close();
  });
  form.onsubmit = async (event) => {
    event.preventDefault();
    if (submit.disabled) return;
    const length = [...next.value].length;
    if (length < 12 || length > 128 || current.value === next.value) {
      error.textContent = messages.invalid_request;
      return next.focus();
    }
    if (next.value !== confirmation.value) {
      error.textContent = "The new passwords don’t match.";
      return confirmation.focus();
    }
    error.textContent = "";
    submit.textContent = "Changing…";
    for (const field of form.elements) field.disabled = true;
    const state = await ipcRenderer.invoke("teamup:change-password", current.value, next.value)
      .catch(() => "unavailable");
    for (const field of form.elements) field.disabled = false;
    submit.textContent = "Change Password";
    current.value = "";
    current.focus();
    error.textContent = messages[state] ?? messages.unavailable;
  };
});
