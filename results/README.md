# Results

Two kinds of results for CiteFilter 1.1.1:

1. **[Accuracy benchmark](#accuracy-benchmark)**: how well it finds the papers a real article cites, in 8 fields.
2. **[Example report](#example-report)**: one full run on a short draft about microwave absorbers, with the report it writes.

## Accuracy benchmark

### How it was measured

Each test case is an open-access arXiv article. Its full text, with the reference list cut off and lines that
look like references removed, plays the role of the draft. The candidate library mixes:

- **the papers the article really cites** (the right answers), and
- **twice as many papers on the same topic that it does not cite** (distractors), from OpenAlex.

CiteFilter ranks every candidate by its best match to any section of the draft, using the title and abstract.
A good ranking puts the cited papers on top. Three measures, each from 0 to 1 (higher is better):

| Measure | Meaning |
|---|---|
| **AP** (average precision) | How high the cited papers sit in the whole ranking. The main measure. |
| **R-prec** | Of the top *R* papers (R = number of cited papers), the share that are cited. |
| **P@20** | Of the top 20 papers, the share that are cited. What a user looking at the first screen sees. |

Picking at random scores about 0.33 on every measure, because a third of the candidates are cited.

The benchmark can be rebuilt and re-run with [`tools/citation_benchmark.py`](../tools/citation_benchmark.py).

### Overall (mean of 8 articles)

| Method | AP | R-prec | P@20 |
|---|---|---|---|
| Word overlap only | **0.610** | **0.548** | 0.675 |
| Local model (SPECTER2) only | 0.406 | 0.348 | 0.419 |
| Words 50% + local model 50% (version 1.0) | 0.514 | 0.478 | 0.569 |
| **Words 85% + local model 15% (shipped in 1.1)** | 0.589 | 0.537 | **0.694** |
| Best reranker blend (ms-marco-MiniLM-L-6-v2, 15%) | 0.593 | 0.531 | **0.694** |
| Rerankers alone (3 models tested) | 0.46 to 0.50 | 0.42 to 0.46 | 0.44 to 0.51 |

What this shows:

- **Word overlap is the strongest single signal** for finding cited papers, because citing papers share their
  specific terms.
- **The local model helps most on the first page:** at 15% it gives the best P@20 (0.694), at a small cost in AP.
  At 50% (version 1.0) it hurt every measure, which is why 1.1 lowered it.
- **Rerankers were not worth shipping:** three cross-encoder rerankers (ms-marco-MiniLM-L-6-v2,
  mxbai-rerank-xsmall-v1, bge-reranker-base) ranked worse alone. Lightly blended, the best one only tied the
  shipped setting while making runs much slower (3 to 12 paper-section pairs a second on a CPU).

### Per article (shipped setting: words 85% + local model 15%)

| Field | Article (arXiv) | Cited / candidates | Words AP | Local model AP | **Shipped AP** | R-prec | P@20 |
|---|---|---|---|---|---|---|---|
| Coral reefs | [2309.12804](https://arxiv.org/abs/2309.12804) | 37 / 111 | 0.44 | 0.28 | **0.39** | 0.41 | 0.40 |
| Exoplanet atmospheres | [2503.03931](https://arxiv.org/abs/2503.03931) | 45 / 135 | 0.72 | 0.33 | **0.65** | 0.51 | 0.80 |
| Graphene thermal transport | [2108.08409](https://arxiv.org/abs/2108.08409) | 84 / 252 | 0.68 | 0.56 | **0.69** | 0.63 | 0.80 |
| Lithium-ion battery degradation | [2112.02037](https://arxiv.org/abs/2112.02037) | 33 / 99 | 0.63 | 0.39 | **0.60** | 0.61 | 0.70 |
| Medical image segmentation | [2012.04885](https://arxiv.org/abs/2012.04885) | 23 / 69 | 0.53 | 0.33 | **0.47** | 0.48 | 0.45 |
| Microwave and acoustic absorbers | [2203.07036](https://arxiv.org/abs/2203.07036) | 111 / 290 | 0.60 | 0.50 | **0.59** | 0.51 | 0.90 |
| Perovskite solar cells | [2403.16988](https://arxiv.org/abs/2403.16988) | 48 / 144 | 0.70 | 0.40 | **0.71** | 0.62 | 0.75 |
| Retrieval-augmented language models | [2302.00083](https://arxiv.org/abs/2302.00083) | 42 / 126 | 0.59 | 0.46 | **0.61** | 0.52 | 0.75 |

### Figures

Here the right section for a figure is the first section of the article that refers to it ("Fig. 3"). Only the
caption is used, so the article's own words about the figure do not give the answer away.

| Method | Right section ranked first | Mean reciprocal rank |
|---|---|---|
| **Word overlap (shipped)** | **79%** (54 of 68 figures) | **0.878** |
| Reranker (ms-marco-MiniLM-L-6-v2) | 53% | 0.682 |

68 figures from 7 of the articles (the graphene article gave no figures that could be matched to a section).

### Limits

- The "draft" is a finished article, which uses its sources more closely than an early draft would.
- Distractors are on the same topic, so many of them would be reasonable to cite too. The scores are a
  lower bound on usefulness, not a measure of how many suggestions are wrong.
- Candidates are judged on title and abstract here. In real use CiteFilter also reads each PDF's introduction.

## Example report

A full CiteFilter run, so you can see what it writes without installing it.

- **Draft:** [`example_draft.docx`](example/example_draft.docx), a short article on thin broadband microwave
  absorbers (5 sections) written for this example.
- **Library:** [`library.csv`](example/library.csv), 15 arXiv papers: 12 on absorbers and metamaterials, and
  3 deliberately off-topic (two on batteries, one on radar mapping) to show that unrelated papers sink.
- **Settings:** local model on, 2 figures per section, no AI, no internet search.

**Open the report:** download [`report.html`](example/report.html) and open it in a browser. GitHub shows HTML
files as code, and the figure images sit next to it in the same folder.

<p align="center"><img src="example/report_preview.jpg" alt="Top of the example report: suggested papers and figures for the Introduction" width="760"></p>

### What it found

| Rank | Paper | Match | Best section |
|---|---|---|---|
| 1 | Sum Rule Bounds Beyond Rozanov Criterion in Linear and Time-Invariant Thin Absorbers | 99%, strong | Thickness-bandwidth limit |
| 2 | Beyond the Rozanov Bound on Electromagnetic Absorption via Periodic Temporal Modulations | 92%, strong | Thickness-bandwidth limit |
| 3 | Inverse design of ultrathin metamaterial absorber | 64%, strong | Introduction |
| 4 to 9 | Six absorber design papers (Dallenbach, surrogate model, Fano, honeycomb, multi-octave, spiral) | 40 to 55%, possible | their matching sections |
| 10 to 12 | Three more absorber papers | 31 to 40%, weak | |
| 13 to 15 | The three off-topic papers (radar mapping, two battery papers) | 8 to 17%, weak | |

The two papers on the Rozanov thickness-bandwidth bound land on the section about that bound, and the three
off-topic papers rank last. All 15 PDFs were read (abstract and introduction for 14, opening pages for 1), and
83 figure captions were found; 8 figures were suggested and cropped.

### Files

| File | What it is |
|---|---|
| [`report.html`](example/report.html) | The report: papers and figures per section of the draft, with permission help |
| `figure1.png` to `figure8.png` | The suggested figures, cropped from the PDFs |
| [`papers.csv`](example/papers.csv) | Every paper with its match %, best section, licence and local-model score |
| [`references.bib`](example/references.bib), [`references.ris`](example/references.ris) | The strong and possible matches, ready to import into Zotero |
| [`example_draft.docx`](example/example_draft.docx), [`library.csv`](example/library.csv) | The inputs (the PDFs are not included: get them from arXiv below) |

Changed for publishing: author email addresses that CiteFilter read from the PDFs were removed (in the report the
draft permission emails say "author's email, hidden"), and links to the local PDFs now point to arxiv.org.

**Note on the licence tags:** the report tags some figures "needs permission". CiteFilter looks the licence up
on OpenAlex, which for those papers describes the journal version. The arXiv versions used here are all
CC BY 4.0, checked on each paper's arXiv page before its PDF was used. Always check the licence of the version
you actually reuse.

### Papers in the example library

All are CC BY 4.0 on arXiv. The figures in `results/example/` are cropped from these papers and are shared
under that licence, with credit to their authors.

| arXiv | Title | Authors | Year | Licence |
|---|---|---|---|---|
| [2504.14901](https://arxiv.org/abs/2504.14901) | Inverse design of ultrathin metamaterial absorber | Jang et al. | 2025 | CC BY 4.0 |
| [2007.02348](https://arxiv.org/abs/2007.02348) | Reconfigurable honeycomb metamaterial absorber having incident angular stability | Shabanpour et al. | 2020 | CC BY 4.0 |
| [1904.03381](https://arxiv.org/abs/1904.03381) | A simple metamaterial absorber associated with Fano-like resonance | Kumar and Ramakrishna | 2019 | CC BY 4.0 |
| [2302.02439](https://arxiv.org/abs/2302.02439) | Thin flexible multi-octave metamaterial absorber for millimetre wavelengths | Pisano et al. | 2023 | CC BY 4.0 |
| [2411.00077](https://arxiv.org/abs/2411.00077) | Seven-octave ultrabroadband metamaterial absorbers via Q-weighted mode density modulation | Wang et al. | 2024 | CC BY 4.0 |
| [2405.03691](https://arxiv.org/abs/2405.03691) | Tunable Metamaterial Absorber Based on Archimedean Spiral-Shaped Structure | Radak and Mirzanejad | 2024 | CC BY 4.0 |
| [2401.03421](https://arxiv.org/abs/2401.03421) | Double tunable metamaterial perfect absorber | Radak and Mirzanejhad | 2024 | CC BY 4.0 |
| [2108.09377](https://arxiv.org/abs/2108.09377) | Genetic-algorithm-aided ultra-broadband perfect absorbers using plasmonic metamaterials | Mayer et al. | 2021 | CC BY 4.0 |
| [2305.13295](https://arxiv.org/abs/2305.13295) | Optimal Design of Dallenbach Absorbers Under Broadband Broad-Angle Illumination | Firestein et al. | 2023 | CC BY 4.0 |
| [2210.06949](https://arxiv.org/abs/2210.06949) | Sum Rule Bounds Beyond Rozanov Criterion in Linear and Time-Invariant Thin Absorbers | Firestein et al. | 2022 | CC BY 4.0 |
| [2305.07235](https://arxiv.org/abs/2305.07235) | Beyond the Rozanov Bound on Electromagnetic Absorption via Periodic Temporal Modulations | Hayran and Monticone | 2023 | CC BY 4.0 |
| [2505.09251](https://arxiv.org/abs/2505.09251) | A Surrogate Model for the Forward Design of Multi-layered Metasurface-based Radar Absorbing Structures | Joy et al. | 2025 | CC BY 4.0 |
| [2201.02891](https://arxiv.org/abs/2201.02891) | "Knees" in lithium-ion battery aging trajectories | Attia et al. | 2022 | CC BY 4.0 |
| [2203.16091](https://arxiv.org/abs/2203.16091) | A Continuum of Physics-Based Lithium-Ion Battery Models Reviewed | Planella et al. | 2022 | CC BY 4.0 |
| [1911.00398](https://arxiv.org/abs/1911.00398) | See Through Smoke: Robust Indoor Mapping with Low-cost mmWave Radar | Lu et al. | 2019 | CC BY 4.0 |
