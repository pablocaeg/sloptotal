<p align="center">
  <a href="https://sloptotal.com"><img src="docs/assets/banner.jpg" alt="SlopTotal: open-source AI text detector that runs 24 detection engines on your own hardware" width="100%"></a>
</p>

<p align="center">
  <a href="https://github.com/pablocaeg/sloptotal/actions/workflows/ci.yml?query=branch%3Amaster"><img src="https://img.shields.io/github/actions/workflow/status/pablocaeg/sloptotal/ci.yml?branch=master&event=push&label=CI" alt="CI status"></a>
  <a href="https://github.com/pablocaeg/sloptotal/releases"><img src="https://img.shields.io/github/v/release/pablocaeg/sloptotal?color=b5282e" alt="Latest release"></a>
  <a href="https://github.com/pablocaeg/sloptotal/pkgs/container/sloptotal"><img src="https://img.shields.io/badge/docker-ghcr.io-1a1a18?logo=docker&logoColor=white" alt="Docker image"></a>
  <img src="https://img.shields.io/badge/python-3.10%2B-3d3b37" alt="Python 3.10+">
  <a href="https://github.com/pablocaeg/sloptotal/stargazers"><img src="https://img.shields.io/github/stars/pablocaeg/sloptotal?style=flat&color=e3b341&logo=github" alt="GitHub stars"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-2d8a4e" alt="MIT license"></a>
  <a href="https://sloptotal.com"><img src="https://img.shields.io/badge/live%20demo-sloptotal.com-b5282e" alt="Live demo"></a>
  <a href="https://github.com/josephmisiti/awesome-machine-learning#python-natural-language-processing"><img src="https://awesome.re/mentioned-badge-flat.svg" alt="Mentioned in Awesome Machine Learning"></a>
</p>

<p align="center"><b>English</b> · <a href="README.zh-CN.md">简体中文</a> · <a href="README.ru.md">Русский</a> · <a href="README.es.md">Español</a> · <a href="README.pt-BR.md">Português</a> · <a href="README.tr.md">Türkçe</a></p>

# SlopTotal

**VirusTotal for AI-generated text.** Paste text, drop in a PDF or Word file, or
give it a URL. Twenty-three independent AI detectors (neural classifiers,
statistical tests and linguistic heuristics) score it in parallel, and a
calibrated ensemble turns their votes into one verdict you can inspect engine by
engine. It runs on your own CPU, so nothing you scan leaves your machine.

It is a free, self-hosted, open-source alternative to hosted AI content
detectors such as GPTZero, Originality.ai, Copyleaks, ZeroGPT and Humalingo.
Instead of one number from one model, it shows you every model's opinion, and
it publishes how accurate that is, failures included.

<p align="center">
  <img src="docs/assets/demo.gif" alt="Trying the sample text on sloptotal.com: the calibrated score, the verdict band and every engine’s vote" width="820">
</p>

