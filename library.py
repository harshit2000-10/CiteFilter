"""My Library: the user's own collection of papers, kept on this computer.

Everything lives in Documents/CiteFilter/Library, never inside the program's folder, so it survives updates
and uninstalling:
    library.db     the list of papers, their projects, tags, notes and read marks (SQLite, one file)
    PDFs/          PDFs added to the library (downloaded, picked, dropped or imported)
    Exports/       BibTeX files exported from the library
A paper can belong to any number of projects (one per article, say). Runs can rate the whole library or
one project. Papers listed before the library existed ("Added papers" folder) are moved in on first use;
their PDFs stay where they are.
"""
import contextlib
import csv
import re
import shutil
import sqlite3
import tempfile
import threading
import time
import zipfile
from pathlib import Path

import zotero_filter as core

COLUMNS = core.ZOTERO_COLUMNS + ("Url", "Found Via")
FIELDS = {"title": "Title", "authors": "Author", "journal": "Publication Title", "year": "Publication Year",
          "doi": "DOI", "abstract": "Abstract Note", "pdf": "File Attachments", "url": "Url", "found_via": "Found Via"}
EDITABLE = ("title", "authors", "journal", "year", "doi", "url", "abstract", "notes")
ARXIV = re.compile(r"(?i)(?:arxiv\.org/(?:abs|pdf)/|arxiv:\s*|10\.48550/arxiv\.)(\d{4}\.\d{4,5})")
SCHEMA = """
CREATE TABLE IF NOT EXISTS papers(
    id INTEGER PRIMARY KEY, title TEXT NOT NULL, authors TEXT DEFAULT '', journal TEXT DEFAULT '',
    year TEXT DEFAULT '', doi TEXT DEFAULT '', abstract TEXT DEFAULT '', pdf TEXT DEFAULT '', url TEXT DEFAULT '',
    found_via TEXT DEFAULT '', tags TEXT DEFAULT '', notes TEXT DEFAULT '', is_read INTEGER DEFAULT 0, added REAL);
CREATE TABLE IF NOT EXISTS projects(name TEXT PRIMARY KEY COLLATE NOCASE, created REAL);
CREATE TABLE IF NOT EXISTS paper_projects(
    paper_id INTEGER REFERENCES papers(id) ON DELETE CASCADE,
    project TEXT COLLATE NOCASE REFERENCES projects(name) ON DELETE CASCADE ON UPDATE CASCADE,
    PRIMARY KEY(paper_id, project));
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
"""
LOCK = threading.RLock()  # one writer at a time: the page, an import and a run can all touch the library


class LibraryError(Exception):
    """A problem to show the user in plain words."""


# ---------- where things are ----------

def folder():
    return core.output_dir() / "Library"


def pdf_dir():
    return folder() / "PDFs"


def db_path():
    return folder() / "library.db"


def old_list():
    """The list kept before the library existed."""
    return core.output_dir() / "Added papers" / "added_papers.csv"


@contextlib.contextmanager
def connect():
    folder().mkdir(parents=True, exist_ok=True)
    with LOCK:
        db = sqlite3.connect(db_path(), timeout=15)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            db.executescript(SCHEMA)
            if not db.execute("SELECT 1 FROM meta WHERE key='moved_added_papers'").fetchone():
                move_old_list(db)
            yield db
            db.commit()
        finally:
            db.close()


def move_old_list(db):
    """Bring in the papers added by link or PDF before the library existed (their PDFs stay in place)."""
    if old_list().is_file():
        with open(old_list(), newline="", encoding="utf-8-sig", errors="replace") as f:
            for r in csv.DictReader(f):
                if (r.get("Title") or "").strip():
                    upsert_into(db, {c: r.get(c) or "" for c in COLUMNS})
    db.execute("INSERT OR REPLACE INTO meta VALUES('moved_added_papers', ?)", (str(time.time()),))


# ---------- one paper ----------

def keys(rec):
    """What makes two records the same paper: the DOI, the arXiv number, the title in plain words."""
    ident = ARXIV.search(rec.get("doi") or "") or ARXIV.search(rec.get("url") or "")
    return [k for k in (core.bare_doi(rec.get("doi")), ident and "arxiv:" + ident.group(1),
                        "t:" + core.norm(rec.get("title") or "")) if k and k != "t:"]


