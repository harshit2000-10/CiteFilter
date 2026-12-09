#!/usr/bin/env python3
"""CiteFilter's window, drawn as a web page: set up, watch the run, open the results.

The page in ./web is shown in a browser window without tabs or address bar (Microsoft Edge or
Chrome in "app" mode). It talks only to the small server started here, on this computer
(127.0.0.1, a random port, a one-time token), which does the real work through zotero_filter.py.
Nothing is sent anywhere else, except when the user turns on the internet search or adds a paper by
link (online.py: search phrases and links go to OpenAlex, Semantic Scholar and arXiv) or AI assist.
My Library (library.py) keeps the user's papers, projects, tags and notes in Documents/CiteFilter/Library. Started by citefilter_ui.py; that file's older window is the fallback.
"""
import contextlib
import json
import mimetypes
import os
import queue
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tkinter import filedialog

import library
import online
import rerank
import zotero_filter as core

WEB = Path(__file__).parent / "web"
LOGO = Path(__file__).parent / "logo"
LLM_FILE = core.config_dir() / "llm.env"
DRAFT_TYPES = [("Drafts", " ".join("*" + t for t in core.DRAFT_TYPES)), ("All files", "*.*")]
CSV_TYPES = [("Zotero CSV export", "*.csv"), ("All files", "*.*")]
# The steps the page shows, with a rough share of the run each one takes (the bar moves by these).
STEPS = (("online", "Searching the internet", 22), ("read", "Reading your draft", 7), ("split", "Finding sections", 6), ("load", "Loading your papers", 15),
         ("words", "Matching by words", 24), ("meaning", "Matching by meaning (SPECTER3-base)", 26),
         ("rerank", "Re-checking top matches (reranker)", 18),
         ("ai", "Rating papers with AI", 26), ("figs", "Picking figures", 14), ("write", "Writing report and table", 8))
WEIGHT = {step: weight for step, _, weight in STEPS}
LABEL = {step: label for step, label, _ in STEPS}
QUIET_SECONDS = 150  # a page in a plain browser tab that stops calling for this long is taken as closed
MAX_UPLOAD = 60 * 1024 * 1024  # a draft dropped on the page is sent here; nothing sensible is larger
IMPORT_TYPES = [("Reference files", "*.bib *.ris *.csv"), ("BibTeX", "*.bib"), ("RIS", "*.ris"),
                ("Zotero CSV export", "*.csv"), ("All files", "*.*")]


class Cancelled(Exception):
    """Raised inside the run when the user pressed Cancel."""


class LogWriter:
    """Stands in for stdout during a run: every printed line becomes a line of the page's log."""

    def __init__(self, session):
        self.session, self.pending = session, ""

    def write(self, text):
        self.pending += text
        *lines, self.pending = self.pending.split("\n")
        for line in lines:
            if line.strip():
                self.session.say(line.strip())

    def flush(self):
        pass


