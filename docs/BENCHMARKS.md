# Benchmarks

## LongMemEval-S answer accuracy

All 500 cleaned histories were used. Each history was imported into its own SQLite store. A neutral Haiku reader received the first five original conversations returned by MNO, or fewer if retrieval returned fewer. The official GPT-4o judge graded the answers. [Upstream benchmark](https://github.com/xiaowu0162/LongMemEval)

| Questions | Count | MNO, first reading | MNO, second reading |
| --- | ---: | ---: | ---: |
| All | 500 | 449 (89.8%) | 447 (89.4%) |
| Across several conversations | 133 | 112 (84.2%) | 111 (83.5%) |
| Temporal reasoning | 133 | 116 (87.2%) | 114 (85.7%) |
| Knowledge updates | 78 | 77 (98.7%) | 77 (98.7%) |
| Single conversation, user | 70 | 65 (92.9%) | 66 (94.3%) |
| Single conversation, assistant | 56 | 56 (100.0%) | 56 (100.0%) |
| Single conversation, preference | 30 | 23 (76.7%) | 23 (76.7%) |
| Abstention, overlapping subset | 30 | 29 (96.7%) | 29 (96.7%) |

Both readings used the same source ranking. Their model-response IDs are distinct within each question. Each reused an earlier reading only when the entire model request was identical. The preceding independent source selection yielded 448 of 500 (89.6%) and 447 of 500 (89.4%) correct. These runs share a benchmark used during development. They measure repeatability on that corpus.

The separate short-answer check looks for the reference words in the answer. MNO matched on 280 of 337 (83.1%) and 279 of 337 (82.8%) overall. On the 69 short temporal answers, MNO matched on 51 (73.9%) and 50 (72.5%).

### What reached the reader

| Source coverage | At least one required conversation at 5 | All required at 5 | At least one required at 10 | All required at 10 |
| --- | ---: | ---: | ---: | ---: |
| All 500, with optional selector and encoder | 499 (99.8%) | 481 (96.2%) | 499 (99.8%) | 490 (98.0%) |
| Same 500 before optional source selection, encoder enabled | 492 (98.4%) | 463 (92.6%) | 497 (99.4%) | 475 (95.0%) |
| 470 questions in the upstream retrieval population, with selector | 469 (99.8%) | 453 (96.4%) | 469 (99.8%) | 460 (97.9%) |

The optional source selector chose from original passages before the candidate limit. The store checked each nominated passage against its current source and exact quotation. On 64 of 500 questions (12.8%) the selector supplied no usable nominations and the native ranking carried through.

### Settings, dates and cost

The measured configuration used the local quantized BGE-small-en-v1.5 encoder, Haiku 5.5 at high effort for source selection and answers, and `gpt-4o-2024-08-06` for judging. The benchmark opted into skipping only conversations rejected by the existing content check. A flagged conversation was excluded in each of 29 of 500 histories (5.8%). The default import rejects the entire affected file. Ordinary installations load the encoder and model callback only when configured.

The benchmark supplied completed histories to retrieval and the selected full conversations to the reader. The source selector used the question clock to filter eligible passages. In 43 of 133 temporal questions (32.3%), at least one labeled supporting conversation was dated later than the question. These scores measure performance on the supplied corpus. A live as-of-date evaluation must restrict the reader to material available at the question date.

At measured Anthropic usage, one complete 500-question source selection plus one full reader pass cost approximately **$12.26–$12.27**. These figures exclude GPT-4o judging and local compute. Serving estimates count all reader inputs at their measured rates, including exact reuses across experiments.

## LoCoMo source retrieval

Ten histories supplied 1,986 questions. Four had no labeled source. Both versions were evaluated on the same 1,982 eligible questions with automatic profile selection, ANN candidate retrieval and no helper lanes. Each ran its native importer and retriever. This test scores the positions of labeled sources directly, without model calls. [LoCoMo dataset and evaluation](https://github.com/snap-research/locomo)

| Eligible metric | v0.3.0, matched run | v0.4.0, matched run | April development record |
| --- | ---: | ---: | ---: |
| Source recall at 1 | 0.2639 | 0.5969 | 0.6075 |
| Source recall at 5 | 0.5131 | 0.8582 | 0.8491 |
| Source recall at 10 | 0.6604 | 0.9339 | 0.9258 |
| Mean reciprocal rank | 0.3803 | 0.7119 | 0.7157 |
| Labeled source in store | 0.9894 | 1.0000 | 1.0000 |

Against the matched v0.3.0 baseline, top-five recall gained on 760 of the 1,986 paired questions (38.3%) and fell on 76 (3.8%). Top-ten recall gained on 579 (29.2%) and fell on 37 (1.9%). The current release led in each question category on aggregate top-five recall. April retained a 1.06-point advantage in top-one recall and a 0.0038 advantage in mean reciprocal rank. April's historical harness revision was not recorded. Question identities, eligibility and documented options match, but an exact reconstruction of that code is unavailable.

The release build reproduced all 1,986 top-ten source lists (100%) from the first qualification run. An intermediate build varied on 14 lists (0.7%) and retained the same measured source hits and reciprocal rank for every question. The paired audit digest in the release aggregate identifies the final run.

[LongMemEval reproduction guide](benchmarks/REPRODUCE_SOURCE_RECALL.md) · [Release qualification aggregate](benchmarks/results/source-recall-qualification-20261205.json)

## Historical April results

### April retrieval snapshot

| Benchmark | Scope | Cases | Key result |
| --- | --- | ---: | --- |
| LongMemEval-S | retrieval/source support | 500 | R@5 `0.9660`, R@10 `0.9760`, source in store `1.0000` |
| LoCoMo | retrieval/source support | 1,986 questions, 1,982 retrieval-eligible | eligible R@1 `0.6075`, R@5 `0.8491`, R@10 `0.9258`, MRR `0.7157` |

These runs were produced on April 8, 2026 from the dev evaluation harness, then reduced into public-safe aggregate summaries. Raw benchmark datasets, per-case outputs, local paths, questions, and source identifiers are intentionally not committed.

### LongMemEval-S

Run: `longmemeval_retrieval_full_auto_core_ranksprint_restore_20260408`

Public aggregate: [longmemeval-retrieval-summary-20260408.json](benchmarks/results/longmemeval-retrieval-summary-20260408.json)

| Metric | Value |
| --- | ---: |
| Cases | `500` |
| Source recall at 5 | `0.9660` |
| Source recall at 10 | `0.9760` |
| Source nDCG at 5 | `0.9067` |
| Source nDCG at 10 | `0.9038` |
| Gold source present in store | `1.0000` |
| Gold source shortlisted | `0.9800` |
| Misses at 5 | `17` (3.4% of 500 cases) |
| Misses with no gold source in store | `0` (0% of 17 misses) |

### LoCoMo

Run: `locomo_retrieval_full_auto_ann_source_support_20260408`

Public aggregate: [locomo-retrieval-summary-20260408.json](benchmarks/results/locomo-retrieval-summary-20260408.json)

The LoCoMo run includes 1,986 completed questions. Four had no gold source identifier, so the clearest comparison line is the retrieval-eligible subset.

| Metric | All questions | Retrieval-eligible |
| --- | ---: | ---: |
| Cases | `1,986` | `1,982` |
| Source recall at 1 | `0.6062` | `0.6075` |
| Source recall at 5 | `0.8474` | `0.8491` |
| Source recall at 10 | `0.9240` | `0.9258` |
| MRR | `0.7143` | `0.7157` |
| Gold source present in store | `0.9980` | `1.0000` |
| Gold source shortlisted | `0.9527` | `0.9546` |
