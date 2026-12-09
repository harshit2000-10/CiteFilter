#!/usr/bin/env python3
"""Suggest papers and figures from a Zotero library for an article draft (research
or review), section by section, with a match %, a note on whether the draft
already cites each paper, corresponding-author emails and draft permission emails.
These are suggestions: nothing is removed, weaker matches are only listed lower.

Usage:  python3 zotero_filter.py review.docx library.csv [--figs 3]
Export: Zotero > File > Export Library > Format: CSV  (keeps the PDF paths)
        or skip the export: give "zotero" or "zotero:Collection name" instead of
        library.csv to read straight from a running Zotero 7+ (Settings > Advanced >
        "Allow other applications on this computer to communicate with Zotero")
        or give a folder instead of library.csv: every PDF in it (and its subfolders) is
        read, with title, authors, year and DOI taken from the PDF itself
Draft:  .docx, .md, .tex or .txt (split on headings; no headings = one section)
Needs:  Poppler (pdftotext, pdftoppm) for figures and emails, either on PATH or in a
        "poppler" folder next to this file; internet for OpenAlex
Runs on macOS, Windows and Linux.
Output: <library>_report/report.html and papers.csv

Before judging a paper the tool reads its abstract and its introduction (taken
from the PDF), not the abstract alone. Match % is similarity between a section
of the draft and that text, on a fixed scale (not relative to the library), and not a
probability of relevance. strong match >= 60%, possible match >= 40%, weak match
below that. If no paper reaches 40% the report says so instead of suggesting the least bad
one. A paper with no abstract and no PDF is judged on its title: check it by hand.

Optional local model: --semantic adds SPECTER3-base, a model trained on scientific
papers that runs on this computer (no key, nothing sent out). It scores by
meaning, so synonyms count, and is blended (15%) with the word-match score for
papers. Figures stay on word matching, which did as well on captions in testing.
Needs:  pip install sentence-transformers   (and ~1.2 GB of model files on first use)

Optional AI mode: point the tool at any OpenAI-style chat endpoint by giving
LLM_BASE_URL and LLM_MODEL (plus LLM_API_KEY unless the model is local) in any
of three ways, highest priority first:
    1. options:   --llm-url URL --llm-model NAME [--llm-key KEY]
    2. terminal:  export LLM_BASE_URL=... LLM_MODEL=... LLM_API_KEY=...
    3. file:      llm.env next to this script or in the CiteFilter settings folder
                  (or --llm-file PATH), one NAME=value per line; copy
                  llm.env.example to start
An AI model then scores each paper 0-100 (same 60/40 cut-offs), picks the
figures and personalises the emails. The local model (--semantic) still runs:
its rating is shown beside the AI's, and used if the AI gives none. Excerpts of the draft, the abstracts and
the captions are sent to that endpoint. Unset, or on any AI failure, the tool
falls back to word matching and the fixed email template.
"""
import argparse
import contextlib
import csv
import functools
import hashlib
import html
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import numpy as np
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity

VERSION = "1.2.1"
APP_DIR = Path(__file__).parent  # also where a packaged app keeps its bundled files
GOOD, MEDIUM = 0.6, 0.4  # match % from which a paper is a strong / possible match
LABELS = {"strong": "strong match", "possible": "possible match", "weak": "weak match",
          "check": "check by hand"}
REFERENCES = re.compile(r"(?i)^\W*(?:\d+\W+)?(?:(?:select(?:ed)?|key|main|cited|list of)\s+)?"
                        r"(references?(?:\s+(?:and\s+notes|cited|list))?|bibliography|works cited|literature cited)\W*$")
# Headings of sections that never cite a paper or carry a figure: left out of the matching altogether.
BACK_MATTER = re.compile(r"(?i)^\W*(?:\d+(?:\.\d+)*\W+)?(acknowledge?ments?|funding(?: sources?| information)?"
                         r"|(?:credit )?author(?:ship)? contributions?(?: statement)?|author information"
                         r"|(?:declaration of )?(?:conflicts?|competing) (?:of )?interests?(?: statement)?"
                         r"|data availability(?: statement)?|supporting information|supplementary (?:material|information)s?"
                         r"|associated content|abbreviations|keywords|ethics statement|notes)\W*$")
NO_FIGURES = re.compile(r"(?i)^\W*(?:\d+\W+)?(abstract|highlights|graphical abstract)\W*$")  # papers yes, figures no
# Match % is on a fixed scale, not relative to the best paper in the library: a library with
# nothing on the draft's topic must come out as "no good match", not as a 100% match.
# ponytail: the anchors below were set on 5 drafts x 10 papers (50 hand-labelled pairs); the raw
# scores moved under 10% when the library grew from 3 to 130 texts. Re-check on more libraries.
WORD_FULL = 0.10  # raw word-overlap (TF-IDF cosine) that counts as a 100% word match
# Local model (SPECTER3-base). Its cosine runs from about 0 (unrelated) to 0.8. The anchors cut its cosines at the
# same points of their spread as SPECTER2's hand-checked anchors (0.87 / 0.95) did on tools/citation_benchmark.py
# (18% of section-paper pairs below the floor). Lower the floor if clearly relevant papers show 0% meaning match.
SEMANTIC_FLOOR, SEMANTIC_FULL = 0.27, 0.73  # cosine shown as 0% / 100% meaning match
# Share of the meaning score in a paper's match (the rest is word overlap). On tools/citation_benchmark.py
# (8 articles, the papers each cites vs same-topic papers it does not; data of December 2026): words alone AP 0.586,
# SPECTER3-base alone 0.531 (SPECTER2 0.400), 0.15 of SPECTER3 0.578 (of SPECTER2 0.567), 0.3 0.570 with the best
# top-20 precision: the model nudges the ranking, words lead it.
MEANING_WEIGHT = 0.15
FIG_MIN = 0.02  # raw word overlap a caption needs with a section before its figure is suggested there
FIG_RERANK_MIN = 0.35  # reranker match a figure needs with a passage of the section (when the reranker runs)
CHUNK_WORDS, CHUNK_STEP = 300, 250  # long sections go in pieces (2000-word pieces scored worse on the benchmark)
# What is read from each paper's PDF before judging it
INTRO_WORDS = 900  # how much of the introduction is read
INTRO_HEAD = re.compile(r"(?im)^[ \t]*(?:[1I][.)]?[ \t]+)?introduction[ \t]*$")
INTRO_END = re.compile(r"(?m)^[ \t]*(?:(?:2|II)[.)]?[ \t]+[A-Z][^\n]{2,60}|(?:\d[.)]?[ \t]+)?(?:Experimental(?: Section)?"
                       r"|Materials and Methods|Methods|Methodology|Theory|Results(?: and Discussion)?|Background"
                       r"|Related Work)[ \t]*)$")
MIN_WORDS = 30  # sections shorter than this match on noise, skip them
OPENING_WORDS = 100  # same for text before the first heading
DRAFT_TYPES = (".docx", ".md", ".tex", ".txt")
SECTION_NAMES = ("abstract", "introduction", "background", "related work", "theory", "methods", "methodology",
                 "materials and methods", "experimental", "experimental section", "results",
                 "results and discussion", "discussion", "conclusion", "conclusions", "summary", "outlook",
                 "acknowledgements", "acknowledgments", "references", "bibliography")
HEADING = re.compile(r"^(?:#+\s+|\\(?:sub)*section\*?\{)(.+?)\}?\s*$")
PAPER_FIELDS = ("Title", "Abstract Note", "Manual Tags", "Automatic Tags")
# Captions: "Fig. 3." / "Figure 3:" / "Fig. 3 |" / "FIG. 3." / "Fig. 3 Capitalised"
FIG = r"((?:Fig(?:ure)?|FIG(?:URE)?)\.?\s*(S?\d+)(?:\s*[.:|]\s*|\s+(?=[A-Z(])))"
# A caption that starts its own text block is trusted over one that only starts
# a line, because "Fig. 3. The ..." can also open a line of running text.
CAPTION_PATTERNS = (re.compile(r"(?:\A|\n[ \t]*\n)[ \t]*" + FIG), re.compile("^" + FIG, re.M))
# A figure the paper itself borrowed: permission must come from the original source.
BORROWED = re.compile(r"(?i)reproduced|reprinted|adapted (?:from|with)|with permission|copyright|©")

BLOCK = re.compile(r'<block xMin="([\d.]+)" yMin="([\d.]+)" xMax="([\d.]+)" yMax="([\d.]+)">(.*?)</block>', re.S)
BODY_WORDS = 12  # a text block this long is running text, not a label inside a figure

EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
NOT_AUTHOR = ("permission", "reprint", "journal", "support", "info", "editor", "office", "help", "contact")
CORRESPONDING = re.compile(r"(?i)correspond|e-?mail\s*:")
FREE_LICENSES = ("cc-by", "cc0", "public-domain")

ZOTERO_API = "http://localhost:23119/api/users/0"  # Zotero's local API; 0 = the local user
ZOTERO_HELP = ('Open Zotero (version 7 or later), then in Settings > Advanced tick "Allow other '
               'applications on this computer to communicate with Zotero".')
ZOTERO_COLUMNS = ("Title", "Author", "Publication Title", "Publication Year", "DOI", "Abstract Note",
                  "Manual Tags", "Automatic Tags", "File Attachments")
# A folder of PDFs instead of a Zotero library: title, authors, year and DOI are read from each PDF.
MAX_FOLDER_PDFS = 1500  # more than this is probably the wrong folder (a whole drive, a backup)
PDF_FIELD = re.compile(r"(?m)^(Title|Author|Subject|Keywords|CreationDate):[ \t]*(.*?)[ \t]*$")
DOI_IN_TEXT = re.compile(r"\b10\.\d{4,9}/[^\s\"<>]*[^\s\"<>.,;:)\]]")
# what word processors and print drivers leave in the Title / Author fields
JUNK_TITLE = re.compile(r"(?i)^(?:microsoft word|untitled|document\d*|title|slide \d+|print|pdf)\b"
                        r"|\.(?:docx?|pdf|indd|tex|dvi|qxd|rtf)$|^[\w.-]+$")
JUNK_AUTHOR = re.compile(r"(?i)^(?:admin(?:istrator)?|user|owner|author|unknown|\w+\d+|.)$")
NAMED_FILE = re.compile(r"^(?P<author>.+?) - (?P<year>(?:19|20)\d\d)[a-z]? - (?P<title>.+)$")  # how Zotero names PDFs
TEXT_LINE = re.compile(r'<line xMin="[\d.]+" yMin="([\d.]+)" xMax="[\d.]+" yMax="([\d.]+)">(.*?)</line>', re.S)
WORD_BOX = re.compile(r'<word xMin="[\d.]+" yMin="([\d.]+)" xMax="[\d.]+" yMax="([\d.]+)">(.*?)</word>')
# the year a paper prints about itself, most trustworthy wording first
PRINTED_YEAR = tuple(re.compile(rf"(?i)(?:{words})[^\n]{{0,40}}?\b((?:19|20)\d\d)\b")
                     for words in ("published(?: online)?", "\u00a9|copyright", "accepted", "received"))
PRINTED_ABSTRACT = re.compile(r"(?is)\babstract\b[\s:.\u2014-]*(.+?)(?=\n[ \t]*(?:key\s?words?|index terms|graphical abstract"
                              r"|(?:1|I)?[.)]?[ \t]*introduction)\b)")

MAIL_BODY = """Dear {name},

I am [YOUR NAME] from [YOUR AFFILIATION]. I am preparing an article titled
"[ARTICLE TITLE]" for submission to [TARGET JOURNAL].

I would like to request your permission to reproduce the following figure:

    Figure {fig} from: {citation}

The figure would appear in the print and electronic versions of the article, with
full citation and the credit line "Reproduced with permission from [REF]".

If the copyright is held by the publisher rather than by you, I would be grateful
if you could let me know so that I can direct the request there.

Thank you for your time and for your work.

Kind regards,
[YOUR NAME]
[YOUR AFFILIATION]
[YOUR EMAIL]"""

# AI mode. ponytail: only the start of each section / abstract is sent, enough
# to convey the topic and small enough for local models; raise if sections are
# long and change subject midway.
SECTION_WORDS, ABSTRACT_WORDS = 250, 300
BATCH = 10  # papers rated per AI call (each carries its abstract and the start of its introduction)
INTRO_AI_WORDS = 200  # how much of each introduction is sent to the AI
CANDIDATES = 10  # word-matched captions per section offered to the AI
RATE_SYSTEM = """You help a researcher writing a research or review article decide which papers in their \
reference library are relevant to it. You get the start of each section of the draft and a list \
of papers, each with its title, abstract and the start of its introduction. Read both before \
judging. Score every paper from 0 to 100 for how useful it is to cite in this article: \
80-100 directly about a section's topic, 60-79 clearly relevant, 40-59 related background, \
below 40 not relevant. Judge by meaning, not shared words: synonyms and abbreviations count. \
Reply with only a JSON array, one object per paper: \
[{"id": 0, "score": 85, "section": "<heading of the best-fitting section, copied exactly>", \
"reason": "<one sentence, at most 20 words>"}]"""
FIG_SYSTEM = """You help a researcher choose figures to reproduce in their article. You get \
one section of the draft and candidate figure captions from papers in their library. Pick the \
figures that would best illustrate this section for a reader, best first. Prefer schematics and \
summary figures over raw data plots when both fit. Pick fewer than asked if the rest do not fit. \
Reply with only a JSON array: [{"id": 3, "reason": "<one sentence, at most 20 words>"}]"""
MAIL_SYSTEM = """You draft a short, polite email from a researcher to the corresponding \
author of a paper, asking permission to reproduce one figure in an article they are writing. Write only \
the email body, starting with the greeting. Under 200 words, plain text. Say specifically why \
this figure suits the section, using only the facts given: do not invent results, \
praise or details about the paper. State that the figure would appear in the print and \
electronic versions with full citation and a credit line. Ask the author to say so if the \
publisher holds the copyright. The researcher's details are not known yet, so keep these \
placeholders exactly as written wherever they belong: [YOUR NAME], [YOUR AFFILIATION], \
[ARTICLE TITLE], [TARGET JOURNAL], [YOUR EMAIL]. Sign off with [YOUR NAME], [YOUR AFFILIATION] \
and [YOUR EMAIL] on separate lines."""