def from_row(r):
    """Zotero-style row -> library fields."""
    rec = {field: " ".join(str(r.get(column) or "").split()) if field != "abstract" else str(r.get(column) or "").strip()
           for field, column in FIELDS.items()}
    rec["pdf"] = next((p.strip() for p in (r.get("File Attachments") or "").split(";") if p.strip().lower().endswith(".pdf")),
                      (r.get("File Attachments") or "").split(";")[0].strip())
    tags = [t.strip() for t in re.split(r"[;,]", r.get("Manual Tags") or "") if t.strip()]
    rec["tags"] = "; ".join(dict.fromkeys(tags))
    return rec


def to_row(rec):
    """Library record -> Zotero-style row, as the engine reads papers."""
    row = {column: rec[field] or "" for field, column in FIELDS.items()}
    row["Manual Tags"], row["Automatic Tags"] = rec["tags"] or "", ""
    return row


def find(db, rec):
    wanted = set(keys(rec))
    if not wanted:
        return None
    doi = core.bare_doi(rec.get("doi"))
    candidates = db.execute("SELECT * FROM papers WHERE (doi != '' AND lower(doi) LIKE ?) OR title LIKE ?",
                            (f"%{doi}" if doi else "\x00", (rec.get("title") or "\x00")[:40] + "%")).fetchall()
    if not candidates:  # titles can differ in punctuation: fall back to comparing every key
        candidates = db.execute("SELECT * FROM papers").fetchall()
    return next((c for c in candidates if wanted & set(keys(dict(c)))), None)


def upsert_into(db, row, project=None):
    """Add a Zotero-style row, or fill in the paper already there. Returns (id, "added" | "updated")."""
    rec = from_row(row)
    if not rec["title"]:
        raise LibraryError("A paper needs at least a title.")
    old = find(db, rec)
    if old:
        fill = {f: v for f, v in rec.items() if v and not old[f]}
        if fill.get("pdf") is None and rec["pdf"] and old["pdf"] and not Path(old["pdf"]).is_file():
            fill["pdf"] = rec["pdf"]  # the PDF listed before has gone: take the new one
        if rec["tags"]:
            fill["tags"] = "; ".join(dict.fromkeys([*split(old["tags"]), *split(rec["tags"])]))
        if fill:
            db.execute(f"UPDATE papers SET {', '.join(f + '=?' for f in fill)} WHERE id=?", (*fill.values(), old["id"]))
        paper_id, how = old["id"], "updated"
    else:
        cur = db.execute(f"INSERT INTO papers({', '.join(rec)}, added) VALUES({', '.join('?' * len(rec))}, ?)",
                         (*rec.values(), time.time()))
        paper_id, how = cur.lastrowid, "added"
    if project:
        add_to_project(db, [paper_id], project)
    return paper_id, how


def upsert(row, project=None):
    """Add or fill in one paper; return (its Zotero-style row, "added" | "updated")."""
    with connect() as db:
        paper_id, how = upsert_into(db, row, project)
        return to_row(dict(db.execute("SELECT * FROM papers WHERE id=?", (paper_id,)).fetchone())), how


def split(text):
    return [t.strip() for t in (text or "").split(";") if t.strip()]


# ---------- reading the library ----------

def has_pdf(rec):
    return bool(rec["pdf"]) and Path(rec["pdf"]).is_file()


def rows(project=None):
    """Every paper (or one project's) as Zotero-style rows, for a run."""
    with connect() as db:
        return [to_row(dict(r)) for r in select(db, project)]


def count(project=None):
    with connect() as db:
        if project:
            return db.execute("SELECT count(*) FROM paper_projects WHERE project=?", (project,)).fetchone()[0]
        return db.execute("SELECT count(*) FROM papers").fetchone()[0]


def select(db, project=None):
    if project:
        return db.execute("SELECT p.* FROM papers p JOIN paper_projects j ON j.paper_id = p.id "
                          "WHERE j.project=? ORDER BY p.added", (project,)).fetchall()
    return db.execute("SELECT * FROM papers ORDER BY added").fetchall()


