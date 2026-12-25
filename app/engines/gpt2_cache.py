"""Share one bounded series of GPT-2 passes across the statistical engines."""

import threading
from collections import OrderedDict
from concurrent.futures import Future

import torch

from app.engines.base import fast_windows_enabled, window_starts

# Each 1,024-token context predicts at most 1,023 next tokens.
_PREDICTIONS = 1023
_MAX_CACHE = 5
_cache_lock = threading.Lock()
_cache: OrderedDict[tuple[int, bool], dict] = OrderedDict()
_distil_cache: OrderedDict[tuple[int, bool], dict] = OrderedDict()
_pending: dict[tuple[int, bool, bool], Future] = {}


def _token_stats(logits: torch.Tensor, targets: torch.Tensor) -> dict:
    """Keep only the rank, loss and curvature of each sampled prediction."""
    indices = targets.unsqueeze(1)
    ranks = (logits > logits.gather(1, indices)).sum(dim=-1)
    log_probs = torch.log_softmax(logits, dim=-1)
    actual = log_probs.gather(1, indices).squeeze(1)

    # Fast-DetectGPT: standardize the observed log probability under the model.
    probs = torch.softmax(logits, dim=-1)
    expected = (probs * log_probs).sum(dim=-1)
    variance = (probs * log_probs**2).sum(dim=-1) - expected**2
    curvature = (actual - expected) / variance.clamp(min=1e-10).sqrt()
    return {"ranks": ranks, "token_losses": -actual, "curvature": curvature}


@torch.no_grad()
def _compute(text: str, distil: bool) -> dict:
    from app.engines.cross_perplexity import _distil_lock, _load_distil_model
    from app.engines.perplexity import _load_model, _lock

    model, tokenizer = _load_distil_model() if distil else _load_model()
    lock = _distil_lock if distil else _lock
    with lock:
        encoded = tokenizer(
            text,
            return_tensors="pt",
            truncation=False,
            verbose=False,
            return_offsets_mapping=not distil,
        )
    ids = encoded.input_ids
    n = max(0, ids.size(1) - 1)
    # Keep the original minimum lengths for the two models.
    if n < (9 if distil else 5):
        return {"loss": None, "n_tokens": n}

    device = next(model.parameters()).device
    total_loss = 0.0
    count = 0
    stats = []
    token_ends = []
    # Window the prediction positions, not the input tokens. Adjacent windows
    # share one context token, so no next-token prediction falls on a seam.
    for start in window_starts(n, _PREDICTIONS, _PREDICTIONS):
        end = min(start + _PREDICTIONS, n)
        left = max(0, end - _PREDICTIONS)
        window = ids[:, left : end + 1].to(device)
        labels = window
        if left < start:
            # Give a short final window full left context, but never score a
            # target twice. GPT-2 shifts the labels internally.
            labels = window.clone()
            labels[:, : start - left + 1] = -100

        with lock:
            output = model(window, labels=labels)
            total_loss += output.loss.item() * (end - start)
            if not distil:
                logits = output.logits[0, start - left : -1].cpu()
            del output
        count += end - start
        if not distil:
            stats.append(_token_stats(logits, ids[0, start + 1 : end + 1]))
            del logits
            if n > _PREDICTIONS:
                # Absolute character offsets keep sampled losses aligned with
                # the original sentences even when the window cap skips text.
                token_ends.extend(
                    encoded.offset_mapping[0, start + 1 : end + 1, 1].tolist()
                )

    result = {"loss": total_loss / count, "n_tokens": count}
    if not distil:
        result.update({key: torch.cat([s[key] for s in stats]) for key in stats[0]})
        result["token_ends"] = token_ends
    return result


def _cached(text: str, *, distil: bool) -> dict:
    cache = _distil_cache if distil else _cache
    key = (hash(text), fast_windows_enabled())
    pending_key = (*key, distil)
    # The model lock is released between windows to let short requests through.
    # Engines sharing a text wait for its result without holding either lock.
    with _cache_lock:
        if key in cache:
            return cache[key]
        pending = _pending.get(pending_key)
        if pending is None:
            future = _pending[pending_key] = Future()
    if pending is not None:
        return pending.result()

    try:
        result = _compute(text, distil)
        with _cache_lock:
            cache[key] = result
            while len(cache) > _MAX_CACHE:
                cache.popitem(last=False)
        future.set_result(result)
        return result
    except BaseException as exc:
        future.set_exception(exc)
        raise
    finally:
        with _cache_lock:
            del _pending[pending_key]


def get_gpt2_outputs(text: str) -> dict:
    """Return pooled loss, ranks, token losses and curvature for sampled targets."""
    return _cached(text, distil=False)


def get_distil_outputs(text: str) -> dict:
    """Use the same target positions as GPT-2 for the two comparison engines."""
    return _cached(text, distil=True)


def clear_caches(text: str | None = None):
    """Free both modes of this text without evicting other running analyses."""
    with _cache_lock:
        for cache in (_cache, _distil_cache):
            if text is None:
                cache.clear()
            else:
                for fast in (False, True):
                    cache.pop((hash(text), fast), None)
