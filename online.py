"""Find papers on the internet for a draft, and keep the papers a user adds by link or PDF.

Online search: a few short search phrases are made from the draft's sections (by the AI when AI
assist is on, else from each section's own key terms) and sent to OpenAlex, Semantic Scholar and
arXiv. Only those phrases leave the computer, never the draft itself. The papers found become an
ordinary CiteFilter library, so they are rated, sorted and reported like the user's own papers.

Adding papers: a DOI, an arXiv link, a publisher page or a direct PDF link, or a PDF file from this
computer. Their details are looked up, a free PDF is downloaded where there is a legal one, and the
paper goes into My Library (library.py), kept in the user's own Documents/CiteFilter/Library, never
inside the program's folder, so it survives updates and uninstalling.
"""
import concurrent.futures
import functools
import csv
import json
import re
import shutil
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path

import numpy as np
from sklearn.feature_extraction.text import ENGLISH_STOP_WORDS, TfidfVectorizer

import library
import zotero_filter as core

USER_AGENT = "CiteFilter/1.0 (desktop literature tool)"  # no personal details in requests
COLUMNS = core.ZOTERO_COLUMNS + ("Url", "Found Via")
SOURCES = ("OpenAlex", "Semantic Scholar", "arXiv")
PER_QUERY = {"OpenAlex": 25, "Semantic Scholar": 20, "arXiv": 10}  # results asked for per search phrase
PAUSE = {"OpenAlex": 0.15, "Semantic Scholar": 1.1, "arXiv": 3.1}  # seconds between calls, as each service asks
MAX_QUERIES = 8  # search phrases per run (OpenAlex allows about 100 searches a day per network without a key)
MAX_ONLINE = 120  # papers found online that go on to be rated (the closest to the draft by words)
MAX_PDF_BYTES = 80 * 1024 * 1024
SEARCH_FILE = core.config_dir() / "search.env"  # optional free keys: OPENALEX_API_KEY, S2_API_KEY
ATOM = {"a": "http://www.w3.org/2005/Atom", "arxiv": "http://arxiv.org/schemas/atom"}
ARXIV_ID = re.compile(r"(?i)(?:arxiv\.org/(?:abs|pdf|html)/|arxiv:\s*|10\.48550/arxiv\.)"
                      r"(\d{4}\.\d{4,5}|[a-z-]+(?:\.[a-z]{2})?/\d{7})(?:v\d+)?")
META = re.compile(r"""<meta\s+[^>]*?(?:name|property)\s*=\s*["']([^"']+)["'][^>]*?content\s*=\s*["']([^"']*)["']""", re.I)
META_REVERSED = re.compile(r"""<meta\s+[^>]*?content\s*=\s*["']([^"']*)["'][^>]*?(?:name|property)\s*=\s*["']([^"']+)["']""", re.I)
# words every paper uses: they make poor search terms
FILLER = {"paper", "study", "studies", "result", "results", "show", "shows", "shown", "using", "used", "use", "based",
          "approach", "method", "methods", "work", "present", "propose", "proposed", "new", "novel", "different",
          "high", "low", "large", "small", "important", "significant", "significantly", "however", "also", "well",
          "may", "can", "could", "would", "one", "two", "three", "first", "second", "et", "al", "fig", "figure",
          "table", "section", "et al", "respectively", "thus", "therefore", "within", "via", "obtained", "found",
          "investigated", "reported", "recent", "recently", "various", "several", "number", "case", "order",
          "provide", "provides", "including", "due", "effect", "effects", "result in", "studied", "article", "review"}
STOP = list(ENGLISH_STOP_WORDS | FILLER)
QUERY_SYSTEM = """You help a researcher find papers to cite in their article. For each section of the \
draft, write one or two search queries for a scholarly search engine such as OpenAlex: 3 to 7 words, \
the specific technical terms of that section's topic, no boolean operators, no quotes, no years. \
Answer with only a JSON array like [{"section": "heading", "query": "..."}]."""


