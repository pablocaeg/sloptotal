# SlopBench findings, October 2026

What SlopBench measured about SlopTotal and its 23 engines, and how the
calibration that followed was chosen. The corpus is described in
[README.md](README.md); every number here is reproduced by `analyze.py`,
`fit.py` and `fit_multilingual.py` from the committed results.

## The ensemble before calibration

1,626 human texts written before ChatGPT and 1,626 AI counterparts, scored by
the production ensemble as of 2026-10-01:

| AUC | AI caught at 1% FPR | AI caught at 5% FPR | AI flagged (>45) | Human flagged (>45) | Human called AI (≥55) |
|---|---|---|---|---|---|
| 0.905 | 31.6% | 58.5% | 84.1% | 14.1% | 7.7% |

The README and the site quoted AUC 0.974 from 110 RAID samples. That number
was real for RAID's 2023 models and four domains; on current models across
15 kinds of writing it is 0.905, and the honest headline is the false-positive
rate: one human text in thirteen was called "Likely AI".

## Who gets wrongly flagged

Human text scoring above 45, by source:

| Human text | Flagged (>45) | Called AI (≥55) |
|---|---|---|
| CC-News articles, 2016-2019 | 64.4% | 44.4% |
| BBC articles, 2010-2017 | 43.3% | 20.0% |
| College admission essays | 34.3% | 12.9% |
| TOEFL essays by non-native writers | 34.1% | 22.0% |
| Wikinews articles, 2020-2022 | 20.0% | 7.8% |
| Wikipedia, as of 2019 | 16.7% | 8.7% |
| arXiv abstracts | 10.0% | 6.0% |
| Stack Exchange answers | 8.0% | 3.3% |
| ELI5 answers | 6.7% | 4.0% |
| Amazon reviews | 3.3% | 1.3% |
| Reddit comments, WritingPrompts stories | 1.3% | 0-1.3% |
| US 8th-grade essays | 1.1% | 0.0% |
| Literature, 1532-1915 | 0.0% | 0.0% |

Three findings:

- **Memorisation, not news prose, explains most of the news problem.** The
  same register written after GPT-2's training data was collected (Wikinews,
  2020-2022) is flagged a third as often as 2016-2019 news (20% against 64%).
  SuperAnnotate's mean on human news falls from 0.53 to 0.16 and Binoculars'
  from 0.50 to 0.19: they were reacting to text they had effectively seen.
  What remains is the TMR classifier, which scores human news 0.98 whatever
  the year.
- **Non-native writers are flagged far more than native ones.** The TOEFL
  essays of Liang et al. (2023) are flagged 34% of the time against 1% for US
  8th graders. Liang et al. report seven commercial detectors misclassifying
  61% of the same essays; SlopTotal is better, and still not fair.
- **The pre-1920 literature control set stays clean** (0 of 87), so the
  old-prose bias fixed in July is still fixed.

## Short texts

The same 301 human texts, cut down:

| Length | Median score | Flagged (>45) | Called AI (≥55) |
|---|---|---|---|
| Full | 20.2 | 18.3% | 10.0% |
| 100 words | 25.6 | 22.6% | 11.6% |
| 50 words | 34.0 | 27.2% | 15.6% |

At 50 words, two thirds of TOEFL essays and CC-News articles and half of
college essays and Wikinews articles are flagged.

## Which models are hard to catch

| Model | Texts | AUC vs all human text | Flagged (>45) |
|---|---|---|---|
| `mistralai/mistral-small-2603` | 235 | 0.956 | 93.6% |
| `meta-llama/llama-4-maverick` | 247 | 0.947 | 93.1% |
| `qwen/qwen3.8-flash` | 256 | 0.938 | 89.8% |
| `openai/gpt-6-luna` | 264 | 0.933 | 86.7% |
| `deepseek/deepseek-v4.1-flash` | 272 | 0.873 | 79.4% |
| `z-ai/glm-5.3-flash` | 253 | 0.806 | 64.4% |

Free-tier models with fewer samples: Gemma 4 31B 0.972 (16 texts), Qwen 3.8
27B 0.853 (21), Nemotron 3 Super 0.832 (24), Nemotron 3 Ultra 0.818 (26).

## Rewritten AI text

| Variant | Texts | Flagged (>45) | Called AI (≥55) | Median | Median before rewriting |
|---|---|---|---|---|---|
| AI, paraphrased by a second model | 267 | 89.5% | 72.3% | 64.1 | 68.6 |
| AI, "humanized" | 269 | 75.8% | 52.8% | 56.2 | 68.3 |
| Human, polished by a model | 257 | 59.9% | 41.6% | 50.1 | 22.0 |
| Human opening, continued by a model | 251 | 61.0% | 43.0% | 51.1 | 22.2 |

