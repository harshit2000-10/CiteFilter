"""Second opinion on the top matches: a cross-encoder reranker reads a passage of the draft and a paper's
title and abstract together, and says how well the paper supports that passage.

The first pass (word overlap plus the SPECTER3-base local model) compares two separately made summaries, which is
fast enough for a whole library. The reranker reads both texts at once, which is slower but sharper, so it only
re-checks each section's best candidates (TOP_K). Its verdict is blended with the first pass. The same model
re-checks figure captions (with the sentences that discuss each figure) against each section.

Runs on this computer, from a model placed in models/reranker; nothing is sent anywhere. Its scores are
cached in Documents/CiteFilter/Library/model_cache.db like the local model's, so a repeat run is quick.

NOT SHIPPED, on the evidence of tools/citation_benchmark.py (8 open-access articles from 8 fields, the papers
each cites against twice as many same-topic papers it does not cite, judged on abstracts): word matching
alone ranked best (AP 0.610); ms-marco-MiniLM-L-6-v2, mxbai-rerank-xsmall-v1 and bge-reranker-base all ranked
lower alone (0.46-0.50) and, at best, tied words when lightly blended (0.593 at WEIGHT 0.15). On figures (each
article's own captions against its own sections) words put the right section first for 79% of figures, the
reranker for 53%. So the app ships without models/reranker, and this module stays off; copy a cross-encoder
there (config.json at its top) to try it, and re-run the benchmark before turning it on for everyone.
"""
import contextlib
import hashlib
import sqlite3
import time

import numpy as np

import zotero_filter as core

MODEL_DIR = core.APP_DIR / "models" / "reranker"
CHUNK_WORDS, CHUNK_STEP = 180, 150  # the reranker reads ~512 tokens: a passage of the section plus the abstract
TOP_K = 25  # candidates per section re-checked
DOC_WORDS = 250  # of the introduction, for a paper with no abstract
FIG_TOP = 12  # figure candidates per section re-checked (from papers that suit the section)
CHUNKS_PER_PAIR = 2  # the passages of a section closest to the paper, each read with it
WEIGHT = 0.15  # share of the reranker in the blended score (the rest is the first pass): best on the benchmark
# reranker probability (sigmoid of its score) shown as 0% / 100%; set from the benchmark like SEMANTIC_FLOOR/FULL
FLOOR, FULL = 0.02, 0.9
CACHE_TAG = "reranker-v1"


def available():
    return (MODEL_DIR / "config.json").is_file()


def load(model_dir=MODEL_DIR):
    """Return score([(query, doc)]) -> logits, or None if the model or its libraries are missing."""
    try:
        import torch
        import transformers

        transformers.logging.set_verbosity_error()
        tokenizer = transformers.AutoTokenizer.from_pretrained(str(model_dir))
        model = transformers.AutoModelForSequenceClassification.from_pretrained(str(model_dir)).eval()
        torch.set_num_threads(max(1, torch.get_num_threads()))
    except Exception as err:  # lite edition, damaged files, version clash
        print(f"Reranker unavailable ({type(err).__name__}: {err}). Keeping the first-pass ratings.")
        return None
    tag = CACHE_TAG + ":" + str(model_dir).replace("\\", "/").rsplit("/", 1)[-1]

    def read(pairs, on_batch=None):
        out = []
        with torch.no_grad():
            for i in range(0, len(pairs), 16):
                part = pairs[i:i + 16]
                batch = tokenizer([q for q, _ in part], [d for _, d in part], padding=True, truncation="longest_first",
                                  max_length=512, return_tensors="pt")
                logits = model(**batch).logits
                out += (logits[:, 0] if logits.shape[1] == 1 else logits[:, -1]).float().tolist()
                if on_batch:
                    on_batch(len(part))
        return out

    def score(pairs, on_batch=None):
        return cached_scores(tag, pairs, read, on_batch)

    return score


