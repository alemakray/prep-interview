#!/usr/bin/env python3
"""prep-interview: local web UI.

Serves ui/index.html on 127.0.0.1 and relays chat messages to Claude Code in
headless mode (`claude -p … --output-format stream-json`), using the user's own
Claude Code login. No third-party dependencies.

    python3 ui/server.py            # http://127.0.0.1:8765
    python3 ui/server.py --port 9000 --no-browser

Security: binds to localhost only; every /api call needs the per-run token that is
embedded in the page, and the Host header must be localhost (blocks other sites and
DNS rebinding from driving Claude). Claude runs with --permission-mode dontAsk and an
explicit tool allowlist: it can read only inside this repo, search the web, and write
only inside inputs/, outputs/ and profile/. It runs no file converters: the server
extracts the text of uploaded PDFs/DOCX and prints the PDFs itself. The user's global
Claude Code settings (permissions, hooks) are not loaded unless PREP_UI_USER_SETTINGS=1.
"""

import argparse
import base64
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent.parent
UI_DIR = Path(__file__).resolve().parent
TOKEN = secrets.token_urlsafe(24)
API_VERSION = "7"  # bump when the page <-> server protocol changes
SERVER_MTIME = Path(__file__).stat().st_mtime  # detect "server.py changed, restart me"
MAX_UPLOAD = 15 * 1024 * 1024
MODELS = {"sonnet", "opus", "haiku"}
READABLE_DIRS = ("outputs", "profile")
READABLE_EXT = {".md", ".json", ".txt", ".html"}
LISTED_EXT = READABLE_EXT | {".pdf"}

HIDDEN_TOOLS = {"ToolSearch", "TodoWrite"}  # internal plumbing, not shown in the activity list
RUN_TTL = 30 * 60  # keep finished runs this long so a page can re-attach


class Run:
    """One `claude -p` execution. It lives independently of any HTTP connection:
    the reader thread drains Claude's stdout into `events`, and clients attach with
    GET /api/run?id=…&from=N to (re)stream from any offset. Switching tabs, a frozen
    background tab or a page reload no longer kills or stalls the run."""

    def __init__(self, cmd):
        self.id = uuid.uuid4().hex
        self.events = []
        self.done = False
        self.finished_at = None
        self.cond = threading.Condition()
        self.err = tempfile.TemporaryFile(mode="w+")  # a file, so a chatty stderr can't block the pipe
        self.proc = subprocess.Popen(cmd, cwd=ROOT, stdin=subprocess.DEVNULL,
                                     stdout=subprocess.PIPE, stderr=self.err,
                                     text=True, bufsize=1)
        threading.Thread(target=self._read, daemon=True).start()

    def _push(self, ev):
        with self.cond:
            self.events.append(ev)
            self.cond.notify_all()

    def _read(self):
        got_result = False
        try:
            for line in self.proc.stdout:
                try:
                    out = translate(json.loads(line))
                except json.JSONDecodeError:
                    continue
                if out is None:
                    continue
                if out.get("t") == "done":
                    got_result = True
                self._push(out)
            self.proc.wait()
            if not got_result:
                self.err.seek(0)
                err = (self.err.read() or "").strip()[-800:]
                self._push({"t": "error", "msg": err or "execução interrompida"})
                self._push({"t": "done", "is_error": True})
        finally:
            self.err.close()
            with self.cond:
                self.done = True
                self.finished_at = time.time()
                self.cond.notify_all()

    def stop(self):
        if self.proc.poll() is None:
            self.proc.terminate()


RUNS = {}  # run_id -> Run
RUNS_LOCK = threading.Lock()


def purge_runs():
    now = time.time()
    with RUNS_LOCK:
        for rid in [r.id for r in RUNS.values() if r.done and now - (r.finished_at or now) > RUN_TTL]:
            RUNS.pop(rid, None)

