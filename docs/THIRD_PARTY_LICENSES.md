# Third-Party Licenses

SlopTotal is licensed under the MIT License. Some dependencies have different licenses:

## Model weights

SlopTotal does not ship model weights. On first start each engine downloads its
model from Hugging Face, at the exact commit pinned in `MODEL_REVISIONS` in
[`app/config.py`](../app/config.py), and that copy is used under the model's own
licence, not SlopTotal's. SlopTotal runs every model unmodified. Licences as
published on each model's Hugging Face page, checked on 2026-12-08:

| Engine | Model | Licence |
|---|---|---|
| Desklib DeBERTa | [`desklib/ai-text-detector-v1.01`](https://huggingface.co/desklib/ai-text-detector-v1.01) | MIT |
| Fakespot | [`fakespot-ai/roberta-base-ai-text-detection-v1`](https://huggingface.co/fakespot-ai/roberta-base-ai-text-detection-v1) | Apache-2.0 |
| SuperAnnotate | [`SuperAnnotate/ai-detector-low-fpr`](https://huggingface.co/SuperAnnotate/ai-detector-low-fpr) | SuperAnnotate AI Public License 1.0 (see below) |
| SuperAnnotate (config and tokenizer) | [`FacebookAI/roberta-large`](https://huggingface.co/FacebookAI/roberta-large) | MIT |
| ReMoDetect | [`hyunseoki/ReMoDetect-deberta`](https://huggingface.co/hyunseoki/ReMoDetect-deberta) | **None published** (see below) |
| ChatGPT Detector | [`Hello-SimpleAI/chatgpt-detector-roberta`](https://huggingface.co/Hello-SimpleAI/chatgpt-detector-roberta) | **None published** (see below) |
| TMR Detector | [`Oxidane/tmr-ai-text-detector`](https://huggingface.co/Oxidane/tmr-ai-text-detector) | MIT |
| E5-Small | [`MayZhou/e5-small-lora-ai-generated-detector`](https://huggingface.co/MayZhou/e5-small-lora-ai-generated-detector) | MIT |
| BERT-tiny RAID | [`ShantanuT01/BERT-tiny-RAID`](https://huggingface.co/ShantanuT01/BERT-tiny-RAID) | MIT |
| OpenAI Detector | [`openai-community/roberta-base-openai-detector`](https://huggingface.co/openai-community/roberta-base-openai-detector) | MIT |
| Perplexity, Binoculars, Fast-DetectGPT, GLTR, Log-Rank, DivEye, Burstiness | [`openai-community/gpt2-medium`](https://huggingface.co/openai-community/gpt2-medium) | MIT |
| Chinese Detector | [`Mike0307/ai-text-detector-zh-en`](https://huggingface.co/Mike0307/ai-text-detector-zh-en) | MIT |
| Cross-Perplexity, Binoculars | [`distilbert/distilgpt2`](https://huggingface.co/distilbert/distilgpt2) | Apache-2.0 |

### SuperAnnotate AI Public License (SAIPL) 1.0

[Full text](https://huggingface.co/SuperAnnotate/ai-detector-low-fpr/blob/main/LICENSE).
It allows commercial use and is modelled on the GNU AGPL:

- Whoever makes the model, or a modified version, available to users over a
  network must give those users access to the source code of the model and of
  any modifications (sections 2 and 5). Commercial use carries the same duty
  (section 3).
- Modified versions and derivative works of the model must stay under SAIPL or
  a compatible licence with the same source-availability conditions (section 4).
- Credit SuperAnnotate AI, link the licence and say whether the model was
  changed (section 6).

SlopTotal does not modify the model; it downloads the published weights and
runs them as they are, and each report links SuperAnnotate's model page. If you
serve SlopTotal to other people and change this model (fine-tune it, prune it,
convert it), you take on the source-availability duty for your version. To run
without it, set the engine's weight to 0 and remove it from `_engines` in
`app/analyzer.py`, then refit the calibration.

### ReMoDetect and ChatGPT Detector: no licence published

Neither `hyunseoki/ReMoDetect-deberta` nor `Hello-SimpleAI/chatgpt-detector-roberta`
declares a licence on Hugging Face, and neither do their source repositories
([hyunseoklee-ai/ReMoDetect](https://github.com/hyunseoklee-ai/ReMoDetect),
[Hello-SimpleAI/chatgpt-comparison-detection](https://github.com/Hello-SimpleAI/chatgpt-comparison-detection);
GitHub reports no licence for either). Without a licence, the default is that
the authors keep all rights; the permissive licence of ReMoDetect's base model
(`OpenAssistant/reward-model-deberta-v3-large-v2`, MIT) does not cover the
fine-tuned weights. Both are public research releases accompanying papers
(ReMoDetect, NeurIPS 2024; HC3, 2023), and SlopTotal downloads them from their
authors' pages rather than redistributing them, but anyone deploying SlopTotal
commercially should know this. ReMoDetect carries most of the weight for
languages other than English (`app/calibration.json`, `multilingual`); the
ChatGPT Detector has a small weight there and none in English. This section
will be updated if either author publishes a licence.

## GPL-3.0 Dependencies

### trafilatura

- **License**: GPL-3.0
- **Purpose**: HTML text extraction for URL scanning
- **Source**: https://github.com/adbar/trafilatura

This means that if you distribute a combined work (e.g., a Docker image containing SlopTotal and all its dependencies), that combined distribution must comply with the GPL-3.0 terms for trafilatura.

The SlopTotal source code itself remains MIT-licensed. When you install dependencies via `pip install -r requirements.txt`, you are downloading trafilatura separately under its own license.

## Apache-2.0 Dependencies

- **transformers** (Hugging Face): Apache-2.0
- **tokenizers**: Apache-2.0

## BSD Dependencies

- **fastapi**: BSD-3-Clause
- **uvicorn**: BSD-3-Clause
- **torch** (PyTorch): BSD-3-Clause

## MIT Dependencies

- **pydantic**: MIT
- **aiosqlite**: MIT
- **textstat**: MIT
- **httpx**: BSD-3-Clause

For a complete list of dependencies, see `requirements.txt`.
