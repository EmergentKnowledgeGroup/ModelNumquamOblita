# Reproduce the LongMemEval-S source-recall evaluation

The runner imports each question's history into a fresh MNO SQLite store and exports one neutral reader request per question. You supply the dataset, local encoder and source responses. With a populated cache, all preparation runs offline. The public release includes aggregate results. To make a fresh source-selection draw, use the explicit provider option below.

## Inputs

Use Python 3.12+ from the release checkout. Install the optional encoder dependencies with `python -m pip install ".[source-encoder]"`. The archived-case replay of this runner used NumPy 2.4.4, ONNX Runtime 1.24.4 and tokenizers 0.22.2.

| Local input | Source |
| --- | --- |
| `data/longmemeval_s_cleaned.json` | Use the cleaned S split. The measured file's SHA-256 was `d6f21ea9d60a0d56f34a05b609c79c88a451d2ae03597821ea3d5a9678c3a442`. [LongMemEval dataset](https://huggingface.co/datasets/xiaowu0162/longmemeval-cleaned) |
| `encoder/model_quantized.onnx`, `encoder/tokenizer.json` | Download `onnx/model_quantized.onnx` and the root `tokenizer.json` from revision `ea104dacec62c0de699686887e3f920caeb4f3e3`. Place them side by side. The runner checks both hashes. [Pinned BGE-small-en-v1.5 export](https://huggingface.co/Xenova/bge-small-en-v1.5/tree/ea104dacec62c0de699686887e3f920caeb4f3e3) |

## Prepare the reader requests

With an existing source-v2 cache, run this from the release checkout. Use a new or empty output directory and a private working directory for all generated files. Append `--limit 1` for a first-case check.

```sh
python -m tools.run_longmemeval_source_recall --data-file data/longmemeval_s_cleaned.json --encoder-dir encoder --source-cache study/source --out-dir study/run
```

For **a fresh, paid source draw**, provide `ANTHROPIC_API_KEY` in the process environment and append `--anthropic-source` to that command. This sends uncached source packets, including the question and historical passages, to the Anthropic Messages API. The adapter posts the native request bytes with API version `2023-06-01`. The qualified source model is `claude-haiku-5-5` with adaptive thinking, high effort, structured output and 4,096 maximum output tokens. It joins response text blocks with a newline, strips surrounding whitespace and parses the resulting JSON as the source answer. A first-stage packet can nominate up to five handles. The engine requests a reduction when their combined count exceeds five.

For a different transport, append `--source-companion my_module:choose` and make that module importable. The callable accepts the detached native envelope. Forward the exact bytes from `engine.retrieval.source_reference_selector.encoded(envelope["request"])`. Return the decoded object, e.g. `{"picks":[]}` for an abstention. The supplied [Anthropic adapter](../../tools/run_longmemeval_source_recall.py) is a working implementation. A fresh source draw can yield different nominations and reader inputs.

The cache layout is `study/source/<question_id>/source-v2/handles/<first|reduce>/cache/<key>.json`. The key is the SHA-256 of the full envelope serialized by the engine's `encoded` function. Each file contains `{"key":"<key>","answer":{"picks":[...]}}`. The engine verifies handles against the current store. For the offline run, a missing packet stops preparation. A recorded invalid nomination retains the engine's native fallback. The preparation command uses one writer per cache. Successful source replies survive a failed run and can be reused with a new output directory.

The date parser interprets the supplied session and question times as UTC. The adapter replaces archive IDs with ordinal IDs, keeps role and content, and imports with `skip_unsafe_conversations=True`. The default auto-profile retriever runs at the original question time. The runner expands ranked atoms to distinct source conversations in first-occurrence order, then reads up to five complete originals from SQLite and checks each turn against the sanitized import. Source nominations use the held clock. Whole-session expansion can expose later-dated material to the reader. The runner reads gold session IDs for coverage only after retrieval. The official judge uses the reference answer.

Each file in `study/run/requests/` contains the exact UTF-8 Anthropic Messages request body. The accompanying `retrieval.jsonl` records source ranks, skipped conversation ordinals, source packet status and the SHA-256 of each reader request. For retrieval coverage, count rows where `all_gold_at_5` or `all_gold_at_10` is true and divide by the number of evaluated rows. The official answer-accuracy denominator for the full S split is 500.

## Run the neutral reader and official judge

For a **paid reader draw**, send each request file as its unmodified HTTP body. The pinned reader uses `claude-haiku-5-5`, high effort and 8,192 maximum output tokens. With `ANTHROPIC_API_KEY` in the environment, the following example sends all prepared requests. Save the snippet as `read_draw.py` in the checkout or run it where the installed `tools` package is available.

```python
import json
from pathlib import Path
import sys
from tools.run_longmemeval_source_recall import anthropic_text

run, draw = map(Path, sys.argv[1:])
rows = [json.loads(line) for line in (run / "retrieval.jsonl").read_text(encoding="utf-8").splitlines()]
draw.mkdir(parents=True, exist_ok=True)
with (draw / "predictions.jsonl").open("x", encoding="utf-8") as predictions:
    for row in rows:
        qid = row["question_id"]
        body = (run / "requests" / (qid + ".json")).read_bytes()
        text = anthropic_text(body)
        print(json.dumps({"question_id": qid, "hypothesis": text}), file=predictions, flush=True)
```

Run `python read_draw.py study/run study/draw-a`. For a second reader draw, repeat with `study/draw-b` and the same prepared requests. Each invocation sends its own paid reader calls. The example writes each completed prediction as it arrives. If interrupted, check the saved IDs and provider records before submitting any remaining calls.

The official evaluator uses the question, reference answer and prediction to construct its category-specific prompt, with separate handling for abstentions. For **paid grading**, provide `OPENAI_API_KEY`, install the evaluator dependencies (`openai`, `backoff`, `tqdm`, `numpy`), and run the following commands. The pinned evaluator maps `gpt-4o` to `gpt-4o-2024-08-06`, sends one user message with `n=1`, temperature 0 and a ten-token limit, and accepts a response containing `yes` after stripping and lowercasing. [Official evaluator at the measured revision](https://github.com/xiaowu0162/LongMemEval/blob/982fbd7045c9977e9119b5424cab0d7790d19413/src/evaluation/evaluate_qa.py)

```sh
git clone https://github.com/xiaowu0162/LongMemEval.git
git -C LongMemEval checkout --detach 982fbd7045c9977e9119b5424cab0d7790d19413
python LongMemEval/src/evaluation/evaluate_qa.py gpt-4o study/draw-a/predictions.jsonl data/longmemeval_s_cleaned.json
```

Repeat the judge command with the second draw's predictions. Check that each prediction file and its `.eval-results-gpt-4o` output contain one row for every expected question ID before comparing overall or category accuracy. Using another provider or model changes the experiment. Source selection, reader output and grading can vary across fresh calls.