# links whose address already says which paper it is, so the page (often closed to programs) need not be read
KNOWN_LINKS = ((re.compile(r"(?i)nature\.com/articles/([a-z0-9.-]+)"), lambda m: "doi:10.1038/" + m.group(1)),
               (re.compile(r"(?i)pubmed\.ncbi\.nlm\.nih\.gov/(\d+)"), lambda m: "pmid:" + m.group(1)),
               (re.compile(r"(?i)ncbi\.nlm\.nih\.gov/pmc/articles/(PMC\d+)|pmc\.ncbi\.nlm\.nih\.gov/articles/(PMC\d+)"),
                lambda m: "pmcid:" + (m.group(1) or m.group(2))),
               (re.compile(r"(?i)openalex\.org/(W\d+)"), lambda m: m.group(1)))


class SearchError(Exception):
    """A link that could not be turned into a paper; the message says why, in plain words."""


# ---------- talking to the services ----------

def search_keys():
    saved = core.read_env_file(SEARCH_FILE) if SEARCH_FILE.is_file() else {}
    return {name: saved.get(name, "") for name in ("OPENALEX_API_KEY", "S2_API_KEY")}


def save_search_keys(openalex="", s2=""):
    SEARCH_FILE.parent.mkdir(parents=True, exist_ok=True)
    SEARCH_FILE.write_text(f"OPENALEX_API_KEY={openalex.strip()}\nS2_API_KEY={s2.strip()}\n", encoding="utf-8")


@functools.lru_cache(maxsize=None)
def certifi_context():
    """Mozilla's certificate list. Python can miss a site's issuer that Windows itself would fetch."""
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except (ImportError, OSError):
        return None


def fetch(url, timeout=25, headers=None, limit=None):
    """GET a URL; return (bytes, content type, final URL). Raises urllib errors."""
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **(headers or {})})
    try:
        return read_reply(urllib.request.urlopen(request, timeout=timeout), limit)
    except urllib.error.URLError as err:
        if not isinstance(err.reason, ssl.SSLCertVerificationError) or not certifi_context():
            raise
        return read_reply(urllib.request.urlopen(request, timeout=timeout, context=certifi_context()), limit)


def read_reply(response, limit):
    with response:
        data = response.read(limit + 1) if limit else response.read()
        if limit and len(data) > limit:
            raise SearchError("The file is larger than 80 MB.")
        return data, response.headers.get_content_type(), response.geturl()


def fetch_json(url, headers=None, timeout=25):
    return json.loads(fetch(url, timeout, headers)[0].decode("utf-8", "replace"))


def zotero_name(name):
    """ "Terry P. Hughes" -> "Hughes, Terry P." as Zotero writes authors (an already "Last, First" name is kept)."""
    name = " ".join((name or "").split())
    if not name or "," in name:
        return name
    *given, last = name.split(" ")
    return f"{last}, {' '.join(given)}" if given else last


def row(**fields):
    return {column: str(fields.get(column) or "") for column in COLUMNS}


def unindex(inverted):
    """OpenAlex keeps abstracts as {word: [positions]}: put the words back in order."""
    at = {i: word for word, places in (inverted or {}).items() for i in places}
    return " ".join(at[i] for i in sorted(at))


def openalex_row(work):
    doi = core.bare_doi(work.get("doi"))
    oa = work.get("best_oa_location") or {}
    source = ((work.get("primary_location") or {}).get("source") or {}).get("display_name")
    return row(Title=" ".join((work.get("title") or work.get("display_name") or "").split()),
               Author="; ".join(zotero_name((a.get("author") or {}).get("display_name")) for a in work.get("authorships") or []),
               **{"Publication Title": source, "Publication Year": work.get("publication_year"), "DOI": doi,
                  "Abstract Note": unindex(work.get("abstract_inverted_index")),
                  "Url": ("https://doi.org/" + doi) if doi else oa.get("landing_page_url") or work.get("id"),
                  "Found Via": "OpenAlex"}), oa.get("pdf_url")


OPENALEX_FIELDS = "id,doi,title,display_name,publication_year,authorships,primary_location,best_oa_location,abstract_inverted_index"