def config_dir():
    """Folder for CiteFilter's own settings (llm.env), in the place each system expects."""
    if os.name == "nt":
        base = Path(os.environ.get("APPDATA") or Path.home())
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "CiteFilter"


def output_dir():
    """Folder for libraries loaded from Zotero and their reports."""
    documents = Path.home() / "Documents"
    # Windows users look in Documents; on macOS that folder triggers a permission prompt, so use home
    return (documents if os.name == "nt" and documents.is_dir() else Path.home()) / "CiteFilter"


@functools.lru_cache(maxsize=None)
def tool(name):
    """Path of a Poppler program: the copy shipped in ./poppler if there is one, else the one on PATH."""
    exe = name + (".exe" if os.name == "nt" else "")
    shipped = sorted((APP_DIR / "poppler").rglob(exe)) if (APP_DIR / "poppler").is_dir() else []
    return str(shipped[0]) if shipped else shutil.which(name)


def run_tool(args):
    """Run a Poppler program quietly and return its output as text."""
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0  # no console window flashing up on Windows
    return subprocess.run([str(a) for a in args], capture_output=True, text=True, encoding="utf-8",
                          errors="ignore", creationflags=flags, check=False).stdout


def looks_like_heading(text, bold=False):
    """Guess a heading in a draft that uses no heading styles: a short line that is all bold,
    numbered like "2. Methods", or a standard section name."""
    words = text.split()
    if not words or len(words) > 12 or text.rstrip().endswith((".", ",", ";")):
        return False
    return bool(bold or re.match(r"\d+(\.\d+)*[.)]?\s+[A-Z]", text.strip())
                or text.strip().rstrip(":").lower() in SECTION_NAMES)


def is_subsection(text):
    """A line like "2.3 Attenuation mechanisms": a heading even when the author skipped the heading style."""
    return bool(len(text.split()) <= 12 and not text.rstrip().endswith((".", ",", ";"))
                and re.match(r"\d+\.\d+(\.\d+)*\.?\s+[A-Z]", text.strip()))


def read_lines(path):
    """Return [(is_heading, text)] for a draft file."""
    path = Path(path)
    if not path.is_file():
        raise SystemExit(f"Draft not found: {path}")
    if path.suffix.lower() not in DRAFT_TYPES:
        raise SystemExit(f"The draft must be a .docx, .md, .tex or .txt file, not \"{path.name}\". "
                         "In Word, use File > Save As and choose Word Document (.docx).")
    if path.suffix.lower() == ".docx":
        import docx

        try:
            paragraphs = docx.Document(str(path)).paragraphs
        except Exception as err:  # not really a Word file, or damaged
            raise SystemExit(f"Could not open {path.name} as a Word document ({type(err).__name__}). "
                             "Open it in Word and save it again as .docx.") from err
        # some generators (Google Docs, LibreOffice, scripts) leave a paragraph with no style at all
        styled = [str(getattr(p.style, "name", "") or "").startswith(("Heading", "Title")) for p in paragraphs]
        lines = [(is_styled or is_subsection(p.text), p.text) for is_styled, p in zip(styled, paragraphs)]
        if not any(styled):  # headings typed by hand, not with styles
            lines = [(looks_like_heading(p.text, bold=all(r.bold for r in p.runs if r.text.strip())
                                         and any(r.text.strip() for r in p.runs)), p.text) for p in paragraphs]
        return lines
    lines, marked = [], False
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        m = HEADING.match(line.strip())
        marked = marked or bool(m)
        lines.append((bool(m) or is_subsection(line), m.group(1) if m else line))
    if not marked:  # no # or \\section markers: guess headings from how lines look
        lines = [(looks_like_heading(text), text) for _, text in lines]
    return lines


def split_sections(lines):
    """Return [(heading, body)]; falls back to one section if no usable headings."""
    whole = [("Whole article", " ".join(text for _, text in lines))]
    if not any(is_heading for is_heading, _ in lines):
        return whole
    sections, title, body = [], None, []
    for is_heading, text in lines + [(True, "")]:
        if not is_heading:
            body.append(text)
            continue
        joined = " ".join(body)
        # text before the first heading is mostly title, authors and addresses: keep it only if long
        if len(joined.split()) >= (MIN_WORDS if title else OPENING_WORDS):
            sections.append((title or "Opening text (before the first heading)", joined))
        title, body = text.strip() or title, []
    return sections or whole


def split_references(lines):
    """Split draft lines into (lines without the reference list, reference-list entries)."""
    best = (lines, [])
    for i, (_, text) in enumerate(lines):
        if REFERENCES.match(text):  # a draft can hold an empty "References" stub too: keep the fullest
            rest = lines[i + 1:]
            end = next((k for k, (is_heading, _) in enumerate(rest) if is_heading), len(rest))
            entries = [t.strip() for _, t in rest[:end] if t.strip()]
            if len(entries) > len(best[1]):
                best = (lines[:i] + rest[end:], entries)
    return best


def norm(text):
    return " ".join(re.findall(r"[a-z0-9]+", text.lower()))


def cited_numbers(text):
    """Numbers cited in square brackets, e.g. "[3, 7-9]" -> {3, 7, 8, 9}."""
    numbers = set()
    for group in re.findall(r"\[([\d,;\s\u2013-]+)\]", text):
        for part in re.split(r"[,;]", group.replace("\u2013", "-")):
            low, _, high = part.strip().partition("-")
            if low.strip().isdigit():
                top = int(high) if high.strip().isdigit() else int(low)
                numbers |= set(range(int(low), min(top, int(low) + 200) + 1))
    return numbers


def find_citations(sections, references, papers):
    """Note on each paper where the draft already cites it.

    Sets p["cited_in"] = {section index: "sure" | "likely"} and p["in_refs"] = "sure" | "likely" | "".
    "sure" = DOI or full title found in the reference list; "likely" = only first author and year match.
    """
    # ponytail: text matching. Misses superscript-number citations with no reference list, and
    # "likely" can confuse two papers by the same first author in one year. A reference manager's
    # own citation data would be exact; this needs none.
    numbered = [(int(m.group(1)) if (m := re.match(r"\W*(\d{1,3})[\].)]", entry)) else k, entry)
                for k, entry in enumerate(references, 1)]
    numbers_in = [cited_numbers(body) for _, body in sections]
    for p in papers:
        title, doi = norm(p["Title"]), (p.get("DOI") or "").lower()
        author = (p.get("Author") or "").split(";")[0].strip()
        surname = (author.split(",")[0] if "," in author else author.split()[-1] if author else "").strip()
        year = (p.get("Publication Year") or "").strip()
        by_author = (re.compile(rf"\b{re.escape(surname)}\b(?:\s+et\s+al\.?|,?\s+(?:and|&)\s+[A-Z][\w-]+|(?:,\s+[A-Z][\w-]+)+)?"
                                rf"[,\s]*\(?\s*{re.escape(year)}[a-z]?\b")
                     if len(surname) >= 3 and year else None)
        refs = {}  # reference number -> how sure
        for number, entry in numbered:
            if (doi and doi in entry.lower()) or (len(title) >= 20 and title in norm(entry)):
                refs[number] = "sure"
            elif by_author and year in entry and re.search(rf"\b{re.escape(surname)}\b", entry):
                refs.setdefault(number, "likely")
        p["in_refs"] = "sure" if "sure" in refs.values() else "likely" if refs else ""
        p["cited_in"] = {}
        for j, (_, body) in enumerate(sections):
            hits = [how for number, how in refs.items() if number in numbers_in[j]]
            if "sure" in hits:
                p["cited_in"][j] = "sure"
            elif hits or (by_author and by_author.search(body)):
                p["cited_in"][j] = "likely"


def read_papers(path):
    if not Path(path).is_file():
        raise SystemExit(f"Library file not found: {path}")
    with open(path, newline="", encoding="utf-8-sig", errors="replace") as f:
        return [r for r in csv.DictReader(f) if r.get("Title")]


def bare_doi(doi):
    return re.sub(r"(?i)^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", (doi or "").strip()).lower()


def merge_duplicates(papers):
    """Fold entries with the same DOI or the same title into one, keeping every filled-in field and PDF."""
    kept, by_key = [], {}
    for p in papers:
        keys = [k for k in (bare_doi(p.get("DOI")), norm(p["Title"])) if k]
        first = next((by_key[k] for k in keys if k in by_key), None)
        if first is None:
            kept.append(p)
            first = p
        else:
            for field, value in p.items():
                if field == "File Attachments":
                    files = [x.strip() for x in f"{first.get(field) or ''};{value or ''}".split(";") if x.strip()]
                    first[field] = "; ".join(dict.fromkeys(files))
                elif value and not first.get(field):
                    first[field] = value
        for k in keys:
            by_key.setdefault(k, first)
    return kept


class ZoteroError(Exception):
    """Zotero is not running, its local API is off, or it refused a request."""


def zotero_request(path):
    """GET one Zotero local API URL; return (body bytes, headers)."""
    request = urllib.request.Request(ZOTERO_API + path, headers={"Zotero-API-Version": "3"})
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return response.read(), response.headers
    except urllib.error.HTTPError as err:
        detail = err.read(200).decode(errors="ignore").strip()
        raise ZoteroError(f"Zotero refused the request (HTTP {err.code}: {detail}). {ZOTERO_HELP}") from err
    except OSError as err:
        raise ZoteroError(f"Could not reach Zotero. {ZOTERO_HELP}") from err


def zotero_list(path):
    """Fetch a whole list. The local API sends everything at once, but page anyway if it does not."""
    results = []
    while True:
        body, headers = zotero_request(f"{path}{'&' if '?' in path else '?'}start={len(results)}")
        try:
            page = json.loads(body)
        except ValueError as err:
            raise ZoteroError("Zotero sent a reply that could not be read.") from err
        results += page
        if not page or len(results) >= int(headers.get("Total-Results") or 0):
            return results


def zotero_collections():
    """Return [(key, "Parent / Child")] for every collection, sorted by name."""
    data = {c["key"]: c["data"] for c in zotero_list("/collections")}

    def full_name(key):
        parent = data[key].get("parentCollection")
        return (full_name(parent) + " / " if parent in data else "") + data[key]["name"]

    return sorted(((key, full_name(key)) for key in data), key=lambda c: c[1].lower())


def zotero_pdf_path(attachment):
    """Return the path of a PDF attachment on this computer, or None."""
    if attachment["data"].get("contentType") != "application/pdf":
        return None
    href = ((attachment.get("links") or {}).get("enclosure") or {}).get("href", "")
    if not href.startswith("file:"):
        try:
            href = zotero_request(f"/items/{attachment['key']}/file/url")[0].decode().strip()
        except ZoteroError:
            return None  # e.g. the file was never downloaded to this computer
    path = urllib.request.url2pathname(urllib.parse.urlparse(href).path)  # also turns /C:/... into C:\...
    return path if Path(path).is_file() else None


def zotero_row(item, pdf_paths):
    """Shape one Zotero item like a row of Zotero's own CSV export."""
    data = item["data"]
    authors = [c.get("name") or f"{c.get('lastName', '')}, {c.get('firstName', '')}".strip(", ")
               for c in data.get("creators") or [] if c.get("creatorType", "author") == "author"]
    year = re.search(r"\d{4}", data.get("date") or "")
    return {"Title": data.get("title") or "", "Author": "; ".join(authors),
            "Publication Title": data.get("publicationTitle") or data.get("bookTitle") or "",
            "Publication Year": year.group(0) if year else "", "DOI": data.get("DOI") or "",
            "Abstract Note": data.get("abstractNote") or "",
            "Manual Tags": "; ".join(t.get("tag", "") for t in data.get("tags") or []),
            "Automatic Tags": "", "File Attachments": "; ".join(pdf_paths)}


