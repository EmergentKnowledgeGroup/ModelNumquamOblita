# MNO v0.4.0 · Source-backed recall

MNO now captures more source-backed details from imported conversations and can consider an original passage before it narrows the candidate list. This helps when a question needs details from several conversations. The optional selector returns passage identifiers. MNO verifies the source, quotation, role, date, offsets and active local owner before using a nomination in retrieval. Review and promotion continue through the existing local workflow.

## What users can enable

- The standard installation keeps retrieval local. Applications can opt into a CPU passage encoder by installing `modelnumquamoblita[source-encoder]` and setting `MNO_DENSE_MODEL` to a local folder containing `tokenizer.json` and `model_quantized.onnx`. The measured encoder was [this pinned BGE-small-en-v1.5 export](https://huggingface.co/Xenova/bge-small-en-v1.5/tree/ea104dacec62c0de699686887e3f920caeb4f3e3).
- An application can pass a callable as `source_reference_companion` to `MemoryRetriever`. The callable receives the question and eligible source passages and decides where to process them. Using an external model discloses that material to the selected provider. A local alternative is `MNO_SOURCE_REFERENCE_DIR`, pointing to the application's private source-v2 cache. An unavailable or invalid nomination leaves native ranking in control. See the [reproduction guide](benchmarks/REPRODUCE_SOURCE_RECALL.md).
- Imports reject a whole file when a conversation fails the existing safety check. An operator using the Python API can explicitly pass `skip_unsafe_conversations=True` to `run_sqlite_import_job` to omit flagged conversations, import the eligible remainder, and inspect the partial-import report and rejected ordinals. Skipped conversations are excluded from the store and evidence selection.

## Existing SQLite stores

An existing v0.3.0 database can be opened by v0.4.0. New imports retain literal source text for citation offsets. Existing callers of `fetch_raw_context_slice` receive the same public quote as in v0.3.0, including the separator between message parts. Callers applying source offsets can request `literal_source=True`. When the public and literal texts differ, the store saves the difference alongside the original. In a local SQLite microbenchmark, default quote reads took 61–64 microseconds versus 48–52 before this compatibility change. Literal reads took 50–55 microseconds versus 49–52.

Some older citations used positions measured after Windows line endings had been normalized. Reimporting that same archive over the existing store could move a citation. If MNO detects this conflict, it rolls back the import and explains how to import the original archive into a separate store. The original database remains usable. Keep an ordinary SQLite backup before updating an installation. To roll back, reinstall the prior wheel and restore the pre-upgrade backup if the newer version wrote new data.

## Benchmark and distribution

On the 500-question LongMemEval-S comparison, the model-assisted setup answered 449 and 447 correctly. The published HARNESS score was 399. The optional encoder and source model were enabled for this comparison. LoCoMo used the local ANN retrieval path and no model calls. See [benchmark methods, paired results and costs](BENCHMARKS.md).

The GitHub release provides the headless Python wheel, source archive and checksum manifest. Python 3.12 or newer is required. Desktop version metadata follows the Python runtime. Desktop binaries are distributed separately when available. [Distribution details](../DISTRIBUTION.md)