def openalex_url(path, **params):
    key = search_keys().get("OPENALEX_API_KEY")
    if key:
        params["api_key"] = key
    return f"https://api.openalex.org/{path}?" + urllib.parse.urlencode(params)


def search_openalex(query, n):
    url = openalex_url("works", search=query, **{"per-page": n}, filter="has_abstract:true,is_paratext:false",
                       select=OPENALEX_FIELDS)
    return [openalex_row(w)[0] for w in fetch_json(url).get("results") or []]


def search_semantic_scholar(query, n):
    key = search_keys().get("S2_API_KEY")
    url = "https://api.semanticscholar.org/graph/v1/paper/search?" + urllib.parse.urlencode(
        {"query": query, "limit": n, "fields": "title,abstract,year,authors,externalIds,venue,url"})
    found = []
    for paper in fetch_json(url, {"x-api-key": key} if key else None).get("data") or []:
        ids = paper.get("externalIds") or {}
        doi = core.bare_doi(ids.get("DOI")) or (f"10.48550/arxiv.{ids['ArXiv']}".lower() if ids.get("ArXiv") else "")
        found.append(row(Title=" ".join((paper.get("title") or "").split()),
                         Author="; ".join(zotero_name(a.get("name")) for a in paper.get("authors") or []),
                         **{"Publication Title": paper.get("venue"), "Publication Year": paper.get("year"), "DOI": doi,
                            "Abstract Note": " ".join((paper.get("abstract") or "").split()),
                            "Url": ("https://doi.org/" + doi) if doi else paper.get("url"),
                            "Found Via": "Semantic Scholar"}))
    return found


def arxiv_rows(xml_bytes):
    """[(row, pdf link)] from an arXiv API reply."""
    found = []
    for entry in ET.fromstring(xml_bytes).findall("a:entry", ATOM):
        text = lambda tag: " ".join((entry.findtext(tag, "", ATOM) or "").split())
        ident = ARXIV_ID.search(text("a:id"))
        if not ident or not text("a:title"):
            continue
        doi = core.bare_doi(text("arxiv:doi")) or f"10.48550/arxiv.{ident.group(1)}".lower()
        pdf = next((link.get("href") for link in entry.findall("a:link", ATOM) if link.get("title") == "pdf"),
                   f"https://arxiv.org/pdf/{ident.group(1)}")
        found.append((row(Title=text("a:title"),
                          Author="; ".join(zotero_name(" ".join((a.findtext("a:name", "", ATOM) or "").split()))
                                           for a in entry.findall("a:author", ATOM)),
                          **{"Publication Title": text("arxiv:journal_ref") or "arXiv",
                             "Publication Year": text("a:published")[:4], "DOI": doi,
                             "Abstract Note": text("a:summary"), "Url": f"https://arxiv.org/abs/{ident.group(1)}",
                             "Found Via": "arXiv"}), pdf))
    return found


def search_arxiv(query, n):
    words = [w for w in re.findall(r"[A-Za-z0-9-]{3,}", query) if w.lower() not in ENGLISH_STOP_WORDS][:4]
    if not words:
        return []
    url = "https://export.arxiv.org/api/query?" + urllib.parse.urlencode(
        {"search_query": " AND ".join("all:" + w for w in words), "max_results": n, "sortBy": "relevance"})
    return [r for r, _ in arxiv_rows(fetch(url)[0])]


SEARCH = {"OpenAlex": search_openalex, "Semantic Scholar": search_semantic_scholar, "arXiv": search_arxiv}


# ---------- what to search for ----------