def zotero_export(collection=None, name="Whole library"):
    """Save the library (or one collection) as a Zotero-style CSV; return (path, papers, with PDF)."""
    top = zotero_list((f"/collections/{collection}" if collection else "") + "/items/top")
    papers = {i["key"]: i for i in top if i["data"].get("itemType") not in ("attachment", "note", "annotation")}
    pdfs = {key: [] for key in papers}
    for attachment in zotero_list("/items?itemType=attachment"):
        parent = attachment["data"].get("parentItem")
        if parent in pdfs and (path := zotero_pdf_path(attachment)):
            pdfs[parent].append(path)
    folder = output_dir()
    folder.mkdir(parents=True, exist_ok=True)
    out = folder / f"zotero_{re.sub(r'[^A-Za-z0-9]+', '_', name).strip('_') or 'library'}.csv"
    with open(out, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=ZOTERO_COLUMNS)
        writer.writeheader()
        writer.writerows(zotero_row(papers[key], pdfs[key]) for key in papers)
    return out, len(papers), sum(1 for key in papers if pdfs[key])


def good_title(text):
    """True for text that reads like a paper's title rather than a file name or a leftover of the editor."""
    text = " ".join((text or "").split())
    return (12 <= len(text) <= 400 and len(text.split()) >= 3 and not JUNK_TITLE.search(text)
            and sum(c.isalpha() for c in text) >= 0.6 * len(text))


