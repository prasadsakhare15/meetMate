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
let setupId = null;
let setupDirty = false;
let setupSaving = false;
let startAfterSetup = false;
let documentPaths = [];
let savedDocuments = [];
let historyMeetings = [];
let selectedMeetings = new Set();
let historyLoading = false;
let historyLoaded = false;
let chatSelected = new Set();
let chatMessages = [];
let chatPending = null;
let chatSequence = 0;
let actionItems = [];
let actionPending = null;
let actionSequence = 0;
let editingAction = null;
let actionWatchId = null;
let actionWatchAttempts = 0;
let workflowSelected = new Set();
let workflowPending = null;
let workflowSequence = 0;
let workflowRuns = [];
let workflowRunId = "";

function renderWorkflowMeetings() {
  el("workflow-meetings").replaceChildren(...historyMeetings.map((meeting) => {
    const item = document.createElement("li");
    const label = document.createElement("label");
    const box = document.createElement("input");
    box.type = "checkbox";
    box.checked = workflowSelected.has(meeting.meeting_id);
    box.disabled = Boolean(workflowPending) || (!box.checked && workflowSelected.size >= 5);
    box.onchange = () => {
      if (box.checked) workflowSelected.add(meeting.meeting_id);
      else workflowSelected.delete(meeting.meeting_id);
      renderWorkflowMeetings();
      renderWorkflowControls();
    };
    label.append(box, document.createTextNode(meeting.title));
    item.append(label);
    return item;
  }));
  el("workflow-more").hidden = el("load-more-meetings").hidden;
}

function renderWorkflowControls() {
  const busy = Boolean(workflowPending) || !cloudConnected || !account;
  el("workflow-run").disabled = busy || !workflowSelected.size;
  el("workflow-refresh").disabled = busy;
  el("workflow-kind").disabled = busy;
  el("workflow-recent").disabled = busy;
  for (const button of el("workflow-result").querySelectorAll("button")) button.disabled = busy;
}

function sendWorkflow(operation, data = {}) {
  if (workflowPending || !cloudConnected || !account) return;
  const id = ++workflowSequence;
  workflowPending = { id, operation };
  api.sendToAgent({ type: "WORKFLOW_REQUEST", request_id: id, operation, ...data });
  el("workflow-status").textContent = operation === "run" ? "Generating report…" : "Loading…";
  renderWorkflowControls();
  renderWorkflowMeetings();
}

const workflowLabels = { summary: "Meeting summary", follow_up_email: "Follow-up email",
  progress: "Project progress", unresolved: "Unresolved discussions" };

function renderWorkflowResult() {
  const container = el("workflow-result");
  container.replaceChildren();
  const run = workflowRuns.find((item) => item.id === workflowRunId);
  if (!run) return;
  const result = run.result;
  const paragraph = (text) => {
    const p = document.createElement("p");
    p.textContent = text;
    container.append(p);
  };
  paragraph(`${workflowLabels[run.kind]} · ${run.status}`);
  if (result.partial) paragraph("Partial report. Long transcripts were sampled across the selected meetings.");
  const claims = document.createElement("ul");
  for (const claim of result.claims || []) {
    const item = document.createElement("li");
    item.textContent = `${claim.category && claim.category !== "key_point" ? claim.category + ": " : ""}${claim.text} [${claim.source_ids.join(", ")}]`;
    claims.append(item);
  }
  if (claims.childElementCount) container.append(claims);
  if (run.kind === "follow_up_email") {
    const subject = document.createElement("input");
    subject.value = result.subject || "";
    subject.setAttribute("aria-label", "Email subject");
    const body = document.createElement("textarea");
    body.rows = 6;
    body.value = result.body || "";
    body.setAttribute("aria-label", "Email body");
    container.append(subject, body);
    const buttons = document.createElement("div");
    buttons.className = "action-buttons";
    for (const approve of [false, true]) {
      const button = document.createElement("button");
      button.className = "small-btn";
      button.textContent = approve ? "Approve draft" : "Save draft";
      button.onclick = () => {
        if (!subject.value.trim() || !body.value.trim()) {
          el("workflow-status").textContent = "Subject and body are required.";
          return;
        }
        sendWorkflow("review", { run_id: run.id, review: { version: run.updated_at,
          subject: subject.value, body: body.value, approve } });
      };
      buttons.append(button);
    }
    container.append(buttons);
    paragraph("Approval records your review. No email is sent.");
  }
  for (const source of result.sources || []) {
    paragraph(`${source.source_id} · ${source.meeting_title} · ${formatTime(source.start)}–${formatTime(source.end)}`);
  }
  renderWorkflowControls();
}

