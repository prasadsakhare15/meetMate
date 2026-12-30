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
      el("action-refresh").click();
      const listRequest = sent.at(-1);
      checks.actionList = listRequest.type === "ACTION_REQUEST" && listRequest.operation === "list";
      const task = { id: "task-id", description: "Send report", assignee: "Alex", status: "Pending",
        due_date: "2020-01-01", overdue: true, meeting_title: "Review", source_start: 12, source_text: "Alex will send report." };
      message({ type: "ACTION_RESULT", request_id: listRequest.request_id, ok: true, result: { items: [task] } });
      checks.actionSource = el("action-items").textContent.includes("Alex will send report.");
      el("action-items").querySelector("button").click();
      el("action-items").querySelector(".action-edit select").value = "Completed";
      el("action-items").querySelector(".action-edit button").click();
      const update = sent.at(-1);
      checks.actionUpdate = update.operation === "update" && update.changes.status === "Completed";
      message({ type: "ACTION_RESULT", request_id: update.request_id, ok: true, result: {} });
      const reload = sent.at(-1);
      message({ type: "ACTION_RESULT", request_id: reload.request_id, ok: true, result: { items: [] } });
      el("test-audio").click();
      checks.testCommand = sent.at(-1).type === "TEST_AUDIO";
      message({ type: "AUDIO_TEST", active: true });
      message({ type: "AUDIO_LEVELS", levels: { YOU: .25, OTHERS: .49 } });
      checks.meters = el("you-level").value === .5 && el("others-level").value === .7;
      message({ type: "AUDIO_TEST", active: false });
      el("setup-history-mode").value = "selected";
      el("setup-history-mode").dispatchEvent(new Event("change"));
      checks.loadHistory = sent.at(-1).type === "LIST_MEETINGS";
      message({ type: "MEETING_LIST", ok: true, offset: 0,
        meetings: [{ meeting_id: "previous", title: "Planning", started_at: 1700000000 }] });
      el("workflow-refresh").click();
      const dashboard = sent.at(-1);
      checks.workflowDashboard = dashboard.type === "WORKFLOW_REQUEST" && dashboard.operation === "dashboard";
      message({ type: "WORKFLOW_RESULT", request_id: dashboard.request_id, ok: true,
        result: { meeting_count: 1, task_counts: { Pending: 2 }, recent_runs: [] } });
      checks.workflowCounts = el("workflow-counts").textContent.includes("2 pending");
      el("workflow-meetings").querySelector("input").click();
      el("workflow-kind").value = "follow_up_email";
      el("workflow-run").click();
      const workflow = sent.at(-1);
      checks.workflowSelection = workflow.operation === "run" && workflow.meeting_ids[0] === "previous";
      const run = { id: "run", kind: "follow_up_email", status: "draft", updated_at: 10, created_at: 10,
        result: { subject: "Follow-up", body: "Hello", claims: [{ text: "Use SQLite", source_ids: ["S1"] }],
          sources: [{ source_id: "S1", meeting_title: "Planning", start: 12, end: 15 }] } };
      message({ type: "WORKFLOW_RESULT", request_id: workflow.request_id, ok: true, result: run });
      checks.workflowSource = el("workflow-result").textContent.includes("Planning · 00:12");
      [...el("workflow-result").querySelectorAll("button")].find((button) => button.textContent === "Approve draft").click();
      const review = sent.at(-1);
      checks.workflowApproval = review.operation === "review" && review.review.approve && review.review.version === 10;
      message({ type: "WORKFLOW_RESULT", request_id: review.request_id, ok: true,
        result: { ...run, status: "approved", updated_at: 11 } });
      el("setup-history-list").querySelector("input").click();
      el("setup-title").value = "Review";
      el("setup-title").dispatchEvent(new Event("input"));
      el("save-setup").click();
      checks.saveSetup = sent.at(-1).type === "SAVE_SETUP" && sent.at(-1).context.title === "Review"
        && sent.at(-1).context.meeting_ids[0] === "previous";
      message({ type: "SETUP_RESULT", ok: true, meeting_id: "draft-id", documents: [] });
      el("setup-notes").value = "Review risks";
      el("setup-notes").dispatchEvent(new Event("input"));
      el("capture-btn").click();
      checks.saveBeforeStart = sent.at(-1).type === "SAVE_SETUP" && el("capture-btn").disabled;
      message({ type: "SETUP_RESULT", ok: true, meeting_id: "draft-id", documents: [] });
      checks.start = sent.at(-1).type === "START_CAPTURE" && sent.at(-1).meeting_id === "draft-id";
      message({ type: "CAPTURE_STARTED", started_at: Date.now() / 1000 - 12 });
      el("chat-question").value = "Which database?";
      el("chat-ask").click();
      const chatRequest = sent.at(-1);
      checks.chatRequest = chatRequest.type === "ASK_CHAT" && chatRequest.scope === "current" && el("chat-ask").disabled;
      message({ type: "CHAT_RESULT", request_id: chatRequest.request_id, ok: true,
        answer: "SQLite", sources: [{ source_id: "S1", meeting_title: "Review", start: 12, text: "We chose SQLite." }] });
      checks.chatCitation = el("chat-messages").textContent.includes("We chose SQLite.")
        && el("chat-messages").querySelector("summary").textContent.includes("00:12");
      el("chat-question").value = "Why?";
      el("chat-ask").click();
      const followup = sent.at(-1);
      checks.chatFollowup = followup.turns.length === 1 && followup.turns[0].answer === "SQLite";
      message({ type: "CHAT_RESULT", request_id: followup.request_id, ok: false, error: "Unavailable" });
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
      checks.setupCleared = el("setup-title").value === "";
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
