import argparse
import json
import os
import subprocess
import sys
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

from jira_harness import list_presets, safe_token

PAGE_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>JIRA Engagement Setup</title>
  <style>
    :root {
      --bg: #f4f7fb;
      --panel: #ffffff;
      --border: #e5eaf2;
      --text: #10233e;
      --muted: #61738d;
      --accent: #2a5bff;
      --accent-soft: #eaf0ff;
      --success-bg: #ecfdf3;
      --success: #0f7a42;
      --error-bg: #fef3f2;
      --error: #b42318;
      --radius: 14px;
    }
    * { box-sizing: border-box; font-family: "Segoe UI", Arial, sans-serif; }
    body { margin: 0; background: var(--bg); color: var(--text); }
    .shell { max-width: 1180px; margin: 28px auto; padding: 0 20px; }
    .header { margin-bottom: 16px; }
    .title { margin: 0 0 6px 0; font-size: 30px; font-weight: 650; }
    .subtitle { margin: 0; color: var(--muted); font-size: 14px; }
    .layout { display: grid; grid-template-columns: 1.25fr 1fr; gap: 16px; align-items: start; }
    .card {
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      padding: 18px;
      box-shadow: 0 4px 14px rgba(16, 24, 40, 0.04);
    }
    .section-title { margin: 0 0 8px 0; font-size: 18px; font-weight: 600; }
    .section-subtitle { margin: 0 0 14px 0; color: var(--muted); font-size: 13px; line-height: 1.4; }
    .stepper { display: flex; gap: 8px; margin-bottom: 14px; flex-wrap: wrap; }
    .step-pill {
      border: 1px solid var(--border);
      border-radius: 999px;
      padding: 6px 10px;
      font-size: 12px;
      color: var(--muted);
      background: #fff;
    }
    .step-pill.active {
      border-color: #bfd0ff;
      background: var(--accent-soft);
      color: var(--accent);
      font-weight: 600;
    }
    .step-panel { display: none; }
    .step-panel.active { display: block; }
    .grid { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; }
    .field { display: flex; flex-direction: column; gap: 6px; margin-bottom: 10px; }
    label { font-size: 13px; font-weight: 600; color: #32455f; }
    input, select {
      width: 100%;
      border: 1px solid #d5deea;
      border-radius: 10px;
      padding: 10px 11px;
      font-size: 14px;
      background: #fff;
      color: var(--text);
    }
    .hint { font-size: 12px; color: var(--muted); line-height: 1.35; }
    .row { display: flex; gap: 12px; align-items: center; flex-wrap: wrap; }
    .toggle { display: flex; align-items: center; gap: 8px; font-size: 13px; color: #344054; }
    .toggle input { width: 16px; height: 16px; }
    .actions { display: flex; gap: 10px; margin-top: 12px; }
    .btn {
      border: 0;
      border-radius: 10px;
      padding: 10px 14px;
      font-size: 14px;
      cursor: pointer;
      font-weight: 600;
    }
    .btn-primary { background: var(--accent); color: #fff; }
    .btn-primary:hover { background: #224cd9; }
    .btn-secondary { background: #eef2ff; color: #25324d; }
    .btn-ghost { background: #f7f9fc; color: #334257; border: 1px solid #dde4ef; }
    .status { margin-top: 14px; border-radius: 10px; padding: 10px 12px; font-size: 13px; display: none; white-space: pre-wrap; }
    .status.success { display: block; background: var(--success-bg); color: var(--success); border: 1px solid #b7ebcd; }
    .status.error { display: block; background: var(--error-bg); color: var(--error); border: 1px solid #fecdca; }
    .review {
      border: 1px solid var(--border);
      border-radius: 10px;
      background: #fbfcff;
      padding: 10px;
      font-size: 13px;
      line-height: 1.45;
    }
    .review strong { color: #23324d; }
    .mini { color: var(--muted); font-size: 12px; margin: 8px 0 0 0; }
    .output {
      margin-top: 12px;
      padding: 10px;
      border-radius: 10px;
      border: 1px solid var(--border);
      background: #fbfcff;
      font-family: Consolas, "Courier New", monospace;
      font-size: 12px;
      white-space: pre-wrap;
      max-height: 420px;
      overflow: auto;
    }
    @media (max-width: 1000px) {
      .layout { grid-template-columns: 1fr; }
      .grid { grid-template-columns: 1fr; }
    }
  </style>
</head>
<body>
  <div class="shell">
    <div class="header">
      <h1 class="title">JIRA Engagement Setup</h1>
      <p class="subtitle">Step-by-step setup for business users. This workflow creates and validates real project files.</p>
    </div>

    <div class="layout">
      <div class="card">
        <h2 class="section-title">Engagement Wizard</h2>
        <p class="section-subtitle">Follow each step. You can move back at any time before generating files.</p>

        <div class="stepper">
          <div class="step-pill active" data-step-pill="1">1. Connection</div>
          <div class="step-pill" data-step-pill="2">2. Delivery Scope</div>
          <div class="step-pill" data-step-pill="3">3. Outputs</div>
          <div class="step-pill" data-step-pill="4">4. Review and Generate</div>
        </div>

        <form id="initForm">
          <div class="step-panel active" data-step="1">
            <div class="grid">
              <div class="field">
                <label>Preset</label>
                <select id="preset"></select>
                <div class="hint">Select the closest operating model.</div>
              </div>
              <div class="field">
                <label>Client Name</label>
                <input id="client" value="Acme Co" />
                <div class="hint">Displayed in output and run summaries.</div>
              </div>
              <div class="field">
                <label>Engagement / Account</label>
                <input id="account" value="NorthAmerica" />
              </div>
              <div class="field">
                <label>Project Key</label>
                <input id="projectKey" value="ACME" />
                <div class="hint">Short Jira project key (for report filters).</div>
              </div>
              <div class="field">
                <label>Project Name</label>
                <input id="projectName" value="Acme Delivery Program" />
              </div>
              <div class="field">
                <label>Jira Base URL</label>
                <input id="jiraUrl" value="https://your-domain.atlassian.net" />
              </div>
              <div class="field">
                <label>Authentication Method</label>
                <select id="authMode">
                  <option value="basic_env">Email + API token</option>
                  <option value="bearer_env">Bearer token</option>
                </select>
                <div class="hint">Only variable names are stored. Secrets are never stored in the config.</div>
              </div>
              <div class="field">
                <label>Username Environment Variable</label>
                <input id="usernameEnv" value="JIRA_API_EMAIL" />
              </div>
              <div class="field">
                <label>Token Environment Variable</label>
                <input id="tokenEnv" value="JIRA_API_TOKEN" />
              </div>
            </div>
          </div>

          <div class="step-panel" data-step="2">
            <div class="grid">
              <div class="field">
                <label>Enabled Routes</label>
                <input id="routes" value="change,raid,defect,agile" />
                <div class="hint">Comma-separated values: change, raid, defect, agile.</div>
              </div>
              <div class="field">
                <label>Optional Sample Export CSV Path</label>
                <input id="sampleExport" placeholder="C:\\extracts\\sample_export.csv" />
                <div class="hint">If provided, setup automatically analyzes issue types, statuses, and field mapping coverage.</div>
              </div>
            </div>
            <div class="row">
              <label class="toggle"><input id="enableApi" type="checkbox" checked /> Enable API Pulls</label>
            </div>
          </div>

          <div class="step-panel" data-step="3">
            <div class="grid">
              <div class="field">
                <label>Insight Mode</label>
                <select id="insightMode">
                  <option value="export">Standard Export</option>
                  <option value="cr-review-export">CR Review Export</option>
                  <option value="key-review-export">Key Review Export</option>
                </select>
              </div>
              <div class="field">
                <label>Insight Selection Strategy</label>
                <select id="selectionMode">
                  <option value="smart">Smart</option>
                  <option value="full">Full</option>
                </select>
              </div>
            </div>
            <div class="row">
              <label class="toggle"><input id="enableDashboard" type="checkbox" checked /> Enable Dashboard Build</label>
              <label class="toggle"><input id="enableInsight" type="checkbox" /> Enable Insight Workflow</label>
            </div>
          </div>

          <div class="step-panel" data-step="4">
            <div class="review" id="reviewPanel"></div>
            <p class="mini">When generated, this writes to config\\profiles and engagements\\ using your values.</p>
          </div>

          <div class="actions">
            <button class="btn btn-ghost" type="button" id="backBtn">Back</button>
            <button class="btn btn-secondary" type="button" id="nextBtn">Next</button>
            <button class="btn btn-primary" type="submit" id="generateBtn" style="display:none;">Generate Configuration and Workspace</button>
          </div>
          <div id="initStatus" class="status"></div>
        </form>
      </div>

      <div class="card">
        <h2 class="section-title">Validate Engagement</h2>
        <p class="section-subtitle">Run a confidence check on generated or existing configurations.</p>
        <div class="field">
          <label>Config Path</label>
          <input id="validateConfigPath" placeholder="C:\\...\\config\\profiles\\jira_pipeline_config_client_account.json" />
        </div>
        <div class="row">
          <label class="toggle"><input id="checkConnectivity" type="checkbox" /> Check Jira Connectivity</label>
          <label class="toggle"><input id="checkReports" type="checkbox" /> Probe Report Queries</label>
        </div>
        <div class="actions">
          <button class="btn btn-secondary" type="button" id="validateBtn">Run Validation</button>
        </div>
        <div id="validateStatus" class="status"></div>
        <div class="mini">Validation and generation run real backend commands, not a simulated preview.</div>
      </div>
    </div>

    <div class="card" style="margin-top:16px;">
      <h2 class="section-title">Execution Output</h2>
      <div id="output" class="output">Waiting for actions...</div>
    </div>
  </div>

  <script>
    const output = document.getElementById("output");
    const initStatus = document.getElementById("initStatus");
    const validateStatus = document.getElementById("validateStatus");
    const validateConfigPath = document.getElementById("validateConfigPath");
    const reviewPanel = document.getElementById("reviewPanel");
    const stepPanels = Array.from(document.querySelectorAll(".step-panel"));
    const stepPills = Array.from(document.querySelectorAll(".step-pill"));
    const backBtn = document.getElementById("backBtn");
    const nextBtn = document.getElementById("nextBtn");
    const generateBtn = document.getElementById("generateBtn");
    let currentStep = 1;

    function setOutput(payload) {
      output.textContent = JSON.stringify(payload, null, 2);
    }

    function showStatus(target, kind, text) {
      target.className = "status " + kind;
      target.textContent = text;
    }

    function gatherPayload() {
      return {
        preset: document.getElementById("preset").value,
        client: document.getElementById("client").value.trim(),
        account: document.getElementById("account").value.trim(),
        project_key: document.getElementById("projectKey").value.trim(),
        project_name: document.getElementById("projectName").value.trim(),
        jira_base_url: document.getElementById("jiraUrl").value.trim(),
        auth_mode: document.getElementById("authMode").value,
        username_env: document.getElementById("usernameEnv").value.trim(),
        token_env: document.getElementById("tokenEnv").value.trim(),
        routes: document.getElementById("routes").value.trim(),
        insight_mode: document.getElementById("insightMode").value,
        selection_mode: document.getElementById("selectionMode").value,
        sample_export: document.getElementById("sampleExport").value.trim(),
        enable_api: document.getElementById("enableApi").checked,
        enable_dashboard: document.getElementById("enableDashboard").checked,
        enable_insight: document.getElementById("enableInsight").checked
      };
    }

    function validateStep(step) {
      const payload = gatherPayload();
      if (step === 1) {
        if (!payload.client || !payload.account || !payload.project_key || !payload.project_name || !payload.jira_base_url || !payload.token_env) {
          showStatus(initStatus, "error", "Please complete all required fields in this step.");
          return false;
        }
        if (!payload.jira_base_url.startsWith("https://")) {
          showStatus(initStatus, "error", "Jira base URL must begin with https://");
          return false;
        }
      }
      if (step === 2) {
        if (!payload.routes) {
          showStatus(initStatus, "error", "Please provide at least one enabled route.");
          return false;
        }
      }
      initStatus.className = "status";
      return true;
    }

    function updateReview() {
      const payload = gatherPayload();
      reviewPanel.innerHTML = `
        <div><strong>Preset:</strong> ${payload.preset}</div>
        <div><strong>Client / Account:</strong> ${payload.client} / ${payload.account}</div>
        <div><strong>Project:</strong> ${payload.project_key} (${payload.project_name})</div>
        <div><strong>Jira URL:</strong> ${payload.jira_base_url}</div>
        <div><strong>Auth Mode:</strong> ${payload.auth_mode}</div>
        <div><strong>Routes:</strong> ${payload.routes}</div>
        <div><strong>API Enabled:</strong> ${payload.enable_api}</div>
        <div><strong>Dashboard Enabled:</strong> ${payload.enable_dashboard}</div>
        <div><strong>Insight Enabled:</strong> ${payload.enable_insight} (${payload.insight_mode}, ${payload.selection_mode})</div>
        <div><strong>Sample Export:</strong> ${payload.sample_export || "Not provided"}</div>
      `;
    }

    function renderStep() {
      stepPanels.forEach((panel) => panel.classList.remove("active"));
      stepPills.forEach((pill) => pill.classList.remove("active"));
      document.querySelector(`.step-panel[data-step="${currentStep}"]`).classList.add("active");
      document.querySelector(`.step-pill[data-step-pill="${currentStep}"]`).classList.add("active");
      backBtn.style.display = currentStep === 1 ? "none" : "inline-block";
      nextBtn.style.display = currentStep === 4 ? "none" : "inline-block";
      generateBtn.style.display = currentStep === 4 ? "inline-block" : "none";
      if (currentStep === 4) {
        updateReview();
      }
    }

    async function loadPresets() {
      const resp = await fetch("/api/presets");
      const data = await resp.json();
      const sel = document.getElementById("preset");
      sel.innerHTML = "";
      for (const preset of data.presets) {
        const opt = document.createElement("option");
        opt.value = preset;
        opt.textContent = preset;
        sel.appendChild(opt);
      }
      if (data.presets.includes("delivery_full")) {
        sel.value = "delivery_full";
      }
    }

    backBtn.addEventListener("click", () => {
      if (currentStep > 1) {
        currentStep -= 1;
        renderStep();
      }
    });

    nextBtn.addEventListener("click", () => {
      if (!validateStep(currentStep)) {
        return;
      }
      if (currentStep < 4) {
        currentStep += 1;
        renderStep();
      }
    });

    document.getElementById("authMode").addEventListener("change", (e) => {
      const authMode = e.target.value;
      const username = document.getElementById("usernameEnv");
      const token = document.getElementById("tokenEnv");
      if (authMode === "bearer_env") {
        username.value = "";
        token.value = "JIRA_API_BEARER_TOKEN";
      } else {
        if (!username.value) username.value = "JIRA_API_EMAIL";
        if (!token.value || token.value === "JIRA_API_BEARER_TOKEN") token.value = "JIRA_API_TOKEN";
      }
    });

    document.getElementById("initForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      if (!validateStep(4)) {
        return;
      }
      initStatus.className = "status";
      const payload = gatherPayload();
      const resp = await fetch("/api/init", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload)
      });
      const data = await resp.json();
      setOutput(data);
      if (resp.ok && data.status === "ok") {
        showStatus(initStatus, "success", "Configuration and workspace generated successfully.");
        if (data.config_path) {
          validateConfigPath.value = data.config_path;
        }
      } else {
        showStatus(initStatus, "error", "Generation failed. Review output details.");
      }
    });

    document.getElementById("validateBtn").addEventListener("click", async () => {
      validateStatus.className = "status";
      const payload = {
        config_path: validateConfigPath.value,
        check_connectivity: document.getElementById("checkConnectivity").checked,
        check_reports: document.getElementById("checkReports").checked
      };
      const resp = await fetch("/api/validate", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload)
      });
      const data = await resp.json();
      setOutput(data);
      if (resp.ok && data.error_count === 0) {
        showStatus(validateStatus, "success", "Validation passed.");
      } else {
        showStatus(validateStatus, "error", "Validation found issues. Review output details.");
      }
    });

    renderStep();
    loadPresets().catch((err) => setOutput({ status: "error", message: err.message }));
  </script>
</body>
</html>
"""


def parse_json_body(handler):
    content_length = int(handler.headers.get("Content-Length", "0"))
    raw = handler.rfile.read(content_length) if content_length > 0 else b"{}"
    if not raw:
        return {}
    return json.loads(raw.decode("utf-8"))


def json_response(handler, status, payload):
    body = json.dumps(payload, indent=2).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def run_harness_command(root, args):
    harness_path = os.path.join(root, "scripts", "jira_harness.py")
    command = [sys.executable, harness_path] + args
    proc = subprocess.run(command, capture_output=True, text=True)
    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()
    payload = None
    if stdout:
        try:
            payload = json.loads(stdout)
        except json.JSONDecodeError:
            payload = {"stdout": stdout}
    if proc.returncode != 0:
        error_payload = {
            "status": "error",
            "return_code": proc.returncode,
            "stdout": stdout,
            "stderr": stderr,
        }
        return proc.returncode, error_payload
    if payload is None:
        payload = {"status": "ok", "stdout": stdout}
    return 0, payload


def normalize_routes(raw_routes):
    if not raw_routes:
        return "change,raid,defect,agile"
    tokens = [safe_token(part) for part in str(raw_routes).split(",") if str(part).strip()]
    unique = []
    for token in tokens:
        if token and token not in unique:
            unique.append(token)
    return ",".join(unique)


class SetupHandler(BaseHTTPRequestHandler):
    root_path = "."

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/":
            body = PAGE_HTML.encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if parsed.path == "/api/presets":
            presets = list_presets(self.root_path)
            json_response(self, HTTPStatus.OK, {"presets": presets})
            return
        json_response(self, HTTPStatus.NOT_FOUND, {"status": "error", "message": "Not found"})

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path == "/api/init":
            self.handle_init()
            return
        if parsed.path == "/api/validate":
            self.handle_validate()
            return
        json_response(self, HTTPStatus.NOT_FOUND, {"status": "error", "message": "Not found"})

    def handle_init(self):
        try:
            body = parse_json_body(self)
            required = ["preset", "client", "account", "project_key", "project_name", "jira_base_url", "auth_mode", "token_env"]
            missing = [field for field in required if not str(body.get(field, "")).strip()]
            if missing:
                json_response(
                    self,
                    HTTPStatus.BAD_REQUEST,
                    {"status": "error", "message": f"Missing required fields: {', '.join(missing)}"},
                )
                return

            slug = f"{safe_token(body['client'])}_{safe_token(body['account'])}"
            config_output = os.path.join(self.root_path, "config", "profiles", f"jira_pipeline_config_{slug}.json")
            workspace_root = os.path.join(self.root_path, "engagements")
            cmd = [
                "init",
                "--root",
                self.root_path,
                "--preset",
                str(body["preset"]),
                "--client",
                str(body["client"]),
                "--account",
                str(body["account"]),
                "--project-key",
                str(body["project_key"]).upper(),
                "--project-name",
                str(body["project_name"]),
                "--jira-base-url",
                str(body["jira_base_url"]),
                "--auth-mode",
                str(body["auth_mode"]),
                "--token-env",
                str(body["token_env"]),
                "--routes",
                normalize_routes(body.get("routes", "")),
                "--insight-mode",
                str(body.get("insight_mode", "export")),
                "--selection-mode",
                str(body.get("selection_mode", "smart")),
                "--non-interactive",
                "--config-output",
                config_output,
                "--workspace-root",
                workspace_root,
            ]
            if body.get("sample_export"):
                cmd.extend(["--sample-export", str(body["sample_export"])])
            if str(body.get("auth_mode", "")).strip().lower() == "basic_env":
                username_env = str(body.get("username_env", "JIRA_API_EMAIL")).strip() or "JIRA_API_EMAIL"
                cmd.extend(["--username-env", username_env])
            if bool(body.get("enable_api", False)):
                cmd.append("--enable-api")
            else:
                cmd.append("--disable-api")
            if bool(body.get("enable_dashboard", True)):
                cmd.append("--enable-dashboard")
            else:
                cmd.append("--disable-dashboard")
            if bool(body.get("enable_insight", False)):
                cmd.append("--enable-insight")
            else:
                cmd.append("--disable-insight")

            rc, payload = run_harness_command(self.root_path, cmd)
            if rc != 0:
                json_response(self, HTTPStatus.BAD_REQUEST, payload)
                return
            payload["write_back_confirmed"] = {
                "config_exists": os.path.exists(payload.get("config_path", "")),
                "workspace_exists": os.path.exists(payload.get("workspace", {}).get("workspace_dir", "")),
            }
            json_response(self, HTTPStatus.OK, payload)
        except Exception as exc:
            json_response(self, HTTPStatus.INTERNAL_SERVER_ERROR, {"status": "error", "message": str(exc)})

    def handle_validate(self):
        try:
            body = parse_json_body(self)
            config_path = str(body.get("config_path", "")).strip()
            if not config_path:
                json_response(self, HTTPStatus.BAD_REQUEST, {"status": "error", "message": "config_path is required."})
                return
            cmd = ["validate", "--root", self.root_path, "--config", config_path]
            if bool(body.get("check_connectivity", False)):
                cmd.append("--check-connectivity")
            if bool(body.get("check_reports", False)):
                cmd.append("--check-reports")
            rc, payload = run_harness_command(self.root_path, cmd)
            if rc != 0:
                json_response(self, HTTPStatus.BAD_REQUEST, payload)
                return
            json_response(self, HTTPStatus.OK, payload)
        except Exception as exc:
            json_response(self, HTTPStatus.INTERNAL_SERVER_ERROR, {"status": "error", "message": str(exc)})

    def log_message(self, format, *args):
        return


def main():
    parser = argparse.ArgumentParser(description="Local web GUI for JIRA engagement setup and validation.")
    parser.add_argument("--root", default=".", help="Root JIRA folder path.")
    parser.add_argument("--host", default="127.0.0.1", help="Host interface to bind.")
    parser.add_argument("--port", type=int, default=8765, help="Port to bind.")
    args = parser.parse_args()

    root = os.path.abspath(args.root)
    SetupHandler.root_path = root
    server = ThreadingHTTPServer((args.host, args.port), SetupHandler)
    print(f"JIRA setup GUI running at http://{args.host}:{args.port}")
    print(f"Project root: {root}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