def cached_scores(tag, pairs, read, on_batch=None):
    hashes = [hashlib.sha1(f"{tag}\x00{q}\x00{d}".encode("utf-8", "replace")).hexdigest() for q, d in pairs]
    found, db = {}, None
    try:
        core.model_cache().parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(core.model_cache(), timeout=15)
        db.execute("CREATE TABLE IF NOT EXISTS scores(hash TEXT PRIMARY KEY, value REAL)")
        wanted = list(dict.fromkeys(hashes))
        for i in range(0, len(wanted), 500):
            part = wanted[i:i + 500]
            found.update(db.execute(f"SELECT hash, value FROM scores WHERE hash IN ({','.join('?' * len(part))})", part))
    except sqlite3.Error:
        db = None
    first = {h: i for i, h in reversed(list(enumerate(hashes)))}
    missing = [i for h, i in first.items() if h not in found]
    if on_batch and len(pairs) > len(missing):
        on_batch(len(pairs) - len(missing))
    if missing:
        for i, value in zip(missing, read([pairs[i] for i in missing], on_batch)):
            found[hashes[i]] = value
        if db:
            with contextlib.suppress(sqlite3.Error):
                db.executemany("INSERT OR REPLACE INTO scores VALUES(?, ?)", [(hashes[i], found[hashes[i]]) for i in missing])
                db.commit()
    if db:
        db.close()
    return np.array([found[h] for h in hashes], dtype=float)


def to_fraction(logits):
    """Reranker logits -> 0..1 on the same footing as the first-pass match %."""
    prob = 1 / (1 + np.exp(-np.asarray(logits, dtype=float)))
    return np.clip((prob - FLOOR) / (FULL - FLOOR), 0, 1)