def key_terms(texts, n=4, distinct=True):
    """For each text, its n most telling terms, two-word terms first, none sharing a word with another.

    distinct=True weighs terms against the other texts (what sets a section apart); False takes the
    terms a text uses most (what the whole draft is about).
    """
    vectorizer = TfidfVectorizer(stop_words=STOP, ngram_range=(1, 2), sublinear_tf=True, use_idf=distinct,
                                 token_pattern=r"(?u)\b[A-Za-z][A-Za-z0-9-]{2,}\b")
    matrix = vectorizer.fit_transform(texts)
    vocabulary = vectorizer.get_feature_names_out()
    analyse = vectorizer.build_analyzer()
    picked = []
    for i in range(len(texts)):
        weights = matrix[i].toarray().ravel()
        counts = Counter(analyse(texts[i]))
        # a two-word term seen once is often two words that only met across a dropped word ("cause mass")
        ranked = [vocabulary[j] for j in np.argsort(-weights, kind="stable")
                  if weights[j] > 0 and (" " not in vocabulary[j] or counts[vocabulary[j]] >= 2)]
        terms = []
        for term in sorted(ranked[:30], key=lambda t: (-(" " in t), ranked.index(t))):  # bigrams first
            if len(terms) == n:
                break
            if not any(set(term.split()) & set(t.split()) for t in terms):
                terms.append(term)
        picked.append(terms)
    return picked


def search_phrases(sections, config=None):
    """Up to MAX_QUERIES short phrases to search for; [(phrase, the section it came from)]."""
    phrases = []
    if config:
        draft = "\n\n".join(f"## {h}\n{core.brief(b, 250)}" for h, b in sections)
        for item in core.parse_list(core.chat(config, QUERY_SYSTEM, draft)):
            phrase = " ".join(str(item.get("query") or "").split())[:120]
            if 2 <= len(phrase.split()) <= 12:
                phrases.append((phrase, str(item.get("section") or "")))
        if phrases:
            print(f"The AI wrote {len(phrases)} search phrases.")
        else:
            print("The AI gave no search phrases: using the key terms of each section instead.")
    if not phrases:
        bodies = [body for _, body in sections]
        topic = key_terms([" ".join(bodies)], 6, distinct=False)[0]  # what the whole draft is about
        if topic:
            phrases.append((" ".join(topic[:3]), "Whole article"))
        if len(bodies) > 1:
            # each section: the draft's main topic, narrowed by the terms that set this section apart
            anchor = topic[0] if topic else ""
            own = key_terms(bodies, 4)
            for j in sorted(range(len(bodies)), key=lambda j: -len(bodies[j].split())):
                extra = [t for t in own[j] if not set(t.split()) & set(anchor.split())][:2]
                if extra:
                    phrases.append((" ".join([anchor, *extra]).strip(), sections[j][0]))
        if len(topic) > 3:
            phrases.append((" ".join(topic[3:6]), "Whole article"))
    unique, seen = [], set()
    for phrase, section in phrases:
        key = core.norm(phrase)
        if key and key not in seen:
            seen.add(key)
            unique.append((phrase, section))
    return unique[:MAX_QUERIES]


# ---------- the search ----------

def paper_keys(paper):
    ident = ARXIV_ID.search(paper.get("DOI") or "") or ARXIV_ID.search(paper.get("Url") or "")
    return [k for k in (core.bare_doi(paper.get("DOI")), ident and "arxiv:" + ident.group(1).lower(),
                        core.norm(paper.get("Title") or "")) if k]


def merge_found(rows):
    """One row per paper; a paper found by several services keeps every detail and names them all."""
    kept, by_key = [], {}
    for r in rows:
        keys = paper_keys(r)
        first = next((by_key[k] for k in keys if k in by_key), None)
        if first is None:
            kept.append(r)
            first = r
        else:
            for field, value in r.items():
                if field == "Found Via":
                    if value not in first[field].split(", "):
                        first[field] += ", " + value
                elif value and (not first.get(field) or (field == "Abstract Note" and len(value) > len(first[field]))):
                    first[field] = value
        for k in keys:
            by_key.setdefault(k, first)
    return kept


