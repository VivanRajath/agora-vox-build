"""Key pool: every (API key x model) pair is a lane with its own per-minute token budget.

Groq limits tokens per minute per organisation *and per model* (measured: 8,000 TPM and 1,000
requests a day for gpt-oss-120b, qwen3.8-27b and gpt-oss-20b each). So one key is three budgets,
and five keys from five organisations are fifteen. Rotating to another key only after a 429 wastes
almost all of that. The pool instead sends each request to the lane with the most room right now,
so parallel work (the split builder's sections) spreads across every lane at once.

Bookkeeping per lane:
  - a 60-second ledger of tokens: a request reserves its estimate (prompt + reply budget) before it
    is sent, and the reservation is replaced by the real usage when the reply comes back
  - the real limits, learned from Groq's x-ratelimit-* response headers
  - a cool-down after a 429 (until Groq's reset time), and after a day's requests are used up

Nothing here sends a request; llm.py asks for a lane, calls the API, and reports back.
"""
import asyncio
import logging
import re
import time
from collections import deque
from dataclasses import dataclass, field

from . import config

log = logging.getLogger("vox-build.keypool")

WINDOW = 60.0


@dataclass
class Lane:
    provider: str
    key_index: int          # 1-based position among the provider's keys (never the key itself)
    api_key: str = field(repr=False)
    base_url: str
    model: str
    rank: int               # 0 = the model asked for; higher = a fallback model
    tpm: int                # tokens per minute (learned from headers)
    ledger: deque = field(default_factory=deque)   # (time, tokens, reservation id)
    cool_until: float = 0.0
    requests_left: int | None = None
    used_total: int = 0
    calls: int = 0

    @property
    def label(self) -> str:
        return f"key {self.key_index} / {self.model.split('/')[-1]}"

    def used(self, now: float) -> int:
        while self.ledger and now - self.ledger[0][0] > WINDOW:
            self.ledger.popleft()
        return sum(t for _, t, _ in self.ledger)

    def room(self, now: float) -> int:
        if now < self.cool_until or self.requests_left == 0:
            return 0
        return self.tpm - self.used(now)

    def free_at(self, need: int, now: float) -> float:
        """When this lane will have `need` tokens of room (entries age out of the window)."""
        if now < self.cool_until:
            return self.cool_until
        if self.requests_left == 0:
            return now + 3600
        excess = self.used(now) + need - self.tpm
        for ts, tokens, _ in self.ledger:
            if excess <= 0:
                break
            excess -= tokens
            if excess <= 0:
                return ts + WINDOW
        return now if excess <= 0 else now + WINDOW


class Pool:
    def __init__(self):
        self.lanes: dict[tuple, Lane] = {}
        self.lock = asyncio.Lock()
        self._next_id = 0

    def lanes_for(self, provider: str, creds: list[dict], models: list[str]) -> list[Lane]:
        out = []
        for rank, model in enumerate(models):
            for i, cred in enumerate(creds, 1):
                key = (provider, cred["api_key"], cred.get("base_url", ""), model)
                lane = self.lanes.get(key)
                if lane is None:
                    lane = self.lanes[key] = Lane(provider, i, cred["api_key"], cred.get("base_url", ""), model, rank,
                                                  default_tpm(provider, model))
                lane.rank = rank
                out.append(lane)
        return out

    async def acquire(self, lanes: list[Lane], need: int, exclude: set | None = None) -> tuple[Lane, int]:
        """The best lane with room for `need` tokens (the asked-for model first, then the most room),
        waiting for room when every lane is busy. Returns (lane, reservation id)."""
        exclude = exclude or set()
        candidates = [l for l in lanes if id(l) not in exclude] or lanes
        need = min(need, max(l.tpm for l in candidates))  # never wait for room no lane can ever have
        while True:
            async with self.lock:
                now = time.monotonic()
                fits = [l for l in candidates if l.room(now) >= need]
                if fits:
                    # Prefer the asked-for model; among equals, the lane with the most room (spreads parallel work).
                    lane = min(fits, key=lambda l: (l.rank, -l.room(now)))
                    self._next_id += 1
                    lane.ledger.append((now, need, self._next_id))
                    return lane, self._next_id
                wait = min(l.free_at(min(need, l.tpm), now) for l in candidates) - now
            await asyncio.sleep(min(max(wait, 0.5), 30))

    def settle(self, lane: Lane, reservation: int, tokens: int | None, headers=None) -> None:
        """Replace a reservation with what the call really used, and learn the lane's limits."""
        for i, (ts, est, rid) in enumerate(lane.ledger):
            if rid == reservation:
                lane.ledger[i] = (ts, est if tokens is None else tokens, rid)
                break
        if tokens:
            lane.used_total += tokens
            lane.calls += 1
        if headers is not None:
            learn(lane, headers)

    def cool(self, lane: Lane, reservation: int, headers=None, seconds: float = 20.0) -> None:
        """A 429: the lane rests until Groq says its budget resets."""
        self.settle(lane, reservation, 0, headers)
        reset = parse_duration((headers or {}).get("retry-after") or (headers or {}).get("x-ratelimit-reset-tokens") or "")
        lane.cool_until = time.monotonic() + (reset or seconds)

    def usage(self) -> list[dict]:
        now = time.monotonic()
        return [{"lane": l.label, "tpm": l.tpm, "used_last_minute": l.used(now), "calls": l.calls, "tokens": l.used_total}
                for l in sorted(self.lanes.values(), key=lambda l: (l.key_index, l.model))]


def default_tpm(provider: str, model: str) -> int:
    if provider == "groq":
        return config.POOL_TPM
    return 10**9  # paid providers: no per-minute bookkeeping


def parse_duration(text: str) -> float:
    """Groq's reset values: "7.66s", "1m2.5s", "120ms", or plain seconds."""
    text = (text or "").strip()
    if not text:
        return 0.0
    try:
        return float(text)
    except ValueError:
        pass
    total = 0.0
    for value, unit in re.findall(r"([\d.]+)(ms|h|m|s)", text):
        total += float(value) * {"ms": 0.001, "s": 1, "m": 60, "h": 3600}[unit]
    return total


def learn(lane: Lane, headers) -> None:
    def num(name):
        try:
            return int(float(headers.get(name)))
        except (TypeError, ValueError):
            return None
    limit = num("x-ratelimit-limit-tokens")
    if limit:
        lane.tpm = limit
    left = num("x-ratelimit-remaining-requests")
    if left is not None:
        lane.requests_left = left


def estimate(text_chars: int, max_tokens: int) -> int:
    """Tokens a request will count against the per-minute budget: the prompt (measured on Groq: ~3.9 characters a
    token; 3.8 keeps a margin) plus the reply budget."""
    return int(text_chars / 3.8) + max_tokens


POOL = Pool()
