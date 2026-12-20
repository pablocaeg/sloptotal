# Fast-first web scans

A full analysis runs 24 engines and costs minutes of CPU. On a busy server most of a visitor's wait is the queue, not the analysis. The fast model (`SlopTotal Multilingual Fast`, see [MODELS.md](MODELS.md)) answers in about a second. Fast-first puts the two together on one report: the fast verdict at once, the engine table filling in after it, the expensive engines only when they are needed.

It is a mode of the web endpoint (`POST /api/web/analyze`), off by default. `/api/analyze` and every other endpoint behave as before, whatever the settings.

## What happens to a scan

A web scan sent with `mode: "auto"` on a server with `SLOPTOTAL_WEB_FAST_FIRST=1`:

1. **At once.** The fast model and the six instant checks run in the fast lane. The report is complete from this moment: its score is the fast model's score.
2. **Then, one of two things**, decided by that score:
   - **The fast model is sure** (the score is outside `SLOPTOTAL_FAST_FIRST_UNSURE`). The cheap engines run by themselves in a background lane and their rows fill in. The score does not move. The other engines read "On request" and run when the visitor asks for the full analysis.
   - **The fast model is not sure** (the score is inside the range). The full analysis starts by itself, through the same queue as any full analysis. Until it ends the page shows the fast score without a verdict. It starts for someone who is reading the report: the report page sets it off by still asking for progress three seconds after the verdict, and if the page has stopped asking by the time its turn in the queue comes, the turn goes to the next analysis and the page gets its own when it comes back. A script that submits one text after another and only reads the fast score therefore queues nothing.
3. **When a full analysis ends**, asked for or not, the report's score becomes the calibrated ensemble score: the same function on the same engine scores as a report from `/api/analyze`, so the same number.

A scan sent with `mode: "fast"` (the visitor picked "Fast" by hand) is fast-first in any language and never starts the full analysis by itself. `mode: "full"` is the full analysis. A request without `mode` behaves exactly as before this feature: the `fast` flag decides.

`mode: "auto"` falls back to the full analysis when the switch is off, the fast model is not installed, the text's language is in `SLOPTOTAL_FAST_FIRST_FULL_LANGS`, or the fast lane's queue is full (`SLOPTOTAL_FAST_QUEUE`, which keeps turning away only requests that asked for the fast mode). The answer says which one started (`"mode": "fast_first" | "fast" | "full"`); it is `"full"` too when the cache already held a full analysis of the text.

The same text sent again while its fast report is being written (a double click, two tabs) gets that report, not a second one.

## Every row is a result or a state

The table never shows a number an engine did not produce on this text. A row is one of:

| Row | Meaning |
|---|---|
| a score | the engine ran on this text |
| running | it is running now |
| queued | it will run by itself, or it waits for a worker of the full analysis |
| on request | it has not run; "run the full analysis" starts it |
| not available | the engine cannot score this language or this length |
| error | it failed |

The count of engines that flag the text is taken over the engines that produced a score, and says so ("3 of 9 engines that have run"). The rows keep one order, the one they get their results in (the fast model, the instant checks, the background engines, the rest): the `staged` object carries it as `order`, so the table reads the same while it fills, when it is done and when the report is opened again.

`GET /api/web/report/{id}/progress` returns the scores, the rows and these states without the text; the report page polls it while anything is queued or running. `GET /api/report/{id}` carries the same `staged` object for a fast-first report and is unchanged for any other.

## Which engines run when

| Step | Engines | Why |
|---|---|---|
| At once | the fast model, the six instant checks | about a second of CPU |
| Background | the two tiny classifiers (BERT RAID, E5) and the eight engines built on the shared GPT-2 pass | an eighth to a quarter of the CPU of everything past the fast verdict (table under "CPU"): one GPT-2 pass feeds eight rows |
| On request, or when the fast model is not sure | Desklib, ReMoDetect, SuperAnnotate and the four other classifiers (seven engines) | the rest of the CPU; the three large models are the costliest engines |