function renderWorkflowRecent() {
  const select = el("workflow-recent");
  select.replaceChildren(new Option("Choose a report", ""), ...workflowRuns.map((run) =>
    new Option(`${workflowLabels[run.kind]} · ${new Date(run.created_at * 1000).toLocaleDateString()}`, run.id)));
  select.value = workflowRunId;
}

function resetWorkflows() {
  workflowSelected = new Set();
  workflowPending = null;
  workflowRuns = [];
  workflowRunId = "";
  el("workflow-counts").textContent = el("workflow-status").textContent = "";
  el("workflow-highlights").replaceChildren();
  renderWorkflowMeetings();
  renderWorkflowRecent();
  renderWorkflowResult();
}

function renderWorkflowHighlights() {
  const container = el("workflow-highlights");
  container.replaceChildren();
  let count = 0;
  for (const run of workflowRuns) {
    for (const claim of run.result.claims || []) {
      if (!(claim.category === "decision" || run.kind === "progress" || run.kind === "unresolved")) continue;
      if (count++ >= 6) return;
      const button = document.createElement("button");
      button.className = "small-btn";
      button.textContent = `${claim.category === "decision" ? "Decision" : workflowLabels[run.kind]} · ${claim.text}`;
      button.onclick = () => {
        workflowRunId = run.id;
        el("workflow-recent").value = run.id;
        renderWorkflowResult();
      };
      container.append(button);
    }
  }
}

function renderActionMeetings() {
  const select = el("action-meeting");
  const previous = select.value;
  select.replaceChildren(new Option("Choose a meeting", ""),
    ...historyMeetings.map((meeting) => new Option(meeting.title, meeting.meeting_id)));
  if (historyMeetings.some((meeting) => meeting.meeting_id === previous)) select.value = previous;
}

function renderActionControls() {
  const busy = Boolean(actionPending) || !cloudConnected || !account;
  el("action-refresh").disabled = busy || Boolean(editingAction);
  el("action-extract").disabled = busy || Boolean(editingAction) || !el("action-meeting").value;
  el("action-more").disabled = busy || Boolean(editingAction);
  el("action-more-meetings").hidden = el("load-more-meetings").hidden;
  for (const button of el("action-items").querySelectorAll("[data-action-operation]")) {
    button.disabled = busy || (Boolean(editingAction) && !button.closest(".action-edit"));
  }
}

function sendAction(operation, data = {}) {
  if (actionPending || !cloudConnected || !account) return false;
  const id = ++actionSequence;
  actionPending = { id, operation, append: Boolean(data.append), meetingId: data.meeting_id };
  api.sendToAgent({ type: "ACTION_REQUEST", request_id: id, operation, ...data });
  renderActionControls();
  return true;
}

function refreshActions(append = false) {
  if (editingAction) return;
  sendAction("list", { offset: append ? actionItems.length : 0, append,
    status: el("action-filter").value, overdue: el("action-overdue").checked });
}

function actionButton(text, callback) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "small-btn";
  button.textContent = text;
  button.dataset.actionOperation = "true";
  button.onclick = callback;
  return button;
}

