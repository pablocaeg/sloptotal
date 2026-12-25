import math
import re
import statistics
from bisect import bisect_right

from app.engines.base import BaseEngine
from app.schemas import EngineResult, score_to_engine_verdict


def sentence_perplexities(text: str, outputs: dict, minimum: int) -> list[float] | None:
    sentences = re.split(r"(?<=[.!?])\s+", text)
    sentences = [s.strip() for s in sentences if len(s.split()) >= 5]
    if len(sentences) < minimum:
        return None

    losses = outputs["token_losses"]
    ends = outputs["token_ends"]
    if not ends:
        # Preserve the calibrated single-window sentence lengths.
        from app.engines.perplexity import _load_model

        _, tokenizer = _load_model()

    pps = []
    char_offset = 0
    end = 0
    for sentence in sentences:
        if ends:
            # Find only the predictions in this sentence. A capped sample can
            # skip whole sentences, so cumulative token counts no longer work.
            pos = text.index(sentence, char_offset)
            char_offset = pos + len(sentence)
            start = bisect_right(ends, pos)
            end = bisect_right(ends, char_offset)
        else:
            start = end
            end = min(
                start + len(tokenizer.encode(sentence, add_special_tokens=False)),
                len(losses),
            )
        if end - start >= 4:
            pps.append(math.exp(losses[start:end].mean().item()))
        if end >= len(losses):
            break
    return pps


class BurstinessEngine(BaseEngine):
    @property
    def name(self) -> str:
        return "Burstiness"

    @property
    def description(self) -> str:
        return "Measures per-sentence perplexity variance — flat rhythm suggests AI"

    @property
    def code(self) -> str:
        return "BU"

    @property
    def engine_type(self) -> str:
        return "linguistic"

    def analyze(self, text: str) -> EngineResult:
        try:
            from app.engines.gpt2_cache import get_gpt2_outputs

            outputs = get_gpt2_outputs(text)
        except Exception as e:
            return EngineResult(
                engine_name=self.name,
                score=0.0,
                verdict=score_to_engine_verdict(0.0),
                details=f"Model failed: {e}",
                description=self.description,
            )

        if outputs["n_tokens"] < 20:
            return EngineResult(
                engine_name=self.name,
                score=0.0,
                verdict=score_to_engine_verdict(0.0),
                details="Text too short for burstiness analysis.",
                description=self.description,
            )

        sentence_pps = sentence_perplexities(text, outputs, minimum=5)
        if sentence_pps is None:
            return EngineResult(
                engine_name=self.name,
                score=0.0,
                verdict=score_to_engine_verdict(0.0),
                details="Not enough sentences for burstiness analysis.",
                description=self.description,
            )

        if len(sentence_pps) < 4:
            return EngineResult(
                engine_name=self.name,
                score=0.0,
                verdict=score_to_engine_verdict(0.0),
                details="Could not compute enough sentence perplexities.",
                description=self.description,
            )

        mean_pp = statistics.mean(sentence_pps)
        stdev_pp = statistics.stdev(sentence_pps)
        cv = stdev_pp / mean_pp if mean_pp > 0 else 0

        # Low CV = uniform/flat = AI-like
        # Human CV typically 0.5-1.5+, AI CV typically 0.1-0.4
        if cv <= 0.15:
            score = 1.0
        elif cv >= 0.8:
            score = 0.0
        else:
            score = 1.0 - ((cv - 0.15) / 0.65)

        details = (
            f"Sentence perplexity CV: {cv:.3f} "
            f"(mean={mean_pp:.1f}, stdev={stdev_pp:.1f}, n={len(sentence_pps)} sentences). "
            f"{'Flat rhythm — AI-like' if score > 0.5 else 'Natural variation — human-like'}"
        )

        return EngineResult(
            engine_name=self.name,
            score=round(score, 3),
            verdict=score_to_engine_verdict(score),
            details=details,
            description=self.description,
        )
