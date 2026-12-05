# MNO v0.4.0 · Source-backed recall

MNO now captures more source-backed details from imported conversations and can consider an original passage before it narrows the candidate list. This helps when a question needs details from several conversations. The optional selector returns passage identifiers. MNO verifies the source, quotation, role, date, offsets and active local owner before using a nomination in retrieval. Review and promotion continue through the existing local workflow.

## What users can enable

- The standard installation keeps retrieval local. Applications can opt into a CPU passage encoder by installing `modelnumquamoblita[source-encoder]` and setting `MNO_DENSE_MODEL` to a local folder containing `tokenizer.json` and `model_quantized.onnx`. The measured encoder was [this pinned BGE-small-en-v1.5 export](https://huggingface.co/Xenova/bge-small-en-v1.5/tree/ea104dacec62c0de699686887e3f920caeb4f3e3).
- An application can pass a callable as `source_reference_companion` to `MemoryRetriever`. The callable receives the question and eligible source passages and decides where to process them. Using an external model discloses that material to the selected provider. A local alternative is `MNO_SOURCE_REFERENCE_DIR`, pointing to the private parent directory that contains `source-v2/`. The selector appends `source-v2/handles/` to that path. An unavailable or invalid nomination leaves native ranking in control. See the [reproduction guide](benchmarks/REPRODUCE_SOURCE_RECALL.md).
- Imports reject a whole file when a conversation fails the existing safety check. An operator using the Python API can explicitly pass `skip_unsafe_conversations=True` to `run_sqlite_import_job` to omit flagged conversations, import the eligible remainder, and inspect the partial-import report and rejected ordinals. A skipped conversation contributes no new turns or atoms. Existing records from earlier imports remain in the store. For a clean import that excludes flagged conversations throughout, use a new store.

With the local encoder enabled, a cold query can spend time encoding the archive. A long-lived host can call `retriever.prewarm(continuity_store=continuity)` after opening its store to pay that cost before the first query. Warm and cold retrieval consider the same passages. If the optional encoder cannot load, native retrieval remains available.

When an active memory and a withdrawn memory point to the same passage, the selector leaves that passage out of the callback. It checks the source again before sending each packet, including the final selection among passages.

For questions about dates, distinguish when a person reported something from when the event happened. “What did I say two days ago about rehearsal?” explicitly dates the report. “What did I say about the rehearsal two days ago?” can also date the rehearsal itself.

## Existing SQLite stores

An existing v0.3.0 database can be opened by v0.4.0. For JSON conversations, new imports retain literal message text for citation offsets. Text and Markdown adapters normalize line endings and parse the file into messages first. Their offsets refer to that imported message text. Existing callers of `fetch_raw_context_slice` receive the same public quote as in v0.3.0, including the separator between message parts. Callers applying source offsets can request `literal_source=True`. When the public and literal texts differ, the store saves the public text alongside the original. In a local SQLite microbenchmark, default quote reads took 61–64 microseconds versus 48–52 before this compatibility change. Literal reads took 50–55 microseconds versus 49–52.

MNO checks that a repeated source record preserves the passage at each existing citation. This also covers records repeated within one import. Some v0.3.0 citations used positions measured after Windows line endings had been normalized. If new text would move or replace a cited passage, MNO rolls back the import. The original database remains usable. To read the original archive with fresh offsets, import it into a separate store. Keep an ordinary SQLite backup before updating an installation. To roll back, reinstall the prior wheel and restore the pre-upgrade backup if the newer version wrote new data.

An older store may retain a citation and its normalized wording without the original message. During reimport MNO can check that wording at the stored coordinates. The original whitespace spelling is recoverable only from a retained original or the source archive.

Older mapping exports sometimes lack message IDs. On reimport, MNO checks the cited text against the stored message positions. If the same passage appears in several places, it protects each possible original position, including after a timestamp correction. Distinct new messages can still be appended. If the store cannot locate the original passage, the importer keeps the conservative citation check.

## Benchmark and distribution

On the 500-question LongMemEval-S comparison, the model-assisted setup answered 449 and 447 correctly. The published HARNESS score was 399. The optional encoder and source model were enabled for this comparison. LoCoMo used the local ANN retrieval path and no model calls. See [benchmark methods, paired results and costs](BENCHMARKS.md).

The GitHub release provides the headless Python wheel, source archive and checksum manifest. Python 3.12 or newer is required. Desktop version metadata follows the Python runtime. Desktop binaries are distributed separately when available. [Distribution details](../DISTRIBUTION.md)
