"""Insta Migrator web app - paste a reel link from any device and post it."""

import hmac
import io
import os
import shutil
import tempfile
import threading
import time
import traceback
import uuid
from datetime import timedelta
from pathlib import Path

from flask import Flask, jsonify, redirect, render_template_string, request, send_file, session, url_for

import migrate

app = Flask(__name__)
app.secret_key = os.getenv("SECRET_KEY") or os.urandom(32)
app.permanent_session_lifetime = timedelta(days=30)
APP_PASSWORD = os.getenv("APP_PASSWORD", "")

# ---------- jobs (one at a time, kept in memory) ----------


class Job:
    def __init__(self, url: str, kind: str = "post"):
        self.id = uuid.uuid4().hex
        self.url = url
        self.kind = kind  # post | download
        self.state = "running"  # running | need_code | done | error
        self.lines: list[str] = []
        self.result = ""
        self.caption = ""
        self.file: Path | None = None  # download jobs: the video waiting to be fetched
        self.tmpdir = ""
        self.code_prompt = ""
        self._code = ""
        self._code_event = threading.Event()

    def log(self, msg: str):
        self.lines.append(msg)

    def ask_code(self, username, choice) -> str:
        """Called by the worker when Instagram wants a security code; waits for the browser."""
        self.code_prompt = f"Instagram sent a security code ({choice}). Enter it:"
        self._code_event.clear()
        self.state = "need_code"
        self.log("Waiting for security code...")
        got = self._code_event.wait(timeout=600)
        self.state = "running"
        return self._code if got else ""

    def give_code(self, code: str):
        self._code = code.strip()
        self._code_event.set()

    def cleanup(self):
        if self.tmpdir:
            shutil.rmtree(self.tmpdir, ignore_errors=True)
            self.tmpdir = ""
            self.file = None

    def run(self):
        try:
            if self.kind == "download":
                self.tmpdir = tempfile.mkdtemp(prefix="dl_")
                self.file, self.caption, _ = migrate.download_video(self.url, Path(self.tmpdir), log=self.log)
                self.log("Ready - your browser is saving the video.")
            else:
                self.result = migrate.migrate(self.url, log=self.log, code_handler=self.ask_code)
            self.state = "done"
        except migrate.MigrateError as e:
            self.log("Error: " + str(e))
            self.state = "error"
        except Exception as e:
            traceback.print_exc()
            if self.kind == "post":
                migrate.reset_client()
            self.log(f"Error: {type(e).__name__}: {e}")
            self.state = "error"
        if self.state == "error":
            self.cleanup()

    def as_dict(self):
        return {"id": self.id, "kind": self.kind, "state": self.state, "log": self.lines,
                "result": self.result, "caption": self.caption,
                "has_file": self.file is not None, "code_prompt": self.code_prompt}


jobs: dict[str, Job] = {}
current: Job | None = None
jobs_lock = threading.Lock()


# ---------- auth ----------


def logged_in() -> bool:
    return session.get("ok") is True


@app.before_request
def require_login():
    if request.endpoint in ("login", "health", "static"):
        return
    if not APP_PASSWORD:
        return "APP_PASSWORD is not set on the server.", 500
    if not logged_in():
        if request.path.startswith("/api/"):
            return jsonify(error="Not logged in"), 401
        return redirect(url_for("login"))


@app.route("/login", methods=["GET", "POST"])
def login():
    error = ""
    if request.method == "POST":
        if APP_PASSWORD and hmac.compare_digest(request.form.get("password", ""), APP_PASSWORD):
            session.permanent = True
            session["ok"] = True
            return redirect(url_for("index"))
        time.sleep(1)  # slow down guessing
        error = "Wrong password"
    return render_template_string(LOGIN_HTML, error=error)


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/health")
def health():
    return "ok"


# ---------- pages & API ----------


@app.route("/")
def index():
    return render_template_string(INDEX_HTML)


def start_job(kind: str):
    global current
    url = (request.get_json(silent=True) or {}).get("url", "").strip()
    if not url:
        return jsonify(error="Paste a reel link first."), 400
    with jobs_lock:
        if current and current.state in ("running", "need_code"):
            return jsonify(error="Another reel is still being processed. Wait for it to finish."), 409
        for old in jobs.values():  # a video nobody fetched shouldn't pile up on the server
            old.cleanup()
        job = Job(url, kind)
        jobs[job.id] = job
        current = job
    threading.Thread(target=job.run, daemon=True).start()
    return jsonify(job.as_dict())