**Try it:** [sloptotal.com](https://sloptotal.com) · **Run locally:** `docker run -d --name sloptotal -p 8000:8000 -v sloptotal-models:/app/models ghcr.io/pablocaeg/sloptotal` ([guide](https://sloptotal.com/self-host/))

<a name="quick-start"></a>

## Run locally

Prefer to watch? [75-second walkthrough on YouTube](https://www.youtube.com/watch?v=QwM7Ri4BscQ).

Docker (x86-64 or ARM, Apple Silicon included), one command:

```bash
docker run -d --name sloptotal -p 8000:8000 -v sloptotal-models:/app/models ghcr.io/pablocaeg/sloptotal
```

The first start downloads about 10 GB of models into the `sloptotal-models`
volume, so later starts are quick. Wait until the log says they are loaded,
then open <http://localhost:8000>:

```bash
until docker logs sloptotal 2>&1 | grep -q "Model preloading complete"; do sleep 10; done
```

Check that it works:

```bash
curl -s -X POST http://localhost:8000/api/analyze \
  -H "Content-Type: application/json" \
  -d '{"text": "Artificial intelligence has fundamentally transformed the landscape of modern education, offering unprecedented opportunities for personalized learning. Moreover, it is important to note that these tools foster critical thinking and collaboration among students."}'
```

It returns a JSON report: `overall_score` (0-100), `overall_verdict` and the
23 `engine_results`. `curl -s http://localhost:8000/health` returns
`"status":"healthy"`.

**Requirements.** About 12 GB of RAM (the loaded models take about 9.6 GB, an
estimate; see [docs/MODELS.md](docs/MODELS.md)) and about 10 GB of disk. No GPU,
account or API key. The image is built for `linux/amd64` and `linux/arm64`, so
it runs natively on Apple Silicon and ARM servers such as AWS Graviton.

**From source** (Python 3.10 to 3.14; macOS ships 3.9, which is too old):

```bash
git clone https://github.com/pablocaeg/sloptotal.git
cd sloptotal
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
./scripts/start.sh    # or: uvicorn app.main:app --port 8000
```

Models go to `~/.cache/huggingface` unless `HF_HOME` is set.
`python scripts/smoke_test.py` then checks every route and all 24 engines.
To build the image yourself: `docker compose -f docker/docker-compose.yml up -d`.

The Docker image uses CPU-only PyTorch by default; for a GPU, use the compose
overrides in [Configuration](#configuration) (NVIDIA and AMD) or install from
source. Offline use, updates and common problems are in the
[self-hosting guide](https://sloptotal.com/self-host/)
([Markdown](https://sloptotal.com/self-host.md)).

## For AI agents

Installing SlopTotal for a user, or calling it as a tool:

1. `docker --version`. With Docker (x86-64 or arm64): use the Docker command
   above. With no Docker: install from source.
2. Start it, then wait for `Model preloading complete` in the log (the loop
   above). The first start takes minutes: it downloads about 10 GB.
3. Check it with the `curl` above. Any JSON with `overall_score` and
   `"engines_total": 23` means it works.
4. Call `POST /api/analyze` with `{"text": "..."}` (50 characters or more) or
   `{"url": "..."}`. 200 is the report. 202 means queued: poll
   `GET /api/queue/ticket/{ticket_id}` until it returns 200. 429 means the
   queue is full: wait `retry_after` seconds and retry.
5. Read `overall_score`: 45 is where the top 5% of human writing begins, 55
   the top 2%, 80 the top 0.5%. Under about 80 words it is a weak signal, and
   no detector is proof on its own.

### As an MCP tool (Claude Code, Cursor, VS Code, Claude Desktop)

The [MCP server](integrations/mcp/) gives agents three tools: `analyze_text`,
`analyze_url` and `check_website_builder`. It calls the SlopTotal server on
`http://localhost:8000`, so start that first. In Claude Code, with
[uv](https://docs.astral.sh/uv/):

```bash
claude mcp add sloptotal -- uvx sloptotal-mcp
```

Or with Docker:

```bash
claude mcp add sloptotal -- docker run -i --rm --add-host=host.docker.internal:host-gateway ghcr.io/pablocaeg/sloptotal-mcp
```

It is on [PyPI](https://pypi.org/project/sloptotal-mcp/), on
[ghcr.io](https://github.com/pablocaeg/sloptotal/pkgs/container/sloptotal-mcp)
and in the [official MCP registry](https://registry.modelcontextprotocol.io/v0.1/servers/io.github.pablocaeg%2Fsloptotal/versions/latest)
as `io.github.pablocaeg/sloptotal`. A real call and reply, the limits and
every client: [sloptotal.com/ai-detector-mcp](https://sloptotal.com/ai-detector-mcp/).

[![SlopTotal MCP server](https://glama.ai/mcp/servers/pablocaeg/sloptotal/badges/score.svg)](https://glama.ai/mcp/servers/pablocaeg/sloptotal)

Configuration for Claude Desktop, Cursor and VS Code is in
[integrations/mcp](integrations/mcp/README.md). Setting
`SLOPTOTAL_URL=https://api.sloptotal.com` uses the public instance instead of a
local server; the text then leaves your machine.

No key is needed. The OpenAPI schema is at `http://localhost:8000/openapi.json`.
Ready-made clients for Python, Node, Go and Ruby are in [examples/](examples/)
(see [API](#api)). Once the models are loaded, the log prints one line asking for a GitHub
star; `SLOPTOTAL_QUIET=1` drops it. API responses never carry it.

## Features

- **24 detection engines, one calibrated score.** DeBERTa and RoBERTa
  classifiers, Binoculars, Fast-DetectGPT, GLTR, perplexity and burstiness
  tests, and stock-phrase heuristics. Results stream in as each engine finishes.
- **Text, URLs and documents.** Paste text, scan a web page (main content is
  extracted automatically), or upload `.pdf`, `.docx`, `.txt` or `.md`.
- **Site check: was this website vibe-coded?** Finds the fingerprints that
  Lovable, v0, Bolt, Base44, Replit, Same and Emergent leave in the sites they deploy,
  and shows the evidence for each one. [How it works](#site-check-detect-sites-built-with-ai-app-builders)
- **Per-paragraph heat map** through the API, to see which parts read as AI.
- **Measured, not claimed.** Every accuracy number below comes with the corpus,
  the harness and the raw per-sample scores.
- **Private by default.** Self-hosted, no third-party AI APIs, no tracking,
  configurable report retention.
- **CPU-only is fine.** Auto-detects your hardware; a GPU is optional. Loaded
  models need about 9.6 GB of RAM (an estimate; see
  [docs/MODELS.md](docs/MODELS.md)).
- **JSON API and a [Chrome extension](https://github.com/pablocaeg/sloptotal-extension)**
  that marks AI-looking results in Google Search and LinkedIn.

## Measured accuracy

Most detectors publish an accuracy figure without saying what it was measured
on. SlopTotal is measured on [SlopBench](tests/eval/slopbench/): 1,626 human
texts, every one written before ChatGPT, and 1,626 AI texts on the same topics
and at the same lengths from 14 current models, across 15 kinds of writing
(news, Wikipedia, arXiv, Stack Exchange, Reddit, reviews, student essays,
non-native English, fiction and literature published 1532-1915). Every number
below is measured on kinds of writing the model was not tuned on.

| | |
|---|---|
| AUC | **0.942** |
| AI texts called "Likely AI" (55+) | 67% |
| Human texts called "Likely AI" (55+) | **1.7%** |
| Human texts flagged at all (45+) | 3.9% |
| Literature published 1532-1915 flagged | **0 of 87** |

The score bands are anchored on that human text: 45 is where the top 5% of
human writing begins, 55 the top 2%, 80 the top 0.5%. So "Likely AI" means
fewer than 2 in 100 human texts score this high.

**Other languages.** Spanish, French, German, Italian, Portuguese, Dutch,
Polish, Russian, Japanese and Chinese are supported (AUC 0.91 to 0.998);
Arabic and Korean are experimental; Hindi and Turkish are not reliable yet, and
the report says so.

**What does not work.** Essays by non-native English writers are still flagged
more than native ones (15% of TOEFL essays called Likely AI, against none of 88
US school essays). Under about 80 words a score is a weak signal. AI text run
through a "humanizer" is caught about half the time. Source code is outside
what these engines do. All of it, per source, per model and per engine, is in
[the findings](tests/eval/slopbench/FINDINGS.md), including that the
classifiers which top the RAID benchmark drop to AUC 0.75 on current models.

## Site check: detect sites built with AI app builders

<p align="center">
  <img src="docs/assets/site-check.jpg" alt="SlopTotal’s website builder check identifying a site built with Lovable from its hosting, badge and scripts" width="760">
</p>

"Is this website vibe-coded?" checkers mostly score style (Tailwind class
counts, missing security headers, buzzwords) and turn it into a percentage.
Hand-written sites share all of those traits. SlopTotal looks only for markers
the builders themselves leave in what they deploy, each one confirmed on live
sites or in the builders' own templates:

| Builder | Fingerprints |
|---|---|
| Lovable | `gptengineer.js` runtime, `/lovable-uploads/` assets, the Lovable badge, `/~flock.js`, `*.lovable.app` |
| v0 (Vercel) | `<meta name="generator" content="v0.app">` from v0's layout template, `*.vusercontent.net` |
| Bolt | `X-Powered-By: Bolt.new` header, `bolt.new/badge.js`, `*.bolt.host` |
| Base44 | `app.base44.com` platform calls, `base44_access_token`, `*.base44.app` |
| Replit | Replit Agent dev banner, Replit badge, `*.replit.app` |
| Same | assets served from `same-assets.com` |
| Emergent | `__emg_sid` and `__emg_vid` cookies, `emergent-main.js` script, `*.emergent.host` |

A site with no marker may still have been written with AI: code exported from
these tools and hosted elsewhere, or written in an AI editor, carries no
fingerprint. So the result is evidence, not a probability. The page's copy is
scored separately by the text engines.

```bash
curl -X POST http://localhost:8000/api/scan/site \
  -H "Content-Type: application/json" -d '{"url": "example.com"}'
```

## API

| Endpoint | Method | What it does | Typical latency (CPU) |
|---|---|---|---|
| `/api/analyze` | POST | Full 23-engine report for `text` or `url` | 2-8 s |
| `/api/quick-score` | POST | 4 classifiers plus heuristics | 0.1-0.5 s |
| `/api/paragraph-score` | POST | Score per paragraph (heat map) | 1-3 s |
| `/api/scan/site` | POST | AI app builder fingerprints plus a copy score | 1-3 s |
| `/api/extract` | POST | Text from an uploaded `.pdf` / `.docx` / `.txt` (multipart `file`) | < 1 s |
| `/api/scan/snippets` | POST | Batch of 1-30 short snippets | ~0.5 s |
| `/api/scan/urls` | POST | Batch of 1-10 URLs, page-type aware | 1-5 s |
| `/api/engines` | GET | Engine metadata | instant |
| `/api/report/{id}` | GET | A stored report | instant |
| `/api/report/{id}/feedback` | POST | Record who actually wrote the text: `{"label": "human" \| "ai" \| "mixed" \| "unsure"}` | instant |
| `/api/queue/status` | GET | Queue capacity | instant |

```bash
curl -X POST http://localhost:8000/api/analyze \
  -H "Content-Type: application/json" \
  -d '{"text": "Your text to analyze here..."}'
```

From Python, [`examples/python_client.py`](examples/python_client.py) analyses a
text, prints the five engines scoring highest and runs a site check, waiting
in the queue when the server is busy:

```bash
python examples/python_client.py "Paste at least 50 characters of text here..." example.com
```

The response lists every engine with its score, verdict and a plain-language
detail line, plus `overall_score` (0-100) and `overall_verdict`.
Each engine entry also carries `elapsed_ms`, the time that engine took in
milliseconds (absent on reports stored before it was added);
`python scripts/engine_timings.py` prints it as a table for 100, 500 and 2,000
word texts.

From Node 18+, [`examples/node_client.mjs`](examples/node_client.mjs) uses the
built-in `fetch` to analyse a text and print the overall score, the verdict and
the five engines scoring highest. Pass `--base` to point it at another server:

```bash
node examples/node_client.mjs "Paste at least 50 characters of text here..." --base http://localhost:8000
```

From Go, [`examples/go_client/main.go`](examples/go_client/main.go) uses only
the standard library to analyse a text and print the overall score, the verdict
and the five engines scoring highest:

```bash
go run examples/go_client/main.go "Paste at least 50 characters of text here..." --base http://localhost:8000
```

From Rust, [`examples/rust_client`](examples/rust_client/) is a small Cargo
project (`reqwest` blocking client plus `serde`) that prints the same summary.
It also reads the text from stdin and honours `SLOPTOTAL_URL`:

```bash
cargo run --manifest-path examples/rust_client/Cargo.toml -- "Paste at least 50 characters of text here..." --base http://localhost:8000
```

## Detection Engines

Every engine links to its page on sloptotal.com, which carries its measured scores against both corpora. AUC below is the probability the engine ranks a random AI passage above a random human one: 1.0 is perfect, 0.5 is a coin flip.

### Neural Classifiers

| Engine | Model | AUC | Notes |
|---|---|---|---|
| [Desklib DeBERTa](https://sloptotal.com/engines/desklib-deberta/) | DeBERTa-v3-large (435M) | 1.000 | Strongest separation in our own tests |
| [SuperAnnotate](https://sloptotal.com/engines/superannotate/) | RoBERTa-large (355M) | 0.989 | No measurable bias against archaic prose |
| [E5-Small](https://sloptotal.com/engines/e5-small/) | E5 + LoRA (33M) | 0.999 | Matches far larger models at 33M params |
| [TMR Detector](https://sloptotal.com/engines/tmr-detector/) | RoBERTa-base (125M) | 1.000 | RAID-trained, so RAID scores flatter it |
| [BERT-tiny RAID](https://sloptotal.com/engines/bert-tiny-raid/) | BERT-tiny (4.4M) | 1.000 | Answers in milliseconds |
| [ReMoDetect](https://sloptotal.com/engines/remodetect/) | DeBERTa (184M) | 0.941 | Targets RLHF-aligned LLMs |
| [ChatGPT Detector](https://sloptotal.com/engines/chatgpt-detector/) | RoBERTa-base (125M) | 0.829 | ChatGPT-specific |
| [Fakespot](https://sloptotal.com/engines/fakespot/) | RoBERTa-base (125M) | 0.999 | Accurate on modern text, but +0.533 bias on pre-1920 prose |
| [OpenAI Detector](https://sloptotal.com/engines/openai-detector/) | RoBERTa-base (125M) | 0.771 | The 2019 GPT-2 detector; weaker on modern LLMs |
| Chinese Detector | XLM-RoBERTa-base (278M) | 0.926 (Chinese) | Scores Chinese text only; ignored in other languages |

### Statistical Methods

| Engine | Method | AUC |
|---|---|---|
| [Log-Rank](https://sloptotal.com/engines/log-rank/) | Average log-rank under GPT-2 | 0.909 |
| [GLTR](https://sloptotal.com/engines/gltr/) | Token rank distribution | 0.904 |
| [Perplexity](https://sloptotal.com/engines/perplexity/) | GPT-2 perplexity scoring | 0.901 |
| [Cross-Perplexity](https://sloptotal.com/engines/cross-perplexity/) | Two-model perplexity comparison | 0.891 |
| [Fast-DetectGPT](https://sloptotal.com/engines/fast-detectgpt/) | Conditional probability curvature | 0.890 |
| [Binoculars](https://sloptotal.com/engines/binoculars/) | Cross-entropy ratio between two LMs | 0.836 |
| [DivEye](https://sloptotal.com/engines/diveye/) | Surprisal diversity | 0.730 |

### Linguistic Heuristics

| Engine | Signal | AUC |
|---|---|---|
| [Structural Analysis](https://sloptotal.com/engines/structural-analysis/) | Em-dash usage, sentence uniformity | 0.836 |
| [Linguistic Markers](https://sloptotal.com/engines/linguistic-markers/) | AI-preferred phrases ("delve", "tapestry"...) | 0.713 |
| [Formulaic Patterns](https://sloptotal.com/engines/formulaic-patterns/) | Cliche openings and closings | 0.698 |
| [Vocabulary Richness](https://sloptotal.com/engines/vocabulary-richness/) | Type-token ratio, hapax legomena | 0.583 |
| [Readability Uniformity](https://sloptotal.com/engines/readability-uniformity/) | Cross-paragraph consistency | 0.581 |
| [Burstiness](https://sloptotal.com/engines/burstiness/) | Per-sentence perplexity variance | 0.582 |
| [Sentiment & Hedging](https://sloptotal.com/engines/sentiment-and-hedging/) | Hedging and forced balance | 0.522 |

The linguistic heuristics are weak on their own. They are kept because they fail *independently* of the neural classifiers, which is what makes them useful as tiebreakers rather than as evidence.

## Scoring

The overall score is a logistic model over the engine scores, fitted on
[SlopBench](tests/eval/slopbench/). The fitted parameters are in
[app/calibration.json](app/calibration.json), and every number in the fit's
report, [tests/eval/slopbench/FINDINGS.md](tests/eval/slopbench/FINDINGS.md), is
measured on kinds of writing the fit never saw. [docs/CALIBRATION.md](docs/CALIBRATION.md)
explains each field in the JSON and how to regenerate it.

1. **Weights from a fit, not by hand.** Each engine's score is turned into
   log-odds and weighted by the model, with weights kept non-negative. An engine
   earns weight only for what it adds once the others are known, so engines that
   fail together do not count twice. In English, 8 of the 24 engines carry
   weight (Structural, Desklib, Fakespot, SuperAnnotate, Formulaic, Readability,
   Binoculars and Burstiness). The other 16 add nothing on top of them, and every
   one is still shown in the report.
2. **Bands set on human text.** The output is mapped so that 45 is where the top
   5% of human texts begin, 55 the top 2% and 80 the top 0.5%.
3. **Short texts held back.** Short English texts are pulled toward a neutral
   score by `words / (words + 5)`; other languages use a fitted short-text term.
   Scripts written without spaces (Chinese, Japanese, Thai and others) skip it.
4. **Other languages.** A separate fit with a per-language offset, placed so 5%
   of human text scores above 45, and a support status: supported for German,
   Spanish, French, Italian, Japanese, Dutch, Polish, Portuguese, Russian and
   Chinese; experimental for Arabic and Korean; not yet reliable for Hindi and
   Turkish.
5. **Confidence from the score.** Low under 80 words, in a language that is not
   yet reliable, or between 35 and 65; medium in an experimental language or
   between 15 and 80; high otherwise.

Up to v1.1 the score was a hand-weighted blend anchored on four classifiers.
[tests/eval/FINDINGS.md](tests/eval/FINDINGS.md) keeps that history, including
the Fakespot bias against pre-1920 prose that led to it.

## Configuration

SlopTotal detects CPU, RAM and GPU at startup and picks a profile. Everything
can be overridden with environment variables; see [`.env.example`](.env.example).

| Profile | When chosen (RAM) | CPU | GPU | Notes |
|---------|-------------------|-----|-----|-------|
| Lite | below 8 GB | 2 cores | None | Fewer workers; still loads every model |
| Standard | 8 GB or more | 4 cores | None | Default for most laptops |
| Performance | 16 GB or more | 6+ cores | CUDA optional | Pool replicas, max throughput |

Profiles change workers and replicas, not which engines run. Every profile loads
all models: about 9.6 GB of RAM once loaded (an estimate) and about 10 GB on
disk. Per-engine memory and latency, measured on one machine, are in
[docs/MODELS.md](docs/MODELS.md).

**NVIDIA GPU:** `requirements.txt` installs the CPU-only torch wheel. To run the
models on the GPU, replace it with a CUDA build of the same torch version (keep
the version: upgrading torch can move scores):

```bash
pip uninstall -y torch
pip install torch==<installed version> --index-url https://download.pytorch.org/whl/cu130 --extra-index-url https://pypi.org/simple
python -c "import torch; print(torch.cuda.is_available())"   # True
```

`cu130` needs an NVIDIA driver with CUDA 13 support and covers RTX 20xx through
50xx; pick another index from [pytorch.org](https://pytorch.org/get-started/locally/)
for older cards. With CUDA and at least 4 GB of VRAM, startup selects the
`performance` profile and the banner shows `Device: cuda`. All models run in
fp32, so scores match the CPU to three decimals.

**GPU with Docker:** the image builds with the CPU-only torch wheel by default,
so `docker run --gpus all` alone still runs on the CPU. Two compose overrides
build a GPU image and pass the GPU through. Both keep the torch version
constraint of `requirements.txt` and accept an optional `TORCH_VERSION` build
arg that pins torch to the CPU image's exact version — the wheel indexes
resolve different latest versions, and upgrading or downgrading torch can move
scores. Find the CPU image's version with
`docker compose -f docker/docker-compose.yml exec sloptotal pip show torch`.

NVIDIA (host needs the [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html)):

```bash
docker compose -f docker/docker-compose.yml -f docker/docker-compose.gpu.yml up -d --build
```

This builds `docker/Dockerfile` with `TORCH_INDEX` set to a CUDA index (`cu130`
above by default) and reserves the GPU. The CUDA libraries install as pip
packages, so the regular Debian-based image is enough.

AMD (ROCm): the ROCm wheels link against ROCm user-space libraries that AMD
publishes only for Ubuntu, so the override builds `docker/Dockerfile.rocm` on
AMD's `rocm/dev-ubuntu-24.04` base (ROCm user-space included) with a matching
`rocm7.2` index, and passes `/dev/kfd` and `/dev/dri` through. The host needs
the amdgpu kernel driver loaded, not ROCm itself, and the container user needs
the host's video/render group IDs:

```bash
VIDEO_GID=$(getent group video | cut -d: -f3) \
RENDER_GID=$(getent group render | cut -d: -f3) \
docker compose -f docker/docker-compose.yml -f docker/docker-compose.amd.yml up -d --build
```

Keep the base image tag and the wheel index on the same ROCm version. GPUs
your ROCm version does not list may also need `HSA_OVERRIDE_GFX_VERSION`; see
[AMD's ROCm docs](https://rocm.docs.amd.com/). On both vendors the banner shows
`Device: cuda` (PyTorch exposes AMD GPUs through the same `torch.cuda` API) and
scores match the CPU as described above.

**High-RAM CPU servers (e.g. 64 GB, no GPU):** you automatically get the `performance` profile. With no CUDA, all inference stays on CPU but you can run more concurrent workers and model pool replicas:

```bash
# Tune for a 64 GB CPU-only server
export SLOPTOTAL_PROFILE=performance
export SLOPTOTAL_TORCH_THREADS=8
export SLOPTOTAL_FULL_WORKERS=8
export SLOPTOTAL_SNIPPET_WORKERS=6
export SLOPTOTAL_MAX_CONCURRENT_FULL=4
export SLOPTOTAL_POOL_FAKESPOT=2
export SLOPTOTAL_POOL_TMR=2
./scripts/start.sh
```

| Variable | Default | Purpose |
|---|---|---|
| `SLOPTOTAL_PROFILE` | auto | `lite`, `standard` or `performance` |
| `SLOPTOTAL_RETENTION_DAYS` | `0` | Delete reports after N days (`0` keeps them indefinitely) |
| `SLOPTOTAL_DIRECT_DAILY_LIMIT` | `0` (no limit) | Calls per client IP per UTC day that start an analysis from outside the first-party origins below; for a public instance |
| `SLOPTOTAL_FIRST_PARTY_ORIGINS` | sloptotal.com, the extension, localhost | Regex of browser origins allowed by CORS and not counted by the daily limit |
| `SLOPTOTAL_ALLOW_PRIVATE_URLS` | off | Let URL scans reach private or intranet hosts (blocked by default) |
| `SLOPTOTAL_DATA_DIR` | project-root `data/` | Directory for stored reports and the database |
| `SLOPTOTAL_DB_NAME` | `sloptotal.db` | Database filename inside the data directory |
| `SLOPTOTAL_DB_TIMEOUT` | `30.0` seconds | SQLite connection timeout |
| `SLOPTOTAL_DB_BUSY_TIMEOUT` | `5000` milliseconds | SQLite busy timeout |
| `SLOPTOTAL_CACHE_ENABLED` | `true` | Enable result caching (`true`, `1` or `yes`, case-insensitive) |
| `SLOPTOTAL_DEVICE` | auto-detected | Override inference device with `cpu` or `cuda`; otherwise CUDA is used when available |
| `SLOPTOTAL_RESERVED_CORES` | `2` | CPU cores reserved when calculating usable analyzer cores |
| `SLOPTOTAL_FAST_RESERVED_CPUS` | `0` (off) | CPUs kept for fast mode (`SLOPTOTAL_WEB_FAST_ONNX`) so heavy analyses can never starve it: the last N CPUs the process may use (its cpuset) run only the fast ONNX model and its 6 checks, everything else runs on the rest at nice +5. Linux only; ignored when fewer than N+1 CPUs are available. Pair it with `docker run --cpuset-cpus` rather than `--cpus`, since a CPU quota is shared by all threads |
| `SLOPTOTAL_FAST_QUEUE` | `64` | Fast-mode web scans waiting for a turn on the fast model before new ones get 429 (they wait in their own lane, never in full/short). Only real model failures count against fast mode: 3 in a row (load error, inference exception, one inference over 10 s) switch it off for 5 minutes |
| `SLOPTOTAL_SHORT_LANE_WORDS` | `350` | Word-count threshold for the short-text lane |
| `SLOPTOTAL_SHORT_WORKERS` | `4` | Short-text worker count |
| `SLOPTOTAL_MAX_CONCURRENT_SHORT` | `2` | Concurrent short-text scan limit enforced by the queue manager |
| `SLOPTOTAL_MAX_CONCURRENT_SNIPPET` | `4` (`2` in lite) | Concurrent snippet scan limit |
| `SLOPTOTAL_POOL_BERT_RAID` | `1` (see below) | BERT RAID model pool replicas |
| `SLOPTOTAL_POOL_E5` | `1` (see below) | E5 model pool replicas |
| `SLOPTOTAL_POOL_FAKESPOT` | `1` (see below) | Fakespot model pool replicas |
| `SLOPTOTAL_POOL_TMR` | `1` (see below) | TMR model pool replicas |
| `SLOPTOTAL_QUIET` | off | `1`, `true` or `yes` drops the one-line GitHub star note from the startup log |
| `SLOPTOTAL_WEB_FAST_ONNX` | off | `1`, `true` or `yes` enables the local ONNX fast mode (`SlopTotal Multilingual Fast` + 6 informational linguistic checks) for `fast=true` web scans and `/api/quick-score`; falls back cleanly if unavailable |
| `SLOPTOTAL_FAST_ONNX_DIR` | unset | Local directory holding `calibration.json`, `tokenizer.json`, and `onnx/model.onnx` (or `onnx/model_int8.onnx`) for `SLOPTOTAL_WEB_FAST_ONNX=1` (never downloaded on demand inside requests) |
| `SLOPTOTAL_WEB_FAST_FIRST` | off | `1`, `true` or `yes` makes a web scan sent with `mode: "auto"` fast-first: the fast model's verdict at once, the ten cheaper engines filling the table in a background lane, the other seven (the large models among them) on request. Needs `SLOPTOTAL_WEB_FAST_ONNX`; `GET /health` says whether it is active (`fast_first.active`). `/api/analyze` is not affected. See [docs/FAST_FIRST.md](docs/FAST_FIRST.md) |
| `SLOPTOTAL_FAST_FIRST_FULL_LANGS` | `ar,de,hi,it,ko,nl,pl,tr` | Comma-separated language codes whose web default stays the full analysis even with `SLOPTOTAL_WEB_FAST_FIRST` on: the languages where fast-first measured clearly worse. An empty value drops the list |
| `SLOPTOTAL_FAST_FIRST_UNSURE` | `24-55` | Fast scores (0-100, upper edge excluded) where the fast model is not relied on: a `mode: "auto"` scan that lands there gets the full analysis by itself, while its report page is open, instead of on request. `off` turns it off; a value that is neither a range nor `off` keeps the default and is reported in the log |
| `SLOPTOTAL_BACKGROUND_WORKERS` | `2` | Reports whose background engines run at the same time under `SLOPTOTAL_WEB_FAST_FIRST`, one thread each. `0` turns the background lane off: every engine past the instant checks waits for "run the full analysis" |
| `HF_HOME` | `~/.cache/huggingface` (Docker image: `/app/models`) | Where model weights are cached |

Startup profiles populate unset settings before the analyzer reads its fallback
defaults. Explicit environment values take precedence. The lite profile sets
the snippet concurrency limit to `2`; other profiles use `4`. On CPU, the
performance profile sets all four classifier pools above to `2` when RAM is at least
32 GB; otherwise these pools use `1`, including CUDA profiles.

## FAQ

**Can AI detectors be trusted?** Not blindly. No detector, this one included,
should be the only evidence for an accusation. That is why SlopTotal shows
all 23 votes, how much they agree, and its measured false-positive rate. Short
text (under about 80 words) and heavily edited AI text are unreliable for every
detector.

**Does it detect ChatGPT, Claude, Gemini, Llama and Mistral?** The evaluation
corpus includes GPT-4, ChatGPT, Llama and Mistral output. The classifiers were
trained on a wider mix. Newer models are covered as far as they share those
fingerprints; the [evaluation harness](tests/eval/) lets you measure any model
you care about.

**Will it flag classic literature or formal writing?** Not in our tests: none
of the 26 passages from Austen, Melville, Kafka, Machiavelli and others is
flagged. Pre-1920 prose is part of the evaluation precisely because naive
detectors fail on it.

**Is my text stored or shared?** It is processed on the server you run, and
nothing is sent to an outside service. Reports are stored in the server's local
SQLite database so report links keep working (set `SLOPTOTAL_RETENTION_DAYS` to
auto-delete them after N days). On the public site at sloptotal.com, stored
analyses are also used to evaluate and improve the detector; self-host if you
want sensitive text to stay strictly on your own machine.

**Can it detect AI-generated code?** No, and we do not claim it can: in testing
the engines never flagged human code but never caught machine-written code
either. The Site check reports which AI app builder produced a website, which is
a different question.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `TypeError: unsupported operand type(s) for \|` at startup | Python 3.9 or older; use 3.10+ |
| An engine reports `Model loading failed` | Check disk space and network for the first model download, then restart; `python scripts/smoke_test.py` shows which engine fails |
| First scan is slow | Models are loading; later scans take seconds |
| `no matching manifest for linux/arm64/v8` | An old local copy of the image from before arm64 builds; run `docker pull ghcr.io/pablocaeg/sloptotal` |
| The container stops with exit code 137 | Out of memory; in Docker Desktop raise the memory limit to 12 GB (Settings, Resources) |
| `port is already allocated` | Port 8000 is taken; run with `-p 8080:8000` and use <http://localhost:8080> |
| A URL scan says "private network address" | Intended; set `SLOPTOTAL_ALLOW_PRIVATE_URLS=1` to scan intranet pages |

## Project layout

```
app/            FastAPI backend: engines, ensemble, site fingerprints, API
web/            The web UI (Jinja2 templates, vanilla JS, no build step)
tests/          Unit tests (seconds, no downloads) and tests/eval/ accuracy harness
scripts/        smoke_test.py (end-to-end) and the model drift check
benchmarks/     Speed and load scripts
```

[ARCHITECTURE.md](docs/ARCHITECTURE.md) covers the internals. [AGENTS.md](AGENTS.md)
is a short brief for contributors and AI coding assistants.

## Newer open detectors we measured

Detector models keep appearing on Hugging Face, each with its own accuracy
claim. Before adding any, we score them on the same two corpora. September 2026,
standalone, 180 RAID texts plus the 26 literary passages:

| Model | RAID AUC | Literary bias (lower is better) | Status |
|---|---|---|---|
| [Gradient](https://huggingface.co/ShantanuT01/gradient-ai-text-detector) (DeBERTa-v3-large) | 0.998 | 0.033 | Next engine to add |
| [Vanguard](https://huggingface.co/ShantanuT01/vanguard-ai-text-detector) (ModernBERT-large) | 0.998 | 0.037 | Candidate; poorly calibrated at 0.5 |
| [Earlybird-fast](https://huggingface.co/noumenon-labs/Earlybird-fast) (82M) | 0.913 | 0.040 | Candidate for fast snippet scans |
| [rasbt ModernBERT](https://huggingface.co/rasbt/ai-text-detector-modernbert) | 0.864 | 0.000 | Not added |

RAID-trained models score near 1.0 on RAID by construction and need a different
test set first. The full table, the models we excluded and why, and the raw
scores are in [tests/eval/FINDINGS.md](tests/eval/FINDINGS.md#newer-open-detectors-measured-standalone).
The roadmap is in [TODO.md](docs/TODO.md).

## Related projects and reading

- [RAID benchmark](https://arxiv.org/abs/2405.07940) (ACL 2024): adversarial AI text detection dataset used in our evaluation
- [Detecting the Machine (2026)](https://arxiv.org/pdf/2603.17522): cross-architecture detector benchmark; ensembles beat single detectors
- [EditLens](https://arxiv.org/abs/2510.03154): human vs AI-edited vs AI-generated classification
- [GLTR](http://gltr.io/): visual token-rank inspection, the inspiration for our GLTR engine
- [distil-labs/distil-ai-slop-detector](https://github.com/distil-labs/distil-ai-slop-detector): a 270M Gemma detector that runs in the browser
- [sloptotal-extension](https://github.com/pablocaeg/sloptotal-extension): the Chrome extension

## Contributing

Contributions are welcome, especially new engines with measurements. Start with
[CONTRIBUTING.md](.github/CONTRIBUTING.md).

- [Good first issues](https://github.com/pablocaeg/sloptotal/issues?q=is%3Aissue+is%3Aopen+label%3A%22good+first+issue%22): small tasks that name the files to change
- [Report a bug](https://github.com/pablocaeg/sloptotal/issues/new?template=bug_report.yml)
- [Request a feature](https://github.com/pablocaeg/sloptotal/issues/new?template=feature_request.yml)
- [Propose a new engine](https://github.com/pablocaeg/sloptotal/issues/new?template=new_engine.yml)
- [Ask a question or share results](https://github.com/pablocaeg/sloptotal/discussions)

If SlopTotal is useful to you, a star helps other people find it.

## License

MIT. Model weights keep their own licenses; see
[THIRD_PARTY_LICENSES.md](docs/THIRD_PARTY_LICENSES.md).
