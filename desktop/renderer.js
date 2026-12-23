const api = window.meetingAssistant;
const el = (id) => document.getElementById(id);
const windowElement = document.querySelector(".window");
const output = el("output-select");
const mic = el("mic-select");
const captureButton = el("capture-btn");
const helpButton = el("helpButton");
const retryButton = el("retry-btn");
const login = el("login-overlay");
const username = el("login-username");
const password = el("login-password");
const newPassword = el("login-new-password");

let localConnected = false;
let cloudConnected = false;
let whisperReady = false;
let account = "";
let authPending = false;
let authMode = "login";
let capturing = false;
let testingAudio = false;
let capturePending = false;
let audioPending = false;
let startedAt = null;
let thinking = false;
let suggestionState = "idle";
let reply = "";
let transcript = [];

function showError(message = "") {
  el("operation-error").textContent = message;
  el("operation-error").hidden = !message;
}

function hasDevices() {
  return output.value !== "" && mic.value !== "";
}

function canAsk() {
  return Boolean(localConnected && cloudConnected && account && capturing && !thinking && !capturePending);
}

function renderControls() {
  const signedIn = Boolean(account);
  const ready = localConnected && signedIn;
  const status = !localConnected ? "Agent disconnected"
    : !signedIn ? "Sign in to continue"
    : !cloudConnected ? "Cloud disconnected"
    : thinking ? "Thinking…"
    : capturePending ? (capturing ? "Stopping…" : "Starting…")
    : capturing ? "Listening"
    : !whisperReady ? "Loading Whisper…"
    : "LIVE · Ready";

  el("status").textContent = status;
  el("status-dot").className = cloudConnected ? (thinking ? "thinking" : "connected") : "";
  el("recording").hidden = !capturing;
  el("account-panel").hidden = !signedIn;
  el("account-username").textContent = account;
  captureButton.textContent = capturePending ? (capturing ? "Stopping…" : "Starting…")
    : capturing ? "Stop meeting" : "Start meeting";
  captureButton.classList.toggle("running", capturing);
  captureButton.disabled = !ready || capturePending || (!capturing && (!whisperReady || !hasDevices()));
  el("compact-stop").hidden = !capturing || !windowElement.classList.contains("collapsed");
  el("compact-stop").disabled = captureButton.disabled;
  output.disabled = mic.disabled = capturing || testingAudio || capturePending || audioPending;
  el("test-audio").textContent = testingAudio ? "Stop audio test" : "Test audio";
  el("test-audio").disabled = !ready || capturing || capturePending || audioPending || !hasDevices();
  helpButton.disabled = !canAsk();
  retryButton.disabled = !canAsk();
  login.hidden = signedIn && authMode !== "update_password";
  el("sign-out").disabled = !ready || authPending;
  el("account-password").disabled = !ready;
  renderAuthControls();
  updateElapsed();
}

function updateElapsed() {
  if (startedAt == null) {
    el("elapsed").textContent = "00:00";
    return;
  }
  el("elapsed").textContent = formatTime(Math.max(0, (Date.now() - startedAt) / 1000));
}

function formatTime(seconds) {
  const whole = Math.floor(seconds);
  const minutes = Math.floor(whole / 60);
  const pad = (value) => String(value).padStart(2, "0");
  return minutes >= 60
    ? [Math.floor(minutes / 60), minutes % 60, whole % 60].map(pad).join(":")
    : [minutes, whole % 60].map(pad).join(":");
}

function setLevels({ YOU = 0, OTHERS = 0 } = {}) {
  el("you-level").value = Math.sqrt(YOU);
  el("others-level").value = Math.sqrt(OTHERS);
}

function fillDevices(select, devices) {
  const previous = select.value;
  select.replaceChildren(...devices.map((device) => new Option(device.name, String(device.index))));
  if (!devices.length) select.add(new Option("No devices found", ""));
  if (devices.some((device) => String(device.index) === previous)) select.value = previous;
}

function renderTranscript() {
  const list = el("transcript");
  list.hidden = transcript.length === 0;
  el("transcript-empty").hidden = !list.hidden;
  list.replaceChildren(...transcript.map((segment) => {
    const item = document.createElement("li");
    const label = document.createElement("span");
    label.textContent = `${formatTime(segment.start)} · ${segment.speaker === "YOU" ? "You" : "Others"}`;
    const text = document.createElement("p");
    text.textContent = segment.text;
    item.append(label, text);
    return item;
  }));
}

