from __future__ import annotations
from dataclasses import dataclass

@dataclass(frozen=True)
class RetryPolicy:
    attempts: int = 4
    base_delay: float = 1.0
    max_delay: float = 15.0
    def delay(self, attempt: int) -> float:
        return min(self.base_delay * (2 ** max(0,attempt)), self.max_delay)
