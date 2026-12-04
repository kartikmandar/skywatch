"use strict";

const problems = {
  "missing-engine": "The bundled Sky Watch engine could not start. Close this window and reinstall the application.",
  "profile-dir": "Sky Watch could not locate its user data directory. Relaunch the app from a signed-in desktop session.",
  "handshake": "The bundled engine returned an invalid startup message. Close this window and reinstall the application.",
  "engine-exited": "The local Sky Watch engine stopped. Close the window and reopen the application.",
  "dashboard": "The app could not open the local dashboard. Close the window and reopen the application.",
  "timeout": "The local dashboard took too long to start. Close the window and try once more."
};

const code = new URLSearchParams(location.search).get("problem");
if (Object.hasOwn(problems, code)) {
  document.querySelector("h1").textContent = "Sky Watch could not start";
  document.getElementById("status").textContent = problems[code];
}