def items():
    """Everything the My Library page shows, newest first."""
    with connect() as db:
        member = {}
        for paper_id, project in db.execute("SELECT paper_id, project FROM paper_projects ORDER BY project"):
            member.setdefault(paper_id, []).append(project)
        out = []
        for r in db.execute("SELECT * FROM papers ORDER BY added DESC"):
            rec = dict(r)
            out.append({"id": rec["id"], "title": rec["title"], "authors": split(rec["authors"]), "year": rec["year"],
                        "journal": rec["journal"], "doi": core.bare_doi(rec["doi"]), "url": rec["url"],
                        "abstract": rec["abstract"], "link": core.link_of(to_row(rec)), "pdf": rec["pdf"],
                        "has_pdf": has_pdf(rec), "tags": split(rec["tags"]), "notes": rec["notes"],
                        "read": bool(rec["is_read"]), "via": rec["found_via"], "added": rec["added"],
                        "projects": member.get(rec["id"], [])})
        return out


def summary():
    """Counts for the page header and the run options."""
    with connect() as db:
        total = db.execute("SELECT count(*) FROM papers").fetchone()[0]
        projects = [{"name": n, "count": c} for n, c in db.execute(
            "SELECT pr.name, count(j.paper_id) FROM projects pr LEFT JOIN paper_projects j ON j.project = pr.name "
            "GROUP BY pr.name ORDER BY pr.name COLLATE NOCASE")]
        return {"count": total, "projects": projects, "folder": str(folder())}


def get(paper_id):
    with connect() as db:
        r = db.execute("SELECT * FROM papers WHERE id=?", (paper_id,)).fetchone()
        if not r:
            raise LibraryError("That paper is no longer in the library.")
        return dict(r)


# ---------- changing the library ----------

def update(paper_id, changes):
    """Save edits from the paper's details box: fields, tags, projects, read mark."""
    fields = {f: " ".join(str(changes[f]).split()) if f not in ("abstract", "notes") else str(changes[f]).strip()
              for f in EDITABLE if f in changes}
    if "title" in fields and not fields["title"]:
        raise LibraryError("The title cannot be empty.")
    if "tags" in changes:
        fields["tags"] = "; ".join(dict.fromkeys(t.strip() for t in re.split(r"[;,]", str(changes["tags"])) if t.strip()))
    if "read" in changes:
        fields["is_read"] = 1 if changes["read"] else 0
    with connect() as db:
        if fields:
            db.execute(f"UPDATE papers SET {', '.join(f + '=?' for f in fields)} WHERE id=?", (*fields.values(), paper_id))
        if "projects" in changes:
            db.execute("DELETE FROM paper_projects WHERE paper_id=?", (paper_id,))
            for name in changes["projects"]:
                add_to_project(db, [paper_id], name)


def add_to_project(db, ids, name):
    name = " ".join(str(name or "").split())
    if not name:
        raise LibraryError("Give the project a name.")
    db.execute("INSERT OR IGNORE INTO projects VALUES(?, ?)", (name, time.time()))
    name = db.execute("SELECT name FROM projects WHERE name=?", (name,)).fetchone()[0]  # its existing spelling
    db.executemany("INSERT OR IGNORE INTO paper_projects VALUES(?, ?)", [(i, name) for i in ids])


def bulk(ids, action, project=""):
    ids = [int(i) for i in ids]
    with connect() as db:
        if action == "add_project":
            add_to_project(db, ids, project)
        elif action == "remove_project":
            db.executemany("DELETE FROM paper_projects WHERE paper_id=? AND project=?", [(i, project) for i in ids])
        elif action in ("read", "unread"):
            db.executemany("UPDATE papers SET is_read=? WHERE id=?", [(action == "read", i) for i in ids])
        elif action == "remove":  # the list entry only: a PDF is the user's file and stays on disk
            db.executemany("DELETE FROM papers WHERE id=?", [(i,) for i in ids])
        else:
            raise LibraryError(f"Unknown action: {action}")


