from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import List, Optional

from .enums import AllocationMethod, DestinationType

@dataclass(frozen=True)
class RuleInput:
    rule_id: str
    rule_name: str
    destination_type: DestinationType
    destination_id: str
    allocation_method: AllocationMethod
    allocation_value: int
    priority: int
    created_at: datetime


@dataclass(frozen=True)
class PlannedAllocation:
    rule_id: str
    rule_name: str
    destination_type: DestinationType
    destination_id: str
    requested_kobo: int
    allocated_kobo: int
    executed: bool
    skip_reason: Optional[str] = None


@dataclass(frozen=True)
class SplitPlan:
    gross_salary_kobo: int
    available_balance_kobo: int
    total_allocated_kobo: int
    remainder_kobo: int
    allocations: List[PlannedAllocation]


def compute_split_plan(
    *,
    gross_salary_kobo: int,
    available_balance_kobo: int,
    rules: List[RuleInput],
) -> SplitPlan:
    if gross_salary_kobo <= 0 or available_balance_kobo <= 0:
        return SplitPlan(
            gross_salary_kobo=gross_salary_kobo,
            available_balance_kobo=available_balance_kobo,
            total_allocated_kobo=0,
            remainder_kobo=max(0, available_balance_kobo),
            allocations=[],
        )

    ordered_rules = sorted(rules, key=lambda r: (r.priority, r.created_at, r.rule_id))
    remaining = available_balance_kobo
    total_allocated = 0
    plans: List[PlannedAllocation] = []

    for rule in ordered_rules:
        if rule.allocation_method == AllocationMethod.FIXED:
            requested = rule.allocation_value
        else:
            requested = (gross_salary_kobo * rule.allocation_value) // 10_000

        if requested <= 0:
            plans.append(
                PlannedAllocation(
                    rule_id=rule.rule_id,
                    rule_name=rule.rule_name,
                    destination_type=rule.destination_type,
                    destination_id=rule.destination_id,
                    requested_kobo=requested,
                    allocated_kobo=0,
                    executed=False,
                    skip_reason="computed_zero_amount",
                )
            )
            continue

        if remaining >= requested:
            remaining -= requested
            total_allocated += requested
            plans.append(
                PlannedAllocation(
                    rule_id=rule.rule_id,
                    rule_name=rule.rule_name,
                    destination_type=rule.destination_type,
                    destination_id=rule.destination_id,
                    requested_kobo=requested,
                    allocated_kobo=requested,
                    executed=True,
                    skip_reason=None,
                )
            )
        else:
            plans.append(
                PlannedAllocation(
                    rule_id=rule.rule_id,
                    rule_name=rule.rule_name,
                    destination_type=rule.destination_type,
                    destination_id=rule.destination_id,
                    requested_kobo=requested,
                    allocated_kobo=0,
                    executed=False,
                    skip_reason="insufficient_funds",
                )
            )

    return SplitPlan(
        gross_salary_kobo=gross_salary_kobo,
        available_balance_kobo=available_balance_kobo,
        total_allocated_kobo=total_allocated,
        remainder_kobo=remaining,
        allocations=plans,
    )
