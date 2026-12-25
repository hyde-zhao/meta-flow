"""Measure (SP-10, SPEC-R5-RELEASE).

Grouped cost/quality sampling by increment class, task scale, host and check
set.  Missing values stay blank (``None``) and are counted as missing samples;
nothing is imputed or extrapolated.  False rejects are reported separately from
illegal passes.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from statistics import median
from typing import Any

DIMENSIONS = ("increment", "task_scale", "host", "check_set")
NUMERIC_METRICS = (
    "prep",
    "rework_rounds",
    "wall_clock",
    "duplicate_reads",
    "non_cached_input",
    "non_cached_output",
    "cache_read",
    "cache_write",
)
TEXT_METRICS = ("first_error_stage",)
LIST_METRICS = ("interrupt_types",)
ALL_METRICS = NUMERIC_METRICS + TEXT_METRICS + LIST_METRICS


@dataclass(frozen=True)
class CohortKey:
    increment: str = ""
    task_scale: str = ""
    host: str = ""
    check_set: str = ""

    def get(self, dimension: str) -> str:
        return str(getattr(self, dimension))

    def to_dict(self) -> dict[str, str]:
        return {dimension: self.get(dimension) for dimension in DIMENSIONS}


@dataclass(frozen=True)
class RunSample:
    session_id: str
    key: CohortKey
    prep: float | None = None
    rework_rounds: int | None = None
    first_error_stage: str | None = None
    interrupt_types: tuple[str, ...] | None = None
    wall_clock: float | None = None
    duplicate_reads: int | None = None
    non_cached_input: int | None = None
    non_cached_output: int | None = None
    cache_read: int | None = None
    cache_write: int | None = None
    required_samples: int | None = None
    sampled_samples: int | None = None
    legal_attempts: int | None = None
    false_rejects: int | None = None
    illegal_allowed: int | None = None


@dataclass(frozen=True)
class RunRecord:
    run_id: str
    samples: tuple[RunSample, ...] = ()
    schema: str = "release-r5-measure-v1"


@dataclass(frozen=True)
class Cohort:
    dimensions: tuple[str, ...] = DIMENSIONS
    filters: Mapping[str, str] | None = None
    baseline: Mapping[str, float | int | None] | None = None
    label: str = ""


@dataclass(frozen=True)
class MetricSummary:
    name: str
    values: tuple[Any, ...]
    median: float | None
    distribution: Mapping[str, int] | None
    missing: int
    total: int

    @property
    def complete(self) -> bool:
        return self.missing == 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "values": list(self.values),
            "median": self.median,
            "distribution": dict(self.distribution) if self.distribution is not None else None,
            "missing": self.missing,
            "total": self.total,
            "complete": self.complete,
        }


@dataclass(frozen=True)
class SamplingSummary:
    sampled: int | None
    required: int | None
    coverage: float | None
    missing_samples: int
    sessions: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "sampled": self.sampled,
            "required": self.required,
            "coverage": self.coverage,
            "missing_samples": self.missing_samples,
            "sessions": self.sessions,
        }


@dataclass(frozen=True)
class FalseRejectSummary:
    legal_attempts: int | None
    false_rejects: int | None
    false_reject_rate: float | None
    illegal_allowed: int | None
    missing: Mapping[str, int]

    def to_dict(self) -> dict[str, Any]:
        return {
            "legal_attempts": self.legal_attempts,
            "false_rejects": self.false_rejects,
            "false_reject_rate": self.false_reject_rate,
            "illegal_allowed": self.illegal_allowed,
            "missing": dict(self.missing),
        }


@dataclass(frozen=True)
class GroupMeasure:
    key: Mapping[str, str]
    sessions: int
    metrics: Mapping[str, MetricSummary]
    sampling: SamplingSummary
    false_reject: FalseRejectSummary
    unmeasured: tuple[str, ...]
    comparisons: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": dict(self.key),
            "sessions": self.sessions,
            "metrics": {name: summary.to_dict() for name, summary in self.metrics.items()},
            "sampling": self.sampling.to_dict(),
            "false_reject": self.false_reject.to_dict(),
            "unmeasured": list(self.unmeasured),
            "comparisons": {name: dict(value) for name, value in self.comparisons.items()},
        }


@dataclass(frozen=True)
class MeasureReport:
    run_id: str
    cohort_label: str
    dimensions: tuple[str, ...]
    filters: Mapping[str, str]
    groups: tuple[GroupMeasure, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "cohort_label": self.cohort_label,
            "dimensions": list(self.dimensions),
            "filters": dict(self.filters),
            "groups": [group.to_dict() for group in self.groups],
        }

    def group(self, **dimensions: str) -> GroupMeasure | None:
        for group in self.groups:
            if all(group.key.get(name) == value for name, value in dimensions.items()):
                return group
        return None


def _metric_summary(name: str, samples: tuple[RunSample, ...]) -> MetricSummary:
    raw_values = [getattr(sample, name) for sample in samples]
    missing = sum(1 for value in raw_values if value is None)
    present = [value for value in raw_values if value is not None]
    distribution: dict[str, int] | None = None
    numeric_median: float | None = None
    if name in NUMERIC_METRICS:
        numeric_values = [float(value) for value in present]
        numeric_median = float(median(numeric_values)) if numeric_values else None
        display_values: tuple[Any, ...] = tuple(present)
    elif name in TEXT_METRICS:
        counts: dict[str, int] = {}
        for value in present:
            counts[str(value)] = counts.get(str(value), 0) + 1
        distribution = counts
        display_values = tuple(present)
    else:
        counts = {}
        tuple_values: list[tuple[str, ...]] = []
        for value in present:
            items = tuple(str(item) for item in value)
            tuple_values.append(items)
            for item in items:
                counts[item] = counts.get(item, 0) + 1
        distribution = counts
        display_values = tuple(tuple_values)
    return MetricSummary(
        name=name,
        values=display_values,
        median=numeric_median,
        distribution=distribution,
        missing=missing,
        total=len(samples),
    )


def _sampling_summary(samples: tuple[RunSample, ...]) -> SamplingSummary:
    missing_samples = sum(
        1
        for sample in samples
        if sample.sampled_samples is None or sample.required_samples is None
    )
    if missing_samples:
        return SamplingSummary(
            sampled=None,
            required=None,
            coverage=None,
            missing_samples=missing_samples,
            sessions=len(samples),
        )
    sampled = sum(int(sample.sampled_samples or 0) for sample in samples)
    required = sum(int(sample.required_samples or 0) for sample in samples)
    coverage = (sampled / required) if required > 0 else None
    return SamplingSummary(
        sampled=sampled,
        required=required,
        coverage=coverage,
        missing_samples=0,
        sessions=len(samples),
    )


def _false_reject_summary(samples: tuple[RunSample, ...]) -> FalseRejectSummary:
    missing: dict[str, int] = {}
    totals: dict[str, int | None] = {}
    for name in ("legal_attempts", "false_rejects", "illegal_allowed"):
        values = [getattr(sample, name) for sample in samples]
        absent = sum(1 for value in values if value is None)
        if absent:
            missing[name] = absent
            totals[name] = None
        else:
            totals[name] = sum(int(value) for value in values if value is not None)
    legal_attempts = totals["legal_attempts"]
    false_rejects = totals["false_rejects"]
    rate = (
        float(false_rejects) / float(legal_attempts)
        if legal_attempts is not None and legal_attempts > 0 and false_rejects is not None
        else None
    )
    return FalseRejectSummary(
        legal_attempts=legal_attempts,
        false_rejects=false_rejects,
        false_reject_rate=rate,
        illegal_allowed=totals["illegal_allowed"],
        missing=missing,
    )


def _comparisons(
    baseline: Mapping[str, float | int | None] | None,
    metrics: Mapping[str, MetricSummary],
    sampling: SamplingSummary,
    false_reject: FalseRejectSummary,
) -> dict[str, Mapping[str, Any]]:
    if baseline is None:
        return {}
    currents: dict[str, float | int | None] = {}
    for name, summary in metrics.items():
        currents[name] = summary.median
    currents["sampling_coverage"] = sampling.coverage
    currents["false_reject_rate"] = false_reject.false_reject_rate
    result: dict[str, Mapping[str, Any]] = {}
    for name, current in currents.items():
        if name not in baseline:
            result[name] = {"status": "not_comparable", "current": current, "baseline": None, "delta": None}
            continue
        base_value = baseline.get(name)
        if base_value is None or current is None:
            result[name] = {
                "status": "not_comparable",
                "current": current,
                "baseline": base_value,
                "delta": None,
            }
            continue
        result[name] = {
            "status": "compared",
            "current": current,
            "baseline": base_value,
            "delta": float(current) - float(base_value),
        }
    return result


def Measure(run: RunRecord, cohort: Cohort | None = None) -> MeasureReport:
    """Group run samples and report metrics with missing data left blank."""
    spec = cohort or Cohort()
    for dimension in spec.dimensions:
        if dimension not in DIMENSIONS:
            raise ValueError(f"unknown cohort dimension: {dimension}")
    filters = dict(spec.filters or {})
    for name in filters:
        if name not in DIMENSIONS:
            raise ValueError(f"unknown cohort filter: {name}")

    filtered: list[RunSample] = []
    for sample in run.samples:
        if all(sample.key.get(name) == str(value) for name, value in filters.items()):
            filtered.append(sample)

    buckets: dict[tuple[str, ...], list[RunSample]] = {}
    for sample in filtered:
        group_key = tuple(sample.key.get(dimension) for dimension in spec.dimensions)
        buckets.setdefault(group_key, []).append(sample)

    groups: list[GroupMeasure] = []
    for group_key in sorted(buckets):
        samples = tuple(buckets[group_key])
        key_map = {
            dimension: group_key[index] for index, dimension in enumerate(spec.dimensions)
        }
        metrics = {name: _metric_summary(name, samples) for name in ALL_METRICS}
        sampling = _sampling_summary(samples)
        false_reject = _false_reject_summary(samples)
        unmeasured = tuple(
            sorted(name for name, summary in metrics.items() if summary.missing == summary.total)
        )
        if sampling.coverage is None:
            unmeasured = unmeasured + ("sampling_coverage",)
        comparisons = _comparisons(spec.baseline, metrics, sampling, false_reject)
        groups.append(
            GroupMeasure(
                key=key_map,
                sessions=len(samples),
                metrics=metrics,
                sampling=sampling,
                false_reject=false_reject,
                unmeasured=unmeasured,
                comparisons=comparisons,
            )
        )
    return MeasureReport(
        run_id=run.run_id,
        cohort_label=spec.label,
        dimensions=spec.dimensions,
        filters=filters,
        groups=tuple(groups),
    )