function setSuggestion(state, data = {}) {
  suggestionState = state;
  reply = state === "reply" ? (data.answer || "").trim() : "";
  el("answer").textContent = reply;
  el("answer").hidden = !reply;
  el("copy-btn").hidden = !reply;
  el("copy-btn").textContent = "Copy reply";
  const summary = {
    idle: "Start a meeting to get suggestions.",
    listening: "Listening for a question…",
    thinking: "Generating a suggestion…",
    no_question: "No question detected.",
    error: "Couldn’t generate a suggestion.",
    offline: "Suggestions will be available after reconnecting.",
    reply: reply ? "" : "No suggested reply was available.",
  }[state];
  el("suggestion-status").textContent = summary;
  el("suggestion-status").hidden = !summary;
  retryButton.hidden = state !== "error";

  const details = {
    question: state === "reply" ? data.question : "",
    followup: state === "reply" ? data.follow_up : "",
    keypoint: ["reply", "no_question"].includes(state) ? data.key_point : "",
  };
  el("suggestion-details").hidden = !Object.values(details).some(Boolean);
  for (const [id, value] of Object.entries(details)) {
    el(id).textContent = value || "";
    el(`${id}-row`).hidden = !value;
  }
}

function setCollapsed(collapsed) {
  windowElement.classList.toggle("collapsed", collapsed);
  el("collapse-btn").textContent = collapsed ? "+" : "−";
  el("collapse-btn").title = collapsed ? "Expand" : "Collapse";
  el("collapse-btn").setAttribute("aria-label", el("collapse-btn").title);
  api.toggleCollapse(collapsed);
  renderControls();
}

function requestHelp() {
  if (!canAsk()) return;
  setCollapsed(false);
  thinking = true;
  setSuggestion("thinking");
  renderControls();
  api.requestHelp();
}

function toggleCapture() {
  if (captureButton.disabled) return;
  capturePending = true;
  showError();
  api.sendToAgent(capturing ? { type: "STOP_CAPTURE" } : {
    type: "START_CAPTURE",
    output_index: Number(output.value),
    mic_index: Number(mic.value),
  });
  renderControls();
}

function renderAuthControls() {
  const changing = authMode === "update_password";
  el("login-title").textContent = changing ? "Change password" : "Sign in to Meeting Copilot";
  el("new-password-container").style.display = changing ? "block" : "none";
  el("label-password").textContent = changing ? "Current password" : "Password";
  el("login-btn").textContent = authPending ? "Working…" : changing ? "Update password" : "Sign in";
  el("show-change-password-btn").textContent = changing ? "Cancel" : "Change password";
  el("register-btn").hidden = changing;
  el("login-btn").disabled = el("register-btn").disabled = !localConnected || authPending;
  el("show-change-password-btn").disabled = authPending;
}

function openAuth(mode) {
  authMode = mode;
  authPending = false;
  username.value = account || username.value;
  username.readOnly = Boolean(account);
  password.value = newPassword.value = "";
  el("login-error").textContent = "";
  renderControls();
  if (!login.hidden) (account ? password : username).focus();
}

function submitAuth(action) {
  if (!localConnected || authPending) return;
  if (!username.value.trim() || !password.value || (action === "update_password" && !newPassword.value)) {
    el("login-error").textContent = "Fill in the required fields.";
    return;
  }
  authPending = true;
  el("login-error").textContent = "";
  api.sendToAgent({ type: "AUTH", action, username: username.value.trim(), password: password.value, new_password: newPassword.value });
  renderControls();
}

api.onBackendStatus((state) => {
  localConnected = state === "connected";
  if (localConnected) {
    api.sendToAgent({ type: "LIST_DEVICES" });
  } else {
    cloudConnected = thinking = capturePending = audioPending = authPending = false;
    setLevels();
    if (suggestionState === "thinking") setSuggestion("offline");
  }
  renderControls();
});