def printed_title(pdf):
    """The title as printed on page 1: the largest lines of text in the top part of the page."""
    # ponytail: "biggest print near the top" is right for most journal layouts but picks the journal's
    # name when that is printed larger than the title; the PDF's own Title field is tried first.
    out = run_tool([tool("pdftotext"), "-enc", "UTF-8", "-bbox-layout", "-f", 1, "-l", 1, pdf, "-"])
    size = re.search(r'<page width="[\d.]+" height="([\d.]+)"', out)
    height = float(size.group(1)) if size else 800.0
    lines = []  # (print height, top, text), in reading order
    for m in TEXT_LINE.finditer(out):
        words = WORD_BOX.findall(m.group(3))
        top = float(m.group(1))
        if words and top < 0.6 * height:
            # the middle word height, so that sub- and superscripts in a line do not change its size
            sizes = sorted(float(y1) - float(y0) for y0, y1, _ in words)
            lines.append((sizes[len(sizes) // 2], top, " ".join(html.unescape(w) for _, _, w in words)))
    groups = []  # neighbouring lines in the same size of print belong together
    for size_pt, top, text in lines:
        last = groups[-1] if groups else None
        if last and abs(last[0] - size_pt) <= 0.1 * size_pt and 0 <= top - last[1] <= 2.2 * size_pt:
            groups[-1] = (last[0], top, last[2] + " " + text)
        else:
            groups.append((size_pt, top, text))
    for size_pt, _, text in sorted(groups, key=lambda g: -g[0]):
        if good_title(text):
            return text
    return ""


def tidy_authors(raw):
    """Authors as Zotero writes them, "Last, First; Last, First", from whatever a PDF records."""
    raw = re.sub(r"(?i)\s+et\s+al\.?$", "", " ".join((raw or "").split()))
    if not raw or JUNK_AUTHOR.search(raw):
        return ""
    if ";" in raw:
        names = [n.strip() for n in raw.split(";")]
    else:
        parts = [n.strip() for n in re.split(r",|\s+and\s+|\s*&\s*", raw) if n.strip()]
        # "Kong, Wenjie" is one author written surname first; "Wenjie Kong, Hao Dong" is two authors
        names = [f"{parts[0]}, {parts[1]}"] if len(parts) == 2 and "," in raw and " " not in parts[0] else parts
    tidy = []
    for name in filter(None, names):
        words = name.split()
        tidy.append(name if "," in name or len(words) == 1 else f"{words[-1]}, {' '.join(words[:-1])}")
    return "; ".join(tidy)


def pdf_record(pdf):
    """One library row for a PDF: what the file records about itself, else what its first pages print."""
    info = dict(PDF_FIELD.findall(run_tool([tool("pdfinfo"), "-enc", "UTF-8", pdf]))) if tool("pdfinfo") else {}
    opening = run_tool([tool("pdftotext"), "-enc", "UTF-8", "-f", 1, "-l", 2, pdf, "-"])
    named = NAMED_FILE.match(pdf.stem)
    recorded = " ".join(info.get("Title", "").split())
    title = (recorded if good_title(recorded) else "") or printed_title(pdf)
    if named and norm(title).split()[:3] != norm(named.group("title")).split()[:3]:
        title = named.group("title")  # a file named by Zotero carries the real title: trust it over a guess
    title = title or pdf.stem.replace("_", " ")
    doi = DOI_IN_TEXT.search(info.get("Subject", "") + "\n" + opening)
    printed = next((m for m in (pattern.search(opening) for pattern in PRINTED_YEAR) if m), None)
    made = re.search(r"\b((?:19|20)\d\d)\b", info.get("CreationDate", ""))
    year = named.group("year") if named else printed.group(1) if printed else made.group(1) if made else ""
    abstract = PRINTED_ABSTRACT.search(opening)
    abstract = " ".join(abstract.group(1).split()) if abstract else ""
    return {"Title": title, "Author": tidy_authors(info.get("Author")) or tidy_authors(named.group("author") if named else ""),
            "Publication Title": "", "Publication Year": year, "DOI": doi.group(0) if doi else "",
            "Abstract Note": abstract if 40 <= len(abstract.split()) <= 600 else "",
            "Manual Tags": "; ".join(k.strip() for k in re.split(r"[;,]", info.get("Keywords", "")) if k.strip()),
            "Automatic Tags": "", "File Attachments": str(pdf)}, bool(opening.strip())


def folder_library(folder, progress=None):
    """Read every PDF in a folder (and its subfolders) into a Zotero-style CSV; return the CSV's path.

    progress, if given, is called as progress("load", files read, files in all) after each PDF.
    """
    folder = Path(folder).expanduser().resolve()
    if not tool("pdftotext"):
        raise SystemExit("Reading a folder of PDFs needs Poppler, which was not found. "
                         + ("Run setup_windows.bat again." if os.name == "nt" else "Install poppler first."))
    pdfs = sorted(f for f in folder.rglob("*") if f.suffix.lower() == ".pdf" and f.is_file())
    if not pdfs:
        raise SystemExit(f"No PDF files found in {folder} or its subfolders.")
    if len(pdfs) > MAX_FOLDER_PDFS:
        raise SystemExit(f"{folder} holds {len(pdfs)} PDFs, more than the {MAX_FOLDER_PDFS} this reads at once. "
                         "Pick the subfolder that holds the papers for this article.")
    print(f"Reading {len(pdfs)} PDF{'s' if len(pdfs) != 1 else ''} in {folder}...")
    rows, unreadable = [], 0
    for i, pdf in enumerate(pdfs, 1):
        row, has_text = pdf_record(pdf)
        rows.append(row)
        unreadable += not has_text
        if progress:
            progress("load", i, len(pdfs))
        if i % 25 == 0 and i < len(pdfs):
            print(f"  {i} of {len(pdfs)} read")
    if unreadable:
        print(f"{unreadable} of them ha{'s' if unreadable == 1 else 've'} no text to read (scanned pages): "
              "judged on the file name only, and no figures can be taken from them.")
    out_folder = output_dir()
    out_folder.mkdir(parents=True, exist_ok=True)
    out = out_folder / f"folder_{re.sub(r'[^A-Za-z0-9]+', '_', folder.name).strip('_') or 'papers'}.csv"
    with open(out, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=ZOTERO_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    return out


def zotero_library(spec):
    """Turn "zotero" or "zotero:Collection name" into the path of a freshly saved CSV."""
    wanted = spec.partition(":")[2].strip().lower()
    key, name = None, "Whole library"
    if wanted:
        collections = zotero_collections()
        match = [c for c in collections if wanted in (c[1].lower(), c[1].lower().rsplit(" / ", 1)[-1])]
        if not match:
            raise ZoteroError(f"No Zotero collection named {wanted!r}. Found: "
                              + (", ".join(n for _, n in collections) or "none"))
        key, name = match[0]
    path, count, with_pdf = zotero_export(key, name)
    print(f"Loaded {count} papers from Zotero ({name}); {with_pdf} have a PDF on this computer.")
    return path


def similarity(queries, docs):
    """TF-IDF cosine similarity, shape (len(docs), len(queries))."""
    # ponytail: TF-IDF matches shared words, not meaning. Swap for embeddings
    # or an LLM rerank if relevant items with different vocabulary rank low.
    tfidf = TfidfVectorizer(stop_words="english", sublinear_tf=True,
                            ngram_range=(1, 2)).fit_transform(queries + docs)
    return cosine_similarity(tfidf[len(queries):], tfidf[:len(queries)])


MODEL_NAME = "SPECTER3-base"
MODEL_REPO, MODEL_FOLDER = "allenai/specter3-base", "specter3_base"  # Hugging Face id; folder in models/ next to the app
MODEL_DOWNLOAD = "1.2 GB"
# SPECTER3 reads a query (here: a piece of the draft) with an instruction in front, and a paper as title + abstract
QUERY_PREFIX = "Instruct: Given a query, find relevant scientific papers using their title and abstract.\nQuery: "


def load_specter():
    """Return embed([(title, text)], on_batch=None, query=False) -> unit vectors using SPECTER3-base,
    or None if unavailable. query=True reads the pairs as queries (pieces of the draft), else as papers."""
    os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
    try:
        import torch
        import transformers
        from sentence_transformers import SentenceTransformer

        transformers.logging.set_verbosity_error()
        transformers.logging.disable_progress_bar()  # "Loading weights" bar: noise in the run log
        logging.getLogger("sentence_transformers").setLevel(logging.ERROR)
        bundled = APP_DIR / "models" / MODEL_FOLDER  # shipped with the .exe so the local model works offline
        if (bundled / "model.safetensors").is_file():
            source = str(bundled)
            os.environ["HF_HUB_OFFLINE"] = os.environ["TRANSFORMERS_OFFLINE"] = "1"  # never go online for it
        else:
            source = MODEL_REPO
        loaded = []

        def model():  # loaded only when a text is not in the cache: a repeat run often needs no model at all
            if not loaded:
                # float32: the weights are stored in bfloat16, which runs about 4x slower on a CPU
                m = SentenceTransformer(source, device="cpu", model_kwargs={"dtype": torch.float32})
                m.max_seq_length = 1024  # a draft piece or an abstract is well under this
                loaded.append(m)
            return loaded[0]

        if source == MODEL_REPO:
            model()  # the first download can fail: find out now, while word matching can still take over
    except Exception as err:  # library missing, no internet for the first download, version clash
        print(f"Local model unavailable ({type(err).__name__}: {err}). Using word matching only.")
        return None

    def read(texts, on_batch=None):
        net = model()
        rows = []
        with torch.no_grad():
            for i in range(0, len(texts), 8):
                rows.append(net.encode(texts[i:i + 8], batch_size=8, normalize_embeddings=True, convert_to_numpy=True))
                if on_batch:
                    on_batch(len(texts[i:i + 8]))
        return np.concatenate(rows)

    def embed(pairs, on_batch=None, query=False):
        if query:
            texts = [f"{QUERY_PREFIX}{title}\n\n{text}" for title, text in pairs]
        else:
            texts = [f"Title: {title}\n\nAbstract: {text}" for title, text in pairs]
        return cached_vectors(texts, read, on_batch)

    return embed


def model_cache():
    """The local model's results, kept so a paper is read once, not in every run (Documents/CiteFilter/Library)."""
    return output_dir() / "Library" / "model_cache.db"


CACHE_TAG = "specter3-base-v1"  # change it if the model or how texts are put together changes
VECTOR_TABLE = "vectors_specter3"  # its own table: vectors from another model are never mixed in
OLD_VECTOR_TABLES = ("vectors",)  # SPECTER2's (up to version 1.1.1), deleted on the first run


def cached_vectors(texts, read, on_batch=None):
    """Vectors for texts: from the cache when the same text was read before, else read now and kept."""
    hashes = [hashlib.sha1((CACHE_TAG + "\0" + t).encode("utf-8", "replace")).hexdigest() for t in texts]
    found = {}
    db = None
    try:
        model_cache().parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(model_cache(), timeout=15)
        old = [t for (t,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'") if t in OLD_VECTOR_TABLES]
        for table in old:
            db.execute(f"DROP TABLE {table}")
        if old:
            db.commit()
            db.execute("VACUUM")  # give the old model's space back
        db.execute(f"CREATE TABLE IF NOT EXISTS {VECTOR_TABLE}(hash TEXT PRIMARY KEY, data BLOB, used REAL)")
        wanted = list(dict.fromkeys(hashes))
        for i in range(0, len(wanted), 500):
            part = wanted[i:i + 500]
            found.update(db.execute(f"SELECT hash, data FROM {VECTOR_TABLE} WHERE hash IN ({','.join('?' * len(part))})",
                                    part).fetchall())
    except sqlite3.Error:  # a locked or broken cache must never stop a run: just read everything
        db = None
    first = {h: i for i, h in reversed(list(enumerate(hashes)))}  # a text repeated in one run is read once
    missing = [i for h, i in first.items() if h not in found]
    if on_batch and len(texts) > len(missing):
        on_batch(len(texts) - len(missing))  # the cached texts count as read at once
    if missing:
        fresh = read([texts[i] for i in missing], on_batch)
        for i, vector in zip(missing, fresh):
            found[hashes[i]] = np.asarray(vector, dtype=np.float32).tobytes()
        if db:
            with contextlib.suppress(sqlite3.Error):
                db.executemany(f"INSERT OR REPLACE INTO {VECTOR_TABLE} VALUES(?, ?, strftime('%s','now'))",
                               [(hashes[i], found[hashes[i]]) for i in missing])
                db.commit()
    if db:
        db.close()
    return np.stack([np.frombuffer(found[h], dtype=np.float32) for h in hashes])


def section_chunks(sections):
    """Sections cut into pieces the model can read: ([(heading, text)], [index of the section each came from])."""
    chunks, owner = [], []
    for j, (heading, body) in enumerate(sections):
        words = body.split()
        for i in range(0, max(len(words), 1), CHUNK_STEP):
            chunks.append((heading, " ".join(words[i:i + CHUNK_WORDS])))
            owner.append(j)
    return chunks, owner


def semantic_similarity(embed, sections, docs, on_batch=None):
    """Meaning-based similarity of (title, text) docs to sections, shape (docs, sections), 0..1.

    on_batch, if given, is called with the number of texts just read, to report progress.
    """
    chunks, owner = section_chunks(sections)
    raw = embed(docs, on_batch) @ embed(chunks, on_batch, query=True).T
    owner = np.array(owner)
    best_chunk = np.stack([raw[:, owner == j].max(axis=1) for j in range(len(sections))], axis=1)
    return np.clip((best_chunk - SEMANTIC_FLOOR) / (SEMANTIC_FULL - SEMANTIC_FLOOR), 0, 1)


def level(fraction):
    return "strong" if fraction >= GOOD else "possible" if fraction >= MEDIUM else "weak"


def category(fraction, has_abstract):
    # never call a paper a weak match on its title alone
    return "check" if level(fraction) == "weak" and not has_abstract else level(fraction)


def pdf_path(paper, folder):
    """First PDF of a paper that exists on disk; relative paths are tried next to the library file."""
    for raw in (paper.get("File Attachments") or "").split(";"):
        path = Path(raw.strip()).expanduser()
        for candidate in (path, Path(folder) / path):
            if candidate.suffix.lower() == ".pdf" and candidate.is_file():
                return candidate.resolve()
    return None


def pdf_text(pdf):
    return run_tool([tool("pdftotext"), "-enc", "UTF-8", pdf, "-"])


def thumbnail(pdf, page_no, out_stem):
    """Render one PDF page to <out_stem>.png."""
    run_tool([tool("pdftoppm"), "-f", page_no, "-l", page_no, "-r", 70, "-png", "-singlefile", pdf, out_stem])


def page_blocks(pdf, page_no):
    """Return (page height, [(x0, y0, x1, y1, text)]) for one PDF page, in points."""
    out = run_tool([tool("pdftotext"), "-enc", "UTF-8", "-bbox-layout", "-f", page_no, "-l", page_no, pdf, "-"])
    size = re.search(r'<page width="[\d.]+" height="([\d.]+)"', out)
    blocks = [(*map(float, m.groups()[:4]),
               html.unescape(" ".join(re.findall(r"<word[^>]*>(.*?)</word>", m.group(5)))))
              for m in BLOCK.finditer(out)]
    return (float(size.group(1)) if size else 0.0), blocks


def figure_box(page_height, blocks, fig_no):
    """Return (left, top, right, bottom) around a figure and its caption, or None if unsure."""
    # ponytail: assumes the caption sits under its figure and running text sits above it.
    # Any other layout returns None and the report shows the whole page instead; move to
    # pdffigures2 or GROBID if too many figures fall back.
    caption = next((b for b in blocks if (m := re.match(FIG, b[4])) and m.group(2) == fig_no), None)
    upright = [b for b in blocks if b[3] - b[1] <= 2 * (b[2] - b[0])]  # drop vertical margin text
    if not caption or caption not in upright:
        return None
    x0, y0, x1, y1, _ = caption
    body = [b for b in upright if b is not caption and len(b[4].split()) >= BODY_WORDS]
    left, right = min(b[0] for b in upright), max(b[2] for b in upright)
    header = max((b[3] for b in upright if b[3] < 0.08 * page_height), default=0.03 * page_height)

    def top_of(lo, hi):  # bottom of the nearest running text above the caption, else the page header
        return max((b[3] for b in body if b[3] <= y0 + 2 and b[2] > lo + 5 and b[0] < hi - 5), default=header)

    top = top_of(left, right)
    if x1 - x0 < 0.55 * (right - left):  # caption is one column wide
        mid, in_left = (left + right) / 2, (x0 + x1) / 2 < (left + right) / 2
        own = (left, mid) if in_left else (mid, right)
        top = top_of(*own)
        beside = sum(max(0, min(b[3], y0) - max(b[1], top)) for b in body
                     if ((b[0] + b[2]) / 2 < mid) != in_left)
        if beside > 0.3 * (y0 - top):  # running text next to the figure: it lives in one column
            left, right = own
        # otherwise the figure spans both columns and only its caption is narrow
    if not 40 <= y0 - top <= 0.85 * page_height:
        return None  # nothing above the caption (caption-on-top layout) or implausibly tall
    return left, top, right, y1


def crop_figure(pdf, page_no, fig_no, out_stem):
    """Render just the figure to <out_stem>.png; return False if it could not be isolated."""
    box = figure_box(*page_blocks(pdf, page_no), fig_no)
    if not box:
        return False
    scale, pad = 150 / 72, 6
    left, top, right, bottom = box
    run_tool([tool("pdftoppm"), "-f", page_no, "-l", page_no, "-r", 150,
              "-x", int(max(left - pad, 0) * scale), "-y", int(max(top + 2, 0) * scale),
              "-W", int((right - left + 2 * pad) * scale), "-H", int((bottom - top + pad) * scale),
              "-png", "-singlefile", pdf, out_stem])
    return Path(f"{out_stem}.png").is_file()


def read_opening(text):
    """From a paper's PDF text return (text before the introduction, introduction, how it was found)."""
    # ponytail: finds an "Introduction" heading and reads to the next heading. Papers without that
    # heading (letters, some journals) fall back to their opening pages. GROBID would split sections
    # properly if this proves too rough.
    match = INTRO_HEAD.search(text)
    if match:
        rest = text[match.end():]
        end = INTRO_END.search(rest)
        words = rest[:end.start() if end else len(rest)].split()
        if len(words) >= 50:
            return " ".join(text[:match.start()].split()[-400:]), " ".join(words[:INTRO_WORDS]), "introduction"
    words = text.split()[:INTRO_WORDS]
    return "", " ".join(words), "opening pages" if words else ""


def find_captions(text):
    """Return [(fig_no, page_no, caption)] from pdftotext output (pages split by \\f)."""
    # ponytail: regex on text blocks starting "Fig. N". Misses scanned PDFs and
    # odd layouts; upgrade to GROBID or pdffigures2 if too many figures are missed.
    found = {}
    for pattern in CAPTION_PATTERNS:
        for page_no, page in enumerate(text.split("\f"), 1):
            for m in pattern.finditer(page):
                block = page[m.start(1):m.start(1) + 800].split("\n\n")[0]
                found.setdefault(m.group(2), (m.group(2), page_no, " ".join(block.split())))
    return sorted(found.values(), key=lambda c: c[1])


def find_mentions(text, fig_no, caption, limit=3, words=120):
    """The paper's own sentences about a figure ("as Fig. 3 shows ..."), which say what it is for better than
    the caption alone. The caption itself is left out."""
    if not text or not fig_no:
        return ""
    # "Figure 3:" / "Fig. 3." / "Figure 3 |" start a caption (this one or a copy of it): not a mention
    cue = re.compile(rf"\b(?:Fig(?:ure)?s?\.?|FIG\.?)\s*{re.escape(str(fig_no))}(?![\d.]\d)(?!\s*[:|]|\.\s+[A-Z])", re.I)
    flat = " ".join(text.split())
    head = " ".join(caption.split()[:12])
    if len(head) > 30:
        flat = flat.replace(head, " ")
    found = []
    for sentence in re.split(r"(?<=[.!?])\s+(?=[A-Z(])", flat):
        if cue.search(sentence) and 6 <= len(sentence.split()) <= 60:
            found.append(sentence)
            if len(found) == limit:
                break
    return " ".join(" ".join(found).split()[:words])


OPENALEX_OFFLINE = False  # set when the first lookup finds no internet


def openalex(doi):
    """Return (corresponding author names, licence) for a DOI; ([], None) if unknown."""
    doi = re.sub(r"^https?://(?:dx\.)?doi\.org/", "", (doi or "").strip())
    if not doi:
        return [], None
    url = ("https://api.openalex.org/works/doi:" + urllib.parse.quote(doi)
           + "?select=authorships,primary_location")
    global OPENALEX_OFFLINE
    if OPENALEX_OFFLINE:
        return [], None
    try:
        with urllib.request.urlopen(url, timeout=15) as response:
            work = json.load(response)
    except urllib.error.HTTPError:  # 404, rate limit
        return [], None
    except (OSError, ValueError):  # no internet (stop trying for the rest of the run), bad JSON
        if not isinstance(sys.exc_info()[1], ValueError):
            OPENALEX_OFFLINE = True
            print("No internet: skipping the OpenAlex lookup of corresponding authors and licences. "
                  "Everything else works offline.")
        return [], None
    names = [(a.get("author") or {}).get("display_name")
             for a in work.get("authorships") or [] if a.get("is_corresponding")]
    return [n for n in names if n], (work.get("primary_location") or {}).get("license")


def match_score(name, email):
    """How well an email's local part fits an author name: 0 none, 1-2 weak, 3+ strong."""
    local = re.sub(r"[^a-z]", "", email.split("@")[0].lower())
    tokens = [unicodedata.normalize("NFKD", t).encode("ascii", "ignore").decode().lower()
              for t in re.split(r"[\W\d_]+", name)]
    tokens = [t for t in tokens if t]
    if not tokens or not local:
        return 0
    surname, given = tokens[-1], tokens[:-1]
    score = 3 * (len(surname) >= 3 and surname in local)
    score += 2 * any(len(g) >= 3 and g in local for g in given)
    if given:  # initials, given-first (hmpark) or surname-first (gwl)
        score += local[0] == given[0][0] or local.startswith(surname[0] + given[0][0])
    return score


def find_emails(text, names):
    """Return (emails, how they were chosen) for a paper's corresponding author(s)."""
    # ponytail: name/marker heuristics on PDF text. Wrong when the right email is
    # not printed in the PDF; the "how" label says how far to trust the result.
    emails = list(dict.fromkeys(m for m in EMAIL.findall(text)
                                if not m.lower().startswith(NOT_AUTHOR)))
    if not emails:
        return [], "not found"
    best = {n: max(emails, key=lambda mail: match_score(n, mail)) for n in names}
    scores = {n: match_score(n, mail) for n, mail in best.items()}
    named = list(dict.fromkeys(mail for n, mail in best.items() if scores[n]))
    if any(s >= 3 for s in scores.values()):
        return named, "matched to corresponding author name"
    marked = [mail for m in CORRESPONDING.finditer(text)
              for mail in EMAIL.findall(text[m.start():m.start() + 300])]
    marked = [mail for mail in dict.fromkeys(marked) if mail in emails]
    if marked:
        return marked, "printed next to 'corresponding author' in the PDF"
    if named:
        return named, "weak name match, verify"
    return emails, "unsure which author, all emails in the PDF"


def license_note(lic):
    if lic in FREE_LICENSES:
        return "no permission needed, cite the source"
    if lic and lic.startswith("cc-"):
        return "reuse is limited (non-commercial / no-derivatives terms), check before use"
    return ("no open licence found: the publisher probably holds the rights, "
            "so also check the publisher's permissions page")


def citation(paper):
    first, *rest = (paper.get("Author") or "[AUTHORS]").split(";")
    return (f'{first.strip()}{" et al." if rest else ""}, "{paper["Title"]}", '
            f'{paper.get("Publication Title") or "[JOURNAL]"} '
            f'({paper.get("Publication Year") or "[YEAR]"}), DOI: {paper.get("DOI") or "[DOI]"}')


def greeting_name(paper):
    return " and ".join("Dr. " + n for n in paper["corr"]) or "Dr. [AUTHOR NAME]"


def draft_mail(paper, fig_no, body=None):
    """Full draft: fixed To/Subject lines, then the AI-written body or the template."""
    head = (f'To: {", ".join(paper["emails"]) or "[AUTHOR EMAIL]"}\n'
            f'Subject: Permission request to reuse Figure {fig_no} from "{paper["Title"]}"\n\n')
    return head + (body or MAIL_BODY.format(name=greeting_name(paper), fig=fig_no,
                                            citation=citation(paper)))


def read_env_file(path):
    """Read NAME=value lines; blank lines, # comments and a leading "export" are ignored."""
    values = {}
    for line in Path(path).read_text(encoding="utf-8", errors="ignore").splitlines():
        name, sep, value = line.partition("=")
        name = name.strip().removeprefix("export ").strip()
        if sep and name and not name.startswith("#"):
            values[name] = value.strip().strip("'\"")
    return values


def llm_config(url="", model="", key="", file=None):
    """Return (base_url, model, key) if AI mode is configured, else None.

    Each setting comes from the command line, else the environment, else the file.
    """
    saved = read_env_file(file) if file else {}
    base = (url or os.environ.get("LLM_BASE_URL") or saved.get("LLM_BASE_URL", "")).rstrip("/")
    model = model or os.environ.get("LLM_MODEL") or saved.get("LLM_MODEL", "")
    key = key or os.environ.get("LLM_API_KEY") or saved.get("LLM_API_KEY", "")
    if base and model:
        return base, model, key
    if base or model or key:
        print("AI mode off: set both LLM_BASE_URL and LLM_MODEL "
              "(and LLM_API_KEY unless the model is local)")
    return None


def chat(config, system, user):
    """One OpenAI-style chat completion. Returns the reply text, or None on any failure."""
    base, model, key = config
    body = json.dumps({"model": model, "messages": [{"role": "system", "content": system},
                                                    {"role": "user", "content": user}]}).encode()
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = "Bearer " + key
    request = urllib.request.Request(base + "/chat/completions", body, headers)
    try:
        with urllib.request.urlopen(request, timeout=180) as response:
            reply = json.load(response)["choices"][0]["message"]["content"]
        if isinstance(reply, str):
            return reply
        print("  AI call failed: reply had no text")
    except urllib.error.HTTPError as err:
        print(f"  AI call failed: HTTP {err.code} {err.read(200).decode(errors='ignore')}")
    except (OSError, ValueError, KeyError, IndexError, TypeError) as err:
        print(f"  AI call failed: {err!r}")
    return None


def check_llm(config, timeout=45):
    """Ask the AI endpoint for one word. Returns (working, what to tell the user)."""
    base, model, key = config
    body = json.dumps({"model": model, "messages": [{"role": "system", "content": "You are a connection test."},
                                                    {"role": "user", "content": "Reply with the single word: OK"}]}).encode()
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = "Bearer " + key
    try:
        with urllib.request.urlopen(urllib.request.Request(base + "/chat/completions", body, headers),
                                    timeout=timeout) as response:
            reply = json.load(response)["choices"][0]["message"]["content"]
        if isinstance(reply, str):
            return True, f"Working: {model} answered."
        return False, "The endpoint answered, but without any text. Is this a chat model?"
    except urllib.error.HTTPError as err:
        said = " ".join(err.read(300).decode(errors="ignore").split())
        try:  # most services wrap the reason as {"error": {"message": ...}}
            said = json.loads(said)["error"]["message"]
        except (ValueError, KeyError, TypeError):
            pass
        why = {401: "The API key was refused. Check that the key is right and belongs to this service.",
               403: "The API key is not allowed to use this model or service.",
               404: "The model name or the address was not found. The model name must be the exact one the service "
                    "lists (for example claude-opus-5-5, not \"Claude 5.5\"), and the URL must end in /v1.",
               429: "The service was reached, but it is rate-limiting this key or the account is out of credit.",
               400: "The service rejected the request. Check that the model name is the exact one the service lists."}.get(
                   err.code, "The service had a problem of its own; try again in a minute." if err.code >= 500
                   else "The service refused the request.")
        return False, f"{why} (HTTP {err.code}{': ' + said[:160] if said else ''})"
    except (ValueError, KeyError, IndexError, TypeError):
        return False, ("Something answered at that address, but not in the OpenAI chat format. "
                       "Check that the URL ends in /v1.")
    except OSError as err:
        local = any(name in base for name in ("localhost", "127.0.0.1"))
        return False, (f"Could not reach {base}. " + ("Is the local model server (for example Ollama) running?" if local
                                                      else "Check the address and the internet connection.")
                       + f" ({getattr(err, 'reason', err)})")


def parse_list(reply):
    """Pull the JSON array of objects out of a model reply (tolerates fences and chatter)."""
    m = re.search(r"\[.*\]", reply or "", re.S)
    try:
        data = json.loads(m.group(0)) if m else []
    except ValueError:
        return []
    return [d for d in data if isinstance(d, dict)] if isinstance(data, list) else []


def brief(text, words):
    return " ".join((text or "").split()[:words])


def ai_rate_papers(config, sections, papers, on_batch=None):
    """Overwrite pct/section/reason on every paper the AI rates; return how many.

    on_batch, if given, is called with (papers sent so far, papers in all) before each request.
    """
    headings = [h for h, _ in sections]
    draft = "\n\n".join(f"## {h}\n{brief(b, SECTION_WORDS)}" for h, b in sections)
    rated = 0
    for start in range(0, len(papers), BATCH):
        if on_batch:
            on_batch(start, len(papers))
        batch = papers[start:start + BATCH]
        listing = json.dumps([{"id": i, "title": p["Title"],
                               "abstract": brief(p.get("abstract") or p.get("Abstract Note"), ABSTRACT_WORDS),
                               "introduction": brief(p.get("intro"), INTRO_AI_WORDS)}
                              for i, p in enumerate(batch)], ensure_ascii=False)
        reply = chat(config, RATE_SYSTEM,
                     f"ARTICLE DRAFT (start of each section):\n{draft}\n\nPAPERS:\n{listing}")
        for item in parse_list(reply):
            i, score = item.get("id"), item.get("score")
            if (type(i) is not int or not 0 <= i < len(batch) or batch[i]["rated_by"] == "ai"
                    or not isinstance(score, (int, float)) or not 0 <= score <= 100):
                continue  # ignore anything malformed; that paper keeps its word-match rating
            p = batch[i]
            p["pct"], p["rated_by"] = score / 100, "ai"
            p["reason"] = str(item.get("reason") or "")[:200]
            if item.get("section") in headings:
                p["section"] = item["section"]
            p["sims"] = [p["pct"] if h == p["section"] else 0.0 for h in headings]
            rated += 1
    return rated


def ai_pick_figures(config, heading, body, figures, candidates, n):
    """Return [(figure index, reason)] chosen from candidates, best first; [] on failure."""
    listing = json.dumps([{"id": i, "paper": figures[i][0]["Title"], "caption": figures[i][3][:400]}
                          for i in candidates], ensure_ascii=False)
    reply = chat(config, FIG_SYSTEM, f"Pick up to {n} figures.\n\nSECTION: {heading}\n"
                                     f"{brief(body, SECTION_WORDS)}\n\nFIGURES:\n{listing}")
    picks = {}
    for item in parse_list(reply):
        if type(item.get("id")) is int and item["id"] in candidates:
            picks.setdefault(item["id"], str(item.get("reason") or "")[:200])
    return list(picks.items())[:n]


def ai_mail_body(config, paper, fig_no, caption, heading, body):
    """Return a personalised email body, or None to fall back to the template."""
    reply = chat(config, MAIL_SYSTEM,
                 f"Address the email to: {greeting_name(paper)}\n"
                 f"Paper: {citation(paper)}\nFigure wanted: Figure {fig_no}\n"
                 f"Its caption: {caption[:600]}\n\n"
                 f"Section of the article where it would appear: {heading}\n{brief(body, 150)}")
    # a reply without the placeholder has probably invented the sender's details
    return reply.strip() if reply and "[YOUR NAME]" in reply else None


def link_of(paper):
    doi = bare_doi(paper.get("DOI"))
    return ("https://doi.org/" + doi) if doi else (paper.get("Url") or "").strip()


def bib_key(paper, taken):
    first = (paper.get("Author") or "").split(";")[0].split(",")[0]
    word = next((w for w in norm(paper.get("Title") or "").split() if len(w) > 3), "paper")
    key = re.sub(r"[^A-Za-z0-9]", "", unicodedata.normalize("NFKD", first).encode("ascii", "ignore").decode()) or "anon"
    key = f"{key.lower()}{paper.get('Publication Year') or ''}{word}"
    stem, n = key, 1
    while key in taken:
        n += 1
        key = f"{stem}{chr(96 + n)}" if n <= 26 else f"{stem}{n}"
    taken.add(key)
    return key


def bibtex(papers):
    """BibTeX entries for these papers, to import into Zotero, JabRef, Overleaf or Word's citation tools."""
    escape = lambda text: re.sub(r"([&%#_$])", r"\\\1", " ".join(str(text or "").split())).replace("{", "").replace("}", "")
    taken, entries = set(), []
    for p in papers:
        arxiv = "arxiv" in (p.get("Publication Title") or "").lower() or "10.48550/arxiv" in bare_doi(p.get("DOI"))
        fields = [("title", "{" + escape(p.get("Title")) + "}"),
                  ("author", escape(" and ".join(a.strip() for a in (p.get("Author") or "").split(";") if a.strip()))),
                  ("journal" if not arxiv else "howpublished", escape(p.get("Publication Title"))),
                  ("year", escape(p.get("Publication Year"))), ("doi", bare_doi(p.get("DOI"))),
                  ("url", (p.get("Url") or "").strip())]
        body = ",\n".join(f"  {name} = {{{value}}}" for name, value in fields if value and value != "{}")
        entries.append(f"@{'misc' if arxiv else 'article'}{{{bib_key(p, taken)},\n{body}\n}}")
    return "\n\n".join(entries) + "\n"


def ris(papers):
    """The same papers as RIS, which Zotero, Mendeley and EndNote import."""
    out = []
    for p in papers:
        lines = ["TY  - JOUR", f"TI  - {' '.join((p.get('Title') or '').split())}"]
        lines += [f"AU  - {a.strip()}" for a in (p.get("Author") or "").split(";") if a.strip()]
        for tag, value in (("T2", p.get("Publication Title")), ("PY", p.get("Publication Year")), ("DO", bare_doi(p.get("DOI"))),
                           ("UR", (p.get("Url") or "").strip()), ("AB", " ".join((p.get("Abstract Note") or "").split()))):
            if value:
                lines.append(f"{tag}  - {value}")
        out.append("\n".join(lines + ["ER  - "]))
    return "\n\n".join(out) + "\n"


def main(draft, library, figs_per_section, config=None, semantic=False, progress=None, recheck=None):
    """Write the report for one draft and one library; return the report folder.

    progress, if given, is called as progress(step, done, total, **facts) as the work moves through the
    steps "read", "split", "load", "words", "meaning", "ai", "matched", "figs", "write" and "done". It may
    raise to stop the run: nothing here catches it.
    """
    tell = progress or (lambda *args, **facts: None)
    tell("read", 0, 1)
    lines, references = split_references(read_lines(draft))
    sections = split_sections(lines)
    sections = [s for s in sections if not BACK_MATTER.match(s[0])] or sections
    bodies = [body for _, body in sections]
    words = sum(len(body.split()) for body in bodies)
    if words < MIN_WORDS:
        raise SystemExit(f"The draft has no text to match papers against (found {words} words). "
                         "Check that you picked the right file.")
    tell("split", 1, 1, sections=len(sections), words=words)
    listed = read_papers(library)
    if not listed:
        raise SystemExit(f"No rows with a Title column in {library} - is it a Zotero CSV export?")
    papers = merge_duplicates(listed)
    duplicates = len(listed) - len(papers)
    if duplicates:
        print(f"Merged {duplicates} duplicate entr{'y' if duplicates == 1 else 'ies'} (same DOI or title).")

    have_poppler = bool(tool("pdftotext") and tool("pdftoppm"))
    if not have_poppler:
        print("Poppler not found - papers are judged on their abstract only, and figures and emails are "
              "skipped. " + ("Run setup_windows.bat again." if os.name == "nt" else
                             "Install it, e.g. brew install poppler (macOS) or apt install poppler-utils (Linux)."))
    print(f"Reading the abstract and introduction of {len(papers)} papers...")
    for i, p in enumerate(papers):
        tell("load", i, len(papers))
        p["pdf"] = pdf_path(p, Path(library).parent)
        p["text"] = pdf_text(p["pdf"]) if p["pdf"] and have_poppler else ""
        before_intro, p["intro"], how = read_opening(p["text"])
        # Zotero's abstract when it has one, else whatever the PDF prints before its introduction
        p["abstract"] = p.get("Abstract Note") or before_intro
        p["read"] = " + ".join(filter(None, ["abstract" if p["abstract"] else "", how])) or "title only"

    no_pdf = sum(1 for p in papers if not p["pdf"])
    title_only = np.array([p["read"] == "title only" for p in papers])
    thin = ""
    if 2 * no_pdf >= len(papers) or 3 * int(title_only.sum()) >= len(papers):
        thin = (f"{no_pdf} of {len(papers)} papers have no PDF on this computer and {int(title_only.sum())} have "
                "neither a PDF nor an abstract. Figures can only come from papers with a PDF, and a paper "
                "judged on its title alone is rated less reliably.")
        print("Note: " + thin)

    tell("load", len(papers), len(papers))
    tell("words", 0, 1)
    words_sim = np.clip(similarity(bodies, [" ".join([*(p.get(k) or "" for k in PAPER_FIELDS), p["abstract"], p["intro"]])
                                            for p in papers]) / WORD_FULL, 0, 1)
    tell("words", 1, 1)

    def rate(with_model):
        """Score every paper by words, plus meaning if asked; return the local model's reader if it was used."""
        sim, method, embed = words_sim.copy(), "words", None
        if with_model:
            tell("meaning", 0, 1)
            print("Loading the local model..." if (APP_DIR / "models" / MODEL_FOLDER).is_dir()
                  else f"Loading the local model (the first run downloads about {MODEL_DOWNLOAD})...")
            embed = load_specter()
        if embed:
            # abstract and introduction go in separately: a paper counts by the closer of the two
            texts, read = 2 * (len(papers) + len(section_chunks(sections)[0])), [0]

            def on_batch(count):
                read[0] += count
                tell("meaning", read[0], texts)

            by_abstract = semantic_similarity(embed, sections, [(p["Title"], p["abstract"]) for p in papers],
                                              on_batch if progress else None)
            by_intro = semantic_similarity(embed, sections, [(p["Title"], brief(p["intro"], CHUNK_WORDS)) for p in papers],
                                           on_batch if progress else None)
            meaning = np.maximum(by_abstract, by_intro)
            sim = (1 - MEANING_WEIGHT) * sim + MEANING_WEIGHT * meaning
            sim[title_only] = meaning[title_only]  # the few words of a title overlap by chance: trust the meaning only
            method = "words+meaning"
        else:  # by word overlap alone a title can never make a paper a match: it goes to "check by hand"
            sim[title_only] = np.minimum(sim[title_only], MEDIUM - 0.01)
        if with_model and recheck and (score := reranker()):
            import rerank

            print(f"Re-checking each section's top {rerank.TOP_K} papers with the reranker...")
            done = [0]

            def on_pairs(count):
                done[0] += count
                tell("rerank", done[0], expected[0])

            expected = [len(sections) * min(rerank.TOP_K, len(papers)) * rerank.CHUNKS_PER_PAIR]
            tell("rerank", 0, expected[0])
            docs = [(p["Title"], p["abstract"] or brief(p["intro"], rerank.DOC_WORDS)) for p in papers]
            checked = rerank.rerank_matrix(score, sections, docs, sim, embed, on_batch=on_pairs if progress else None)
            before = sim.copy()
            sim = rerank.blend(sim, checked)
            sim[title_only] = before[title_only]  # a bare title gives the reranker too little to judge
            tell("rerank", expected[0], expected[0])
            method += "+rerank"
        for p, row in zip(papers, sim):
            p["sims"], p["pct"] = row, float(row.max())
            p["fits"] = row >= MEDIUM  # sections this paper suits, before any AI rating replaces the scores
            p["section"] = sections[row.argmax()][0]
            p["rated_by"], p["reason"] = method, ""
            # the local model's own rating, kept beside the AI's when AI assist rates the paper afterwards
            p["local_pct"], p["local_sims"] = (float(row.max()), row.copy()) if embed else (None, None)
            p["corr"], p["license"], p["emails"], p["email_how"] = [], None, [], ""
        return embed

    loaded = []

    def reranker():
        """The reranker's scorer, loaded once per run; None in the lite edition or if it cannot be loaded."""
        if not loaded:
            import rerank

            print("Loading the reranker...")
            loaded.append(rerank.load() if rerank.available() else None)
        return loaded[0]

    if recheck is None:  # by default the reranker re-checks whenever the local model runs and it is installed
        import rerank

        recheck = rerank.available()
    recheck = bool(recheck and semantic)  # the reranker is part of the local model's work: off with it
    # The local model always rates the papers when it is on; with AI assist on as well, the AI's rating
    # decides the match and the local model's is shown beside it.
    embed = rate(semantic)
    ai_rated = 0
    if config:
        print(f"AI mode on: sending draft excerpts, abstracts and captions to {config[0]} "
              f"(model {config[1]})")
        ai_rated = ai_rate_papers(config, sections, papers, (lambda done, total: tell("ai", done, total)) if progress else None)
        print(f"  AI rated {ai_rated}/{len(papers)} papers; the rest keep their word-match rating")
        if not ai_rated:
            print("  AI gave no usable ratings: continuing without AI"
                  + (", with the local model's ratings" if embed else ""))
            config = None
        else:
            tell("ai", len(papers), len(papers))
    for p in papers:
        p["cat"] = category(p["pct"], p["read"] != "title only")
    papers.sort(key=lambda p: -p["pct"])
    cats = {c: [p for p in papers if p["cat"] == c] for c in LABELS}
    shortlist = cats["strong"] + cats["possible"]
    find_citations(sections, references, papers)
    cited = sum(1 for p in papers if p["cited_in"] or p["in_refs"])
    suits = [sum(1 for p in papers if p["sims"][j] >= MEDIUM) for j in range(len(sections))]  # papers per section
    tell("matched", 1, 1, matches=len(shortlist), papers=len(papers),
         sections=[(heading, count) for (heading, _), count in zip(sections, suits)])

    print(f"Looking up {len(shortlist)} strong/possible matches on OpenAlex and in their PDFs...")
    figures = []  # (paper, fig_no, page_no, caption)
    fig_steps = len(shortlist) + len(sections)
    for i, p in enumerate(shortlist):
        tell("figs", i, fig_steps, picked=0)
        p["corr"], p["license"] = openalex(p.get("DOI"))
        p["emails"], p["email_how"] = find_emails(p["text"], p["corr"])
        figures += [(p, *c) for c in find_captions(p["text"])]
    # the paper's own sentences about each figure ("Fig. 3 shows ..."): shown to the user and read by the
    # reranker; word matching still ranks on the caption alone, which did better on the benchmark
    mentions = [find_mentions(p["text"], fig_no, cap) for p, fig_no, _, cap in figures]
    fig_texts = [f"{cap} {said}".strip() for (_, _, _, cap), said in zip(figures, mentions)]
    fig_sim = similarity(bodies, [cap for _, _, _, cap in figures]) if figures else []
    fig_checked, fig_where = None, {}
    if figures and recheck and (score := reranker()):
        import rerank

        # only figures from papers that suit the section are re-checked there, the closest by words first
        suits = np.array([[p["fits"][j] or p["sims"][j] >= MEDIUM for j in range(len(sections))] for p, *_ in figures])
        first = np.where(suits & (fig_sim >= FIG_MIN / 2), fig_sim, -np.inf)
        for j, (heading, _) in enumerate(sections):
            if NO_FIGURES.match(heading):
                first[:, j] = -np.inf
        if np.isfinite(first).any():
            print("Re-checking the best figure captions for each section with the reranker...")
            fig_checked = rerank.rerank_matrix(score, sections, [(f"Figure {n}", t) for (_, n, _, _), t in zip(figures, fig_texts)],
                                               first, embed, top_k=rerank.FIG_TOP, best=fig_where)

    out = Path(library).with_name(Path(library).stem + "_report")
    out.mkdir(exist_ok=True)
    for old in out.glob("figure*.png"):  # pictures from an earlier run of the same library would pile up
        if re.fullmatch(r"figure\d+\.png", old.name):
            old.unlink(missing_ok=True)
    with open(out / "papers.csv", "w", newline="", encoding="utf-8-sig") as f:  # the BOM lets Excel show accents
        w = csv.writer(f)
        w.writerow(["rank", "match", "match_pct", "rated_by", "read_before_judging", "reason", "best_section",
                    "cited_in_draft", "title", "year", "doi", "has_abstract", "has_pdf", "corresponding_author",
                    "email", "email_basis", "license", "found_via", "link", "local_model_pct"])
        for i, p in enumerate(papers, 1):
            where = "; ".join(sections[j][0] for j in sorted(p["cited_in"])) or ("reference list" if p["in_refs"] else "no")
            w.writerow([i, LABELS[p["cat"]], f"{p['pct']:.0%}", p["rated_by"], p["read"], p["reason"], p["section"],
                        where, p["Title"],
                        p.get("Publication Year", ""), p.get("DOI", ""),
                        "yes" if p.get("Abstract Note") else "no", "yes" if p["pdf"] else "no",
                        "; ".join(p["corr"]), "; ".join(p["emails"]), p["email_how"], p["license"] or "",
                        p.get("Found Via") or "your library", link_of(p),
                        "" if p.get("local_pct") is None else f"{p['local_pct']:.0%}"])
    # the strong and possible matches as references to import (all papers if none matched, so the files are never empty)
    (out / "references.bib").write_text(bibtex(shortlist or papers), encoding="utf-8")
    (out / "references.ris").write_text(ris(shortlist or papers), encoding="utf-8")
    online_found = [p for p in shortlist if (p.get("Found Via") or "") not in ("", "added by link", "added PDF")]

    e = html.escape
    method = (f"an AI model ({e(config[1])})" + (f", with the {MODEL_NAME} local model's rating shown beside it" if embed else "")
              if config else
              f"word overlap plus meaning ({MODEL_NAME} local model)" if embed else "word overlap")
    if recheck and loaded and loaded[0]:
        method += (", then each section's top papers re-checked by a reranker that reads the section and the "
                   "abstract together; figures are re-checked the same way, with the sentences that discuss them")
    doc = ["<!doctype html><meta charset='utf-8'><title>CiteFilter suggestions</title><style>"
           "body{font:15px/1.5 system-ui;max-width:1000px;margin:2em auto;padding:0 1em;color:#0f172a}"
           ".fig{display:flex;gap:1em;margin:1em 0;padding:1em;border:1px solid #ccc;border-radius:6px}"
           ".fig img{width:340px;height:auto;max-height:420px;object-fit:contain;border:1px solid #ddd;flex:none}"
           "pre{white-space:pre-wrap;background:#f4f4f4;padding:1em;border-radius:6px}"
           ".warn{color:#a40000}small{color:#666}"
           ".note{background:#eef7f6;border-left:4px solid #1a9e8f;padding:.7em 1em;border-radius:4px}"
           "ul.papers{list-style:none;padding:0}ul.papers li{margin:.45em 0;display:flex;align-items:flex-start}"
           ".pct{flex:none;width:3em;font-weight:600;text-align:right}ul.papers li>span:last-child{flex:1}"
           ".bar{flex:none;width:90px;height:8px;background:#e2e8f0;border-radius:4px;margin:.5em .7em 0}"
           ".bar i{display:block;height:8px;background:#1a9e8f;border-radius:4px}"
           ".tag{font-size:12px;padding:1px 8px;border-radius:10px;white-space:nowrap}"
           ".new{background:#fdebc8;color:#7a4b00}.here{background:#e2e8f0;color:#475569}.else{background:#dbeafe;color:#1e40af}"
           ".web{background:#e0f2fe;color:#075985}.added{background:#ede9fe;color:#5b21b6}"
           ".reuse{background:#dcfce7;color:#166534}.limited{background:#fef3c7;color:#92400e}.ask{background:#fee2e2;color:#991b1b}"
           "summary{cursor:pointer;color:#475569}</style>",
           f"<h1>Suggestions for {e(Path(draft).name)}</h1>",
           "<p class='note'><b>Suggestions only. You decide what to cite.</b> Nothing has been removed: "
           "weaker matches are just listed lower.<br>"
           f"<b>Match %</b> is how similar a section is to a paper's title, abstract and introduction, measured by {method}. "
           "It is on a fixed scale, not relative to your library, and it is not a probability that the paper is relevant.</p>",
           ("" if shortlist else "<p class='warn'><b>No paper in this library is a good match for this draft.</b> "
            "Every paper scored below the possible-match level, so none is suggested. "
            "Check that this is the right library for this draft.</p>"),
           (f"<p class='note'><b>{len(online_found)} of the matches were found online</b> and are not in your library yet "
            "(tagged &ldquo;found online&rdquo;; the title links to the paper). Read them before citing. "
            "<a href='references.bib'>references.bib</a> and <a href='references.ris'>references.ris</a> in this folder hold "
            "the strong and possible matches, ready to import into Zotero.</p>" if online_found else
            "<p><small>The strong and possible matches are also in <a href='references.bib'>references.bib</a> and "
            "<a href='references.ris'>references.ris</a> in this folder, ready to import into Zotero.</small></p>"),
           (f"<p><small>{e(thin)}</small></p>" if thin and not any(p.get("Found Via") for p in papers) else ""),
           (f"<p><small>{duplicates} duplicate entr{'y was' if duplicates == 1 else 'ies were'} merged "
            "(same DOI or title).</small></p>" if duplicates else ""),
           f"<p>{len(papers)} papers: {len(cats['strong'])} strong match (&ge;{GOOD:.0%}), "
           f"{len(cats['possible'])} possible match (&ge;{MEDIUM:.0%}), {len(cats['weak'])} weak match, "
           f"{len(cats['check'])} to check by hand. {len(figures)} figure captions found.<br>"
           f"Read before judging: abstract and introduction for {sum(1 for p in papers if p['read'] == 'abstract + introduction')} "
           f"papers, abstract and opening pages for {sum(1 for p in papers if 'opening pages' in p['read'])} "
           "(no Introduction heading in the PDF), abstract only for "
           f"{sum(1 for p in papers if p['read'] == 'abstract')} (no PDF), title only for "
           f"{sum(1 for p in papers if p['read'] == 'title only')}.<br>"
           + (f"Citations: {cited} of these papers are already cited in the draft"
              f"{f' (reference list with {len(references)} entries found)' if references else ''}."
              if cited else
              "Citations: none of these papers were found cited in the draft, so all are tagged "
              "&ldquo;not cited yet&rdquo;. Citations written as superscript numbers without a reference "
              "list cannot be detected.") + "</p>"]

    def cite_tag(p, j):
        if j in p["cited_in"]:
            return ("<span class='tag here'>already cited here</span>" if p["cited_in"][j] == "sure" else
                    "<span class='tag here'>probably cited here (same author and year)</span>")
        if p["cited_in"] or p["in_refs"]:
            return "<span class='tag else'>cited elsewhere in your draft</span>"
        return "<span class='tag new'>not cited yet</span>"

    def title_html(p):
        link = link_of(p)
        return f"<a href='{e(link)}'>{e(p['Title'])}</a>" if link.startswith(("http://", "https://")) else e(p["Title"])

    def source_tag(p):
        via = p.get("Found Via") or ""
        if via in ("added by link", "added PDF"):
            return " <span class='tag added'>you added it</span>"
        return f" <span class='tag web'>found online &middot; {e(via)}</span>" if via else ""

    def paper_line(p, j):
        pct = p["sims"][j]
        return (f"<li><span class='pct'>{pct:.0%}</span><span class='bar'><i style='width:{pct:.0%}'></i></span>"
                f"<span>{title_html(p)}{source_tag(p)} <small>({e(p.get('Publication Year') or 'n.d.')}) &middot; {LABELS[level(pct)]}"
                f"{'' if p['read'] == 'abstract + introduction' else ' &middot; read: ' + e(p['read'])}</small> "
                f"{local_tag(p, j)}{cite_tag(p, j)}{'<br><small>' + e(p['reason']) + '</small>' if p['reason'] else ''}</span></li>")

    def local_tag(p, j):  # with AI assist, what the local model thought of the same paper
        if p["rated_by"] != "ai" or p.get("local_sims") is None:
            return ""
        return f"<span class='tag here'>local model {float(p['local_sims'][j]):.0%} here, best {p['local_pct']:.0%}</span> "

    passages, owner = section_chunks(sections)

    def fits_here(i, j):
        """Where in the section the figure belongs (the passage closest to its caption) and what its paper says about it."""
        passage = fig_where.get((i, j))
        if not passage:  # no reranker: the passage of this section sharing most words with the caption
            mine = [c for c, o in enumerate(owner) if o == j]
            near = similarity([passages[c][1] for c in mine], [figures[i][3]])[0]
            passage = passages[mine[int(np.argmax(near))]][1] if len(mine) > 1 else ""
        score = f" ({fig_checked[i, j]:.0%} match)" if fig_checked is not None and (i, j) in fig_where else ""
        out = (f"<p><small><b>Fits this part of your draft{score}:</b> &ldquo;{e(' '.join(passage.split()[:30]))}"
               f"&hellip;&rdquo;</small></p>") if passage else ""
        if mentions[i]:
            out += f"<p><small><b>The paper says about it:</b> {e(mentions[i][:500])}</small></p>"
        return out

    def reuse_tag(p):
        if p["license"] in FREE_LICENSES:
            return " <span class='tag reuse'>free to reuse with credit</span>"
        if p["license"] and p["license"].startswith("cc-"):
            return " <span class='tag limited'>reuse limited: check the licence</span>"
        return " <span class='tag ask'>needs permission</span>"

    thumbs, mail_bodies, shown = {}, {}, []  # shown: figures suggested under each section
    for j, (heading, body) in enumerate(sections):
        tell("figs", len(shortlist) + j, fig_steps, picked=sum(shown))
        ranked_papers = sorted(papers, key=lambda p: -p["sims"][j])
        likely = [p for p in ranked_papers if p["sims"][j] >= MEDIUM]
        weaker = [p for p in ranked_papers if p["sims"][j] < MEDIUM]
        doc.append(f"<h2>{e(heading)}</h2><h3>Suggested papers</h3><ul class='papers'>")
        doc += [paper_line(p, j) for p in likely] or ["<li><span><small>No strong or possible matches for this section.</small></span></li>"]
        doc.append(f"</ul><details><summary>{len(weaker)} weaker matches</summary><ul class='papers'>")
        doc += [paper_line(p, j) for p in weaker]
        doc.append("</ul></details>")
        doc.append("<h3>Suggested figures</h3>")
        # a figure is offered only where its paper suits this section and its own caption shares enough with it;
        # with the reranker, its verdict on caption + mentions against the draft orders and gates them instead
        if fig_checked is not None:
            ranked = [i for i in sorted(range(len(figures)), key=lambda i: -np.nan_to_num(fig_checked[i, j], nan=-1))
                      if fig_checked[i, j] >= FIG_RERANK_MIN]
        else:
            ranked = [] if NO_FIGURES.match(heading) else [
                i for i in sorted(range(len(figures)), key=lambda i: -fig_sim[i][j])
                if fig_sim[i][j] >= FIG_MIN and (figures[i][0]["fits"][j] or figures[i][0]["sims"][j] >= MEDIUM)]
        top = [(i, "") for i in ranked[:figs_per_section]]
        if config and ranked:
            top = ai_pick_figures(config, heading, body, figures, ranked[:CANDIDATES],
                                  figs_per_section) or top
        for i, why in top:
            p, fig_no, page_no, caption = figures[i]
            key = (p["pdf"], fig_no)
            if key not in thumbs:
                stem = f"figure{len(thumbs) + 1}"
                cropped = crop_figure(p["pdf"], page_no, fig_no, out / stem)
                if not cropped:
                    thumbnail(p["pdf"], page_no, out / stem)
                thumbs[key] = (stem, cropped)
            stem, cropped = thumbs[key]
            borrowed = ("<p class='warn'>Caption credits another source: this paper may have borrowed the "
                        "figure, so permission must come from the original source named in the caption. "
                        "The draft email below goes to this paper's author, who can point you to it.</p>"
                        if BORROWED.search(caption) else "")
            mail = ""
            if p["license"] not in FREE_LICENSES or borrowed:
                if config and (p["pdf"], fig_no) not in mail_bodies:
                    mail_bodies[p["pdf"], fig_no] = ai_mail_body(config, p, fig_no, caption, heading, body)
                ai_body = mail_bodies.get((p["pdf"], fig_no))
                mail = (f"<details><summary>Draft permission email "
                        f"({'AI-personalised' if ai_body else 'template'})</summary>"
                        f"<pre>{e(draft_mail(p, fig_no, ai_body))}</pre></details>")
            doc.append(f"<div class='fig'><a href='{p['pdf'].as_uri()}#page={page_no}'>"
                       f"<img src='{stem}.png' alt='Figure {e(fig_no)}'></a><div>"
                       f"<b>Fig. {e(fig_no)}, page {page_no}</b>{reuse_tag(p)} <small>"
                       f"{'<a href=' + chr(39) + stem + '.png' + chr(39) + '>cropped image</a>' if cropped else 'whole page shown: figure could not be isolated'}"
                       f"</small><br>{e(p['Title'])} "
                       f"<small>({e(p.get('Publication Year') or 'n.d.')}, {LABELS[p['cat']]}) {e(p.get('DOI') or '')}</small>"
                       f"<p>{e(caption[:400])}{'&hellip;' if len(caption) > 400 else ''}</p>"
                       f"{'<p><small>Why this figure: ' + e(why) + '</small></p>' if why else ''}"
                       f"{fits_here(i, j)}"
                       f"<p><small>Corresponding author: {e(', '.join(p['corr']) or 'not identified by OpenAlex')}"
                       f"<br>Email: {e(', '.join(p['emails']) or '-')} ({e(p['email_how'])})"
                       f"<br>Licence: {e(p['license'] or 'unknown')}, {e(license_note(p['license']))}"
                       f"</small></p>{borrowed}{mail}</div></div>")
        shown.append(len(top))
        if not top:
            doc.append("<p><small>" + ("Not suggested for this kind of section." if NO_FIGURES.match(heading) else
                                       "None: no figure in a paper that suits this section has a caption close to it.")
                       + "</small></p>")
    for name, label in (("check", "Check by hand: no abstract and no PDF, so judged on the title only"),
                        ("weak", "Weak match in every section")):
        doc.append(f"<h2>{label}</h2><details><summary>{len(cats[name])} papers</summary><ul>")
        doc += [f"<li>{e(p['Title'])} <small>(best match {p['pct']:.0%}, {e(p['section'])})</small></li>"
                for p in cats[name]]
        doc.append("</ul></details>")
    tell("write", 0, 1, picked=sum(shown))
    (out / "report.html").write_text("\n".join(doc), encoding="utf-8")
    tell("done", 1, 1, folder=str(out), matches=len(shortlist), papers=len(papers), strong=len(cats["strong"]),
         possible=len(cats["possible"]), figures=sum(shown), ai_rated=ai_rated, online=len(online_found),
         rated_by="ai" if config else "words+meaning" if embed else "words", local_model=bool(embed),
         reranked=bool(recheck and loaded and loaded[0]),
         sections=[(heading, count, figs) for (heading, _), count, figs in zip(sections, suits, shown)])

    if not shortlist:
        print("No paper in this library is a good match for this draft: every paper scored below the "
              "possible-match level. Check that this is the right library.")
    print(f"{len(papers)} papers vs {len(sections)} sections: {len(cats['strong'])} strong match, "
          f"{len(cats['possible'])} possible, {len(cats['weak'])} weak, {len(cats['check'])} to check; "
          f"{cited} already cited in the draft")
    print(f"{len(figures)} figure captions; emails for {sum(1 for p in shortlist if p['emails'])}"
          f"/{len(shortlist)} strong/possible papers; corresponding author named by OpenAlex for "
          f"{sum(1 for p in shortlist if p['corr'])}")
    print(f"Report: {out / 'report.html'}\nTable:  {out / 'papers.csv'}")
    return out


def demo():
    lines = [(True, "Absorbers"), (False, "microwave absorber reflection loss ferrite composite " * 8),
             (True, "Batteries"), (False, "lithium battery cathode capacity cycling electrolyte " * 8),
             (True, "Stub"), (False, "too short")]
    sections = split_sections(lines)
    assert [h for h, _ in sections] == ["Absorbers", "Batteries"], sections
    sim = similarity([b for _, b in sections],
                     ["Deep learning for image segmentation neural network pixels",
                      "Ferrite composite microwave absorber reflection loss in X band",
                      "Cathode degradation lithium battery capacity fade on cycling"])
    assert sim[0].max() == 0 and sim[1].argmax() == 0 and sim[2].argmax() == 1, sim
    assert [category(f, True) for f in (1.0, 0.6, 0.59, 0.4, 0.39)] == ["strong", "strong", "possible", "possible", "weak"]
    assert category(0.1, False) == "check" and category(0.7, False) == "strong"

    assert looks_like_heading("2. Materials and Methods") and looks_like_heading("Results") and looks_like_heading("My bold title", bold=True)
    assert is_subsection("2.3 Attenuation Mechanisms in 3D Architectures") and not is_subsection("2.3 GHz was used.") \
        and not is_subsection("1. A numbered list item")
    front = [(False, "Title Author Address " * 10), (True, "Intro"), (False, "word " * 40)]
    assert [h for h, _ in split_sections(front)] == ["Intro"]                      # short front matter dropped
    assert split_sections([(False, "word " * 40)])[0][0] == "Whole article"       # no headings at all
    assert not looks_like_heading("We measured the samples twice.") and not looks_like_heading("2 mm thick samples were cut and then polished") \
        and not looks_like_heading("plain short line")
    assert pdf_path({"File Attachments": "/nonexistent/a.pdf; b.html"}, "/tmp") is None
    assert good_title("Aerodynamics of porous airfoils and wings") and not good_title("Microsoft Word - 17---yr-JAC0510_new_") \
        and not good_title("s10854-026-17782-z") and not good_title("paper.pdf") and not good_title("Too short")
    assert tidy_authors("Wenjie Kong, Hao Dong and Jie Wu") == "Kong, Wenjie; Dong, Hao; Wu, Jie"
    assert tidy_authors("Kong, Wenjie") == "Kong, Wenjie" and tidy_authors("Kong et al.") == "Kong"
    assert tidy_authors("Park, H; Lee, J") == "Park, H; Lee, J" and tidy_authors("Administrator") == "" and tidy_authors("") == ""
    named = NAMED_FILE.match("Yuan et al. - 2021 - Microwave induced formation of SiC nanowires")
    assert named and named.group("year") == "2021" and named.group("author") == "Yuan et al."
    assert DOI_IN_TEXT.search("see https://doi.org/10.1007/s40145-021-0510-1. Next").group(0) == "10.1007/s40145-021-0510-1"
    assert PRINTED_YEAR[0].search("Received: 3 May 2020 / Published online: 12 January 2021").group(1) == "2021"
    assert PRINTED_ABSTRACT.search("Title\nAbstract: We study absorbers in detail.\nKeywords: a; b").group(1) == "We study absorbers in detail."

    body, refs = split_references([(True, "Intro"), (False, "text"), (True, "6. References"),
                                   (False, "[1] Kim S. Radar absorbing carbon materials. 2023."), (False, ""),
                                   (False, "[2] Lee J. doi:10.1/ABC"), (True, "Appendix"), (False, "more")])
    assert body == [(True, "Intro"), (False, "text"), (True, "Appendix"), (False, "more")] and len(refs) == 2
    assert split_references([(False, "no list here")]) == ([(False, "no list here")], [])
    assert all(REFERENCES.match(t) for t in ("References", "9. Select References", "REFERENCES AND NOTES", "Bibliography"))
    assert not REFERENCES.match("5.1 Uncoated references") and not REFERENCES.match("Reference materials used")
    assert BACK_MATTER.match("7. Acknowledgements") and BACK_MATTER.match("CRediT authorship contribution statement") \
        and not BACK_MATTER.match("Results") and not BACK_MATTER.match("Notes on the method")
    assert NO_FIGURES.match("Abstract") and not NO_FIGURES.match("1. Introduction")
    merged = merge_duplicates([{"Title": "A Paper", "DOI": "https://doi.org/10.1/X", "Abstract Note": "", "File Attachments": "a.pdf"},
                               {"Title": "A paper!", "DOI": "10.1/x", "Abstract Note": "abs", "File Attachments": "b.pdf; a.pdf"},
                               {"Title": "Another paper", "DOI": ""}])
    assert len(merged) == 2 and merged[0]["Abstract Note"] == "abs" and merged[0]["File Attachments"] == "a.pdf; b.pdf", merged
    assert cited_numbers("as shown [1, 3-5] and [7\u20138]; not [a] or 2020") == {1, 3, 4, 5, 7, 8}
    lib = [{"Title": "Radar absorbing carbon materials", "Author": "Kim, S; Lee, J", "Publication Year": "2023"},
           {"Title": "Something on waveguides and loss", "DOI": "10.1/abc", "Author": "Lee, J", "Publication Year": "2019"},
           {"Title": "Porous carbon foams for shielding", "Author": "Park, H", "Publication Year": "2021"},
           {"Title": "A paper nobody cites in this draft", "Author": "Nobody, A", "Publication Year": "2020"}]
    find_citations([("Intro", "Absorbers matter [1]."), ("Methods", "We follow [2]; see also Park et al. (2021)."),
                    ("Results", "Nothing cited.")], refs, lib)
    assert [p["cited_in"] for p in lib] == [{0: "sure"}, {1: "sure"}, {1: "likely"}, {}], [p["cited_in"] for p in lib]
    assert [p["in_refs"] for p in lib] == ["sure", "sure", "", ""]

    text = ("Intro text.\nFig. 1. The in-text mention continues here\nand on.\n\n"
            "Fig. 1. SEM images of the\nferrite composite.\n\nBody again.\f"
            "Figure 2: Reflection loss curves.\n\nMore body. Fig. 9. Not a caption.\n\n"
            "Fig. 3 | Nature style caption.\n\nFIG. 4. APS style caption.\n\n"
            "(b)\nFig. 5. Caption right under a panel label.\n\nFigure 6. a) lowercase start.")
    caps = find_captions(text)
    assert [(n, pg) for n, pg, _ in caps] == [("1", 1), ("2", 2), ("3", 2), ("4", 2), ("6", 2), ("5", 2)], caps
    assert caps[0][2] == "Fig. 1. SEM images of the ferrite composite.", caps[0]

    words = lambda n: "word " * n
    two_col = [(50, 60, 290, 200, words(40)), (310, 60, 550, 700, words(200)),      # body text, both columns
               (120, 260, 140, 270, "(a)"), (50, 400, 290, 430, "Fig. 3. A caption."),  # label + caption, left
               (50, 440, 290, 700, words(60)), (570, 100, 580, 600, words(8))]         # body below; margin text
    assert figure_box(800, two_col, "3") == (50, 200, 290, 430)                         # stays in its column
    spanning = [b for b in two_col if b[0] != 310] + [(310, 440, 550, 700, words(60))]
    assert figure_box(800, spanning, "3") == (50, 200, 550, 430)                        # widens to both columns
    assert figure_box(800, two_col, "9") is None                                        # no such caption
    on_top = [(50, 60, 550, 380, words(80)), (50, 400, 550, 420, "Fig. 3. Caption above its figure.")]
    assert figure_box(800, on_top, "3") is None                                         # nothing above caption

    paper_text = ("Title of paper\nA. Author\nAbstract\nWe study absorbers.\n\n1. Introduction\n" + "intro words " * 40
                  + "\n\n2. Experimental\nSamples were made.\n")
    before, intro, how = read_opening(paper_text)
    assert how == "introduction" and intro.split() == ["intro", "words"] * 40 and "We study absorbers." in before
    assert read_opening("A letter with no headings.") == ("", "A letter with no headings.", "opening pages")
    assert read_opening("") == ("", "", "")
    assert read_opening("Introduction\ntoo short\n\n2. Methods\nrest of the paper")[2] == "opening pages"

    page = ("A. Coauthor (acoauthor@uni.edu), Hana‐Mi Park, Weilin Gu\n"
            "E-mail: hmpark@uni.example; gwl@inst.example\nContact permissions@publisher.example")
    assert find_emails(page, ["Hana‐Mi Park", "Weilin Gu"]) == (
        ["hmpark@uni.example", "gwl@inst.example"], "matched to corresponding author name")
    assert find_emails(page, []) == (["hmpark@uni.example", "gwl@inst.example"],
                                     "printed next to 'corresponding author' in the PDF")
    assert find_emails("a@b.org and c@d.org", ["Zed Quux"])[1].startswith("unsure")
    assert find_emails("no addresses here", ["X Y"]) == ([], "not found")
    assert "no permission" in license_note("cc-by") and "publisher" in license_note(None)
    paper = {"Title": "T", "Author": "Kim, S; Lee, S", "emails": ["a@b.org"], "corr": ["Jo Bloggs"]}
    working, said = check_llm(("http://127.0.0.1:9/v1", "m", ""), timeout=3)   # nothing listens on port 9
    assert not working and "Could not reach" in said and "local model server" in said, said
    assert "[ARTICLE TITLE]" in MAIL_BODY and "[ARTICLE TITLE]" in MAIL_SYSTEM
    mail = draft_mail(paper, "6")
    assert "To: a@b.org" in mail and "Dear Dr. Jo Bloggs" in mail and "Kim, S et al." in mail
    assert draft_mail(paper, "6", "Hello [YOUR NAME]").endswith('from "T"\n\nHello [YOUR NAME]')

    # fake 2-d embeddings: 0 deg = topic A, 90 deg = topic B; "long" needs its 2nd chunk to match
    angle = {"docA": 0, "docB": 90, "docMid": 45, "A": 0, "B": 90}
    def fake_embed(pairs, on_batch=None, query=False):
        degrees = [angle.get(title, 90 if "late" in text.split()[:CHUNK_STEP] else 0) for title, text in pairs]
        return np.array([[np.cos(np.radians(d)), np.sin(np.radians(d))] for d in degrees])
    scale = SEMANTIC_FLOOR, SEMANTIC_FULL
    globals()["SEMANTIC_FLOOR"], globals()["SEMANTIC_FULL"] = 0.0, 1.0
    try:
        sem = semantic_similarity(fake_embed, [("A", "x"), ("B", "y"), ("long", "w " * 260 + "late")],
                                  [("docA", ""), ("docB", ""), ("docMid", "")])
    finally:
        globals()["SEMANTIC_FLOOR"], globals()["SEMANTIC_FULL"] = scale
    assert sem.shape == (3, 3) and np.allclose(sem[0], [1, 0, 1]) and np.allclose(sem[1], [0, 1, 1], atol=1e-6), sem
    assert np.allclose(sem[2], [0.7071] * 3, atol=1e-3), sem

    with tempfile.TemporaryDirectory() as folder:  # a folder, not a temp file: Windows cannot reopen an open temp file
        env_file = Path(folder) / "test.env"
        env_file.write_text("# comment\nexport LLM_BASE_URL = http://x/v1/\nLLM_MODEL='m'\nLLM_API_KEY=k=1\n\njunk\n",
                            encoding="utf-8")
        assert read_env_file(env_file) == {"LLM_BASE_URL": "http://x/v1/", "LLM_MODEL": "m", "LLM_API_KEY": "k=1"}
        env, os.environ = os.environ, {"LLM_MODEL": "from-env"}
        try:
            assert llm_config(file=env_file) == ("http://x/v1", "from-env", "k=1")
            assert llm_config(model="from-cli", file=env_file) == ("http://x/v1", "from-cli", "k=1")
            os.environ = {}
            assert llm_config() is None and llm_config(url="http://y", model="m") == ("http://y", "m", "")
        finally:
            os.environ = env

    item = {"data": {"title": "T", "date": "March 2021", "DOI": "10.1/x", "abstractNote": "A",
                     "creators": [{"creatorType": "author", "lastName": "Park", "firstName": "S"},
                                  {"creatorType": "editor", "lastName": "Ed", "firstName": "E"},
                                  {"creatorType": "author", "name": "ACME Lab"}],
                     "tags": [{"tag": "radar"}, {"tag": "carbon"}], "publicationTitle": "J"}}
    row = zotero_row(item, ["/a.pdf", "/b.pdf"])
    assert set(row) == set(ZOTERO_COLUMNS) and row["Author"] == "Park, S; ACME Lab", row
    assert (row["Publication Year"], row["Manual Tags"], row["File Attachments"]) == ("2021", "radar; carbon", "/a.pdf; /b.pdf")
    assert zotero_pdf_path({"key": "K", "data": {"contentType": "text/html"}}) is None

    assert parse_list('Sure!\n```json\n[{"id": 0}, 7]\n```') == [{"id": 0}]
    assert parse_list("no json") == [] and parse_list(None) == [] and parse_list("[oops]") == []
    global chat
    real_chat, secs = chat, [("Absorbers", "x"), ("Batteries", "y")]
    new = lambda: [{"Title": t, "pct": 0.1, "section": "Absorbers", "rated_by": "words", "reason": ""}
                   for t in ("A", "B", "C")]
    try:
        chat = lambda *_: ('[{"id": 1, "score": 90, "section": "Batteries", "reason": "fits"},'
                           '{"id": 2, "score": 900}, {"id": 9, "score": 5}, {"id": 1, "score": 1}]')
        ps = new()
        assert ai_rate_papers(None, secs, ps) == 1
        assert (ps[1]["pct"], ps[1]["section"], ps[1]["sims"], ps[1]["rated_by"]) == (0.9, "Batteries", [0.0, 0.9], "ai")
        assert ps[0]["rated_by"] == ps[2]["rated_by"] == "words" and ps[2]["pct"] == 0.1
        chat = lambda *_: None  # endpoint down: nothing changes
        ps = new()
        assert ai_rate_papers(None, secs, ps) == 0 and all(p["pct"] == 0.1 for p in ps)
        figs = [({"Title": "T"}, "1", 1, "cap")] * 4
        assert ai_pick_figures(None, "h", "b", figs, [0, 1, 2], 2) == []
        chat = lambda *_: '[{"id": 2, "reason": "r"}, {"id": 3}, {"id": 2}, {"id": 0}, {"id": 1}]'
        assert ai_pick_figures(None, "h", "b", figs, [0, 1, 2], 2) == [(2, "r"), (0, "")]
        full = dict(paper, corr=[], emails=[])
        chat = lambda *_: "Dear Dr. Bloggs, I am Jane Smith."  # invented a sender: rejected
        assert ai_mail_body(None, full, "6", "cap", "h", "b") is None
        chat = lambda *_: " Dear Dr. X,\n[YOUR NAME] "
        assert ai_mail_body(None, full, "6", "cap", "h", "b") == "Dear Dr. X,\n[YOUR NAME]"
    finally:
        chat = real_chat
    print("demo ok")


def cli(argv=None):
    for stream in (sys.stdout, sys.stderr):  # an old Windows console cannot print every character: never crash on one
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("draft", nargs="?")
    ap.add_argument("library", nargs="?")
    ap.add_argument("--figs", type=int, default=3, help="figures suggested per section (default 3)")
    ap.add_argument("--semantic", action="store_true",
                    help="also match by meaning with the SPECTER3-base local model (needs: pip install sentence-transformers)")
    ai = ap.add_argument_group("optional AI mode (any OpenAI-style endpoint)")
    ai.add_argument("--llm-url", default="", help="base URL, e.g. http://localhost:11434/v1")
    ai.add_argument("--llm-model", default="", help="model name at that endpoint")
    ai.add_argument("--llm-key", default="", help="API key (stays in your shell history; "
                                                  "prefer the file or LLM_API_KEY)")
    ai.add_argument("--llm-file", help="settings file with LLM_BASE_URL / LLM_MODEL / LLM_API_KEY "
                                       "lines (default: llm.env next to this script)")
    args = ap.parse_args(argv)
    if not args.library:
        demo()
        ap.print_usage()
    else:
        default_file = next((p for p in (APP_DIR / "llm.env", config_dir() / "llm.env") if p.is_file()),
                            APP_DIR / "llm.env")
        if args.llm_file and not Path(args.llm_file).is_file():
            raise SystemExit(f"--llm-file {args.llm_file} not found")
        llm_file = args.llm_file or (default_file if default_file.is_file() else None)
        if Path(args.library).is_dir():
            args.library = folder_library(args.library)
        elif args.library.lower().startswith("zotero") and not Path(args.library).is_file():
            try:
                args.library = zotero_library(args.library)
            except ZoteroError as err:
                raise SystemExit(str(err))
        main(args.draft, args.library, args.figs,
             llm_config(args.llm_url, args.llm_model, args.llm_key, llm_file), args.semantic)


if __name__ == "__main__":
    cli()