class Session:
    """Everything the page shows: the chosen files, the options, and the state of the run."""

    def __init__(self, dialogs=None):
        self.lock, self.dialogs = threading.RLock(), dialogs
        saved = core.read_env_file(LLM_FILE) if LLM_FILE.is_file() else {}
        setting = lambda name: saved.get(name) or os.environ.get(name, "")
        self.draft = self.papers = None
        self.figs, self.semantic = 3, False
        self.search, self.include_added = False, True  # also search the internet; rate My Library's papers too
        self.project = ""  # the My Library project runs use ("" = the whole library)
        self.job = {"state": "idle"}  # an import into My Library, which runs in the background
        self.job_stop = threading.Event()
        self.ai = {"url": setting("LLM_BASE_URL"), "model": setting("LLM_MODEL"), "key": setting("LLM_API_KEY")}
        self.ai_check = {"state": "untested", "message": ""}  # untested | checking | ok | failed
        # AI assist can be switched off without forgetting the endpoint, model and key
        self.ai_enabled = (saved.get("LLM_ENABLED") or "1").strip().lower() not in ("0", "no", "off", "false")
        self.run = {"status": "idle"}
        self.stop = threading.Event()
        self.last_call, self.closed = time.time(), threading.Event()
        self.drops = None  # folder for a draft dropped on the page
        self.local_model = local_model_ready()  # asked once, now: it cannot be asked while the model is loading
        self.semantic = self.local_model  # the local model rates every run unless the user turns it off
        self.reranker = self.local_model and rerank.available()  # installed with the full edition
        self.recheck = self.reranker  # re-check the top matches with it

    # ---- what the page asks for

    def view(self):
        with self.lock:
            run = dict(self.run)
            if run.get("status") == "running":
                run["elapsed"] = time.time() - run["started"]
                run["step_age"] = time.time() - run["step_started"]
            return {"draft": self.draft, "papers": self.papers, "figs": self.figs, "semantic": self.semantic,
                    "reranker": self.reranker, "recheck": self.recheck,
                    "ai": {"url": self.ai["url"], "model": self.ai["model"], "has_key": bool(self.ai["key"]),
                           "configured": self.ai_configured(), "enabled": self.ai_enabled,
                           "on": self.ai_on(), "check": dict(self.ai_check)},
                    "local_model": self.local_model, "run": run, "search": self.search,
                    "library": {**library.summary(), "include": self.include_added, "project": self.project,
                                "job": dict(self.job)},
                    "search_keys": {k: bool(v) for k, v in online.search_keys().items()}}

    def set_draft(self, path):
        path = Path(path)
        with contextlib.redirect_stdout(open(os.devnull, "w")):
            lines, _ = core.split_references(core.read_lines(path))  # SystemExit carries the reason if it cannot be read
        sections = core.split_sections(lines)
        sections = [s for s in sections if not core.BACK_MATTER.match(s[0])] or sections
        words = sum(len(body.split()) for _, body in sections)
        if words < core.MIN_WORDS:
            raise SystemExit(f"{path.name} has no text to match papers against (found {words} words).")
        with self.lock:
            self.draft = {"path": str(path), "name": path.name, "sections": len(sections), "words": words}

    def set_papers(self, source, path="", label="", meta=""):
        if source in ("online", "library"):
            where = f"My Library · {self.project}" if self.project else "My Library"
            mine = library.count(self.project or None)
            if source == "library" and not mine:
                raise SystemExit(f"{where} has no papers yet. Add some in the My Library tab.")
            plus = mine if self.include_added else 0
            with self.lock:
                self.papers = {"source": source, "path": "", "count": mine if source == "library" else None,
                               "label": "Internet search" if source == "online" else where,
                               "meta": ("OpenAlex, Semantic Scholar and arXiv"
                                        + (f" · plus {plus} paper{'s' if plus != 1 else ''} from {where}" if plus else "")
                                        if source == "online" else f"{mine} paper{'s' if mine != 1 else ''}, "
                                        f"{'one project' if self.project else 'the whole library'}")}
            return
        path = Path(path)
        if source == "pdf":
            if not path.is_dir():
                raise SystemExit(f"Folder not found: {path}")
            count = sum(1 for f in path.rglob("*") if f.suffix.lower() == ".pdf" and f.is_file())
            if not count:
                raise SystemExit(f"No PDF files found in {path} or its subfolders.")
            if count > core.MAX_FOLDER_PDFS:
                raise SystemExit(f"{path.name} holds {count} PDFs, more than the {core.MAX_FOLDER_PDFS} read at once. "
                                 "Pick the subfolder with the papers for this article.")
            label = label or " / ".join(path.parts[-2:])
            meta = meta or f"{count} PDF file{'s' if count != 1 else ''}, subfolders included"
        else:
            rows = core.read_papers(path)  # SystemExit if the file is missing
            if not rows:
                raise SystemExit(f"No rows with a Title column in {path.name}. Is it a Zotero CSV export?")
            count = len(core.merge_duplicates(rows))
            with_pdf = sum(1 for r in rows if ".pdf" in (r.get("File Attachments") or "").lower())
            label = label or path.name
            meta = meta or f"{count} paper{'s' if count != 1 else ''} · {with_pdf} with a PDF attached"
        with self.lock:
            self.papers = {"source": source, "path": str(path), "label": label, "meta": meta, "count": count}

    def load_zotero(self, key, name):
        path, count, with_pdf = core.zotero_export(key or None, name or "Whole library")
        self.set_papers("zotero", path, f"Zotero · {name or 'Whole library'}",
                        f"{count} paper{'s' if count != 1 else ''} · {with_pdf} with a PDF on this computer")

    def ai_configured(self):
        return bool(self.ai["url"] and self.ai["model"])

    def ai_on(self):
        return self.ai_enabled and self.ai_configured()

    def save_ai(self):
        LLM_FILE.parent.mkdir(parents=True, exist_ok=True)
        LLM_FILE.write_text(f"LLM_BASE_URL={self.ai['url']}\nLLM_MODEL={self.ai['model']}\n"
                            f"LLM_API_KEY={self.ai['key']}\nLLM_ENABLED={1 if self.ai_enabled else 0}\n",
                            encoding="utf-8")
        with contextlib.suppress(OSError):
            LLM_FILE.chmod(0o600)  # owner-only; has no effect on Windows

    def enable_ai(self, on):
        """The AI assist switch: off keeps the settings, so turning it back on needs nothing retyped."""
        with self.lock:
            if on and not self.ai_configured():
                raise SystemExit("Set up AI assist first: open Settings and enter the endpoint and model.")
            self.ai_enabled = bool(on)
        if LLM_FILE.is_file():  # remember the choice only where the settings themselves were saved
            self.save_ai()

    def set_ai(self, url, model, key, save):
        url, model, key = url.strip().rstrip("/"), model.strip(), key.strip()
        if bool(url) != bool(model):
            raise SystemExit("AI assist needs both the endpoint URL and the model name. Fill both, or clear both.")
        with self.lock:
            changed = self.ai != {"url": url, "model": model, "key": key}
            self.ai = {"url": url, "model": model, "key": key}
            if changed:
                self.ai_check = {"state": "untested", "message": ""}
                if url and model:
                    self.ai_enabled = True  # settings just entered are meant to be used
        if save:
            self.save_ai()

    def refresh_added(self):
        """The papers card counts the added papers: keep its line right after one is added or removed."""
        with self.lock:
            if self.papers and self.papers["source"] in ("online", "library"):
                try:
                    self.set_papers(self.papers["source"])
                except SystemExit:
                    self.papers = None

    def check_ai(self, wait=False):
        """Try the saved AI settings with a one-word question; the page shows whether they work."""
        with self.lock:
            config = (self.ai["url"], self.ai["model"], self.ai["key"])
            if not self.ai_on() or self.ai_check["state"] == "checking":
                return
            self.ai_check = {"state": "checking", "message": ""}

        def work():
            started = time.time()
            ok, message = core.check_llm(config)
            with self.lock:
                if config == (self.ai["url"], self.ai["model"], self.ai["key"]):  # not changed meanwhile
                    self.ai_check = {"state": "ok" if ok else "failed", "message": message,
                                     "seconds": round(time.time() - started, 1)}

        thread = threading.Thread(target=work, daemon=True)
        thread.start()
        if wait:
            thread.join()

    # ---- the run

    def searching(self):
        return bool(self.papers) and (self.papers["source"] == "online" or self.search)

    def planned_steps(self, ai):
        """The steps a run will go through: the local model whenever it is on, then the AI if AI assist is on."""
        skip = {"" if self.semantic else "meaning", "" if ai else "ai", "" if self.searching() else "online",
                "" if self.semantic and self.recheck and self.reranker else "rerank"}
        return [[step, label] for step, label, _ in STEPS if step not in skip]

    def say(self, text):
        with self.lock:
            if self.run.get("status") == "running":
                self.run["log"].append([time.time() - self.run["started"], text])

    def progress(self, step, done=0, total=0, **facts):
        """Called by the engine as it works; also the place a Cancel takes effect."""
        if self.stop.is_set():
            raise Cancelled()
        with self.lock:
            run = self.run
            for name in ("matches", "papers", "picked", "words", "found"):
                if name in facts:
                    run[name] = facts[name]
            if "sections" in facts:
                run["sections"] = facts["sections"] if isinstance(facts["sections"], int) else len(facts["sections"])
                if not isinstance(facts["sections"], int):
                    run["by_section"] = [list(row) for row in facts["sections"]]
            if step == "done":
                run["summary"] = {k: v for k, v in facts.items() if k != "sections"}
                return
            if step == "matched":
                return
            if step == "load":
                run["read"], run["to_read"] = done, total  # shown as they are: files listed, then papers read
                done, total = self.scale_load(done, total)
            ids = [row[0] for row in run["steps"]]
            if step == "meaning" and step not in ids and "ai" in ids:  # the AI gave nothing: the local model steps in
                run["steps"].insert(ids.index("ai") + 1, [step, LABEL[step]])
                ids = [row[0] for row in run["steps"]]
            if step in ids:
                if run.get("step") != step:
                    run["step"], run["step_started"] = step, time.time()
                run["done"], run["total"] = done, total
                weights = [WEIGHT[name] for name in ids]
                before = sum(weights[:ids.index(step)])
                part = min(1.0, done / total) if total else 0.0
                run["step_from"] = 100 * before / sum(weights)
                run["step_to"] = 100 * (before + weights[ids.index(step)]) / sum(weights)
                run["pct"] = 100 * (before + weights[ids.index(step)] * part) / sum(weights)

    def scale_load(self, done, total):
        """A folder of PDFs is read twice (to list the papers, then to read them): count both as one step."""
        if self.run.get("source") != "pdf":
            return done, total
        if not self.run.get("listed"):
            return done, 2 * total
        return total + done, 2 * total

    def start(self):
        with self.lock:
            if self.run.get("status") == "running":
                raise SystemExit("A run is already going.")
            if not self.draft or not self.papers:
                raise SystemExit("Add your draft and your papers first.")
            config = (self.ai["url"], self.ai["model"], self.ai["key"]) if self.ai_on() else None
            self.stop.clear()
            now = time.time()
            self.run = {"status": "running", "started": now, "step": "read", "step_started": now, "pct": 0.0,
                        "step_from": 0.0, "step_to": 0.0, "done": 0, "total": 0, "log": [], "read": 0, "to_read": 0,
                        "draft": self.draft["name"], "semantic": self.semantic, "figs": self.figs,
                        "source": self.papers["source"], "ai": bool(config), "listed": False,
                        "ai_model": self.ai["model"] if config else "", "steps": self.planned_steps(bool(config))}
            self.run["search"] = self.searching()
            args = (self.draft["path"], self.papers["path"], self.papers["source"], self.figs, config, self.semantic,
                    self.searching(), self.include_added, self.project or None, self.recheck and self.reranker)
        threading.Thread(target=self.work, args=args, daemon=True).start()

    def work(self, draft, papers_file, source, figs, config, semantic, search, include_library, project, recheck):
        try:
            with contextlib.redirect_stdout(LogWriter(self)):
                found = online.search_online(draft, config, self.progress) if search else []
                if source == "pdf":  # a folder of PDFs: list its papers first
                    papers_file = core.folder_library(papers_file, self.progress)
                    with self.lock:
                        self.run["listed"] = True
                include_library = include_library or source == "library"
                if search or source == "library" or (include_library and library.count(project)):
                    # one list from the chosen papers, My Library and the papers found online
                    combined = online.run_library_path(draft)
                    counts = online.combine(combined, papers_file if source in ("csv", "zotero", "pdf") else None,
                                            include_library, found, project)
                    print("Papers to rate: " + ", ".join(f"{n} {what}" for what, n in (
                        ("from the papers you picked", counts["library"]), ("from My Library", counts["added"]),
                        ("found online", counts["online"])) if n) + ".")
                    if not sum(counts.values()):
                        raise SystemExit("There are no papers to rate: the internet search found none for this draft. "
                                         "Try again with AI assist on, which writes better search phrases.")
                    papers_file = combined
                out = core.main(draft, str(papers_file), figs, config, semantic, self.progress, recheck)
            with self.lock:
                self.run.update(status="done", pct=100.0, folder=str(out), took=time.time() - self.run["started"])
        except Cancelled:
            with self.lock:
                self.run = {"status": "idle"}
        except (Exception, SystemExit) as err:  # show any failure on the page, keep the window open
            reason = str(err) if isinstance(err, SystemExit) else f"{type(err).__name__}: {err}"
            with self.lock:
                self.run = {"status": "error", "error": reason or "The run stopped for an unknown reason."}

    def cancel(self):
        self.stop.set()

    # ---- My Library imports, in the background

    def start_import(self, kind, path, project):
        with self.lock:
            if self.job.get("state") == "running":
                raise SystemExit("An import is already going. Wait for it to finish, or stop it.")
            self.job = {"state": "running", "kind": kind, "name": Path(path).name, "done": 0, "total": 0,
                        "added": 0, "updated": 0, "failed": 0, "messages": []}
            self.job_stop.clear()
        threading.Thread(target=self.do_import, args=(kind, Path(path), project or None), daemon=True).start()

    def do_import(self, kind, path, project):
        def tell(done, total):
            if self.job_stop.is_set():
                raise Cancelled()
            with self.lock:
                self.job.update(done=done, total=total)

        try:
            if kind == "folder":
                pdfs = sorted(f for f in path.rglob("*") if f.suffix.lower() == ".pdf" and f.is_file())
                if not pdfs:
                    raise SystemExit(f"No PDF files found in {path.name} or its subfolders.")
                if len(pdfs) > core.MAX_FOLDER_PDFS:
                    raise SystemExit(f"{path.name} holds {len(pdfs)} PDFs, more than the {core.MAX_FOLDER_PDFS} "
                                     "imported at once. Pick a smaller folder.")
                for n, pdf in enumerate(pdfs):
                    tell(n, len(pdfs))
                    try:
                        message = online.add_pdf(pdf, project)
                        outcome = "updated" if message.startswith(("Updated", "Already")) else "added"
                    except (online.SearchError, library.LibraryError, OSError) as err:
                        message, outcome = f"{pdf.name}: {err}", "failed"
                    with self.lock:
                        self.job[outcome] += 1
                        self.job["messages"] = (self.job["messages"] + [[outcome != "failed", message]])[-6:]
                tell(len(pdfs), len(pdfs))
            else:
                counts = library.import_file(path, project, tell)
                with self.lock:
                    self.job.update(added=counts["added"], updated=counts["updated"], failed=counts["skipped"],
                                    done=self.job["total"])
            with self.lock:
                self.job["state"] = "done"
        except Cancelled:
            with self.lock:
                self.job["state"] = "stopped"
        except (Exception, SystemExit) as err:  # show it on the page
            with self.lock:
                self.job.update(state="error", error=str(err) if isinstance(err, SystemExit) else f"{type(err).__name__}: {err}")
        self.refresh_added()

    def open(self, what):
        if what in ("added", "library"):
            library.folder().mkdir(parents=True, exist_ok=True)
            return open_path(library.folder())
        folder = Path(self.run.get("folder") or "")
        target = {"report": folder / "report.html", "table": folder / "papers.csv", "folder": folder,
                  "bib": folder / "references.bib", "ris": folder / "references.ris"}.get(what)
        if not target or not target.exists():
            raise SystemExit("That file is not there any more. Run again to make it.")
        if what in ("bib", "ris"):  # often no program opens these: show the file in its folder instead
            return reveal(target)
        open_path(target)