The background lane has its own threads (`SLOPTOTAL_BACKGROUND_WORKERS`, default 2, one report each) and gives way: it starts an engine only while the full and short lanes have a free slot and nobody queued, and it drops a report it could not serve for two minutes (its rows then read "On request"). It also only works for someone who is looking: a report whose page has not asked for progress in 20 seconds stops after the engine it is on, and picks up again if the page comes back.

When the visitor asks for the full analysis, everything still missing runs in the full or short lane like any full analysis, with the same queue, limits and position. Results the background lane already stored are kept, not computed again. It has the time limit of any full analysis (15 minutes): past it, or if it cannot start when its turn comes, the lane's slot is freed, the report keeps its fast score and offers the full analysis again.

## Where the fast model is not relied on

The fast model ranks texts better than the ensemble on both published corpora, but its own score bands are conservative: it almost never puts human text at 55 or above, and it leaves most AI text between 20 and 55. Measured with the model as the server runs it (ONNX INT8, 512 tokens), against the ensemble scores stored in `tests/eval/`:

| Corpus | Texts (human / AI) | | Fast model alone | Ensemble | Fast-first, 24 to 55 sent to the full analysis |
|---|---|---|---|---|---|
| SlopBench (English) | 1,626 / 2,162 | ROC-AUC | 0.987 | 0.956 | |
| | | human text at 55 or above | 0.0% | 0.9% | 0.2% |
| | | AI text at 55 or above | 51.3% | 67.4% | 72.8% |
| | | AI text under 30 ("clean") | 24.0% | 12.9% | 15.1% |
| Multilingual-14 | 713 / 1,118 | ROC-AUC | 0.942 | 0.923 | |
| | | human text at 55 or above | 0.1% | 2.9% | 1.4% |
| | | AI text at 55 or above | 26.1% | 62.9% | 59.5% |
| | | AI text under 30 ("clean") | 60.7% | 12.6% | 28.9% |

So the fast verdict alone would call "clean" a large share of AI text that the full analysis flags. The unsure range fixes this where it happens. From 55 up the fast model is almost never looking at human text, under 24 it is rarely looking at AI text that the ensemble would flag, and between the two, where about half of all AI text lands, the full analysis decides, as it did before fast-first:

| Range | SlopBench: human / AI text sent to the full analysis | AI at 55 or above | human at 55 or above | Multilingual-14: human / AI sent | AI at 55 or above | human at 55 or above |
|---|---|---|---|---|---|---|
| 20-55 | 12.3% / 46.3% | 74.8% | 0.4% | 32.1% / 69.1% | 62.8% | 2.2% |
| 22-55 | 8.1% / 44.9% | 74.0% | 0.3% | 12.9% / 62.2% | 62.3% | 1.8% |
| 24-55 (default) | 4.2% / 42.6% | 72.8% | 0.2% | 3.9% / 47.7% | 59.5% | 1.4% |
| 26-55 | 1.9% / 39.3% | 71.0% | 0.1% | 1.5% / 35.3% | 54.7% | 1.0% |
| 30-55 | 0.3% / 24.7% | 63.2% | 0.1% | 0.3% / 13.1% | 38.2% | 0.4% |
| off | 0.0% / 0.0% | 51.3% | 0.0% | 0.0% / 0.0% | 26.1% | 0.1% |

`SLOPTOTAL_FAST_FIRST_UNSURE` (default `24-55`, upper edge excluded) sets the range. `off` removes it: every fast score then stands until the visitor asks for more. A lower first number sends more scans to the full analysis and catches a little more; a higher one saves CPU and misses more.

Two limits of these figures. The corpus texts are short (median about 200 words), so they say little about the 512-token cut: on a long text the fast model reads only the beginning (about 380 words), and the page says so. And the ensemble scores they are compared with are the stored results of 2026-09-30, from before the Chinese engine was added.

## Languages

With the unsure range in place, per language on Multilingual-14 (human / AI texts; share scored 55 or above):