def search_online(draft, config=None, progress=None):
    """Search the three services for papers about the draft; return their rows (not yet rated)."""
    tell = progress or (lambda *args, **facts: None)
    lines, _ = core.split_references(core.read_lines(draft))
    sections = [s for s in core.split_sections(lines) if not core.BACK_MATTER.match(s[0])] or core.split_sections(lines)
    tell("online", 0, 1)
    phrases = search_phrases(sections, config)
    if not phrases:
        print("No search terms could be found in the draft.")
        return []
    print(f"Searching OpenAlex, Semantic Scholar and arXiv for: " + "; ".join(p for p, _ in phrases))
    total, done, lock = len(phrases) * len(SOURCES), [0], threading.Lock()
    tell("online", 0, total, found=0)
    found, notes = [], {}

    def run(source):
        rows, failures = [], 0
        for i, (phrase, _) in enumerate(phrases):
            if i:
                time.sleep(PAUSE[source])
            try:
                rows += SEARCH[source](phrase, PER_QUERY[source])
                failures = 0
            except urllib.error.HTTPError as err:
                failures += 1
                if err.code in (401, 403, 429) or failures >= 2:
                    notes[source] = (
                        "its free allowance for this network is used up for today" if source == "OpenAlex" and err.code == 429
                        else "it is limiting requests without a key" if err.code == 429
                        else "it refused the search key" if err.code in (401, 403) else f"it answered HTTP {err.code}")
                    break
            except (OSError, ValueError, ET.ParseError) as err:
                failures += 1
                if failures >= 2:
                    notes[source] = f"it could not be reached ({getattr(err, 'reason', err)})"
                    break
            finally:
                with lock:
                    done[0] += 1
                    tell("online", done[0], total)
        with lock:
            found.extend(rows)
            done[0] += len(phrases) - i - 1  # the searches skipped after a refusal count as done
            tell("online", min(done[0], total), total)
        return len(rows)

    with concurrent.futures.ThreadPoolExecutor(len(SOURCES)) as pool:
        counts = dict(zip(SOURCES, pool.map(run, SOURCES)))
    for source, why in notes.items():
        hint = " Add a free key in Search settings." if source in ("OpenAlex", "Semantic Scholar") else ""
        print(f"{source} was skipped part of the way: {why}.{hint}")
    print("Found " + ", ".join(f"{counts[s]} on {s}" for s in SOURCES) + ".")
    merged = [r for r in merge_found(found) if r["Title"]]
    if not merged:
        if len(notes) == len(SOURCES):
            raise SystemExit("The internet search did not work: " + "; ".join(f"{s}: {w}" for s, w in notes.items())
                             + ". Check the internet connection, or run without searching online.")
        return []
    # keep the papers closest to the draft by words, so the rating step stays quick
    bodies = [body for _, body in sections]
    closeness = core.similarity(bodies, [f"{r['Title']} {r['Abstract Note']}" for r in merged]).max(axis=1)
    ranked = [merged[i] for i in np.argsort(-closeness)]
    if len(ranked) > MAX_ONLINE:
        print(f"{len(merged)} different papers found; the {MAX_ONLINE} closest to the draft go on to be rated.")
        ranked = ranked[:MAX_ONLINE]
    else:
        print(f"{len(merged)} different papers found.")
    tell("online", total, total, found=len(ranked))
    return ranked


# ---------- a library from several places ----------

def absolute_attachments(rows, folder):
    """PDF paths in a library are often relative to its file: make them absolute before the rows move."""
    for r in rows:
        parts = []
        for raw in (r.get("File Attachments") or "").split(";"):
            path = Path(raw.strip()).expanduser()
            if raw.strip() and not path.is_absolute() and (Path(folder) / path).exists():
                path = Path(folder) / path
            if raw.strip():
                parts.append(str(path))
        r["File Attachments"] = "; ".join(parts)
    return rows