def local_model_ready():
    """True when the local model libraries are installed (the full edition); the lite edition has none."""
    import importlib.util

    try:
        return all(name in sys.modules or importlib.util.find_spec(name) for name in ("torch", "sentence_transformers"))
    except (ImportError, ValueError):  # a half-installed package: treat it as missing
        return False


def reveal(path):
    if os.name == "nt":
        subprocess.Popen(f'explorer /select,"{path}"')
    else:
        open_path(Path(path).parent)


def added_list():
    """The newest papers in My Library, for the quick add box."""
    return [{"id": i["id"], "title": i["title"], "year": i["year"], "authors": (i["authors"] or [""])[0],
             "more": len(i["authors"]) > 1, "pdf": i["has_pdf"], "link": i["link"], "via": i["via"]}
            for i in library.items()[:40]]


def open_path(path):
    if os.name == "nt":
        os.startfile(path)  # noqa: S606 - opens the user's own report with their default program
    else:
        subprocess.run(["open" if sys.platform == "darwin" else "xdg-open", str(path)], check=False)


class Dialogs:
    """File and folder choosers. Tk must be driven from the main thread, so requests queue up for it."""

    def __init__(self, root):
        self.root, self.jobs = root, queue.Queue()
        root.after(60, self.pump)

    def ask(self, kind, **options):
        done, box = threading.Event(), {}
        self.jobs.put((kind, options, box, done))
        done.wait()
        return box.get("value") or ""

    def pump(self):
        with contextlib.suppress(queue.Empty):
            while True:
                kind, options, box, done = self.jobs.get_nowait()
                try:
                    # an invisible always-on-top parent keeps the chooser in front of the browser window
                    top = tk.Toplevel(self.root)
                    top.overrideredirect(True)
                    top.geometry(f"1x1+{self.root.winfo_screenwidth() // 2}+{self.root.winfo_screenheight() // 3}")
                    top.attributes("-topmost", True)
                    with contextlib.suppress(tk.TclError):
                        top.attributes("-alpha", 0.0)
                    top.lift()
                    top.focus_force()
                    choose = {"folder": filedialog.askdirectory, "files": filedialog.askopenfilenames}.get(kind, filedialog.askopenfilename)
                    box["value"] = choose(parent=top, **options)
                    top.destroy()
                except Exception as err:  # never leave the page waiting for an answer
                    box["error"] = str(err)
                finally:
                    done.set()
        self.root.after(60, self.pump)