Paraphrasing barely helps; a "humanizer" prompt costs about one AI text in
five its "Likely AI" verdict. Human text that a model polished moves from a
median of 22 to 50, squarely into the band the report calls Suspicious, which
is where a mixed text belongs.

## The engines on their own

AUC of each engine, AI against human text, with its July RAID figure:

| Engine | SlopBench | RAID (July) |
|---|---|---|
| SuperAnnotate | 0.938 | 1.000 |
| Desklib DeBERTa | 0.936 | 1.000 |
| Fakespot | 0.917 | 0.999 |
| ReMoDetect | 0.865 | 0.941 |
| Structural Analysis | 0.755 | |
| TMR Detector | 0.749 | 1.000 |
| E5-Small | 0.721 | 0.999 |
| ChatGPT Detector | 0.688 | |
| Binoculars | 0.680 | 0.849 |
| BERT-tiny RAID | 0.654 | |
| Perplexity, Log-Rank | 0.644 | 0.901, 0.909 |
| Fast-DetectGPT | 0.633 | |
| GLTR | 0.622 | 0.904 |
| Cross-Perplexity | 0.618 | |

The classifiers that topped RAID largely do not carry over to current models:
TMR gives modern human text a mean of 0.72, and the GPT-2 statistical tests,
which were among the most dependable engines on RAID, are close to a coin flip
on text from 2026 models. Four classifiers (SuperAnnotate, Desklib, Fakespot,
ReMoDetect) do the real work. Per-engine pages on sloptotal.com carry these
numbers.

## The calibration

`fit.py` replaces the hand-tuned ensemble with a logistic model over the 23
engine scores. Weights are non-negative, so an engine can only push a text
toward "AI" when it says AI. Human text from the slices where detectors are
unfair (non-native essays, news, encyclopedias, literature) counts three times
in training. Short texts are pulled toward a neutral score by
`words / (words + 5)`. The band edges are placed where a measured share of
held-out human text begins: 30 at the top 15%, 45 at the top 5%, 55 at the top
2%, 80 at the top 0.5%.

Every number below is leave-one-source-out: the model that scores a source
never saw any text from it, human or AI.

| | AUC | AI flagged (>45) | AI called AI (≥55) | Human flagged (>45) | Human called AI (≥55) |
|---|---|---|---|---|---|
| Before | 0.904 | 83.8% | 65.4% | 14.1% | 7.7% |
| After | **0.942** | 75.0% | **66.4%** | **3.9%** | **1.7%** |

These rows include the paraphrased and "humanized" AI texts. On the 1,626
unmodified AI texts alone, 67.3% are called "Likely AI" (66.4% before).

At the "Likely AI" line the calibrated score catches slightly more AI and
calls a quarter as many humans AI. The trade sits at 45, which now marks the
top 5% of human text instead of the top 14%. Human text flagged above 45, by
source, before and after: CC-News 64% → 17%, BBC 43% → 7%, college essays
34% → 11%, Wikinews 20% → 1%, Wikipedia 17% → 3%, TOEFL essays 34% → 26%.
AI recall drops where the old score also flagged many humans: arXiv 79% →
60%, ELI5 86% → 60%, Stack Exchange 94% → 72%.

The weights land on Structural Analysis (0.41), Desklib (0.37), Fakespot (0.26),
SuperAnnotate (0.16) and a few heuristics; TMR, E5, ReMoDetect and the GPT-2
statistical tests get none on English text, either because they no longer
separate current models or because the four classifiers already carry what
they know.

Not fixed: non-native writers. 15% of TOEFL essays are still called "Likely
AI", against none of 88 US 8th-grade essays.

### Candidates measured in December, not adopted

`wasitaigeneratedcom/tropa-mini-ai-text-detector` (Apache-2.0, a fine-tune of
Desklib with the same cost) was scored on all of SlopBench and refitted in
Desklib's place, both fits without the short-text term so they compare like
for like. Leave-one-source-out, it lifts AUC from 0.942 to 0.973, "Likely AI"
on AI text from 66.9% to 78.8% (humanized AI 56.5% to 68.4%; GLM-5.3 AUC 0.898
to 0.976), with TOEFL essays above 45 down from 28.6% to 27.5% and the classics
still 0 of 87. It is not adopted in 1.4.0: human texts called "Likely AI" go
from 27 to 28 of 1,626, and the false positives move toward college essays
(8 to 13 above 45) and ELI5 answers (0 to 3 at 55 or more), which needs its
own decision rather than a release-day refit. Added next to Desklib instead of
replacing it, it raises TOEFL essays at 55 or more from 16.5% to 22.0%.
Gradient (`ShantanuT01/gradient-ai-text-detector`) is still to be scored.