SYSTEM_PROMPT = """\
Você é o agent prep-interview e está rodando pela INTERFACE WEB local (não há terminal).
Antes da primeira resposta da sessão, leia `.claude/skills/prep-interview/SKILL.md` e `AGENT.md`
e siga-os à risca (princípios, economia de tokens, idioma, memória, regra de salvar respostas).
Regras extras da interface:
- O diretório atual é a raiz do repositório: `AGENT.md`, `steps/`, `templates/`, `profile/`,
  `inputs/` e `outputs/` estão aqui.
- Mensagens que começam com `[Vaga: outputs/<pasta>]` referem-se a essa vaga: leia o
  `context.json` dela.
- Arquivos enviados pela interface ficam em `inputs/`. Use esses caminhos.
- Para PDF e DOCX enviados, a interface já salva o texto extraído ao lado, em
  `inputs/<arquivo>.txt` (ex.: `inputs/cv.pdf.txt`). Leia esse arquivo em vez de rodar
  `pdftotext` ou `pandoc`, que não estão disponíveis aqui. Se ele não existir, leia o PDF
  direto com Read; para DOCX, peça o arquivo em PDF ou o texto colado.
- Você só pode ler arquivos dentro deste repositório.
- Termine cada etapa com a linha de próximo passo no formato exato
  `Próximo: 1) … 2) … 3) parar aqui` — a interface transforma as opções em botões.
- Nunca peça ao usuário para rodar comandos no terminal. Se uma ação não for permitida
  (ex.: gerar PDF sem conversor instalado), entregue o arquivo HTML e explique em 1 linha.
- Você só pode escrever em `inputs/`, `outputs/` e `profile/`.
- PDFs: a interface converte HTML em PDF sozinha. Quando pedirem o CV editado (ou outro PDF),
  escreva um HTML pronto para impressão no caminho pedido e não tente converter.
- A etapa 7 (simulação) roda numa aba própria da interface. Se o candidato pedir uma
  simulação aqui no chat, não comece: responda em 1 linha que ele pode abrir pelo botão
  "🎭 Simular entrevista" da vaga.
- Mensagens que começam com `[Simulação na interface]` vêm dessa aba: siga a etapa 7 e o
  formato pedido na própria mensagem, sem comentários fora da fala do entrevistador.
"""


AGENT_TOOLS = ["Read", "Write", "Edit", "Glob", "Grep", "WebSearch", "WebFetch", "Bash", "Agent"]


def allowed_tools():
    root = str(ROOT)
    # Reads (Read, Glob and Grep follow the Read rule) stay inside the repo: a prompt injected
    # by a job or company page must not reach ~/.ssh, other projects, etc.
    tools = [f"Read(/{root}/**)", "WebSearch", "WebFetch", "Agent"]
    for d in ("inputs", "outputs", "profile"):
        tools += [f"Edit(/{root}/{d}/**)", f"Write(/{root}/{d}/**)"]
    # No converters here: `pandoc --lua-filter` runs code and `pdftotext in out` writes anywhere.
    # The server does both jobs itself (extract_text and /api/pdf), with fixed arguments.
    for cmd in ("ls", "mkdir", "date"):
        tools.append(f"Bash({cmd} *)")
    return tools


def extract_text(src):
    """Save the text of an uploaded PDF/DOCX next to it (inputs/<name>.txt), so the agent
    needs no converter of its own. Best effort: returns the new path or None."""
    out = src.with_name(src.name + ".txt")
    suffix = src.suffix.lower()
    if suffix == ".pdf" and shutil.which("pdftotext"):
        cmd = ["pdftotext", "-layout", str(src), str(out)]
    elif suffix == ".docx" and shutil.which("pandoc"):
        cmd = ["pandoc", "--sandbox", "-f", "docx", "-t", "plain", "-o", str(out), str(src)]
    else:
        return None
    try:
        subprocess.run(cmd, capture_output=True, timeout=60, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if out.is_file() and out.stat().st_size > 0:
        return out
    out.unlink(missing_ok=True)
    return None


def safe_name(name):
    name = os.path.basename(name or "arquivo")
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-.") or "arquivo"
    return name[:80]


def read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def job_summary(folder):
    ctx = read_json(folder / "context.json") or {}
    job = ctx.get("job") or {}
    fit = ctx.get("fit") or {}
    app = ctx.get("application") or {}
    files = sorted(p.name for p in folder.iterdir()
                   if p.is_file() and p.suffix in LISTED_EXT)
    mtime = max((p.stat().st_mtime for p in folder.iterdir() if p.is_file()), default=0)
    return {
        "slug": folder.name,
        "company": job.get("company") or folder.name,
        "title": job.get("title") or "",
        "seniority": job.get("seniority") or "",
        "score": fit.get("score"),
        "verdict": fit.get("verdict"),
        "status": app.get("status") or "researching",
        "next_event": app.get("next_event") or None,
        "step_completed": ctx.get("step_completed"),
        "mode": ctx.get("mode"),
        "market": ctx.get("market") or "international",
        "files": files,
        "mtime": mtime,
    }


def candidate_name():
    """Name from the first heading of profile/cv.md (e.g. '# Jane Doe — Sr DevOps Engineer')."""
    cv = ROOT / "profile" / "cv.md"
    if not cv.is_file():
        return None
    try:
        for line in cv.read_text(encoding="utf-8").splitlines()[:15]:
            m = re.match(r"^#\s+(.+)$", line.strip())
            if m:
                name = re.split(r"\s+[—–|-]\s+|,", m.group(1))[0].strip(" *_")
                return name[:60] or None
    except OSError:
        pass
    return None


COMP_FILE = ROOT / "outputs" / ".comparisons.json"
SLUG_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,120}")
COMP_LOCK = threading.Lock()