function renderActions() {
  el("action-items").replaceChildren(...actionItems.map((item) => {
    const card = document.createElement("li");
    if (editingAction === item.id) {
      const form = document.createElement("div");
      form.className = "action-edit";
      function field(labelText, element) {
        const label = document.createElement("label");
        label.append(document.createTextNode(labelText), element);
        form.append(label);
        return element;
      }
      const description = field("Description", document.createElement("textarea"));
      description.value = item.description;
      description.maxLength = 1000;
      const assignee = field("Assignee", document.createElement("input"));
      assignee.value = item.assignee || "";
      assignee.maxLength = 160;
      const deadline = field("Deadline wording", document.createElement("input"));
      deadline.value = item.deadline_text || "";
      deadline.maxLength = 160;
      const due = field("Due date", document.createElement("input"));
      due.type = "date";
      due.value = item.due_date || "";
      const status = field("Status", document.createElement("select"));
      for (const value of ["Pending", "In Progress", "Completed"]) status.add(new Option(value, value));
      status.value = item.status;
      form.append(actionButton("Save", () => {
        if (!description.value.trim()) return;
        sendAction("update", { item_id: item.id, changes: { description: description.value.trim(),
          assignee: assignee.value.trim() || null, deadline_text: deadline.value.trim() || null,
          due_date: due.value || null, status: status.value } });
      }), actionButton("Cancel", () => { editingAction = null; renderActions(); }));
      card.append(form);
      return card;
    }
    const title = document.createElement("strong");
    title.textContent = item.description;
    const meta = document.createElement("p");
    meta.className = item.overdue ? "action-overdue" : "empty";
    meta.textContent = [item.status, item.assignee || "Unassigned", item.due_date ? `Due ${item.due_date}` : item.deadline_text,
      item.overdue ? "Overdue" : ""].filter(Boolean).join(" · ");
    const source = document.createElement("details");
    source.className = "chat-source";
    const summary = document.createElement("summary");
    summary.textContent = `${item.meeting_title || "Meeting"}${item.source_start != null ? ` · ${formatTime(item.source_start)}` : ""}`;
    const excerpt = document.createElement("p");
    excerpt.textContent = item.source_text || "Source excerpt is no longer available.";
    source.append(summary, excerpt);
    const buttons = document.createElement("div");
    buttons.className = "action-buttons";
    buttons.append(actionButton("Edit", () => { editingAction = item.id; renderActions(); }));
    const remove = actionButton("Delete", () => {
      if (remove.textContent === "Confirm delete") sendAction("delete", { item_id: item.id });
      else {
        remove.textContent = "Confirm delete";
        setTimeout(() => { remove.textContent = "Delete"; }, 5000);
      }
    });
    buttons.append(remove);
    card.append(title, meta, source, buttons);
    return card;
  }));
  renderActionControls();
}

function pollActions() {
  if (!el("action-panel").open || actionPending || editingAction || !cloudConnected) return;
  if (actionWatchId && actionWatchAttempts < 12) {
    actionWatchAttempts++;
    sendAction("status", { meeting_id: actionWatchId });
  } else if (actionItems.length <= 100) refreshActions();
}

const setupFields = ["title", "objectives", "agenda", "project", "notes"];

function setupContext() {
  const context = Object.fromEntries(setupFields.map((key) => [key, el(`setup-${key}`).value.trim()]));
  context.history_mode = el("setup-history-mode").value;
  context.meeting_ids = context.history_mode === "selected" ? [...selectedMeetings] : [];
  return context;
}

function renderSetupControls() {
  el("meeting-setup-fields").disabled = capturing || capturePending || setupSaving;
  el("save-setup").disabled = !cloudConnected || !account || setupSaving;
  el("setup-history-selection").hidden = el("setup-history-mode").value !== "selected";
}

function renderDocuments() {
  const entries = [...savedDocuments.map((doc) => ({ name: doc.name, saved: true })),
    ...documentPaths.map((path) => ({ name: path.split(/[\\/]/).pop(), path }))];
  el("setup-documents").replaceChildren(...entries.map((entry) => {
    const item = document.createElement("li");
    const name = document.createElement("span");
    name.textContent = entry.name;
    const remove = document.createElement("button");
    remove.type = "button";
    remove.className = "small-btn";
    remove.textContent = "Remove";
    remove.onclick = () => {
      if (entry.saved) savedDocuments = savedDocuments.filter((doc) => doc.name !== entry.name);
      else documentPaths = documentPaths.filter((path) => path !== entry.path);
      setupDirty = true;
      renderDocuments();
    };
    item.append(name, remove);
    return item;
  }));
}