@app.post("/api/post")
def api_post():
    return start_job("post")


@app.post("/api/download")
def api_download():
    return start_job("download")


@app.get("/api/job/<job_id>/file")
def api_file(job_id):
    job = jobs.get(job_id)
    if not job or not job.file or not job.file.exists():
        return "This video is no longer available. Download it again.", 404
    name = job.file.name
    data = job.file.read_bytes()  # reels are small; read it, then delete the server copy
    job.cleanup()
    return send_file(io.BytesIO(data), as_attachment=True, download_name=name, mimetype="video/mp4")


@app.get("/api/job/<job_id>")
def api_job(job_id):
    job = jobs.get(job_id)
    if not job:
        return jsonify(error="Job not found (the server may have restarted)."), 404
    return jsonify(job.as_dict())


@app.post("/api/job/<job_id>/code")
def api_code(job_id):
    job = jobs.get(job_id)
    if not job or job.state != "need_code":
        return jsonify(error="No code is being asked for right now."), 400
    job.give_code((request.get_json(silent=True) or {}).get("code", ""))
    return jsonify(ok=True)


# ---------- HTML ----------

BASE_CSS = """
*{box-sizing:border-box}
body{margin:0;font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;background:#f4f4f5;color:#18181b}
.card{max-width:560px;margin:6vh auto;background:#fff;border-radius:14px;padding:24px;box-shadow:0 1px 3px rgba(0,0,0,.08)}
h1{font-size:20px;margin:0 0 16px}
input{width:100%;font-size:16px;padding:12px;border:1px solid #d4d4d8;border-radius:10px}
button{font-size:16px;padding:12px 16px;border:0;border-radius:10px;background:#2563eb;color:#fff;font-weight:600;cursor:pointer}
button:disabled{background:#93a3c4;cursor:default}
button.secondary{background:#e4e4e7;color:#18181b}
.row{display:flex;gap:8px;margin-top:10px}
.row input{flex:1}
.err{color:#b91c1c;margin-top:10px}
pre{background:#18181b;color:#e4e4e7;padding:12px;border-radius:10px;font-size:13px;white-space:pre-wrap;min-height:120px;max-height:45vh;overflow:auto}
.top{display:flex;justify-content:space-between;align-items:center}
.top a{color:#71717a;font-size:14px}
.ok{background:#dcfce7;color:#166534;padding:12px;border-radius:10px;margin-top:10px;word-break:break-all}
.ok a{color:#166534;font-weight:600}
.hidden{display:none}
textarea{width:100%;font:14px system-ui,sans-serif;padding:10px;border:1px solid #d4d4d8;border-radius:10px;resize:vertical}
#capbox .top button{padding:6px 12px;font-size:14px}
@media (prefers-color-scheme:dark){body{background:#09090b;color:#f4f4f5}.card{background:#18181b}
input,textarea{background:#27272a;color:#f4f4f5;border-color:#3f3f46}button.secondary{background:#3f3f46;color:#f4f4f5}}
"""