api.onMessage((message) => {
  switch (message.type) {
    case "AUTH_RESULT":
      authPending = false;
      if (!message.ok) {
        el("login-error").textContent = message.error || "Account request failed.";
      } else if (message.action === "update_password") {
        password.value = newPassword.value = "";
        if (account) openAuth("login");
        el("login-error").textContent = "Password updated.";
        if (account) {
          const notice = el("account-notice");
          notice.textContent = "Password updated.";
          notice.hidden = false;
        } else {
          authMode = "login";
        }
      } else {
        account = message.username;
        openAuth("login");
        api.sendToAgent({ type: "LIST_DEVICES" });
      }
      break;
    case "SIGNED_OUT":
    case "AUTH_REQUIRED":
      account = "";
      capturing = testingAudio = cloudConnected = thinking = capturePending = audioPending = false;
      startedAt = null;
      transcript = [];
      renderTranscript();
      setSuggestion("idle");
      setLevels();
      el("account-notice").hidden = true;
      setCollapsed(false);
      openAuth("login");
      break;
    case "DEVICES":
      if (message.username) account = message.username;
      whisperReady = Boolean(message.whisper_ready);
      cloudConnected = Boolean(message.cloud_connected);
      capturing = Boolean(message.capturing);
      testingAudio = Boolean(message.testing_audio);
      startedAt = message.started_at ? message.started_at * 1000 : null;
      fillDevices(output, message.outputs || []);
      fillDevices(mic, message.microphones || []);
      break;
    case "CLOUD_STATUS":
      cloudConnected = message.text === "connected";
      if (!cloudConnected) {
        thinking = false;
        if (capturing && ["listening", "thinking"].includes(suggestionState)) setSuggestion("offline");
      } else if (suggestionState === "offline") {
        setSuggestion(capturing ? "listening" : "idle");
      }
      break;
    case "CAPTURE_STARTED":
      capturing = true;
      capturePending = false;
      startedAt = message.started_at * 1000;
      transcript = [];
      renderTranscript();
      setSuggestion(cloudConnected ? "listening" : "offline");
      el("setup-panel").open = false;
      break;
    case "CAPTURE_STOPPED":
      capturing = capturePending = thinking = false;
      startedAt = null;
      setLevels();
      if (["thinking", "listening", "offline"].includes(suggestionState)) setSuggestion("idle");
      break;
    case "AUDIO_TEST":
      testingAudio = Boolean(message.active);
      audioPending = false;
      if (!testingAudio) setLevels();
      break;
    case "AUDIO_LEVELS":
      if (localConnected && (capturing || testingAudio)) setLevels(message.levels);
      return;
    case "TRANSCRIPT_PREVIEW":
      if (capturing) {
        transcript = [...transcript, ...message.segments].sort((a, b) => a.start - b.start).slice(-12);
        renderTranscript();
      }
      return;
    case "STATUS":
      if (message.text?.toUpperCase() === "THINKING..." && capturing && !capturePending) {
        thinking = true;
        setSuggestion("thinking");
      } else if (message.text?.toUpperCase() === "LISTENING") {
        thinking = false;
        if (suggestionState === "thinking") setSuggestion("listening");
      }
      break;
    case "SUGGESTION":
      if (!capturing || capturePending) return;
      console.debug("[suggestion] confidence:", message.confidence);
      console.log("[timing] ui_shown", Date.now(), new Date().toISOString());
      thinking = false;
      setSuggestion(message.question_detected === false ? "no_question" : "reply", message);
      if (suggestionState === "reply") setCollapsed(false);
      break;
    case "SUGGESTION_ERROR":
      if (!capturing || capturePending) return;
      thinking = false;
      setSuggestion("error");
      setCollapsed(false);
      break;
    case "ERROR":
      showError(message.text || "An operation failed.");
      capturePending = audioPending = thinking = false;
      if (suggestionState === "thinking") setSuggestion("error");
      break;
    default:
      return;
  }
  renderControls();
});

el("collapse-btn").onclick = () => setCollapsed(!windowElement.classList.contains("collapsed"));
el("close-btn").onclick = () => api.closeWindow();
captureButton.onclick = el("compact-stop").onclick = toggleCapture;
helpButton.onclick = retryButton.onclick = requestHelp;
api.onHotkey(requestHelp);

el("copy-btn").onclick = async () => {
  if (!reply) return;
  try {
    await navigator.clipboard.writeText(reply);
    el("copy-btn").textContent = "Copied";
  } catch {
    showError("Couldn’t copy the reply.");
  }
};

el("test-audio").onclick = () => {
  audioPending = true;
  showError();
  renderControls();
  api.sendToAgent({ type: "TEST_AUDIO", output_index: Number(output.value), mic_index: Number(mic.value) });
};

el("login-btn").onclick = () => submitAuth(authMode);
el("register-btn").onclick = () => submitAuth("register");
el("account-password").onclick = () => openAuth("update_password");
el("sign-out").onclick = () => {
  authPending = true;
  renderControls();
  api.sendToAgent({ type: "SIGN_OUT" });
};
el("show-change-password-btn").onclick = () => openAuth(authMode === "login" ? "update_password" : "login");
for (const input of [username, password, newPassword]) {
  input.addEventListener("keydown", (event) => {
    if (event.key === "Enter") submitAuth(authMode);
  });
}

setInterval(updateElapsed, 1000);
renderControls();