def make_handler(session, token, port):
    hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):  # a windowed app has nowhere to print to
            pass

        def send(self, code, body, kind="application/json"):
            body = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def allowed(self):
            # only this computer's own page may talk to the app: right address, right one-time token
            return self.headers.get("Host", "") in hosts

        def do_GET(self):
            if not self.allowed():
                return self.send(403, {"error": "forbidden"})
            path = self.path.split("?")[0]
            if path in ("/", "/index.html"):
                if self.path.split("?")[-1] != "t=" + token:
                    return self.send(403, b"Open CiteFilter from its own shortcut.", "text/plain")
                page = (WEB / "index.html").read_text(encoding="utf-8").replace("__TOKEN__", token)
                return self.send(200, page.encode("utf-8"), "text/html; charset=utf-8")
            folder, _, name = path.lstrip("/").partition("/")
            base = {"static": WEB, "logo": LOGO}.get(folder)
            target = (base / name) if base and name and "/" not in name and "\\" not in name and ".." not in name else None
            if target and target.is_file():
                kind = "font/woff2" if target.suffix == ".woff2" else mimetypes.guess_type(target.name)[0] or "application/octet-stream"
                return self.send(200, target.read_bytes(), kind)
            self.send(404, {"error": "not found"})

        def do_POST(self):
            if not self.allowed() or not self.path.startswith("/api/"):
                return self.send(403, {"error": "forbidden"})
            name, _, query = self.path[5:].partition("?")
            sent = self.headers.get("X-CiteFilter-Token") or (query[2:] if query.startswith("t=") else "")
            if not secrets.compare_digest(sent, token):
                return self.send(403, {"error": "forbidden"})
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_UPLOAD:
                return self.send(413, {"error": "That file is too large."})
            raw = self.rfile.read(length) if length else b""
            session.last_call = time.time()
            try:
                extra = self.call(name, raw) or {}
                self.send(200, {**session.view(), **extra})
            except core.ZoteroError as err:
                self.send(200, {**session.view(), "error": str(err)})
            except (SystemExit, library.LibraryError, online.SearchError) as err:
                self.send(200, {**session.view(), "error": str(err)})
            except Exception as err:  # a bug should show on the page, not kill the window
                self.send(200, {"error": f"{type(err).__name__}: {err}"})

        def call(self, name, raw):
            if name == "drop_draft":  # the file's bytes, sent because a page never learns a dropped file's path
                wanted = Path(urllib.parse.unquote(self.headers.get("X-File-Name") or "draft.docx")).name
                if Path(wanted).suffix.lower() not in core.DRAFT_TYPES:
                    raise SystemExit(f"The draft must be a .docx, .md, .tex or .txt file, not \"{wanted}\".")
                session.drops = session.drops or Path(tempfile.mkdtemp(prefix="CiteFilter-draft-"))
                (session.drops / wanted).write_bytes(raw)
                return session.set_draft(session.drops / wanted)
            if name == "drop_pdf":  # a PDF dropped on the add-papers box goes straight into the user's folder
                wanted = Path(urllib.parse.unquote(self.headers.get("X-File-Name") or "paper.pdf")).name
                if Path(wanted).suffix.lower() != ".pdf" or not raw[:1024].lstrip().startswith(b"%PDF"):
                    raise SystemExit(f"{wanted} is not a PDF file.")
                folder = online.added_dir()
                folder.mkdir(parents=True, exist_ok=True)
                target, n = folder / wanted, 2
                while target.exists() and target.read_bytes() != raw:
                    target, n = folder / f"{Path(wanted).stem} ({n}).pdf", n + 1
                target.write_bytes(raw)
                project = urllib.parse.unquote(self.headers.get("X-Project") or "") or None
                try:
                    message = online.add_pdf(target, project)
                except online.SearchError as err:
                    raise SystemExit(str(err))
                session.refresh_added()
                return {"added_result": [[wanted, True, message]], "added_list": added_list()}
            data = json.loads(raw.decode("utf-8")) if raw else {}
            if name in ("state", "ping"):
                return None
            if name == "bye":
                session.closed.set()
            elif name == "pick_draft":
                path = session.dialogs.ask("file", title="Your draft", filetypes=DRAFT_TYPES) if session.dialogs else ""
                if path:
                    session.set_draft(path)
            elif name == "set_draft":
                session.set_draft(data["path"])
            elif name == "clear_draft":
                session.draft = None
            elif name == "pick_papers":
                if data.get("source") == "zotero":
                    return {"collections": [{"key": "", "name": "Whole library"}]
                            + [{"key": k, "name": n} for k, n in core.zotero_collections()]}
                if data.get("source") == "pdf":
                    path = session.dialogs.ask("folder", title="Folder that holds your papers (PDF files)",
                                               mustexist=True) if session.dialogs else ""
                else:
                    path = session.dialogs.ask("file", title="Zotero CSV export", filetypes=CSV_TYPES) if session.dialogs else ""
                if path:
                    session.set_papers(data.get("source") or "csv", path)
            elif name == "set_papers":
                session.set_papers(data.get("source") or "csv", data.get("path", ""))
            elif name == "added_list":
                return {"added_list": added_list()}
            elif name == "add_links":
                results = online.add_links(data.get("text", ""), data.get("project") or None)
                if not results:
                    raise SystemExit("Paste a DOI, an arXiv link, or a link to the paper's page or PDF.")
                session.refresh_added()
                return {"added_result": [list(r) for r in results], "added_list": added_list()}
            elif name == "pick_pdfs":
                paths = session.dialogs.ask("files", title="PDF files of papers to add",
                                            filetypes=[("PDF files", "*.pdf")]) if session.dialogs else ""
                results = []
                for path in paths or ():
                    try:
                        results.append([Path(path).name, True, online.add_pdf(path, data.get("project") or None)])
                    except (online.SearchError, OSError) as err:
                        results.append([Path(path).name, False, str(err)])
                session.refresh_added()
                return {"added_result": results, "added_list": added_list()}
            elif name == "lib_items":
                return {"library_items": library.items()}
            elif name == "lib_update":
                library.update(int(data["id"]), data.get("changes") or {})
                session.refresh_added()
                return {"library_items": library.items()}
            elif name == "lib_bulk":
                library.bulk(data.get("ids") or [], data.get("action", ""), data.get("project", ""))
                session.refresh_added()
                return {"library_items": library.items()}
            elif name == "lib_project":
                library.project_action(data.get("action", ""), data.get("name", ""), data.get("new", ""))
                with session.lock:  # a run set to a renamed or deleted project follows it
                    if session.project and session.project.lower() == str(data.get("name", "")).strip().lower():
                        session.project = data.get("new", "").strip() if data.get("action") == "rename" else ""
                session.refresh_added()
                return {"library_items": library.items()}
            elif name == "lib_attach_pdf":
                path = session.dialogs.ask("file", title="The paper's PDF", filetypes=[("PDF files", "*.pdf")]) if session.dialogs else ""
                if path:
                    library.attach_pdf(int(data["id"]), path)
                return {"library_items": library.items()}
            elif name == "lib_open_pdf":
                rec = library.get(int(data["id"]))
                if not library.has_pdf(rec):
                    raise SystemExit("This paper's PDF is not on this computer. Attach it with Attach PDF.")
                open_path(rec["pdf"])
            elif name == "lib_show_pdf":
                rec = library.get(int(data["id"]))
                if library.has_pdf(rec):
                    reveal(rec["pdf"])
            elif name == "lib_cite":
                return {"citation": library.cite(int(data["id"]), data.get("style", "apa"))}
            elif name == "lib_export":
                reveal(library.export_bib(data.get("ids") or []))
            elif name == "lib_backup":
                target = library.backup()
                reveal(target)
                return {"backup": str(target)}
            elif name == "lib_import":
                kind = data.get("kind")
                if kind == "folder":
                    path = session.dialogs.ask("folder", title="Folder of PDFs to add to My Library", mustexist=True) if session.dialogs else ""
                else:
                    path = session.dialogs.ask("file", title="BibTeX, RIS or Zotero CSV file", filetypes=IMPORT_TYPES) if session.dialogs else ""
                if path:
                    session.start_import("folder" if kind == "folder" else "file", path, data.get("project") or "")
            elif name == "lib_import_stop":
                session.job_stop.set()
            elif name == "lib_job_clear":
                with session.lock:
                    if session.job.get("state") != "running":
                        session.job = {"state": "idle"}
            elif name == "search_keys_set":  # an empty box keeps the saved key
                saved = {} if data.get("forget") else online.search_keys()
                online.save_search_keys(data.get("openalex", "").strip() or saved.get("OPENALEX_API_KEY", ""),
                                        data.get("s2", "").strip() or saved.get("S2_API_KEY", ""))
            elif name == "open_link":  # in the user's own browser, not in this window
                url = str(data.get("url") or "")
                if url.startswith(("https://", "http://")):
                    webbrowser.open(url)
            elif name == "load_zotero":
                session.load_zotero(data.get("key") or "", data.get("name") or "")
            elif name == "clear_papers":
                session.papers = None
            elif name == "options":
                if "figs" in data:
                    session.figs = max(1, min(10, int(data["figs"])))
                if "semantic" in data:
                    session.semantic = bool(data["semantic"])
                if "recheck" in data:
                    session.recheck = bool(data["recheck"]) and session.reranker
                if "search" in data:
                    session.search = bool(data["search"])
                if "include_added" in data:
                    session.include_added = bool(data["include_added"])
                if "project" in data:
                    session.project = str(data["project"] or "")
                session.refresh_added()
            elif name == "ai_get":
                return {"ai_form": dict(session.ai)}
            elif name == "ai_set":
                session.set_ai(data.get("url", ""), data.get("model", ""), data.get("key", ""), bool(data.get("save")))
                session.check_ai()  # the user has just entered them: say at once whether they work
            elif name == "ai_enable":
                session.enable_ai(bool(data.get("on")))
                session.check_ai()
            elif name == "ai_check":
                session.check_ai()
            elif name == "ai_test":  # try what is typed in the settings box, without saving it
                url, model = data.get("url", "").strip().rstrip("/"), data.get("model", "").strip()
                if not (url and model):
                    raise SystemExit("Fill in the endpoint URL and the model name first.")
                started = time.time()
                ok, message = core.check_llm((url, model, data.get("key", "").strip()))
                return {"ai_test": {"ok": ok, "message": message, "seconds": round(time.time() - started, 1)}}
            elif name == "run":
                session.start()
            elif name == "cancel":
                session.cancel()
            elif name == "reset":
                with session.lock:
                    if session.run.get("status") != "running":
                        session.run = {"status": "idle"}
            elif name == "open":
                session.open(data.get("what"))
            else:
                raise SystemExit(f"Unknown request: {name}")
            return None

    return Handler