def load_comparisons():
    try:
        data = json.loads(COMP_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def save_comparisons(items):
    COMP_FILE.parent.mkdir(exist_ok=True)
    tmp = COMP_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(COMP_FILE)


def safe_user_file(rel, exts):
    """Resolve a path inside outputs/ or profile/ (both gitignored) with an allowed extension."""
    try:
        p = (ROOT / rel).resolve()
    except (OSError, ValueError):
        return None
    ok = any(str(p).startswith(str((ROOT / d).resolve()) + os.sep) for d in ("outputs", "profile"))
    return p if ok and p.suffix in exts and p.is_file() else None


def find_browser():
    """A Chrome/Edge/Chromium able to print to PDF: Linux/macOS binaries, or the Windows one from WSL."""
    for name in ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable", "microsoft-edge"):
        if shutil.which(name):
            return shutil.which(name), False
    for mac in ("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"):
        if os.path.exists(mac):
            return mac, False
    if shutil.which("wslpath"):
        for win in ("/mnt/c/Program Files/Google/Chrome/Application/chrome.exe",
                    "/mnt/c/Program Files (x86)/Google/Chrome/Application/chrome.exe",
                    "/mnt/c/Program Files (x86)/Microsoft/Edge/Application/msedge.exe",
                    "/mnt/c/Program Files/Microsoft/Edge/Application/msedge.exe"):
            if os.path.exists(win):
                return win, True
    return None


def state():
    out_dir = ROOT / "outputs"
    jobs = []
    if out_dir.is_dir():
        for f in out_dir.iterdir():
            if f.is_dir() and not f.name.startswith("."):
                jobs.append(job_summary(f))
    jobs.sort(key=lambda j: j["mtime"], reverse=True)
    prof = read_json(ROOT / "profile" / "candidate-profile.json")
    inputs = sorted(p.name for p in (ROOT / "inputs").glob("*")
                    if p.is_file() and p.name != ".gitkeep") if (ROOT / "inputs").is_dir() else []
    return {
        "profile": bool(prof),
        "profile_files": sorted(p.name for p in (ROOT / "profile").glob("*")
                                if p.is_file() and p.suffix in READABLE_EXT),
        "cv_cached": (ROOT / "profile" / "cv.md").is_file(),
        "candidate_name": candidate_name(),
        "inputs": inputs,
        "jobs": jobs,
        "comparisons": load_comparisons(),
        "api_version": API_VERSION,
        "server_outdated": Path(__file__).stat().st_mtime > SERVER_MTIME + 1,
        "claude": bool(shutil.which("claude")),
        "pdftotext": bool(shutil.which("pdftotext")),
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "prep-interview-ui"

    def log_message(self, fmt, *args):  # quiet
        pass

    # ---------- helpers
    def _json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _host_ok(self):
        host = (self.headers.get("Host") or "").split(":")[0]
        return host in ("127.0.0.1", "localhost")

    def _auth_ok(self):
        return self._host_ok() and secrets.compare_digest(
            self.headers.get("X-Token", ""), TOKEN)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_UPLOAD * 2:
            raise ValueError("payload too large")
        return json.loads(self.rfile.read(n) or b"{}")

    # ---------- GET
    def do_GET(self):
        if not self._host_ok():
            return self._json(403, {"error": "host not allowed"})
        url = urlparse(self.path)
        if url.path in ("/", "/index.html"):
            html = (UI_DIR / "index.html").read_text(encoding="utf-8")
            body = html.replace("__TOKEN__", TOKEN).replace("__API_VERSION__", API_VERSION).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return self.wfile.write(body)
        if not url.path.startswith("/api/"):
            return self._json(404, {"error": "not found"})
        if url.path == "/api/download":
            q = parse_qs(url.query)
            if not secrets.compare_digest((q.get("t") or [""])[0], TOKEN):
                return self._json(403, {"error": "forbidden"})
            p = safe_user_file((q.get("path") or [""])[0], {".pdf", ".html"})
            if not p:
                return self._json(404, {"error": "arquivo não disponível"})
            body = p.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "application/pdf" if p.suffix == ".pdf" else "text/html; charset=utf-8")
            self.send_header("Content-Disposition", f'inline; filename="{p.name}"')
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            return self.wfile.write(body)
        if not self._auth_ok():
            return self._json(403, {"error": "forbidden"})
        if url.path == "/api/state":
            return self._json(200, state())
        if url.path == "/api/run":
            q = parse_qs(url.query)
            with RUNS_LOCK:
                run = RUNS.get((q.get("id") or [""])[0])
            if not run:
                return self._json(404, {"error": "execução não encontrada (o servidor foi reiniciado?)"})
            try:
                start = max(0, int((q.get("from") or ["0"])[0]))
            except ValueError:
                start = 0
            return self._stream(run, start)
        if url.path == "/api/file":
            rel = (parse_qs(url.query).get("path") or [""])[0]
            p = (ROOT / rel).resolve()
            ok = any(str(p).startswith(str(ROOT / d) + os.sep) for d in READABLE_DIRS)
            if not ok or p.suffix not in READABLE_EXT or not p.is_file():
                return self._json(404, {"error": "file not available"})
            return self._json(200, {"path": rel, "content": p.read_text(encoding="utf-8", errors="replace")})
        return self._json(404, {"error": "not found"})

    # ---------- POST
    def do_POST(self):
        if not self._auth_ok():
            return self._json(403, {"error": "forbidden"})
        url = urlparse(self.path)
        try:
            data = self._body()
        except Exception as e:
            return self._json(400, {"error": str(e)})
        if url.path == "/api/upload":
            return self._upload(data)
        if url.path == "/api/stop":
            with RUNS_LOCK:
                run = RUNS.get(data.get("run_id"))
            if run:
                run.stop()
            return self._json(200, {"ok": True})
        if url.path == "/api/chat":
            return self._chat(data)
        if url.path == "/api/delete_job":
            return self._delete_job(data)
        if url.path == "/api/cv_choices":
            return self._cv_choices(data)
        if url.path == "/api/pdf":
            return self._pdf(data)
        if url.path == "/api/comparisons":
            return self._comparisons(data)
        if url.path == "/api/task":
            return self._task(data)
        if url.path == "/api/polish":
            return self._polish(data)
        if url.path == "/api/fill":
            return self._fill(data)
        return self._json(404, {"error": "not found"})

    def _upload(self, data):
        try:
            raw = base64.b64decode(data.get("content_b64") or "", validate=True)
        except Exception:
            return self._json(400, {"error": "invalid file"})
        if len(raw) > MAX_UPLOAD:
            return self._json(413, {"error": "arquivo maior que 15 MB"})
        dest_dir = ROOT / "inputs"
        dest_dir.mkdir(exist_ok=True)
        name = safe_name(data.get("name"))
        dest = dest_dir / name
        if dest.exists():
            stem, suf = os.path.splitext(name)
            dest = dest_dir / f"{stem}-{uuid.uuid4().hex[:6]}{suf}"
        dest.write_bytes(raw)
        text = extract_text(dest)
        return self._json(200, {"path": f"inputs/{dest.name}",
                                "text_path": f"inputs/{text.name}" if text else None})

    def _delete_job(self, data):
        """Move outputs/<slug> to outputs/.trash/<slug>-<timestamp> (recoverable, still gitignored)."""
        slug = data.get("slug") or ""
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,120}", slug):
            return self._json(400, {"error": "vaga inválida"})
        out_dir = (ROOT / "outputs").resolve()
        src = (out_dir / slug).resolve()
        if src.parent != out_dir or not src.is_dir():
            return self._json(404, {"error": "vaga não encontrada"})
        trash = out_dir / ".trash"
        trash.mkdir(exist_ok=True)
        dest = trash / f"{slug}-{time.strftime('%Y%m%d-%H%M%S')}"
        shutil.move(str(src), str(dest))
        return self._json(200, {"ok": True, "moved_to": f"outputs/.trash/{dest.name}"})

    def _comparisons(self, data):
        """Saved job comparisons (selection + optional agent recommendation), kept in
        outputs/.comparisons.json so they survive browser resets."""
        op = data.get("op")
        with COMP_LOCK:
            items = load_comparisons()
            if op == "add":
                slugs = [x for x in (data.get("slugs") or []) if isinstance(x, str) and SLUG_RE.fullmatch(x)]
                slugs = list(dict.fromkeys(slugs))[:3]
                if len(slugs) < 2:
                    return self._json(400, {"error": "escolha de 2 a 3 vagas"})
                for it in items:  # same set already saved -> reuse it
                    if sorted(it.get("slugs", [])) == sorted(slugs):
                        return self._json(200, {"id": it["id"]})
                item = {"id": uuid.uuid4().hex[:8], "slugs": slugs, "created": time.strftime("%Y-%m-%d")}
                items.insert(0, item)
                save_comparisons(items)
                return self._json(200, {"id": item["id"]})
            target = next((it for it in items if it.get("id") == data.get("id")), None)
            if not target:
                return self._json(404, {"error": "comparação não encontrada"})
            if op == "remove":
                items.remove(target)
            elif op == "set_rec":
                target["rec"] = str(data.get("text") or "")[:8000]
                target["rec_at"] = time.strftime("%Y-%m-%d %H:%M")
            else:
                return self._json(400, {"error": "operação inválida"})
            save_comparisons(items)
            return self._json(200, {"ok": True})

    def _task(self, data):
        """Tick/untick the N-th checklist item ("- [ ] …") of a Markdown file in
        outputs/ or profile/ (both gitignored). The item text is checked too, so a
        file the agent rewrote in the meantime is never ticked in the wrong place."""
        rel = str(data.get("path") or "")
        p = (ROOT / rel).resolve()
        ok_dir = any(str(p).startswith(str((ROOT / d).resolve()) + os.sep) for d in ("outputs", "profile"))
        if not ok_dir or p.suffix != ".md" or not p.is_file():
            return self._json(404, {"error": "arquivo não disponível"})
        try:
            index = int(data.get("index"))
        except (TypeError, ValueError):
            return self._json(400, {"error": "item inválido"})
        norm = lambda t: re.sub(r"[^0-9a-zà-ú]+", "", str(t).lower())[:40]
        want = norm(data.get("text") or "")
        lines = p.read_text(encoding="utf-8").split("\n")
        rx = re.compile(r"^(\s*(?:[-*+]|\d+[.)])\s+)\[( |x|X)\](\s+)(.*)$")
        fence, n, hits = False, -1, []
        for i, line in enumerate(lines):
            if re.match(r"^\s*(>\s*)?```", line):
                fence = not fence
                continue
            m = rx.match(re.sub(r"^\s*>\s?", "", line)) if not fence else None
            if m:
                n += 1
                hits.append((n, i, m))
        target = next(((i, m) for k, i, m in hits if k == index and (not want or norm(m.group(4)).startswith(want[:25]))), None)
        if target is None and want:  # position changed: fall back to the matching text
            target = next(((i, m) for k, i, m in hits if norm(m.group(4)).startswith(want[:25])), None)
        if target is None:
            return self._json(409, {"error": "o documento mudou; atualize a aba"})
        i, m = target
        mark = "x" if data.get("checked") else " "
        lines[i] = lines[i][: lines[i].index("[")] + f"[{mark}]" + lines[i][lines[i].index("]") + 1:]
        tmp = p.with_suffix(".md.tmp")
        tmp.write_text("\n".join(lines), encoding="utf-8")
        tmp.replace(p)
        return self._json(200, {"ok": True})

    def _polish(self, data):
        """Turn the candidate's rough note into the text that replaces a [fill in: …]
        placeholder. Lightweight call: no tools, short system prompt (~1k tokens)."""
        raw = str(data.get("text") or "").strip()[:2000]
        if not raw:
            return self._json(400, {"error": "escreva algo para aperfeiçoar"})
        claude = shutil.which("claude")
        if not claude:
            return self._json(500, {"error": "Claude Code não encontrado no PATH"})
        prof = read_json(ROOT / "profile" / "candidate-profile.json") or {}
        context = str(data.get("context") or "")[:1500]
        hint = str(data.get("placeholder") or "")[:200]
        system = (
            "You fill one placeholder inside a job-interview answer written for a candidate. "
            "Return JSON {\"text\": \"...\"} where text replaces the «___» in CONTEXT so the result reads naturally. "
            "Rules: use ONLY facts from CANDIDATE NOTE (never invent numbers, names or experience); write in the same "
            "language as CONTEXT (if CONTEXT is English, translate the note to English); spoken style, short, plain words, "
            "no hype, no exclamation marks, no quotes around the text; keep grammar consistent with the words around «___»; "
            "if the note is vague, stay vague rather than adding details. "
            f"Candidate level: {prof.get('level', 'n/a')}. Candidate voice: {prof.get('voice', 'n/a')}."
        )
        prompt = f"CONTEXT:\n{context}\n\nPLACEHOLDER HINT: {hint}\n\nCANDIDATE NOTE:\n{raw}"
        schema = json.dumps({"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]})
        model = data.get("model") if data.get("model") in MODELS else "sonnet"
        try:
            out = subprocess.run([claude, "-p", prompt, "--model", model, "--system-prompt", system, "--tools", "",
                                  "--disable-slash-commands", "--no-session-persistence", "--output-format", "json",
                                  "--json-schema", schema],
                                 cwd=ROOT, capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
            res = json.loads(out.stdout or "{}")
        except (subprocess.TimeoutExpired, ValueError) as e:
            return self._json(502, {"error": f"falha ao aperfeiçoar: {e}"})
        text = None
        so = res.get("structured_output")
        if isinstance(so, dict):
            text = so.get("text")
        if not text:
            try:
                text = json.loads(res.get("result") or "{}").get("text")
            except (ValueError, AttributeError):
                text = res.get("result")
        if not text or res.get("is_error"):
            return self._json(502, {"error": (res.get("result") or out.stderr or "sem resposta")[:300]})
        usage = res.get("usage") or {}
        tokens = sum(usage.get(k) or 0 for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens"))
        return self._json(200, {"text": text.strip().strip('"'), "tokens": tokens})

    def _fill(self, data):
        """Replace the N-th [fill in: …]/[preencher: …] placeholder of a Markdown file in
        outputs/ or profile/ (gitignored). The placeholder text must match."""
        rel = str(data.get("path") or "")
        p = (ROOT / rel).resolve()
        ok_dir = any(str(p).startswith(str((ROOT / d).resolve()) + os.sep) for d in ("outputs", "profile"))
        if not ok_dir or p.suffix != ".md" or not p.is_file():
            return self._json(404, {"error": "arquivo não disponível"})
        text = str(data.get("text") or "").strip()
        ph = str(data.get("placeholder") or "")
        if not text or not ph:
            return self._json(400, {"error": "texto vazio"})
        try:
            index = int(data.get("index"))
        except (TypeError, ValueError):
            return self._json(400, {"error": "campo inválido"})
        src = p.read_text(encoding="utf-8")
        rx = re.compile(r"\[(?:fill in|preencher)[^\]]*\]", re.I)
        # positions outside fenced code blocks and inline code
        skip = [(m.start(), m.end()) for m in re.finditer(r"```.*?```|`[^`\n]+`", src, re.S)]
        spots = [m for m in rx.finditer(src) if not any(a <= m.start() < b for a, b in skip)]
        target = spots[index] if 0 <= index < len(spots) and spots[index].group(0) == ph else None
        if target is None:
            target = next((m for m in spots if m.group(0) == ph), None)
        if target is None:
            return self._json(409, {"error": "o documento mudou; atualize a aba"})
        new = src[: target.start()] + text + src[target.end():]
        tmp = p.with_suffix(".md.tmp")
        tmp.write_text(new, encoding="utf-8")
        tmp.replace(p)
        return self._json(200, {"ok": True})

    def _cv_choices(self, data):
        """Save which CV suggestions were accepted/rejected in the job's context.json
        (cv_update.accepted / cv_update.rejected); step 2 applies exactly those."""
        slug = str(data.get("slug") or "")
        if not SLUG_RE.fullmatch(slug):
            return self._json(400, {"error": "vaga inválida"})
        ctx_path = ROOT / "outputs" / slug / "context.json"
        if not ctx_path.is_file():
            return self._json(404, {"error": "vaga não encontrada"})
        ints = lambda xs: sorted({int(x) for x in (xs or []) if str(x).isdigit()})
        ctx = read_json(ctx_path) or {}
        cv = ctx.setdefault("cv_update", {})
        cv["accepted"], cv["rejected"] = ints(data.get("accepted")), ints(data.get("rejected"))
        tmp = ctx_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(ctx, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(ctx_path)
        return self._json(200, {"ok": True})

    def _pdf(self, data):
        """Print an HTML file from outputs/ or profile/ to PDF with a headless Chrome/Edge."""
        src = safe_user_file(str(data.get("path") or ""), {".html"})
        if not src:
            return self._json(404, {"error": "HTML não encontrado"})
        browser = find_browser()
        if not browser:
            return self._json(501, {"error": "nenhum Chrome/Edge/Chromium encontrado para gerar o PDF; abra o HTML e use Imprimir → Salvar como PDF"})
        exe, windows = browser
        out = src.with_suffix(".pdf")
        if windows:  # Chrome/Edge for Windows, called from WSL: needs Windows paths
            to_win = lambda p: subprocess.run(["wslpath", "-w", str(p)], capture_output=True, text=True).stdout.strip()
            src_arg, out_arg = "file:///" + to_win(src).replace("\\", "/"), to_win(out)
        else:
            src_arg, out_arg = src.as_uri(), str(out)
        try:
            subprocess.run([exe, "--headless=new", "--disable-gpu", "--no-pdf-header-footer",
                            f"--print-to-pdf={out_arg}", src_arg],
                           capture_output=True, text=True, timeout=90, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            return self._json(504, {"error": "o navegador demorou demais para gerar o PDF"})
        if not out.is_file() or out.stat().st_size < 500:
            return self._json(500, {"error": "não foi possível gerar o PDF"})
        return self._json(200, {"pdf": str(out.relative_to(ROOT))})

    def _emit(self, obj):
        try:
            self.wfile.write((json.dumps(obj, ensure_ascii=False) + "\n").encode())
            self.wfile.flush()
            return True
        except OSError:  # BrokenPipe, ConnectionReset, …
            return False

    def _chat(self, data):
        msg = (data.get("message") or "").strip()
        if not msg:
            return self._json(400, {"error": "empty message"})
        model = data.get("model") if data.get("model") in MODELS else "sonnet"
        session = data.get("session_id")
        if session and not re.fullmatch(r"[0-9a-fA-F-]{36}", session):
            session = None
        claude = shutil.which("claude")
        if not claude:
            return self._json(500, {"error": "Claude Code não encontrado no PATH. Instale e faça login: https://claude.com/claude-code"})

        cmd = [claude, "-p", msg, "--output-format", "stream-json", "--verbose",
               "--include-partial-messages", "--model", model,
               "--permission-mode", "dontAsk",
               "--append-system-prompt", SYSTEM_PROMPT,
               # Token economy: load only the built-in tools the agent uses, no MCP servers and no
               # skill list (the system prompt points to SKILL.md directly). ~40% less per step.
               "--tools", ",".join(AGENT_TOOLS), "--strict-mcp-config", "--disable-slash-commands",
               "--allowedTools", *allowed_tools()]
        # Skip ~/.claude/settings.json: its allow rules and hooks would widen the allowlist above.
        # Opt back in if your login depends on it (e.g. `env` or `apiKeyHelper` set there).
        if os.environ.get("PREP_UI_USER_SETTINGS") != "1":
            cmd += ["--setting-sources", "project,local"]
        if session:
            cmd += ["--resume", session]

        purge_runs()
        run = Run(cmd)
        with RUNS_LOCK:
            RUNS[run.id] = run
        return self._json(200, {"run_id": run.id})

    def _stream(self, run, start):
        """Stream run events from `start` as NDJSON lines {"i": index, "ev": {...}}.
        The connection may drop at any time; the run keeps going and the client
        re-attaches with from=<last index + 1>."""
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()  # HTTP/1.0: body ends when the connection closes
        i = start
        while True:
            with run.cond:
                if i >= len(run.events) and not run.done:
                    run.cond.wait(timeout=15)
                batch = run.events[i:]
                finished = run.done and i + len(batch) >= len(run.events)
            if not batch and not finished:
                if not self._emit({"i": -1, "ev": {"t": "ping"}}):  # keep-alive / dead-client check
                    return
                continue
            for ev in batch:
                if not self._emit({"i": i, "ev": ev}):
                    return  # client gone; the run continues without it
                i += 1
            if finished:
                return


def tool_detail(name, inp):
    inp = inp or {}
    for key in ("query", "url", "file_path", "pattern", "command", "description", "skill", "path"):
        if inp.get(key):
            val = str(inp[key])
            if key == "file_path":
                try:
                    rel = os.path.relpath(val, ROOT)
                    val = val if rel.startswith("..") else rel
                except ValueError:
                    pass
            return val[:140]
    return ""


def translate(ev):
    """Claude Code stream-json event -> compact UI event (or None)."""
    typ = ev.get("type")
    sub_agent = bool(ev.get("parent_tool_use_id"))
    if typ == "system" and ev.get("subtype") == "init":
        return {"t": "init", "session_id": ev.get("session_id"), "model": ev.get("model")}
    if typ == "stream_event" and not sub_agent:
        e = ev.get("event") or {}
        if e.get("type") == "content_block_delta" and (e.get("delta") or {}).get("type") == "text_delta":
            return {"t": "text", "d": e["delta"].get("text", "")}
        if e.get("type") == "message_start":
            return {"t": "turn"}
        if e.get("type") == "content_block_start" and (e.get("content_block") or {}).get("type") in ("thinking", "redacted_thinking"):
            return {"t": "thinking"}
        return None
    if typ == "user" and not sub_agent:
        content = (ev.get("message") or {}).get("content") or []
        if isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
            return {"t": "tool_done"}
        return None
    if typ == "assistant":
        blocks = (ev.get("message") or {}).get("content") or []
        tools = [{"name": b.get("name"), "detail": tool_detail(b.get("name"), b.get("input"))}
                 for b in blocks if b.get("type") == "tool_use"
                 and b.get("name") not in HIDDEN_TOOLS]
        if tools:
            return {"t": "tools", "tools": tools, "sub": sub_agent}
        return None
    if typ == "result":
        denials = [d.get("tool_name") for d in (ev.get("permission_denials") or [])]
        usage = ev.get("usage") or {}
        return {"t": "done", "session_id": ev.get("session_id"),
                "is_error": ev.get("is_error", False),
                "error": ev.get("result") if ev.get("is_error") else None,
                "cost": ev.get("total_cost_usd"), "turns": ev.get("num_turns"),
                "tokens_in": (usage.get("input_tokens") or 0)
                + (usage.get("cache_read_input_tokens") or 0)
                + (usage.get("cache_creation_input_tokens") or 0),
                "tokens_out": usage.get("output_tokens") or 0,
                "denied": [d for d in denials if d]}
    return None


def main():
    ap = argparse.ArgumentParser(description="prep-interview local UI")
    ap.add_argument("--port", type=int, default=int(os.environ.get("PREP_UI_PORT", 8765)))
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()
    if not shutil.which("claude"):
        print("⚠️  Claude Code (`claude`) não está no PATH. Instale e faça login antes de usar o chat.")
    httpd = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    url = f"http://127.0.0.1:{args.port}/"
    print(f"prep-interview UI em {url}  (Ctrl+C para sair)")
    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nencerrado.")
    finally:
        with RUNS_LOCK:
            for r in RUNS.values():
                r.stop()


if __name__ == "__main__":
    sys.exit(main())