def chunks(sections):
    """Sections cut into passages the reranker can read with an abstract: ([(heading, text)], [section index])."""
    out, owner = [], []
    for j, (heading, body) in enumerate(sections):
        words = body.split()
        for i in range(0, max(len(words) - CHUNK_STEP // 3, 1), CHUNK_STEP):
            out.append((heading, " ".join(words[i:i + CHUNK_WORDS])))
            owner.append(j)
    return out, np.array(owner)


def closeness(passages, docs, embed=None):
    """How close each passage is to each doc, (docs, passages): the local model's cosine, else word overlap."""
    if embed is not None:
        return embed(docs) @ embed(passages, query=True).T
    return core.similarity([t for _, t in passages], [f"{t}. {a}" for t, a in docs])


def rerank_matrix(score, sections, docs, first, embed=None, top_k=TOP_K, on_batch=None, best=None):
    """Reranker fraction for the top_k docs of each section by the first pass, NaN elsewhere: shape (docs, sections).

    docs are (title, text) pairs; first is the first-pass score, (docs, sections); a doc whose first-pass score
    is -inf for a section is never checked there. best, if a dict, gets the passage that matched each (doc,
    section) best, to show the user where in the draft it fits.
    """
    passages, owner = chunks(sections)
    near = closeness(passages, docs, embed)
    jobs, pairs = [], []
    for j in range(len(sections)):
        mine = np.flatnonzero(owner == j)
        for i in np.argsort(-first[:, j], kind="stable")[:top_k]:
            if not np.isfinite(first[i, j]):
                continue
            for c in mine[np.argsort(-near[i, mine], kind="stable")[:CHUNKS_PER_PAIR]]:
                heading, text = passages[c]
                title, abstract = docs[i]
                jobs.append((i, j, c))
                pairs.append((f"{heading}: {text}", f"{title}. {abstract}"))
    out = np.full(first.shape, np.nan)
    if not pairs:
        return out
    fractions = to_fraction(score(pairs, on_batch))
    for (i, j, c), value in zip(jobs, fractions):
        if np.isnan(out[i, j]) or value > out[i, j]:
            out[i, j] = value
            if best is not None:
                best[i, j] = passages[c][1]
    return out


def blend(first, reranked, weight=WEIGHT):
    """First pass and reranker together; a paper the reranker did not re-check keeps its first-pass score
    (scoring it 0 instead did worse on the benchmark)."""
    return np.where(np.isnan(reranked), first, (1 - weight) * first + weight * np.nan_to_num(reranked))


# ---------- benchmark (tools/citation_benchmark.py) ----------

def benchmark(cases, metrics, models=None):
    """Compare word matching, the local model and each reranker on real articles and the papers they cite."""
    import itertools
    from pathlib import Path

    models = models or [MODEL_DIR]
    global FLOOR, FULL
    FLOOR, FULL = 0.0, 1.0  # rank on the plain probability: clipping would tie the ends
    embed = core.load_specter()
    loaded = {Path(m).name: load(m) for m in models}
    table, timing = {}, {}
    for case, sections in cases:
        docs = [(c["title"], c["abstract"]) for c in case["candidates"]]
        cited = [c["cited"] for c in case["candidates"]]
        bodies = [b for _, b in sections]
        words = np.clip(core.similarity(bodies, [f"{t} {a}" for t, a in docs]) / core.WORD_FULL, 0, 1)
        meaning = core.semantic_similarity(embed, sections, docs)
        first = (1 - core.MEANING_WEIGHT) * words + core.MEANING_WEIGHT * meaning
        runs = {"words": words, "meaning (SPECTER3-base)": meaning, "words+meaning (now)": first}
        for name, score in loaded.items():
            started, n = time.time(), [0]
            rr = rerank_matrix(score, sections, docs, first, embed, on_batch=lambda k: n.__setitem__(0, n[0] + k))
            timing.setdefault(name, []).append((n[0], time.time() - started))
            runs[f"{name} alone"] = np.where(np.isnan(rr), -1 + first, rr)
            for w in (0.3, 0.5, 0.7):
                runs[f"{name} blend {w}"] = blend(first, rr, w)
        print(f"\n{case['topic']}  ({len(sections)} sections, {sum(cited)} cited of {len(cited)})")
        for name, m in runs.items():
            result = metrics(m.max(axis=1), cited)
            table.setdefault(name, []).append(result)
            print(f"  {name:34s} " + "  ".join(f"{k} {v:.3f}" for k, v in result.items()))
    print("\nMEAN over", len(next(iter(table.values()))), "articles")
    for name, rows in table.items():
        print(f"  {name:34s} " + "  ".join(f"{k} {np.mean([r[k] for r in rows]):.3f}" for k in rows[0]))
    for name, runs in timing.items():
        pairs, secs = map(sum, zip(*runs))
        print(f"  {name}: {pairs} pairs in {secs:.0f} s ({pairs / max(secs, 1e-9):.1f} pairs/s)")
    return table


def benchmark_figures(cases, model_dir=MODEL_DIR, pdfs=None):
    """Each article's own figures against its own sections: the right section for a figure is the first one
    that refers to it ("Fig. 3"). Captions only, so the draft's own words about the figure do not give it away.
    Prints how often the right section ranks the figure first (top-1) and the mean reciprocal rank."""
    import re

    score = load(model_dir)
    embed = core.load_specter()
    rows = {"words": [], "reranker": []}
    for case, sections in cases:
        text = core.pdf_text(pdfs / case["draft"].replace(".txt", ".pdf"))
        captions = core.find_captions(text)
        truth = []
        for fig_no, _, caption in captions:
            cue = re.compile(rf"\b(?:Fig(?:ure)?s?\.?)\s*{re.escape(fig_no)}(?![\d.]\d)(?!\s*[:|])", re.I)
            home = next((j for j, (_, body) in enumerate(sections) if cue.search(body)), None)
            if home is not None:
                truth.append((caption, home))
        if len(truth) < 3:
            continue
        figs = [(f"Figure", c) for c, _ in truth]
        words = core.similarity([b for _, b in sections], [c for c, _ in truth])  # (figs, sections)
        checked = rerank_matrix(score, sections, figs, np.zeros((len(figs), len(sections))), embed, top_k=len(figs))
        for name, m in (("words", words), ("reranker", np.nan_to_num(checked, nan=-1))):
            for f, (_, home) in enumerate(truth):  # rank of the right section among all sections, for this figure
                rank = 1 + int((m[f] > m[f, home]).sum())
                rows[name].append(1 / rank)
        print(f"{case['topic'][:40]:40s} {len(truth)} figures, {len(sections)} sections: "
              + "  ".join(f"{n} top-1 {np.mean([r == 1 for r in rows[n][-len(truth):]]):.2f}" for n in rows))
    for name, rr in rows.items():
        print(f"  {name:10s} top-1 {np.mean([r == 1 for r in rr]):.3f}   MRR {np.mean(rr):.3f}   ({len(rr)} figures)")