def project_action(action, name, new=""):
    name, new = " ".join(str(name or "").split()), " ".join(str(new or "").split())
    with connect() as db:
        if action == "create":
            if not name:
                raise LibraryError("Give the project a name.")
            if db.execute("SELECT 1 FROM projects WHERE name=?", (name,)).fetchone():
                raise LibraryError(f"There is already a project called {name}.")
            db.execute("INSERT INTO projects VALUES(?, ?)", (name, time.time()))
        elif action == "rename":
            if not new:
                raise LibraryError("Give the project a name.")
            if new.lower() != name.lower() and db.execute("SELECT 1 FROM projects WHERE name=?", (new,)).fetchone():
                raise LibraryError(f"There is already a project called {new}.")
            db.execute("UPDATE projects SET name=? WHERE name=?", (new, name))  # members follow (ON UPDATE CASCADE)
        elif action == "delete":  # the papers stay in the library
            db.execute("DELETE FROM projects WHERE name=?", (name,))
        else:
            raise LibraryError(f"Unknown action: {action}")


def store_pdf_file(source, paper):
    """Copy a PDF into the library's PDFs folder under a readable name; return the new path."""
    import online  # here, not at the top: online uses this module

    source = Path(source)
    data = source.read_bytes()
    if not data[:1024].lstrip().startswith(b"%PDF"):
        raise LibraryError(f"{source.name} is not a PDF file.")
    if source.resolve().parent == pdf_dir().resolve():
        return source
    return online.store_pdf(data, paper)


def attach_pdf(paper_id, path):
    rec = get(paper_id)
    target = store_pdf_file(path, to_row(rec))
    with connect() as db:
        db.execute("UPDATE papers SET pdf=? WHERE id=?", (str(target), paper_id))
    return target


# ---------- citations and export ----------

def initials(given):
    return " ".join(part[0] + "." for part in re.split(r"[\s.]+", given) if part and part[0].isalpha())


def apa(rec):
    """A reference in APA style, good enough to paste and tidy."""
    names = []
    for a in split(rec["authors"]):
        last, _, given = a.partition(",")
        names.append(f"{last.strip()}, {initials(given)}".rstrip(", ") if given else last.strip())
    if len(names) > 20:
        names = names[:19] + ["…", names[-1]]
    who = (", ".join(names[:-1]) + ", & " + names[-1]) if len(names) > 1 else (names[0] if names else "")
    title = rec["title"].rstrip(".")
    parts = [f"{who} ({rec['year'] or 'n.d.'}).", f"{title}."]
    if rec["journal"]:
        parts.append(f"{rec['journal']}.")
    link = core.link_of(to_row(rec))
    return " ".join(p for p in parts if p.strip(". ")) + (f" {link}" if link else "")


def cite(paper_id, style):
    rec = get(paper_id)
    return core.bibtex([to_row(rec)]).strip() if style == "bibtex" else apa(rec)


def export_bib(ids):
    with connect() as db:
        recs = [dict(r) for i in ids for r in db.execute("SELECT * FROM papers WHERE id=?", (int(i),))]
    if not recs:
        raise LibraryError("Select the papers to export first.")
    out = folder() / "Exports" / time.strftime("library-%Y%m%d-%H%M%S.bib")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(core.bibtex([to_row(r) for r in recs]), encoding="utf-8")
    return out


def backup():
    """One zip with the library list and every PDF it uses; return its path."""
    target = core.output_dir() / "Backups" / time.strftime("CiteFilter-Library-%Y%m%d-%H%M%S.zip")
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as scratch:
        copy = Path(scratch) / "library.db"
        with connect() as db:  # a consistent copy, even while the page is writing
            out = sqlite3.connect(copy)
            db.backup(out)
            out.close()
            pdfs = {r["pdf"] for r in db.execute("SELECT pdf FROM papers WHERE pdf != ''")}
        with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as z:
            z.write(copy, "library.db")
            seen = set()
            for pdf in sorted(pdfs):
                path = Path(pdf)
                if not path.is_file():
                    continue
                inside = pdf_dir() in path.parents
                name = ("PDFs/" if inside else "PDFs from other folders/") + path.name
                while name in seen:
                    name = name[:-4] + "_.pdf"
                seen.add(name)
                z.write(path, name)
    return target


# ---------- importing reference files ----------