LOGIN_HTML = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Insta Migrator</title>
<style>""" + BASE_CSS + """</style></head><body><div class="card">
<h1>Insta Migrator</h1>
<form method="post"><input type="password" name="password" placeholder="App password" autofocus>
<div class="row"><button type="submit" style="width:100%">Log in</button></div></form>
{% if error %}<div class="err">{{ error }}</div>{% endif %}
</div></body></html>"""

INDEX_HTML = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Insta Migrator</title>
<style>""" + BASE_CSS + """</style></head><body><div class="card">
<div class="top"><h1>Insta Migrator</h1><a href="/logout">Log out</a></div>
<label for="url">Reel link</label>
<div class="row"><input id="url" type="url" placeholder="https://www.instagram.com/reel/..." autocomplete="off">
<button class="secondary" id="paste" type="button">Paste</button></div>
<div class="row"><button id="download" class="secondary" style="flex:1">Download</button>
<button id="post" style="flex:1">Post reel</button></div>
<div id="codebox" class="hidden"><p id="codeprompt"></p>
<div class="row"><input id="code" inputmode="numeric" placeholder="Security code"><button id="sendcode">Send</button></div></div>
<div id="ok" class="ok hidden"></div>
<div id="capbox" class="hidden"><div class="top"><p>Caption:</p><button class="secondary" id="copycap" type="button">Copy</button></div>
<textarea id="caption" readonly rows="5"></textarea></div>
<div id="err" class="err"></div>
<p>Log:</p><pre id="log"></pre>
</div>
<script>
const $ = id => document.getElementById(id);
let jobId = null, timer = null;

async function api(path, body) {
  const r = await fetch(path, body ? {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(body)} : {});
  if (r.status === 401) { location.href = "/login"; throw new Error("login"); }
  const data = await r.json();
  if (!r.ok) throw new Error(data.error || "Request failed");
  return data;
}

function show(job) {
  $("log").textContent = job.log.join("\\n");
  $("log").scrollTop = $("log").scrollHeight;
  $("codebox").classList.toggle("hidden", job.state !== "need_code");
  $("codeprompt").textContent = job.code_prompt;
  const busy = job.state === "running" || job.state === "need_code";
  setBusy(busy, job.kind);
  if (job.state === "done" && job.kind === "post") {
    $("ok").innerHTML = 'Posted! <a target="_blank" rel="noopener"></a>';
    $("ok").querySelector("a").href = job.result; $("ok").querySelector("a").textContent = job.result;
    $("ok").classList.remove("hidden"); $("url").value = "";
  }
  if (job.state === "done" && job.kind === "download") {
    const fileUrl = "/api/job/" + job.id + "/file";
    if (job.has_file && localStorage.getItem("fetched") !== job.id) {
      localStorage.setItem("fetched", job.id);
      const a = document.createElement("a"); a.href = fileUrl; a.download = ""; document.body.appendChild(a); a.click(); a.remove();
    }
    $("ok").innerHTML = 'Downloaded! If it didn\\'t save, <a href="' + fileUrl + '" download>tap here</a>.';
    $("ok").classList.remove("hidden"); $("url").value = "";
    $("caption").value = job.caption || "(no caption)";
    $("capbox").classList.remove("hidden");
  }
  if (!busy) { clearInterval(timer); timer = null; localStorage.removeItem("jobId"); }
}

function setBusy(busy, kind) {
  $("post").disabled = busy; $("download").disabled = busy;
  $("post").textContent = busy && kind === "post" ? "Posting..." : "Post reel";
  $("download").textContent = busy && kind === "download" ? "Downloading..." : "Download";
}

async function poll() {
  try { show(await api("/api/job/" + jobId)); }
  catch (e) { if (e.message !== "login") { $("err").textContent = e.message; clearInterval(timer); setBusy(false); localStorage.removeItem("jobId"); } }
}

function watch(id) { jobId = id; localStorage.setItem("jobId", id); poll(); timer = setInterval(poll, 2000); }

async function start(kind) {
  $("err").textContent = ""; $("ok").classList.add("hidden"); $("capbox").classList.add("hidden");
  const url = $("url").value.trim();
  if (!url) { $("err").textContent = "Paste a reel link first."; return; }
  setBusy(true, kind);
  try { const job = await api("/api/" + kind, {url}); show(job); watch(job.id); }
  catch (e) { $("err").textContent = e.message; setBusy(false); }
}
$("post").onclick = () => start("post");
$("download").onclick = () => start("download");
$("copycap").onclick = async () => {
  try { await navigator.clipboard.writeText($("caption").value); $("copycap").textContent = "Copied!"; }
  catch { $("caption").select(); document.execCommand("copy"); $("copycap").textContent = "Copied!"; }
  setTimeout(() => $("copycap").textContent = "Copy", 1500);
};
$("paste").onclick = async () => {
  try { $("url").value = (await navigator.clipboard.readText()).trim(); }
  catch { $("url").focus(); $("err").textContent = "Clipboard blocked - long-press the box and paste."; }
};
$("sendcode").onclick = async () => {
  try { await api("/api/job/" + jobId + "/code", {code: $("code").value}); $("code").value = ""; $("codebox").classList.add("hidden"); }
  catch (e) { $("err").textContent = e.message; }
};
// Resume watching if the page was reloaded mid-post (e.g. phone screen locked).
const saved = localStorage.getItem("jobId"); if (saved) watch(saved);
</script></body></html>"""


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "5000")), debug=False)