function renderHistorySelection() {
  el("setup-history-list").replaceChildren(...historyMeetings.map((meeting) => {
    const item = document.createElement("li");
    const label = document.createElement("label");
    const checkbox = document.createElement("input");
    checkbox.type = "checkbox";
    checkbox.checked = selectedMeetings.has(meeting.meeting_id);
    checkbox.onchange = () => {
      if (checkbox.checked) selectedMeetings.add(meeting.meeting_id);
      else selectedMeetings.delete(meeting.meeting_id);
      setupDirty = true;
    };
    label.append(checkbox, document.createTextNode(`${meeting.title} · ${new Date(meeting.started_at * 1000).toLocaleDateString()}`));
    item.append(label);
    return item;
  }));
  renderChatSelection();
  renderActionMeetings();
  renderWorkflowMeetings();
}

function renderChatSelection() {
  el("chat-meetings").replaceChildren(...historyMeetings.map((meeting) => {
    const item = document.createElement("li");
    const label = document.createElement("label");
    const checkbox = document.createElement("input");
    checkbox.type = "checkbox";
    checkbox.checked = chatSelected.has(meeting.meeting_id);
    checkbox.disabled = Boolean(chatPending);
    checkbox.onchange = () => {
      if (checkbox.checked) chatSelected.add(meeting.meeting_id);
      else chatSelected.delete(meeting.meeting_id);
      clearChat(false);
      renderChatControls();
    };
    label.append(checkbox, document.createTextNode(meeting.title));
    item.append(label);
    return item;
  }));
}

function renderChatControls() {
  const scope = el("chat-scope").value;
  el("chat-scope").querySelector('[value="current"]').disabled = !capturing;
  el("chat-scope").disabled = Boolean(chatPending);
  el("chat-question").disabled = Boolean(chatPending);
  el("chat-selection").hidden = scope !== "selected";
  el("chat-load-more").hidden = el("load-more-meetings").hidden;
  el("chat-ask").disabled = !account || !cloudConnected || Boolean(chatPending)
    || (scope === "current" && !capturing) || (scope === "selected" && !chatSelected.size);
}

function renderChat() {
  const list = el("chat-messages");
  list.replaceChildren(...chatMessages.map((message) => {
    const item = document.createElement("li");
    const question = document.createElement("strong");
    question.textContent = message.question;
    const answer = document.createElement("p");
    answer.textContent = message.answer;
    item.append(question, answer);
    for (const source of message.sources || []) {
      const detail = document.createElement("details");
      detail.className = "chat-source";
      const summary = document.createElement("summary");
      const location = source.start != null ? ` · ${formatTime(source.start)}` : "";
      summary.textContent = `${source.source_id} · ${source.meeting_title || "Meeting"}${location}${source.document_name ? ` · ${source.document_name}` : ""}`;
      const excerpt = document.createElement("p");
      excerpt.textContent = source.text;
      detail.append(summary, excerpt);
      item.append(detail);
    }
    for (const warning of message.warnings || []) {
      const note = document.createElement("p");
      note.className = "empty";
      note.textContent = warning;
      item.append(note);
    }
    return item;
  }));
  list.scrollTop = list.scrollHeight;
}

function clearChat(clearSelection = true) {
  chatSequence++;
  chatPending = null;
  chatMessages = [];
  if (clearSelection) chatSelected = new Set();
  el("chat-status").textContent = "";
  el("chat-question").value = "";
  renderChat();
}

function askChat() {
  if (el("chat-ask").disabled) return;
  const question = el("chat-question").value.trim();
  if (!question) return;
  const scope = el("chat-scope").value;
  const id = ++chatSequence;
  chatPending = { id, question };
  const turns = chatMessages.filter((m) => !m.error).slice(-4)
    .map(({ question, answer }) => ({ question, answer }));
  api.sendToAgent({ type: "ASK_CHAT", request_id: id, question, scope,
    meeting_ids: scope === "selected" ? [...chatSelected] : [], turns });
  el("chat-status").textContent = "Searching and answering…";
  renderChatSelection();
  renderChatControls();
  renderActionControls();
}

function loadHistory() {
  if (historyLoading || !cloudConnected || !account) return;
  historyLoading = true;
  el("setup-status").textContent = "Loading meetings…";
  api.sendToAgent({ type: "LIST_MEETINGS", offset: historyMeetings.length });
}