def bib_entries(text):
    """(type, {field: value}) for each entry of a BibTeX file, braces and quotes handled."""
    out, i = [], 0
    while (at := text.find("@", i)) != -1:
        head = re.match(r"@\s*(\w+)\s*([{(])", text[at:])
        if not head:
            i = at + 1
            continue
        kind, i = head.group(1).lower(), at + head.end()
        depth, start = 1, i
        while i < len(text) and depth:
            depth += {"{": 1, "}": -1, "(": 0, ")": 0}.get(text[i], 0) if head.group(2) == "{" else \
                {"(": 1, ")": -1}.get(text[i], 0)
            i += 1
        if kind in ("comment", "preamble", "string"):
            continue
        body = text[start:i - 1]
        fields, j = {}, body.find(",") + 1
        while j and j < len(body):
            m = re.match(r"\s*([\w-]+)\s*=\s*", body[j:])
            if not m:
                break
            name, j = m.group(1).lower(), j + m.end()
            if j < len(body) and body[j] in "{\"":
                close, depth, k = "}" if body[j] == "{" else "\"", 1, j + 1
                while k < len(body) and depth:
                    if body[j] == "{":
                        depth += {"{": 1, "}": -1}.get(body[k], 0)
                    elif body[k] == "\"" and body[k - 1] != "\\":
                        depth = 0
                    k += 1
                value, j = body[j + 1:k - 1], k
            else:
                m = re.match(r"[^,]*", body[j:])
                value, j = m.group(0).strip(), j + m.end()
            fields[name] = re.sub(r"\s+", " ", re.sub(r"[{}]", "", value)).strip()
            j = body.find(",", j) + 1 if body.find(",", j) != -1 else len(body)
        out.append((kind, fields))
    return out


LATEX = {r"\&": "&", r"\%": "%", r"\_": "_", r"\$": "$", r"\#": "#", "--": "–", "~": " "}


def unlatex(text):
    text = re.sub(r"\\[\"'`^~=.]\s*([A-Za-z])", r"\1", text or "")  # \"o -> o: accents dropped, letters kept
    for code, plain in LATEX.items():
        text = text.replace(code, plain)
    return re.sub(r"\\[A-Za-z]+\s*", "", text).strip()


def pdf_in(value, base):
    """A PDF path from a reference manager's file field (JabRef, Zotero and Mendeley each write it differently)."""
    for m in re.finditer(r"(?i)(?:file:///)?((?:[A-Za-z]\\?:)?[^:;{}]*?\.pdf)", value or ""):
        path = Path(m.group(1).replace("\\:", ":").replace("\\\\", "\\").replace("%20", " "))
        path = path if path.is_absolute() else Path(base) / path
        if path.is_file():
            return str(path)
    return ""


def bib_rows(path):
    rows_out = []
    for kind, f in bib_entries(Path(path).read_text(encoding="utf-8", errors="replace")):
        authors = [a.strip() for a in unlatex(f.get("author", "")).split(" and ")
                   if a.strip() and a.strip().lower() != "others"]  # "and others" is BibTeX for et al.
        authors = [a if "," in a else (lambda w: f"{w[-1]}, {' '.join(w[:-1])}" if len(w) > 1 else a)(a.split())
                   for a in authors]
        rows_out.append({"Title": unlatex(f.get("title", "")), "Author": "; ".join(authors),
                         "Publication Title": unlatex(f.get("journal") or f.get("booktitle") or f.get("howpublished")
                                                      or ("arXiv" if f.get("eprint") else "")),
                         "Publication Year": (re.search(r"\d{4}", f.get("year") or f.get("date") or "") or [""])[0],
                         "DOI": f.get("doi", ""), "Url": f.get("url", "") or (f"https://arxiv.org/abs/{f['eprint']}"
                                                                           if f.get("eprint") else ""),
                         "Abstract Note": unlatex(f.get("abstract", "")),
                         "Manual Tags": "; ".join(k.strip() for k in re.split(r"[;,]", f.get("keywords", "")) if k.strip()),
                         "File Attachments": pdf_in(f.get("file") or f.get("pdf") or "", Path(path).parent),
                         "Found Via": "imported"})
    return rows_out


