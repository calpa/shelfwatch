# What mock mode replays

Recorded once, by hand, on 2026-11-28 (04:55 to 04:58 UTC) with
`scripts/record_fixtures.py`, from the real sources that `profile.example.toml`
names. Mock mode opens no connection: the agent asks the same URLs, and this
folder answers. `mocknet.json` says which URL answers with which file, when it
was recorded, and the bytes and SHA-256 of each.

| File | Bytes | Taken from | Under |
| --- | --- | --- | --- |
| `recorded/arxiv.xml` | 12,212 | `https://export.arxiv.org/api/query?...`, the profile's query, newest first | arXiv API metadata, as served |
| `recorded/pdf-2611.34278v1.pdf` | 543,111 | `https://arxiv.org/pdf/2611.34278v1` | [CC BY 4.0](https://creativecommons.org/licenses/by/4.0) |
| `recorded/pdf-2611.34188v1.pdf` | 463,997 | `https://arxiv.org/pdf/2611.34188v1` | [CC BY 4.0](https://creativecommons.org/licenses/by/4.0) |
| `recorded/pdf-2611.32958v1.pdf` | 955,988 | `https://arxiv.org/pdf/2611.32958v1` | [CC BY 4.0](https://creativecommons.org/licenses/by/4.0) |
| `recorded/pdf-2611.32957v1.pdf` | 161,216 | `https://arxiv.org/pdf/2611.32957v1` | [CC BY 4.0](https://creativecommons.org/licenses/by/4.0) |
| `recorded/pdf-2611.32199v1.pdf` | 1,441,538 | `https://arxiv.org/pdf/2611.32199v1` | [CC BY 4.0](https://creativecommons.org/licenses/by/4.0) |
| `recorded/feed-nist-news.xml` | 9,217 | `https://www.nist.gov/news-events/news/rss.xml`, cut to its newest 15 of 40 items | NIST, a US government work |
| `recorded/page-stala-2027.html` | 31,437 | `https://stala-workshop.github.io/`, as served that day | the page of the STALA 2027 organisers |

The five papers, as the arXiv API lists them:

- Latent-in-the-Middle: On the Security of Cross-Model Latent Communication in Multi-Agent Systems (Manit Baser, Vyoman Jain, Rachel Yeo Hui Min et al.), arXiv:2611.34278
- MINE: A Training-Free Defense against Indirect Prompt Injection via Mutual Information and Embedding Variance (Truong Phan, Ngoc-Quan Pham, Dat Quoc Nguyen), arXiv:2611.34188
- Attestation is All You Need: Toward a Zero-Trust Architecture for HPC AI Agents (Jie Li, Chenxu Niu, Tongyang Wang et al.), arXiv:2611.32958
- "I Do Intend to Deliver": Will LLMs Run a Marketplace Advance-Fee Scam? (Megan Squire), arXiv:2611.32957
- Steerable by Design: Conditional Pretraining for Robust Control of Language Models (Henry Castillo, Yanchen Liu, Claudio Mayrink Verdun et al.), arXiv:2611.32199

## What was left out, and why

The arXiv API answered 10 entries. 5 were kept. An entry is kept only when its
abstract page states a Creative Commons Attribution or ShareAlike license and
its PDF is under 2 MB. The other 5 are under arXiv's non-exclusive license or
under CC BY-NC-ND, which do not allow redistributing the PDF, so neither their
PDF nor their entry is here. `mocknet.json` records the counts.

A recording is a snapshot. In live mode the same profile asks the real sources
and gets whatever they answer today.