def combine(out_csv, papers_file=None, include_library=True, online_rows=(), project=None):
    """Write one library from the user's own papers, My Library (or one of its projects) and the papers found online.

    Returns {"library": n, "added": n, "online": n} counted after duplicates are dropped.
    """
    rows, known = [], set()
    counts = {"library": 0, "added": 0, "online": 0}

    def take(group, name, skip_known):
        for r in group:
            keys = paper_keys(r)
            if skip_known and any(k in known for k in keys):
                continue
            known.update(keys)
            rows.append(r)
            counts[name] += 1

    if papers_file:
        take(absolute_attachments(core.read_papers(papers_file), Path(papers_file).parent), "library", False)
    if include_library:
        take(library.rows(project), "added", True)
    take([dict(r) for r in online_rows], "online", True)  # a paper the user already has is not "found online"
    columns = list(dict.fromkeys([*COLUMNS, *(c for r in rows for c in r)]))
    out_csv = Path(out_csv)
    out_csv.parent.mkdir(parents=True, exist_ok=True)
    with open(out_csv, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    return counts


def run_library_path(draft):
    """Where the combined library of a run is written (its report goes next to it)."""
    stem = re.sub(r"[^A-Za-z0-9]+", "_", Path(draft).stem).strip("_")[:60] or "draft"
    return core.output_dir() / "Runs" / f"{stem}_papers.csv"


# ---------- papers added by link or PDF, into My Library ----------

def added_dir():
    """Where PDFs added to the library are kept."""
    return library.pdf_dir()


def remember(new, project=None):
    """Add a paper to My Library, or fill in the one already there; return (row kept, "added" | "updated")."""
    return library.upsert(new, project)


def file_name(paper):
    first = (paper.get("Author") or "").split(";")[0].split(",")[0].strip() or "Unknown"
    title = re.sub(r"\s+", " ", re.sub(r'[<>:"/\\|?*\x00-\x1f]', " ", paper.get("Title") or "paper")).strip()
    name = f"{first} - {paper.get('Publication Year') or 'n.d.'} - {title}"[:150].rstrip(" .")  # Zotero's pattern
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", name) + ".pdf"


def store_pdf(data, paper):
    """Write PDF bytes into the added-papers folder under a readable name; return the path."""
    added_dir().mkdir(parents=True, exist_ok=True)
    target = added_dir() / file_name(paper)
    n = 2
    while target.exists() and target.read_bytes() != data:
        target = target.with_name(f"{Path(file_name(paper)).stem} ({n}).pdf")
        n += 1
    target.write_bytes(data)
    return target


def download_pdf(urls):
    """Bytes of the first link that really gives a PDF (a paywall answers with a web page instead), else None."""
    for url in dict.fromkeys(u for u in urls if u):
        try:
            data, _, _ = fetch(url, timeout=60, headers={"Accept": "application/pdf,*/*"}, limit=MAX_PDF_BYTES)
        except (OSError, ValueError, SearchError):
            continue
        if data[:1024].lstrip().startswith(b"%PDF"):
            return data
    return None


def by_doi(doi, ident=None):
    """(row, free PDF links) for a DOI (or another OpenAlex id such as "pmid:123"), from OpenAlex."""
    ident = ident or "doi:" + doi
    try:
        work = fetch_json(openalex_url("works/" + urllib.parse.quote(ident, safe=":"), select=OPENALEX_FIELDS + ",locations"))
    except urllib.error.HTTPError as err:
        if err.code == 404:
            raise SearchError(f"No paper with the DOI {doi} was found." if doi else "OpenAlex does not know this paper. Paste its DOI instead.")
        raise SearchError(f"OpenAlex could not look it up (HTTP {err.code}).")
    paper, best = openalex_row(work)
    paper["Found Via"] = "added by link"
    pdfs = [best] + [loc.get("pdf_url") for loc in work.get("locations") or []]
    ident = ARXIV_ID.search(json.dumps(work.get("locations") or []))
    if ident:
        pdfs.append(f"https://arxiv.org/pdf/{ident.group(1)}")
    return paper, pdfs


def by_arxiv(ident):
    found = arxiv_rows(fetch("https://export.arxiv.org/api/query?" + urllib.parse.urlencode({"id_list": ident}))[0])
    if not found:
        raise SearchError(f"No arXiv paper {ident} was found.")
    paper, pdf = found[0]
    paper["Found Via"] = "added by link"
    return paper, [pdf]


def from_pdf_file(path):
    """A row for a PDF on disk, filled in from OpenAlex when the PDF prints its DOI."""
    paper, has_text = core.pdf_record(Path(path))
    paper = row(**paper, **{"Found Via": "added PDF"})
    if paper["DOI"]:
        try:
            looked_up, _ = by_doi(core.bare_doi(paper["DOI"]))
            for field in ("Title", "Author", "Publication Title", "Publication Year", "Abstract Note", "Url"):
                paper[field] = looked_up[field] or paper[field]
        except (SearchError, OSError, ValueError):
            pass  # offline, or not in OpenAlex: keep what the PDF says
    return paper, has_text


def add_pdf(path, project=None):
    """Copy a PDF from this computer into the library's PDFs folder and list it; return a message."""
    path = Path(path)
    data = path.read_bytes()
    if not data[:1024].lstrip().startswith(b"%PDF"):
        raise SearchError(f"{path.name} is not a PDF file.")
    copied = path.resolve().parent != added_dir().resolve()
    if copied:
        added_dir().mkdir(parents=True, exist_ok=True)
        target = added_dir() / path.name
        n = 2
        while target.exists() and target.read_bytes() != data:
            target = added_dir() / f"{path.stem} ({n}){path.suffix}"
            n += 1
        target.write_bytes(data)
        path = target
    paper, has_text = from_pdf_file(path)
    paper["File Attachments"] = str(path)
    kept, how = remember(paper, project)
    if kept["File Attachments"] != str(path):  # the paper was listed with a PDF already: drop the copy just made
        if copied:
            path.unlink(missing_ok=True)
        return f"Already in My Library, with its PDF: {kept['Title']}"
    return f"{how.capitalize()}: {kept['Title']}" + ("" if has_text else " (scanned PDF: no text to read)")


def add_link(link, project=None):
    """Turn one DOI, arXiv id or web link into a listed paper (with its free PDF if there is one); return a message."""
    link = link.strip().strip("<>\"'")
    ident = ARXIV_ID.search(link)
    doi = core.DOI_IN_TEXT.search(urllib.parse.unquote(link))
    pdf_bytes = None
    try:
        known = next((make(m) for pattern, make in KNOWN_LINKS if (m := pattern.search(link))), None)
        if ident:
            paper, pdfs = by_arxiv(ident.group(1))
        elif doi:
            paper, pdfs = by_doi(core.bare_doi(doi.group(0)))
        elif known:
            paper, pdfs = by_doi("", known)
        elif re.match(r"(?i)https?://", link):
            data, kind, final = fetch(link, timeout=60, headers={"Accept": "text/html,application/pdf,*/*"},
                                      limit=MAX_PDF_BYTES)
            if data[:1024].lstrip().startswith(b"%PDF"):  # a direct link to a PDF
                scratch = added_dir() / ".incoming.pdf"
                added_dir().mkdir(parents=True, exist_ok=True)
                scratch.write_bytes(data)
                try:
                    paper, _ = from_pdf_file(scratch)
                finally:
                    scratch.unlink(missing_ok=True)
                paper["Url"] = paper["Url"] or link
                paper["Found Via"] = "added by link"
                pdf_bytes, pdfs = data, []
            else:
                page = data[:3_000_000].decode("utf-8", "replace")
                tags = {}
                for name, value in META.findall(page) + [(n, v) for v, n in META_REVERSED.findall(page)]:
                    tags.setdefault(name.lower(), value)
                found = core.DOI_IN_TEXT.search(tags.get("citation_doi", "") + " " + tags.get("dc.identifier", "")
                                                + " " + urllib.parse.unquote(final)) or core.DOI_IN_TEXT.search(page)
                arxiv = ARXIV_ID.search(final)
                if arxiv:
                    paper, pdfs = by_arxiv(arxiv.group(1))
                elif found:
                    paper, pdfs = by_doi(core.bare_doi(found.group(0)))
                elif tags.get("citation_title"):
                    paper = row(Title=tags["citation_title"], Url=link, **{"Found Via": "added by link",
                                "Publication Year": tags.get("citation_publication_date", "")[:4],
                                "Abstract Note": tags.get("citation_abstract") or tags.get("description", "")})
                    pdfs = []
                elif len(page) < 20000 and "<title" not in page.lower():  # a "checking your browser" page
                    raise SearchError("That site does not let programs read its pages. Paste the paper's DOI instead "
                                      "(it is printed on the paper's page).")
                else:
                    raise SearchError("No DOI or paper details were found on that page. Paste the paper's DOI instead.")
                pdfs = [tags.get("citation_pdf_url")] + pdfs
        else:
            raise SearchError("This is not a DOI, an arXiv id or a web link.")
    except urllib.error.HTTPError as err:
        raise SearchError(f"The site refused the request (HTTP {err.code}). Paste the paper's DOI instead, "
                          "or download the PDF yourself and add the file.")
    except (OSError, ValueError, ET.ParseError) as err:
        if isinstance(err, SearchError):
            raise
        raise SearchError(f"The link could not be opened ({getattr(err, 'reason', err)}). Check the internet connection.")
    pdf_bytes = pdf_bytes or download_pdf(pdfs)
    if pdf_bytes:
        paper["File Attachments"] = str(store_pdf(pdf_bytes, paper))
    kept, how = remember(paper, project)
    if kept.get("File Attachments"):
        note = ""
    elif any(pdfs):
        note = (" (a free PDF exists, but its site would not send it to a program: open the paper's page, "
                "download the PDF and add the file, for figures)")
    else:
        note = " (no free PDF: details and abstract only. Add the PDF file yourself for figures)"
    return f"{how.capitalize()}: {kept['Title']}{note}"


def add_links(text, project=None):
    """Add every link, DOI or arXiv id in a block of text; return [(link, worked, message)]."""
    looks_like = lambda word: re.match(r"(?i)https?://", word) or core.DOI_IN_TEXT.search(word) or ARXIV_ID.search(word)
    links = []
    for line in (text or "").splitlines():
        words = [w for w in re.split(r"[\s,;]+", line) if w]
        # several links on one line are taken one by one; anything else on a line is one entry
        links += words if words and all(looks_like(w) for w in words) else [line.strip()] if line.strip() else []
    links = list(dict.fromkeys(links))[:30]
    results = []
    for link in links:
        try:
            results.append((link, True, add_link(link, project)))
        except SearchError as err:
            results.append((link, False, str(err)))
    return results


# ---------- check ----------

def demo():
    assert zotero_name("Terry P. Hughes") == "Hughes, Terry P." and zotero_name("Hughes, T.") == "Hughes, T."
    assert unindex({"world": [1], "hello": [0, 2]}) == "hello world hello"
    assert ARXIV_ID.search("https://arxiv.org/abs/2407.05851v1").group(1) == "2407.05851"
    assert ARXIV_ID.search("10.48550/arXiv.2610.01119").group(1) == "2610.01119"
    a = row(Title="Gyroid absorbers", DOI="10.1/X", **{"Found Via": "OpenAlex"})
    b = row(Title="Gyroid Absorbers.", **{"Abstract Note": "longer abstract", "Found Via": "arXiv"})
    merged = merge_found([a, b])
    assert len(merged) == 1 and merged[0]["Found Via"] == "OpenAlex, arXiv" and merged[0]["Abstract Note"] == "longer abstract"
    terms = key_terms(["coral reef bleaching marine heatwave coral reef bleaching symbiotic algae",
                       "satellite sea surface temperature degree heating weeks satellite sea surface temperature"])
    assert any(" " in t for t in terms[0]) and "coral reef" in " ".join(terms[0]), terms
    xml = (b'<feed xmlns="http://www.w3.org/2005/Atom"><entry><id>http://arxiv.org/abs/2401.00001v2</id>'
           b'<title>A  title</title><summary>Text</summary><published>2024-01-01</published>'
           b'<author><name>Ada Lovelace</name></author></entry></feed>')
    (paper, pdf), = arxiv_rows(xml)
    assert paper["Title"] == "A title" and paper["Author"] == "Lovelace, Ada" and paper["DOI"] == "10.48550/arxiv.2401.00001"
    assert pdf == "https://arxiv.org/pdf/2401.00001" and paper["Publication Year"] == "2024"
    assert file_name({"Author": "Lovelace, Ada", "Publication Year": "2024", "Title": 'A: "b"/c?'}) == "Lovelace - 2024 - A b c.pdf"
    print("online demo ok")


if __name__ == "__main__":
    demo()