RIS_FIELDS = {"TI": "Title", "T1": "Title", "AU": "Author", "A1": "Author", "PY": "Publication Year",
              "Y1": "Publication Year", "DA": "Publication Year", "T2": "Publication Title", "JO": "Publication Title",
              "JF": "Publication Title", "JA": "Publication Title", "DO": "DOI", "UR": "Url", "AB": "Abstract Note",
              "N2": "Abstract Note", "KW": "Manual Tags", "L1": "File Attachments"}


def ris_rows(path):
    rows_out, cur = [], None
    for line in Path(path).read_text(encoding="utf-8-sig", errors="replace").splitlines():
        m = re.match(r"^([A-Z][A-Z0-9])  -\s?(.*)$", line)
        if not m:
            continue
        tag, value = m.group(1), m.group(2).strip()
        if tag == "TY":
            cur = {}
        elif tag == "ER" and cur is not None:
            cur.setdefault("Found Via", "imported")
            if cur.get("Publication Year"):
                cur["Publication Year"] = (re.search(r"\d{4}", cur["Publication Year"]) or [""])[0]
            if cur.get("File Attachments"):
                cur["File Attachments"] = pdf_in(cur["File Attachments"], Path(path).parent)
            rows_out.append(cur)
            cur = None
        elif cur is not None and tag in RIS_FIELDS and value:
            column = RIS_FIELDS[tag]
            if column in ("Author", "Manual Tags"):
                cur[column] = "; ".join(filter(None, [cur.get(column), value]))
            else:
                cur.setdefault(column, value)
    return rows_out


def csv_rows(path):
    found = []
    for r in core.read_papers(path):
        r = {c: r.get(c) or "" for c in COLUMNS}
        r["File Attachments"] = pdf_in(r["File Attachments"], Path(path).parent) or r["File Attachments"]
        r["Found Via"] = r["Found Via"] or "imported"
        found.append(r)
    return found


def import_file(path, project=None, progress=None):
    """Bring the papers of a .bib, .ris or Zotero .csv file in; return (added, updated, skipped)."""
    reader = {".bib": bib_rows, ".ris": ris_rows, ".csv": csv_rows}.get(Path(path).suffix.lower())
    if not reader:
        raise LibraryError("Pick a BibTeX (.bib), RIS (.ris) or Zotero CSV (.csv) file.")
    found = reader(path)
    if not found:
        raise LibraryError(f"No papers were found in {Path(path).name}.")
    counts = {"added": 0, "updated": 0, "skipped": 0}
    with connect() as db:
        for n, r in enumerate(found):
            if progress:
                progress(n, len(found))
            try:
                counts[upsert_into(db, r, project)[1]] += 1
            except LibraryError:
                counts["skipped"] += 1
    return counts


# ---------- check ----------

def demo():
    entries = bib_entries('@comment{x}\n@article{k1, title = {A {MXene} foam}, author = {Lovelace, Ada and Alan Turing},'
                          ' year = 2024, doi = "10.1/ABC", keywords = {foam, EMI}}\n@misc(k2, title="Gyroid", eprint={2401.00001})')
    assert entries[0] == ("article", {"title": "A MXene foam", "author": "Lovelace, Ada and Alan Turing", "year": "2024",
                                      "doi": "10.1/ABC", "keywords": "foam, EMI"}), entries[0]
    assert entries[1][1]["title"] == "Gyroid" and entries[1][1]["eprint"] == "2401.00001"
    assert unlatex(r"Schr\"odinger \& co") == "Schrodinger & co"
    rec = {"authors": "Lovelace, Ada; Turing, Alan M.", "year": "2024", "title": "A foam.", "journal": "Nature",
           "doi": "10.1/x", "url": "", "abstract": "", "pdf": "", "found_via": "", "tags": ""}
    assert apa(rec) == "Lovelace, A., & Turing, A. M. (2024). A foam. Nature. https://doi.org/10.1/x", apa(rec)
    assert keys({"doi": "https://doi.org/10.48550/arXiv.2401.00001", "title": "X"}) == \
        ["10.48550/arxiv.2401.00001", "arxiv:2401.00001", "t:x"]
    print("library demo ok")


if __name__ == "__main__":
    demo()