function saveSetup(starting = false) {
  if (setupSaving) return;
  const context = setupContext();
  context.existing_documents = savedDocuments.map((doc) => doc.name);
  if (context.history_mode === "selected" && !context.meeting_ids.length) {
    el("setup-status").textContent = "Select at least one previous meeting.";
    el("meeting-setup-panel").open = true;
    return;
  }
  if (!cloudConnected) {
    el("setup-status").textContent = "Connect to the server to save setup.";
    el("meeting-setup-panel").open = true;
    return;
  }
  setupSaving = true;
  startAfterSetup = starting;
  if (starting) capturePending = true;
  el("setup-status").textContent = "Saving setup…";
  api.sendToAgent({ type: "SAVE_SETUP", meeting_id: setupId, context, paths: documentPaths });
  renderControls();
}

function startCapture() {
  capturePending = true;
  api.sendToAgent({ type: "START_CAPTURE", output_index: Number(output.value),
    mic_index: Number(mic.value), ...(setupId ? { meeting_id: setupId } : {}) });
  renderControls();
}

function resetSetup() {
  setupId = null;
  setupDirty = setupSaving = startAfterSetup = historyLoading = historyLoaded = false;
  documentPaths = [];
  savedDocuments = [];
  historyMeetings = [];
  selectedMeetings = new Set();
  for (const key of setupFields) el(`setup-${key}`).value = "";
  el("setup-history-mode").value = "none";
  el("setup-status").textContent = "";
  el("load-more-meetings").hidden = true;
  el("setup-drafts").hidden = true;
  el("setup-draft-select").replaceChildren();
  renderDocuments();
  renderHistorySelection();
}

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
  captureButton.disabled = !ready || capturePending || setupSaving || (!capturing && (!whisperReady || !hasDevices()));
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
  renderSetupControls();
  renderChatControls();
  renderWorkflowControls();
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
  showError();
  if (capturing) {
    capturePending = true;
    api.sendToAgent({ type: "STOP_CAPTURE" });
  } else if (setupDirty) {
    saveSetup(true);
  } else {
    startCapture();
  }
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
      resetSetup();
      resetWorkflows();
      clearChat();
      actionPending = editingAction = actionWatchId = null;
      actionItems = [];
      actionWatchAttempts = 0;
      el("action-status").textContent = "";
      renderActions();
      el("chat-scope").value = "selected";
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
    case "WORKFLOW_RESULT": {
      if (!workflowPending || message.request_id !== workflowPending.id) return;
      const operation = workflowPending.operation;
      workflowPending = null;
      if (!message.ok) {
        el("workflow-status").textContent = message.error || "Workflow request failed.";
      } else if (operation === "dashboard") {
        const data = message.result;
        const counts = data.task_counts || {};
        el("workflow-counts").textContent = `${data.meeting_count} meetings · ${counts.Pending || 0} pending · ${counts["In Progress"] || 0} in progress · ${counts.Completed || 0} completed · ${data.overdue_count || 0} overdue`;
        workflowRuns = data.recent_runs || [];
        if (!workflowRuns.some((run) => run.id === workflowRunId)) {
          workflowRunId = "";
          renderWorkflowResult();
        }
        renderWorkflowRecent();
        renderWorkflowHighlights();
        el("workflow-status").textContent = "Dashboard updated.";
      } else {
        const run = message.result;
        workflowRuns = [run, ...workflowRuns.filter((item) => item.id !== run.id)];
        workflowRunId = run.id;
        renderWorkflowRecent();
        renderWorkflowHighlights();
        renderWorkflowResult();
        el("workflow-status").textContent = operation === "run" ? "Report saved." : "Draft review saved.";
      }
      renderWorkflowControls();
      renderWorkflowMeetings();
      break;
    }
    case "ACTION_RESULT": {
      if (!actionPending || message.request_id !== actionPending.id) return;
      const pending = actionPending;
      actionPending = null;
      if (!message.ok) {
        el("action-status").textContent = message.error || "Action item request failed.";
      } else if (pending.operation === "list") {
        const items = message.result.items || [];
        actionItems = pending.append ? [...actionItems, ...items] : items;
        el("action-more").hidden = items.length < 100;
        renderActions();
      } else if (pending.operation === "update" || pending.operation === "delete") {
        editingAction = null;
        el("action-status").textContent = pending.operation === "update" ? "Task saved." : "Task deleted.";
        refreshActions();
      } else if (pending.operation === "extract" || pending.operation === "status") {
        const status = message.result.status;
        el("action-status").textContent = !message.result.worker_available ? "Action extraction worker is unavailable. Check Groq configuration."
          : `Extraction: ${status}.`;
        if (message.result.worker_available && ["pending", "running", "retry"].includes(status)) {
          actionWatchId = pending.meetingId;
          actionWatchAttempts = 0;
        } else {
          actionWatchId = null;
          if (status === "done") refreshActions();
        }
      }
      break;
    }
    case "CHAT_RESULT": {
      if (!chatPending || message.request_id !== chatPending.id) return;
      const question = chatPending.question;
      chatPending = null;
      if (message.ok) {
        chatMessages.push({ question, answer: message.answer, sources: message.sources,
          warnings: message.warnings, insufficient: message.insufficient });
        el("chat-question").value = "";
        el("chat-status").textContent = message.insufficient ? "Insufficient evidence." : "";
      } else {
        chatMessages.push({ question, answer: message.error || "Could not answer the question.", error: true });
        el("chat-status").textContent = "You can retry the question.";
      }
      chatMessages = chatMessages.slice(-20);
      renderChat();
      renderChatSelection();
      break;
    }
    case "SETUP_RESULT": {
      setupSaving = false;
      const shouldStart = startAfterSetup;
      startAfterSetup = false;
      if (!message.ok) {
        capturePending = false;
        el("setup-status").textContent = message.error || "Could not save setup.";
        el("meeting-setup-panel").open = true;
      } else {
        setupId = message.meeting_id;
        setupDirty = false;
        savedDocuments = message.documents || [];
        documentPaths = [];
        renderDocuments();
        const truncated = (message.documents || []).some((doc) => doc.truncated);
        el("setup-status").textContent = truncated ? "Saved. Some documents were shortened to 12,000 characters." : "Setup saved.";
        if (shouldStart) startCapture();
      }
      break;
    }
    case "SETUP_LIST": {
      if (!message.ok) {
        el("setup-status").textContent = message.error || "Could not load drafts.";
        break;
      }
      const drafts = message.setups || [];
      el("setup-draft-select").replaceChildren(...drafts.map((draft) => new Option(draft.title, draft.meeting_id)));
      el("setup-drafts").hidden = !drafts.length;
      el("setup-status").textContent = drafts.length ? "" : "No saved drafts.";
      break;
    }
    case "SETUP_LOADED": {
      setupSaving = false;
      if (!message.ok) {
        el("setup-status").textContent = message.error || "Could not load draft.";
        break;
      }
      const context = message.context;
      setupId = message.meeting_id;
      setupDirty = false;
      for (const key of setupFields) el(`setup-${key}`).value = context[key] || "";
      el("setup-history-mode").value = context.history_mode;
      selectedMeetings = new Set(context.meeting_ids || []);
      savedDocuments = context.documents || [];
      documentPaths = [];
      renderDocuments();
      renderHistorySelection();
      el("setup-status").textContent = "Draft loaded.";
      if (context.history_mode === "selected" && !historyLoaded) loadHistory();
      break;
    }
    case "MEETING_LIST":
      historyLoading = false;
      if (!message.ok) {
        el("setup-status").textContent = message.error || "Could not load meetings.";
        if (el("chat-scope").value === "selected") el("chat-status").textContent = message.error || "Could not load meetings.";
      } else {
        historyMeetings = message.offset ? [...historyMeetings, ...message.meetings] : message.meetings;
        historyLoaded = true;
        el("load-more-meetings").hidden = message.meetings.length < 100;
        renderHistorySelection();
        el("setup-status").textContent = historyMeetings.length ? "" : "No completed meetings yet.";
      }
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
      if (cloudConnected && el("setup-history-mode").value === "selected" && !historyLoaded) loadHistory();
      break;
    case "CAPTURE_STARTED":
      capturing = true;
      clearChat();
      el("chat-scope").value = "current";
      capturePending = false;
      startedAt = message.started_at * 1000;
      transcript = [];
      renderTranscript();
      setSuggestion(cloudConnected ? "listening" : "offline");
      el("setup-panel").open = false;
      break;
    case "CAPTURE_STOPPED":
      capturing = capturePending = thinking = false;
      actionWatchId = message.meeting_id || null;
      actionWatchAttempts = 0;
      historyLoaded = false;
      historyMeetings = [];
      if (setupId) {
        resetSetup();
      }
      startedAt = null;
      setLevels();
      if (["thinking", "listening", "offline"].includes(suggestionState)) setSuggestion("idle");
      renderHistorySelection();
      if (el("action-panel").open) setTimeout(pollActions, 1500);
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
for (const key of setupFields) {
  el(`setup-${key}`).addEventListener("input", () => { setupDirty = true; });
}
el("setup-history-mode").onchange = () => {
  setupDirty = true;
  renderSetupControls();
  if (el("setup-history-mode").value === "selected" && !historyLoaded) loadHistory();
};
el("load-more-meetings").onclick = loadHistory;
el("save-setup").onclick = () => saveSetup();
el("chat-ask").onclick = askChat;
el("chat-scope").onchange = () => {
  clearChat(false);
  if (el("chat-scope").value === "selected" && !historyLoaded) loadHistory();
  renderChatSelection();
  renderChatControls();
};
el("meeting-chat-panel").addEventListener("toggle", () => {
  if (el("meeting-chat-panel").open && el("chat-scope").value === "selected" && !historyLoaded) loadHistory();
});
el("chat-load-more").onclick = loadHistory;
el("intelligence-panel").addEventListener("toggle", () => {
  if (!el("intelligence-panel").open) return;
  sendWorkflow("dashboard");
  if (!historyLoaded) loadHistory();
});
el("workflow-run").onclick = () => sendWorkflow("run", {
  kind: el("workflow-kind").value, meeting_ids: [...workflowSelected] });