| Language | Texts (human / AI) | AI at 55 or above: fast alone | ensemble | fast-first | AI under 30: ensemble | fast-first | Human at 55 or above: ensemble | fast-first |
|---|---|---|---|---|---|---|---|---|
| Chinese (`zh`) | 60 / 90 | 45.6% | 88.9% | 92.2% | 2.2% | 3.3% | 0.0% | 0.0% |
| Russian (`ru`) | 41 / 74 | 29.7% | 81.1% | 75.7% | 4.1% | 13.5% | 2.4% | 2.4% |
| Spanish (`es`) | 60 / 74 | 75.7% | 95.9% | 95.9% | 0.0% | 1.4% | 3.3% | 1.7% |
| Portuguese (`pt`) | 60 / 75 | 56.0% | 90.7% | 89.3% | 5.3% | 6.7% | 3.3% | 1.7% |
| French (`fr`) | 60 / 77 | 42.9% | 88.3% | 88.3% | 2.6% | 6.5% | 3.3% | 1.7% |
| Japanese (`ja`) | 44 / 67 | 7.5% | 80.6% | 79.1% | 7.5% | 10.4% | 4.5% | 2.3% |
| Hindi (`hi`) | 40 / 78 | 3.8% | 0.0% | 3.8% | 48.7% | 70.5% | 2.5% | 0.0% |
| German (`de`) | 60 / 94 | 22.3% | 63.8% | 59.6% | 18.1% | 33.0% | 3.3% | 1.7% |
| Italian (`it`) | 60 / 98 | 39.8% | 84.7% | 78.6% | 9.2% | 19.4% | 5.0% | 1.7% |
| Polish (`pl`) | 48 / 75 | 18.7% | 57.3% | 53.3% | 8.0% | 26.7% | 4.2% | 4.2% |
| Dutch (`nl`) | 60 / 74 | 13.5% | 83.8% | 64.9% | 4.1% | 27.0% | 1.7% | 0.0% |
| Arabic (`ar`) | 40 / 95 | 1.1% | 12.6% | 11.6% | 26.3% | 66.3% | 2.5% | 0.0% |
| Turkish (`tr`) | 40 / 73 | 2.7% | 24.7% | 17.8% | 30.1% | 60.3% | 2.5% | 2.5% |
| Korean (`ko`) | 40 / 74 | 4.1% | 32.4% | 25.7% | 6.8% | 54.1% | 2.5% | 0.0% |

"Fast-first" is the fast model's score outside the range and the ensemble's inside it, which is what the visitor ends up with.

In German, Italian, Polish, Dutch, Arabic, Turkish and Korean fast-first leaves clearly more AI text under 30 than the full analysis does (10 points or more): the fast model puts much of the AI text of those languages below the range, where nothing checks it. In Hindi neither works (the ensemble does not separate Hindi at all, ROC-AUC 0.51), so it stays as it was. Those eight are the default of `SLOPTOTAL_FAST_FIRST_FULL_LANGS`: a `mode: "auto"` scan in one of them gets the full analysis, as before. Russian is the nearest to the line among the rest. Set the variable to an empty value to drop the list, or to your own.

On the six languages other than English that stay fast-first (Chinese, Russian, Spanish, Portuguese, French, Japanese: 325 human and 457 AI texts) the ensemble puts 87.7% of AI text at 55 or above and 3.5% under 30; fast-first 87.1% and 6.8%, with 1.5% of human text at 55 or above against 2.2%.

## CPU

Measured on one machine, two CPUs, one torch thread, with texts built from the evaluation corpora at six lengths, from a short paragraph to a long article (CPU seconds of the server process per scan):

| Words | Full analysis before (two torch threads) | Fast verdict | Fast verdict and background rows | The rest, when asked for |
|---|---|---|---|---|
| English, 90 | 15 s | 0.2 s | 2.5 s | 8 s |
| English, 240 | 30 s | 0.4 s | 6.9 s | 19 s |
| English, 500 | 77 s | 0.9 s | 17 s | 49 s |
| English, 1,050 | 152 s | 1.1 s | 27 s | 108 s |
| English, 2,100 | 222 s | 1.0 s | 30 s | 167 s |
| English, 6,000 | 234 s | 1.1 s | 32 s | 170 s |
| Chinese, 99 | 39 s | 0.3 s | 10 s | 22 s |
| Chinese, 255 | 112 s | 0.8 s | 26 s | 73 s |
| Chinese, 503 | 176 s | 0.9 s | 24 s | 140 s |
| Chinese, 1,057 | 227 s | 1.0 s | 27 s | 186 s |
| Chinese, 2,110 | 220 s | 1.2 s | 27 s | 174 s |
| Chinese, 5,997 | 225 s | 1.2 s | 28 s | 177 s |

