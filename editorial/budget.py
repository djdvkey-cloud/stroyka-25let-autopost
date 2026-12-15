"""Budget reservation, settlement and hard spend caps ($15/month, $12 warning)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
import uuid

from .config import EditorialConfig
from .db import EditorialDB


class BudgetExceededError(RuntimeError):
    """Raised before executing a paid API request when budget caps would be exceeded."""


# Conservative pre-call estimates (USD) used for pre-reservation before API calls.
DEFAULT_ESTIMATES_USD: dict[str, float] = {
    "text": 0.06,
    "search": 0.08,
    "vision": 0.04,
    "image_flare": 0.08,
    "image_sunburst": 0.22,
    "stt": 0.02,
}


@dataclass(frozen=True)
class BudgetReservation:
    operation_id: str
    estimated_usd: float
    monthly_after_reserve: float
    warning_triggered: bool


class BudgetGuard:
    """Thread/async-safe budget guard backed by SQLite api_usage table."""

    def __init__(self, db: EditorialDB, config: EditorialConfig):
        self.db = db
        self.config = config
        self._lock = asyncio.Lock()

    @staticmethod
    def current_year_month() -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m")

    def estimate_operation(self, kind: str, model: str = "") -> float:
        if kind == "image":
            if "sunburst" in model.lower():
                return DEFAULT_ESTIMATES_USD["image_sunburst"]
            return DEFAULT_ESTIMATES_USD["image_flare"]
        return DEFAULT_ESTIMATES_USD.get(kind, 0.05)

    def get_summary(self, post_id: int | None = None) -> dict[str, float]:
        ym = self.current_year_month()
        monthly = self.db.get_monthly_spend_usd(ym)
        res = {
            "monthly_spend_usd": round(monthly, 4),
            "monthly_limit_usd": self.config.monthly_budget_usd,
            "monthly_remaining_usd": round(max(0.0, self.config.monthly_budget_usd - monthly), 4),
            "warn_threshold_usd": self.config.budget_warn_usd,
        }
        if post_id is not None:
            ps = self.db.get_post_spend_usd(post_id)
            res["post_spend_usd"] = round(ps, 4)
            res["post_limit_usd"] = self.config.post_budget_limit_usd
        return res

    async def reserve(
        self,
        *,
        kind: str,
        provider: str,
        model: str,
        post_id: int | None = None,
        estimated_usd: float | None = None,
        operation_id: str | None = None,
    ) -> BudgetReservation:
        est = float(estimated_usd if estimated_usd is not None else self.estimate_operation(kind, model))
        op_id = operation_id or f"{kind}-{uuid.uuid4().hex[:16]}"
        ym = self.current_year_month()

        async with self._lock:
            monthly_now = self.db.get_monthly_spend_usd(ym)
            if monthly_now + est > self.config.monthly_budget_usd:
                raise BudgetExceededError(
                    f"Достигнут месячный лимит бюджета (${monthly_now:.2f} / "
                    f"${self.config.monthly_budget_usd:.2f}). Платные генерации остановлены; "
                    f"утверждённые публикации, архив и загрузка своих медиа доступны."
                )
            if post_id is not None:
                post_now = self.db.get_post_spend_usd(post_id)
                if post_now + est > self.config.post_budget_limit_usd:
                    raise BudgetExceededError(
                        f"Достигнут лимит стоимости одного материала #${post_id} "
                        f"(${post_now:.2f} / ${self.config.post_budget_limit_usd:.2f})."
                    )
            self.db.reserve_usage(
                operation_id=op_id,
                post_id=post_id,
                kind=kind,
                provider=provider,
                model=model,
                estimated_usd=est,
            )
            after = monthly_now + est
            return BudgetReservation(
                operation_id=op_id,
                estimated_usd=est,
                monthly_after_reserve=round(after, 4),
                warning_triggered=after >= self.config.budget_warn_usd,
            )

    def settle(
        self,
        operation_id: str,
        actual_usd: float,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
    ) -> None:
        self.db.settle_usage(
            operation_id=operation_id,
            actual_usd=max(0.0, float(actual_usd)),
            input_tokens=input_tokens,
            output_tokens=output_tokens,
        )

    def fail(self, operation_id: str, error_text: str, actual_usd: float = 0.0) -> None:
        self.db.fail_usage(operation_id=operation_id, error_text=error_text, actual_usd=actual_usd)
