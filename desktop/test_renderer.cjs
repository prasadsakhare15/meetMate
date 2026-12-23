const assert = require("node:assert/strict");
const path = require("node:path");

if (process.type === "renderer") {
  const callbacks = {};
  const sent = [];
  window.meetingAssistant = {
    onBackendStatus: (callback) => { callbacks.status = callback; },
    onMessage: (callback) => { callbacks.message = callback; },
    onHotkey: (callback) => { callbacks.hotkey = callback; },
    sendToAgent: (message) => sent.push(message),
    requestHelp: () => sent.push({ type: "HELP_ME" }),
    toggleCollapse: () => {},
    closeWindow: () => {},
  };
  window.harness = { callbacks, sent };
} else {
  const { app, BrowserWindow } = require("electron");
  app.whenReady().then(async () => {
    const window = new BrowserWindow({
      width: 420,
      height: 640,
      show: false,
      webPreferences: { preload: __filename, contextIsolation: false, sandbox: false },
    });
    await window.loadFile(path.join(__dirname, "index.html"));
    const results = await window.webContents.executeJavaScript(`(() => {
      const { callbacks, sent } = window.harness;
      const el = (id) => document.getElementById(id);
      const checks = {};
      const message = callbacks.message;
      callbacks.status("connected");
      message({ type: "AUTH_RESULT", ok: true, username: "test" });
      message({ type: "DEVICES", whisper_ready: true, cloud_connected: true,
        outputs: [{ index: 2, name: "Speakers" }], microphones: [{ index: 3, name: "Mic" }] });
      checks.ready = el("status").textContent === "LIVE · Ready";
      el("test-audio").click();
      checks.testCommand = sent.at(-1).type === "TEST_AUDIO";
      message({ type: "AUDIO_TEST", active: true });
      message({ type: "AUDIO_LEVELS", levels: { YOU: .25, OTHERS: .49 } });
      checks.meters = el("you-level").value === .5 && el("others-level").value === .7;
      message({ type: "AUDIO_TEST", active: false });
      el("capture-btn").click();
      checks.start = sent.at(-1).type === "START_CAPTURE";
      message({ type: "CAPTURE_STARTED", started_at: Date.now() / 1000 - 12 });
      checks.timer = !el("recording").hidden && el("elapsed").textContent === "00:12";
      message({ type: "TRANSCRIPT_PREVIEW", segments: [{ speaker: "OTHERS", start: 4, text: "Can we ship Friday?" }] });
      checks.transcript = el("transcript").textContent.includes("00:04 · OthersCan we ship Friday?");
      callbacks.hotkey();
      checks.help = sent.at(-1).type === "HELP_ME" && el("suggestion-status").textContent.includes("Generating");
      message({ type: "SUGGESTION", question_detected: true, question: "Can we ship Friday?", answer: "I’ll confirm today." });
      checks.reply = el("answer").textContent === "I’ll confirm today." && !el("copy-btn").hidden
        && !el("question-row").hidden && el("followup-row").hidden;
      message({ type: "SUGGESTION", question_detected: false, key_point: "Testing is still open." });
      checks.noQuestion = el("answer").hidden && el("copy-btn").hidden
        && !el("keypoint-row").hidden && el("suggestion-status").textContent === "No question detected.";
      message({ type: "SUGGESTION_ERROR" });
      checks.retry = !el("retry-btn").hidden && !el("retry-btn").disabled;
      el("retry-btn").click();
      checks.retryCommand = sent.at(-1).type === "HELP_ME";
      message({ type: "CLOUD_STATUS", text: "disconnected" });
      checks.offline = el("helpButton").disabled && el("status").textContent === "Cloud disconnected";
      el("collapse-btn").click();
      checks.compact = !el("compact-stop").hidden;
      el("compact-stop").click();
      checks.stop = sent.at(-1).type === "STOP_CAPTURE";
      message({ type: "CAPTURE_STOPPED" });
      el("collapse-btn").click();
      el("account-password").click();
      checks.password = !el("login-overlay").hidden && el("login-title").textContent === "Change password";
      el("show-change-password-btn").click();
      el("sign-out").click();
      checks.signOut = sent.at(-1).type === "SIGN_OUT";
      message({ type: "SIGNED_OUT" });
      checks.cleared = !el("login-overlay").hidden && el("transcript").hidden && el("account-panel").hidden;
      return checks;
    })()`);
    for (const [name, passed] of Object.entries(results)) assert.equal(passed, true, name);
    console.log(`${Object.keys(results).length} Electron renderer checks passed.`);
    app.exit(0);
  }).catch((error) => {
    console.error(error);
    app.exit(1);
  });
}