## Other languages

`fit_multilingual.py` fits one set of weights for every non-English language
plus an offset per language that puts about 5% of that language's human text
above 45, on 713 human and 1,118 AI texts in 14 languages (Wikipedia as of
2019, pre-1920 literature, and AI text from DeepSeek plus four other model
families). Five-fold cross-validation within each language:

| | Before | After |
|---|---|---|
| AUC | 0.731 | **0.910** |
| AI flagged (>45) | 28% | **68%** |
| Human flagged (>45) | 10% | **7%** |

Fitted on DeepSeek alone and scored on the four model families it never saw,
it still flags 72% of their text, so the weights learned machine text rather
than one model's habits. ReMoDetect carries most of the weight; it is the
only classifier that keeps working across scripts.

| Status | Languages |
|---|---|
| Supported (AUC ≥ 0.90, at least 60% of AI flagged) | German, Spanish, French, Italian, Japanese, Dutch, Polish, Portuguese, Russian, Chinese (since December) |
| Experimental (AUC ≥ 0.80) | Arabic, Korean |
| Unsupported | Hindi (0.53), Turkish (0.78) |

The report states the language it scored and its status, and never reports
more than low confidence for an unsupported language.

### Chinese (December 2026)

About one text in eight checked on sloptotal.com is Chinese, and Chinese was
unsupported (AUC 0.76). The Chinese engine, `Mike0307/ai-text-detector-zh-en`
(XLM-RoBERTa-base fine-tuned on Chinese and English, MIT), scores Chinese text
only; elsewhere it reports 0.5 and the calibration ignores it. On the same 60
human and 90 AI Chinese texts, refitted with the same method (five-fold within
each language):

| Chinese | Before | After |
|---|---|---|
| AUC | 0.761 | **0.984** |
| AI flagged (>45) | 34% | **92%** |
| Human flagged (>45) | 7% | 5% |
| Human called AI (≥55) | 1 of 60 | 1 of 60 |
| Pre-1920 literature called AI (≥55) | 0 of 20 | 0 of 20 |
| Other models flagged, fitted on DeepSeek only | 44% | **90%** |

On its own the engine averages 0.001 on Chinese literature and 0.010 on
Chinese Wikipedia, 0.78 on DeepSeek text and 0.71 on the four newer model
families, but catches only 7 of 20 of the 2023 SemEval ChatGPT and davinci
texts. Its training data is not public, so overlap with these sources cannot
be ruled out; its card reports AUC 0.971 on an out-of-distribution Chinese set
(DetectRL-X). As a noisy secondary check, on 443 Chinese texts that users of
sloptotal.com voted AI or human, it separates the votes better than the score
did before (AUC 0.78 against 0.62); votes are not ground truth and were not
used to fit anything.

Where it is weaker:

- **Short texts.** The corpus texts are about 420 characters. Cut to their
  first 200, 100 and 50 characters, the engine alone ranks AI above human text
  with AUC 0.87, 0.74 and 0.70 (0.95 on the full texts, unrounded), and its own
  length calibration keeps short texts low: at 200 characters it puts 11% of
  AI text above 0.5, against 69% at full length, and no human text. Below
  about 200 characters a Chinese "Clean" verdict says little.
- **Mixed Chinese and English, and traditional characters**, were not measured:
  the corpus has no mixed texts and no separate traditional-character set.
  A text is routed to the Chinese engine only when Han characters are its main
  script.

The other 13 languages keep their status and move by at most 0.016 in AUC
(Korean 0.862 → 0.846). The multilingual weights now go to 12 engines, the
Chinese engine second (0.40) after ReMoDetect (0.89).

### Short texts in other languages

The English length pull does not apply to other languages, and short
non-English text was flagged too often: cut to 50 words, a fifth of French,
Spanish, German, Italian and Portuguese human texts scored above 45. Below
150 words the score now subtracts `82.6 * (1/words - 1/150)` from the
log-odds, fitted on 352 texts cut to 50 and 100 words so that about 5% of
short human text still lands above 45:

| Words | Human flagged (>45), before → after | AI flagged (>45), before → after |
|---|---|---|
| 50 | 20% → 5% | 69% → 46% |
| 100 | 6% → 6% | 76% → 71% |

At 50 words a quarter of the AI text drops below 45 with it: a sentence or two
does not carry enough evidence either way, and the report says so.