el("workflow-refresh").onclick = () => sendWorkflow("dashboard");
el("workflow-more").onclick = loadHistory;
el("workflow-recent").onchange = () => {
  workflowRunId = el("workflow-recent").value;
  renderWorkflowResult();
};

el("action-panel").addEventListener("toggle", () => {
  if (!el("action-panel").open) return;
  if (!historyLoaded) loadHistory();
  refreshActions();
});
el("action-refresh").onclick = () => { actionWatchAttempts = 0; refreshActions(); };
el("action-filter").onchange = () => refreshActions();
el("action-overdue").onchange = () => refreshActions();
el("action-meeting").onchange = renderActionControls;
el("action-more-meetings").onclick = loadHistory;
el("action-more").onclick = () => refreshActions(true);
el("action-extract").onclick = () => sendAction("extract", { meeting_id: el("action-meeting").value });
setInterval(pollActions, 15000);
el("list-setups").onclick = () => {
  if (!cloudConnected) return;
  api.sendToAgent({ type: "LIST_SETUPS" });
};
el("load-setup").onclick = () => {
  const meetingId = el("setup-draft-select").value;
  if (!meetingId || setupSaving || !cloudConnected) return;
  setupSaving = true;
  api.sendToAgent({ type: "LOAD_SETUP", meeting_id: meetingId });
  renderControls();
};
el("add-context-documents").onclick = async () => {
  try {
    const paths = await api.chooseContextDocuments();
    const combined = [...new Set([...documentPaths, ...paths])];
    if (combined.length + savedDocuments.length > 5) {
      el("setup-status").textContent = "Choose up to five documents.";
      return;
    }
    if (combined.length !== documentPaths.length) setupDirty = true;
    documentPaths = combined;
    renderDocuments();
  } catch {
    el("setup-status").textContent = "Could not open the file picker.";
  }
};
for (const input of [username, password, newPassword]) {
  input.addEventListener("keydown", (event) => {
    if (event.key === "Enter") submitAuth(authMode);
  });
}

setInterval(updateElapsed, 1000);
renderControls();