def serve(session):
    """Start the local server; return (server, the page's address)."""
    token = secrets.token_urlsafe(24)
    server = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    port = server.server_address[1]
    server.RequestHandlerClass = make_handler(session, token, port)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{port}/?t={token}"


def find_app_browser():
    """A Chromium browser that can show a page as its own window: Edge (on every Windows 10/11), else Chrome."""
    if os.name == "nt":
        roots = [os.environ.get(name, "") for name in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA")]
        tails = (r"Microsoft\Edge\Application\msedge.exe", r"Google\Chrome\Application\chrome.exe")
        found = [Path(root) / tail for tail in tails for root in roots if root]
    elif sys.platform == "darwin":
        found = [Path("/Applications") / f"{name}.app/Contents/MacOS/{name}" for name in ("Microsoft Edge", "Google Chrome")]
    else:
        found = [Path(p) for name in ("microsoft-edge", "google-chrome", "chromium", "chromium-browser")
                 if (p := shutil.which(name))]
    return next((p for p in found if p.is_file()), None)


def open_window(url, screen):
    """Show the page in an app window; return that window's browser profile folder, or None if it went to a browser tab."""
    browser = find_app_browser()
    if not browser:
        webbrowser.open(url)
        return None
    for kind in ("window", "draft"):  # a browser profile or a dropped draft left behind by a crash
        for stale in Path(tempfile.gettempdir()).glob(f"CiteFilter-{kind}-*"):
            if time.time() - stale.stat().st_mtime > 86400:
                shutil.rmtree(stale, ignore_errors=True)
    # its own throwaway profile: the window is then a browser of its own (closing it ends the app) and
    # none of the user's browser data, extensions or sign-ins are involved
    profile = Path(tempfile.mkdtemp(prefix="CiteFilter-window-"))
    width, height = min(1280, screen[0] - 60), min(980, screen[1] - 90)
    subprocess.Popen([
        str(browser), f"--app={url}", f"--user-data-dir={profile}", f"--window-size={width},{height}",
        f"--window-position={max(0, (screen[0] - width) // 2)},{max(0, (screen[1] - height) // 3)}",
        "--no-first-run", "--no-default-browser-check", "--disable-sync", "--disable-extensions",
        "--disable-background-mode", "--disable-background-networking", "--disable-component-update",
        "--disable-domain-reliability", "--no-pings", "--disable-features=Translate,msEdgeSidebarV2,EdgeCollections"])
    return profile


def window_open(profile):
    """True while the browser that owns this profile is running: it keeps a lock file there until it exits."""
    # the program started above hands over to another process and ends at once, so it cannot be waited on
    return any(os.path.lexists(profile / name) for name in ("lockfile", "SingletonLock"))


def main():
    """Run the app until its window is closed. Returns False if the web window cannot be used at all."""
    if not (WEB / "index.html").is_file():
        return False
    root = tk.Tk()
    root.withdraw()
    session = Session(Dialogs(root))
    try:
        server, url = serve(session)
    except OSError:
        root.destroy()
        return False
    profile = open_window(url, (root.winfo_screenwidth(), root.winfo_screenheight()))
    gone = threading.Event()

    def watch():
        started = time.time()
        while profile and not window_open(profile) and time.time() - started < 30:  # the browser is starting
            time.sleep(0.2)
        if profile and window_open(profile):
            while window_open(profile):
                time.sleep(0.5)
        else:  # a plain browser tab: closed when it says so, or when it has gone quiet with no run going
            while True:
                if session.closed.wait(5):
                    time.sleep(3)
                    if time.time() - session.last_call > 2.5:
                        break
                    session.closed.clear()  # the page was only reloaded: it is calling again
                elif time.time() - session.last_call > QUIET_SECONDS and session.run.get("status") != "running":
                    break
        gone.set()

    def leave():  # Tk is only touched from this, the main thread
        root.quit() if gone.is_set() else root.after(300, leave)

    threading.Thread(target=watch, daemon=True).start()
    root.after(300, leave)
    root.mainloop()
    session.cancel()
    server.shutdown()
    for folder in (profile, session.drops):
        for _ in range(10):  # the browser lets go of its last files a moment after its window closes
            if not folder or not folder.exists():
                break
            shutil.rmtree(folder, ignore_errors=True)
            time.sleep(0.3)
    return True


def webtest(report):
    """Check a packaged app's page and server without opening a window: write what works, exit 0 or 1."""
    import urllib.request

    lines, ok = [], True
    try:
        session = Session()
        server, url = serve(session)
        token = url.split("t=")[1]
        page = urllib.request.urlopen(url, timeout=10).read().decode("utf-8")
        lines.append(f"page: {len(page)} characters, token filled in: {token in page}")
        for name in ("static/IBMPlexSans.woff2", "static/IBMPlexMono.woff2", "logo/citefilter_icon.png"):
            size = len(urllib.request.urlopen(url.split("/?")[0] + "/" + name, timeout=10).read())
            lines.append(f"{name}: {size} bytes")
        request = urllib.request.Request(url.split("/?")[0] + "/api/state", b"{}", {"X-CiteFilter-Token": token})
        state = json.load(urllib.request.urlopen(request, timeout=10))
        lines.append(f"state: run {state['run']['status']}, local model {state['local_model']}")
        lines.append(f"app window browser: {find_app_browser()}")
        ok = token in page and state["run"]["status"] == "idle"
        server.shutdown()
    except Exception as err:
        lines, ok = lines + [f"FAILED: {type(err).__name__}: {err}"], False
    Path(report).write_text("\n".join(lines) + "\n", encoding="utf-8")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
