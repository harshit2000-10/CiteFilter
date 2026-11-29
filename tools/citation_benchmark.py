"""Measure how well CiteFilter finds the papers a real article cites.

    python tools/citation_benchmark.py build DATA_DIR     # once: fetch test articles and their candidates
    python tools/citation_benchmark.py score DATA_DIR     # compare the matching methods

Each test case is an open-access arXiv article. Its full text (minus the reference list) plays the draft.
The candidates are the papers it cites (the right answers) mixed with papers on the same topic, published
no later, that it does not cite (hard distractors), all with their OpenAlex title and abstract only - the
hardest setting, since the engine reads no PDF. "Cited" is a proxy for "relevant": some distractors are
relevant but uncited, which lowers every method's score equally.

Scores per method: AP (average precision over the whole ranking), R-prec (precision in the top R, R = number
of cited papers) and P@20. Higher is better; a random ranking scores about the share of cited papers.
"""
import json
import random
import re
import sys
import time
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import numpy as np

import online
import zotero_filter as core

TOPICS = ["microwave absorption metamaterial", "coral reef bleaching", "perovskite solar cell stability",
          "retrieval augmented language model", "medical image segmentation deep learning",
          "lithium ion battery cathode degradation", "graphene thermal transport", "exoplanet atmosphere spectroscopy"]
ARXIV_SOURCE = "S4306400194"


def openalex(path, **params):
    return online.fetch_json(online.openalex_url(path, **params), timeout=60)


def abstract_rows(ids):
    rows = []
    for i in range(0, len(ids), 50):
        part = "|".join(x.rsplit("/", 1)[-1] for x in ids[i:i + 50])
        data = openalex("works", filter=f"openalex_id:{part}", select="id,title,abstract_inverted_index,publication_year",
                        **{"per-page": 50})
        rows += [{"id": w["id"], "title": w.get("title") or "", "abstract": online.unindex(w.get("abstract_inverted_index"))}
                 for w in data["results"]]
        time.sleep(0.2)
    return [r for r in rows if r["title"] and len(r["abstract"].split()) >= 40]


def build(folder):
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    for topic in TOPICS:
        slug = re.sub(r"\W+", "_", topic)
        if (folder / f"{slug}.json").is_file():
            print("have", topic)
            continue
        found = openalex("works", search=topic, select="id,title,publication_year,referenced_works,locations",
                         filter=f"locations.source.id:{ARXIV_SOURCE},referenced_works_count:40-150,publication_year:2020-2025,type:article",
                         **{"per-page": 15})["results"]
        for seed in found:
            arxiv = next((m.group(1) for l in seed["locations"] if (m := online.ARXIV_ID.search(l.get("landing_page_url") or ""))), None)
            if not arxiv:
                continue
            pdf = online.download_pdf([f"https://arxiv.org/pdf/{arxiv}"])
            if not pdf:
                continue
            raw = folder / f"{slug}.pdf"
            raw.write_bytes(pdf)
            text = core.run_tool([core.tool("pdftotext"), "-enc", "UTF-8", str(raw), "-"])
            draft = folder / f"{slug}.txt"
            draft.write_text(text, encoding="utf-8")
            lines, refs = core.split_references(core.read_lines(draft))
            body = "\n".join(text for _, text in lines)
            if len(body.split()) < 2500 or not refs:
                continue  # too short, or the reference list could not be cut off
            draft.write_text(body, encoding="utf-8")
            cited = abstract_rows(seed["referenced_works"])
            if len(cited) < 20:
                continue
            known = {r["id"] for r in cited} | {seed["id"]}
            others = []
            for query in (seed["title"], topic):
                data = openalex("works", search=" ".join(re.findall(r"\w+", query)[:12]),
                                filter=f"publication_year:<{seed['publication_year'] + 1},has_abstract:true",
                                select="id,title,abstract_inverted_index", **{"per-page": 100})
                others += [{"id": w["id"], "title": w.get("title") or "", "abstract": online.unindex(w.get("abstract_inverted_index"))}
                           for w in data["results"] if w["id"] not in known]
                time.sleep(0.2)
            others = [r for r in {r["id"]: r for r in others}.values() if r["title"] and len(r["abstract"].split()) >= 40]
            random.Random(1).shuffle(others)
            others = others[:2 * len(cited)]
            case = {"topic": topic, "seed": seed["title"], "arxiv": arxiv, "draft": draft.name,
                    "candidates": [{**r, "cited": True} for r in cited] + [{**r, "cited": False} for r in others]}
            (folder / f"{slug}.json").write_text(json.dumps(case, indent=1), encoding="utf-8")
            print(f"{topic}: {seed['title'][:70]} - {len(cited)} cited, {len(others)} distractors", flush=True)
            break
        else:
            print("no usable article for", topic)


def metrics(scores, cited):
    order = np.argsort(-np.asarray(scores), kind="stable")
    hits = np.asarray(cited)[order]
    r = int(hits.sum())
    precision_at = np.cumsum(hits) / np.arange(1, len(hits) + 1)
    return {"AP": float((precision_at * hits).sum() / r), "R-prec": float(hits[:r].mean()), "P@20": float(hits[:20].mean())}


REFERENCE_LINE = re.compile(r"^\s*(\[\d+\]|\d{1,3}\.\s+[A-Z][\w'-]+,\s+[A-Z]\.|[A-Z][\w'-]+,\s+[A-Z]\.(\s?[A-Z]\.)*,)"
                            r"|\bet al\.?,?\s*\(?(19|20)\d\d|\b(doi|arXiv):|\b(19|20)\d\d[a-z]?\.\s")


def scrub(lines, candidates):
    """Drop reference-list lines that survived inside the text (appendix and supplementary lists), and any line
    printing a candidate's title: a real draft's body does not hold its references, and a printed title would
    hand word matching the answer. Applied alike to cited papers and distractors."""
    titles = [core.norm(c["title"])[:45] for c in candidates if len(core.norm(c["title"])) >= 25]
    kept = []
    for is_heading, text in lines:
        plain = core.norm(text)
        if REFERENCE_LINE.search(text) or any(t in plain for t in titles):
            continue
        kept.append((is_heading, text))
    return kept


def cases(folder):
    for case_file in sorted(Path(folder).glob("*.json")):
        case = json.loads(case_file.read_text(encoding="utf-8"))
        lines, _ = core.split_references(core.read_lines(Path(folder) / case["draft"]))
        lines = scrub(lines, case["candidates"])
        sections = [s for s in core.split_sections(lines) if not core.BACK_MATTER.match(s[0])]
        sections = [s for s in sections if len(s[1].split()) >= core.MIN_WORDS] or sections
        # titles broken over two lines escape scrub(): cut the title's words wherever they run on in the text
        patterns = [re.compile(r"\W+".join(map(re.escape, words[:8])), re.I)
                    for c in case["candidates"] if len(words := re.findall(r"\w+", c["title"])) >= 6]
        cleaned = []
        for heading, body in sections:
            for pattern in patterns:
                body = pattern.sub(" ", body)
            cleaned.append((heading, body))
        yield case, cleaned


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] not in ("build", "score"):
        raise SystemExit(__doc__)
    if sys.argv[1] == "build":
        build(sys.argv[2])
    else:
        import rerank
        rerank.benchmark(cases(sys.argv[2]), metrics)