The "before" column is the code before this change with two torch threads; the other columns are this code with one. The fast verdict was on screen in 0.3 to 1.8 seconds. The background rows were all in after 3 seconds on the shortest text and about 30 seconds on the long ones, on two CPUs. On all twelve texts the score after the full analysis was the same, to the decimal, as the full analysis gave before.

Taking, as an assumption, a mix of these lengths with a mean of about 1,600 words, a full analysis costs 119 CPU seconds in English and 163 in Chinese, and a fast-first scan that stops at the background rows 19 and 23. What a visit costs on average depends on how many scans land in the unsure range and how many visitors ask for the full analysis. As a worked example, assuming about 43% of English and 28% of Chinese fast scores fall in the range and a mostly English mix:

| Visitors who ask for the full analysis | CPU seconds per scan | Against the full analysis before |
|---|---|---|
| none | 58 | 60% less |
| one in ten | 65 | 55% less |
| one in four | 76 | 48% less |
| (full analysis before) | 146 | |

The range is the knob: at `26-55` the first row is 65% less, with the rule off 85% less, at the price in the tables above.

## Settings

| Variable | Default | |
|---|---|---|
| `SLOPTOTAL_WEB_FAST_FIRST` | off | the switch. Off: `mode: "auto"` is the full analysis |
| `SLOPTOTAL_FAST_FIRST_UNSURE` | `24-55` | fast scores that start the full analysis by themselves; `off` for none. Anything else keeps the default and logs a warning |
| `SLOPTOTAL_FAST_FIRST_FULL_LANGS` | `ar,de,hi,it,ko,nl,pl,tr` | languages whose default stays the full analysis |
| `SLOPTOTAL_BACKGROUND_WORKERS` | `2` | background lane threads; `0` turns the lane off |

It needs `SLOPTOTAL_WEB_FAST_ONNX=1` and the fast model's files (`SLOPTOTAL_FAST_ONNX_DIR`). The switch is off by default because the fast model is not part of the default download; without it nothing changes for anyone.

Both variables are read when the server starts: set them in its environment and restart it (with Docker, recreate the container). `GET /health` then says what is in effect, without sending an analysis:

```json
"fast_first": {"active": true, "switch": true, "fast_model": true,
               "unsure_range": [24.0, 55.0],
               "full_languages": ["ar", "de", "hi", "it", "ko", "nl", "pl", "tr"],
               "background_workers": 2}
```

`active` is the one to read: the switch is on and the fast model is loaded.

## Switched off

With the switch off the server answers as it did before this feature. `mode: "auto"` is the full analysis. A fast report (`+fast_onnx`) is the plain fast report: no `staged` object, no background engines, and the two routes above answer 404. Link previews are unchanged.

## Cached reports

A fast-first report whose full analysis has run is stored under its own tag (`+fast_first_full`), apart from both the fast reports and the reports of `/api/analyze`. A request for a full analysis is never answered with a report that only has the fast score, and a fast-first scan is never answered with a half-window report of the older fast mode (`+fast`): that one cannot be completed.

Turning the switch on: a fast report already in the cache (made by the "Fast" option before) is reused for the same text and continued in place, so its link gains rows and, if its full analysis runs, the ensemble score. Its preview card is cached by link-preview apps for as long as they were told when it was drawn.

Turning it off again: nothing is deleted. Fast reports go back to being plain fast reports, with the rows they have. Reports completed while it was on keep their ensemble score and say so. Nothing left half-done keeps running: the background lane and the queued full analyses live in memory and end with the restart; their reports keep the fast score.

## Link previews

`GET /api/report/{id}/preview` and `og.png` follow the page. A fast report in the unsure range has no verdict on the page, so its preview title and card carry the score alone. While a fast report can still become an ensemble report its card is cached for five minutes, not for good.
