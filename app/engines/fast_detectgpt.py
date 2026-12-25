from app.engines.base import BaseEngine
from app.schemas import EngineResult, score_to_engine_verdict


class FastDetectGPTEngine(BaseEngine):
    @property
    def name(self) -> str:
        return "Fast-DetectGPT"

    @property
    def description(self) -> str:
        return "Conditional probability curvature — AI tokens sit at peaks of the model's distribution"

    @property
    def code(self) -> str:
        return "FD"

    @property
    def engine_type(self) -> str:
        return "statistical"

    @property
    def url(self) -> str:
        return "https://arxiv.org/abs/2310.05130"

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

        if outputs["n_tokens"] < 10:
            return EngineResult(
                engine_name=self.name,
                score=0.0,
                verdict=score_to_engine_verdict(0.0),
                details="Text too short for curvature analysis.",
                description=self.description,
            )

        n_tokens = outputs["n_tokens"]
        mean_curvature = outputs["curvature"].mean().item()

        # GPT-2 Medium: AI text curvature ~0.15-0.35, human text ~-0.3 to 0.05
        if mean_curvature >= 0.30:
            score = 1.0
        elif mean_curvature <= 0.0:
            score = 0.0
        else:
            score = mean_curvature / 0.30

        return EngineResult(
            engine_name=self.name,
            score=round(min(max(score, 0.0), 1.0), 3),
            verdict=score_to_engine_verdict(score),
            details=f"Mean curvature: {mean_curvature:.3f} (higher = more AI-like, n={n_tokens} tokens)",
            description=self.description,
        )
