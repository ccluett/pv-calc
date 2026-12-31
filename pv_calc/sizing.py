"""The bounded thickness sizing operations: tube, plate, and smooth-buckling size."""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, cast

from pv_calc.assessment import margin_meets_target
from pv_calc.contracts import (
    CALC_SCHEMA_VERSION,
    PLATE_SIZE_OPERATION_VERSION,
    PLATE_SIZING_BENDING_CHECK,
    PLATE_SIZING_DEFLECTION_CHECK,
    SMOOTH_BUCKLING_SIZE_OPERATION_VERSION,
    SMOOTH_BUCKLING_SIZING_CHECK_SET,
    SMOOTH_BUCKLING_SIZING_LOAD_CASE,
    SMOOTH_BUCKLING_SIZING_RADIUS_CONVENTION,
    TUBE_SIZE_OPERATION_VERSION,
    TUBE_SIZING_CHECK,
    TUBE_SIZING_CHECK_SET,
    DerivedBranchBoundary,
    FixedCylinderRadius,
    QuantityInput,
    ExcludedThicknessInterval,
    NormalizedThicknessBounds,
    PlateSizeRequest,
    PlateSizingBracket,
    PlateSizingCheckName,
    PlateSizingMetadata,
    PlateSizingPoint,
    PlateSizingStateChange,
    SizingCheckName,
    SmoothBucklingSizeRequest,
    SmoothBucklingSizingBracket,
    SmoothBucklingSizingMetadata,
    SmoothBucklingSizingPoint,
    SmoothBucklingSizingStateChange,
    TubeSizeRequest,
    TubeSizingBracket,
    TubeSizingMetadata,
    TubeSizingPoint,
    TubeSizingStateChange,
    _millimeters,
    _quantity,
    _to_unit,
)
from pv_calc.errors import CalcCliError
from pv_calc.evaluate import (
    _calculate_plate_result,
    _calculate_smooth_buckling_result,
    _calculate_tube_result,
)
from pv_calc.pressure_vessel import (
    SMOOTH_CYLINDER_PLASTICITY_PENDING_REASON,
    FlatCircularPlateResult,
    SmoothCylinderBucklingResult,
    TubeStressResult,
    _thin_shell_wall_limit,
    shell_mid_surface_radius,
)
from pv_calc.resolve import MaterialSource, ResolvedMaterial, _resolve_material
from pv_calc.serialize import _json_text, _response, _serialize_result

_SIZING_MAX_BISECTION_ITERATIONS = 100
_SIZING_RELATIVE_THICKNESS_TOLERANCE = 1.0e-9
_SIZING_ABSOLUTE_THICKNESS_TOLERANCE_MM = 1.0e-9
_SIZING_MARGIN_COMPARISON_TOLERANCE = 1.0e-12
# A derived branch boundary is a real number; the branch a kernel reports flips
# at a representable one. Only a few units in the last place separate the two,
# and a boundary that moves no branch within that window does not split these
# bounds at all.
_SIZING_MAX_BRANCH_SNAP_STEPS = 8


@dataclass(frozen=True)
class _SizingSample:
    """One evaluated thickness, with the labels the solver reasons on.

    ``branch`` names the continuous piece the sample sits on: the solver splits
    the bounds where it changes, brackets only inside one piece, and requires
    every check to rise against its target along each piece. ``states`` carries
    every reported label, that one included, so a change in any of them is
    reported even when it moves no branch.
    """

    thickness_mm: float
    branch: str
    states: dict[str, str]
    check_margins: dict[str, float]
    # Withheld formula values never enter the target calculation. The details
    # explain which required outputs are unavailable. Any released check
    # margins remain available for reporting, including known failures.
    unavailable_details: dict[str, Any] | None = None

    @property
    def eligible(self) -> bool:
        return self.unavailable_details is None

    @property
    def minimum_margin(self) -> float:
        return min(self.check_margins.values())


def _target_slack(sample: _SizingSample, check_targets: Mapping[str, float]) -> float:
    """How far the closest-to-binding check sits above its own target margin.

    Each declared check carries its own target because they are not all
    margins: a plate's caller-supplied centre-deflection limit is a limit, met
    at margin zero, while a bending target is a margin. Where every target is
    the same number this is the minimum margin shifted by it, which is what
    both wall-thickness operations ask for.
    """
    # Preserve the measured margins. A shortfall inside the same equality
    # tolerance as the forward check has zero decision slack.
    def slack(margin: float, target: float) -> float:
        if margin < target and margin_meets_target(margin, target):
            return 0.0
        return margin - target

    return min(slack(margin, check_targets[name]) for name, margin in sample.check_margins.items())


@dataclass(frozen=True)
class _SizingStateChange:
    """Two adjacent samples that report different values of one state."""

    lower: _SizingSample
    upper: _SizingSample
    from_state: str
    to_state: str

    @property
    def margin_jump(self) -> float:
        return self.upper.minimum_margin - self.lower.minimum_margin


@dataclass(frozen=True)
class _SizingSolution:
    """The thickness the shared solver selected, and its evidence."""

    selected: _SizingSample
    solution_type: Literal["lower_bound", "branch_start", "interior_root", "stock_candidate"]
    bracket: tuple[_SizingSample, _SizingSample] | None
    samples: tuple[_SizingSample, ...]
    bisection_iterations: int
    thickness_tolerance_mm: float
    excluded_intervals: tuple[tuple[_SizingSample, _SizingSample], ...]
    stock_candidates: tuple[dict[str, Any], ...] = ()


def _stock_values(values: list[QuantityInput] | None) -> list[float] | None:
    if values is None:
        return None
    converted = [
        _to_unit(value, "mm", f"inputs.stock_thicknesses.{index}")
        for index, value in enumerate(values)
    ]
    if any(value <= 0 for value in converted):
        raise CalcCliError("invalid_request", "stock thicknesses must be positive")
    return converted


def _fixed_radius(
    inputs: FixedCylinderRadius, upper_bound_mm: float,
) -> tuple[float | None, float | None]:
    inner = (
        _to_unit(inputs.internal_radius, "mm", "inputs.internal_radius")
        if inputs.internal_radius is not None else None
    )
    outer = (
        _to_unit(inputs.external_radius, "mm", "inputs.external_radius")
        if inputs.external_radius is not None else None
    )
    radius = inner if inner is not None else outer
    if radius is None or radius <= 0:
        raise CalcCliError("invalid_request", "the fixed radius must be positive")
    if outer is not None and upper_bound_mm >= outer:
        raise CalcCliError(
            "invalid_bounds",
            "wall thickness upper bound must be smaller than external_radius to retain a positive bore",
        )
    return inner, outer


def _positive_sizing_pressure(pressure_mpa: float) -> float:
    if pressure_mpa <= 0:
        raise CalcCliError("invalid_request", "sizing requires positive design pressure")
    return pressure_mpa


def _solve_stock_thickness(
    *,
    candidates_mm: list[float],
    lower_bound_mm: float,
    upper_bound_mm: float,
    bounds_variable: str,
    check_targets: Mapping[str, float],
    evaluate: Callable[[float], _SizingSample],
) -> _SizingSolution:
    """Check every supplied stock size independently, retaining caller order.

    No continuity, applicability, or monotonicity is inferred between stock
    sizes. Out-of-bounds values remain visible but cannot be selected.
    """
    _validate_thickness_bounds(lower_bound_mm, upper_bound_mm, variable=bounds_variable)
    rows: list[dict[str, Any]] = []
    samples: list[_SizingSample] = []
    passing: list[_SizingSample] = []
    for index, thickness in enumerate(candidates_mm):
        row: dict[str, Any] = {
            "candidate_index": index,
            "thickness": _quantity(thickness, "mm"),
        }
        if not lower_bound_mm <= thickness <= upper_bound_mm:
            row["outcome"] = "outside_bounds"
        else:
            sample = evaluate(thickness)
            samples.append(sample)
            row["check_margins"] = sample.check_margins
            row["states"] = sample.states
            if not sample.eligible:
                row["outcome"] = "unavailable"
                row["details"] = sample.unavailable_details
            elif _target_slack(sample, check_targets) < 0:
                row["outcome"] = "fails_targets"
            else:
                row["outcome"] = "meets_targets"
                passing.append(sample)
        rows.append(row)
    if not passing:
        raise CalcCliError(
            "no_reliable_solution",
            "no supplied stock thickness has every required output and meets every target within bounds",
            [{"stock_candidates": rows}],
        )
    selected = min(passing, key=lambda sample: sample.thickness_mm)
    return _SizingSolution(
        selected=selected,
        solution_type="stock_candidate",
        bracket=None,
        samples=tuple(sorted(samples, key=lambda sample: sample.thickness_mm)),
        bisection_iterations=0,
        thickness_tolerance_mm=0.0,
        excluded_intervals=(),
        stock_candidates=tuple(rows),
    )


def _stock_metadata(solution: _SizingSolution) -> dict[str, Any]:
    return {"stock_candidates": list(solution.stock_candidates)} if solution.stock_candidates else {}


def _sizing_state_changes(
    samples: Sequence[_SizingSample],
    state_name: str,
) -> list[_SizingStateChange]:
    changes: list[_SizingStateChange] = []
    for lower, upper in zip(samples, samples[1:]):
        # Regime labels remain known when a required capacity is unavailable;
        # governing checks do not. Report only labels present at both ends.
        if state_name not in lower.states or state_name not in upper.states:
            continue
        from_state = lower.states[state_name]
        to_state = upper.states[state_name]
        if from_state == to_state:
            continue
        changes.append(
            _SizingStateChange(
                lower=lower,
                upper=upper,
                from_state=from_state,
                to_state=to_state,
            )
        )
    return changes


def _branch_split(
    *,
    boundary_mm: float,
    branch: str,
    lower_mm: float,
    upper_mm: float,
    sample: Callable[[float], _SizingSample],
) -> tuple[float, float] | None:
    """Place a derived branch boundary on the representable values around it.

    Returns the last thickness still on ``branch`` and the first past it, or
    None when no branch change is observed within a few units in the last place
    of the derived boundary, which means it separates nothing inside these
    bounds. Subtracting a fixed epsilon can skip a valid solution on the low
    side, and one nextafter is not always enough for a given floating-point
    radius, so the walk is stepwise in both directions.
    """
    low_mm = boundary_mm
    for _ in range(_SIZING_MAX_BRANCH_SNAP_STEPS):
        if sample(low_mm).branch == branch:
            break
        low_mm = math.nextafter(low_mm, -math.inf)
        if low_mm < lower_mm:
            return None
    else:
        return None
    high_mm = math.nextafter(low_mm, math.inf)
    for _ in range(_SIZING_MAX_BRANCH_SNAP_STEPS):
        if high_mm > upper_mm:
            return None
        if sample(high_mm).branch != branch:
            return low_mm, high_mm
        low_mm = high_mm
        high_mm = math.nextafter(high_mm, math.inf)
    return None


def _validate_thickness_bounds(
    lower_bound_mm: float,
    upper_bound_mm: float,
    *,
    variable: str,
) -> None:
    if (
        not math.isfinite(lower_bound_mm)
        or not math.isfinite(upper_bound_mm)
        or lower_bound_mm <= 0
        or upper_bound_mm <= lower_bound_mm
    ):
        raise CalcCliError(
            "invalid_bounds",
            f"{variable} bounds must be finite and positive, with lower less than upper",
            [
                {
                    "lower": _quantity(lower_bound_mm, "mm"),
                    "upper": _quantity(upper_bound_mm, "mm"),
                }
            ],
        )


def _solve_thickness(
    *,
    lower_bound_mm: float,
    upper_bound_mm: float,
    bounds_variable: str,
    check_targets: Mapping[str, float],
    evaluate: Callable[[float], _SizingSample],
    partition_thicknesses: Sequence[float] | Callable[[], Sequence[float]],
    branch_label: str,
    failure_details: Callable[[tuple[_SizingSample, ...]], list[dict[str, Any]]],
    stock_thicknesses_mm: list[float] | None = None,
) -> _SizingSolution:
    """Select the smallest model-eligible thickness that meets every target.

    The lower bound wins outright when it already meets every check's own
    target, before anything else here is evaluated; partition thicknesses
    passed as a sequence were already computed by the caller. Otherwise the
    bounds are split at every supplied branch-boundary thickness so that each
    interval carries one continuous branch, and the intervals are walked in
    ascending thickness until one either opens at a thickness that already
    meets them or has failing and passing ends, which is bisected.
    Known applicability boundaries also partition the domain. A wholly
    withheld interval is excluded, never used as a failing target bracket.
    Missing outputs are not inferred; any independently released check
    margins are retained in the exclusion report.
    The slack against those targets is only assumed monotonic inside a branch,
    and that assumption is checked against every evaluated sample before a
    solution is returned.
    """
    if stock_thicknesses_mm is not None:
        return _solve_stock_thickness(
            candidates_mm=stock_thicknesses_mm,
            lower_bound_mm=lower_bound_mm,
            upper_bound_mm=upper_bound_mm,
            bounds_variable=bounds_variable,
            check_targets=check_targets,
            evaluate=evaluate,
        )
    _validate_thickness_bounds(
        lower_bound_mm,
        upper_bound_mm,
        variable=bounds_variable,
    )

    def thickness_tolerance(thickness_mm: float) -> float:
        return max(
            _SIZING_ABSOLUTE_THICKNESS_TOLERANCE_MM,
            _SIZING_RELATIVE_THICKNESS_TOLERANCE * thickness_mm,
        )

    cache: dict[float, _SizingSample] = {}

    def sample(thickness_mm: float) -> _SizingSample:
        cached = cache.get(thickness_mm)
        if cached is not None:
            return cached
        evaluated = evaluate(thickness_mm)
        cache[thickness_mm] = evaluated
        return evaluated

    def slack(evaluated: _SizingSample) -> float:
        return _target_slack(evaluated, check_targets)

    def ordered() -> tuple[_SizingSample, ...]:
        return tuple(sorted(cache.values(), key=lambda item: item.thickness_mm))

    lower_sample = sample(lower_bound_mm)

    solution_type: Literal["lower_bound", "branch_start", "interior_root", "stock_candidate"]
    bracket: tuple[_SizingSample, _SizingSample] | None = None
    bisection_iterations = 0
    excluded_intervals: list[tuple[_SizingSample, _SizingSample]] = []
    if lower_sample.eligible and slack(lower_sample) >= 0.0:
        # The winning lower bound is the whole answer, so nothing above it is
        # evaluated here: an upper bound or a lazy partition probe the models
        # cannot answer for must not fail a search whose result never depends
        # on it. A partition passed as a sequence has already been probed.
        selected = lower_sample
        solution_type = "lower_bound"
    else:
        sample(upper_bound_mm)

        intervals: list[tuple[float, float]] = []
        interval_lower_mm = lower_bound_mm
        interval_branch = lower_sample.branch
        boundaries = partition_thicknesses() if callable(partition_thicknesses) else partition_thicknesses
        for boundary_mm in sorted(set(boundaries)):
            if boundary_mm < interval_lower_mm:
                continue
            # The forward model can switch branches just inside the upper
            # bound even when the derived boundary rounds just outside it.
            if boundary_mm - upper_bound_mm > _SIZING_MAX_BRANCH_SNAP_STEPS * math.ulp(upper_bound_mm):
                break
            split = _branch_split(
                boundary_mm=min(boundary_mm, upper_bound_mm),
                branch=interval_branch,
                lower_mm=interval_lower_mm,
                upper_mm=upper_bound_mm,
                sample=sample,
            )
            if split is None:
                continue
            interval_upper_mm, next_lower_mm = split
            intervals.append((interval_lower_mm, interval_upper_mm))
            interval_lower_mm = next_lower_mm
            interval_branch = sample(next_lower_mm).branch
        intervals.append((interval_lower_mm, upper_bound_mm))

        opening_sample: _SizingSample | None = None
        candidate_bracket: tuple[_SizingSample, _SizingSample] | None = None
        for lower_mm, upper_mm in intervals:
            interval_lower = sample(lower_mm)
            interval_upper = sample(upper_mm)
            # Known applicability boundaries have already split the domain.
            # Regime changes inside a wholly withheld interval need no bracket.
            if not interval_lower.eligible and not interval_upper.eligible:
                excluded_intervals.append((interval_lower, interval_upper))
                continue
            if interval_lower.branch != interval_upper.branch:
                raise CalcCliError(
                    "no_reliable_solution",
                    "a model branch or applicability boundary was not isolated",
                    failure_details(ordered()),
                )
            if not interval_lower.eligible or not interval_upper.eligible:
                excluded_intervals.append((interval_lower, interval_upper))
                continue
            # Capacity can jump at a boundary, so a branch can open above every
            # target where the branch below it closed short of one, and there is
            # no root to bracket. Earlier model-eligible intervals failed, and
            # the slack rises inside each branch, so this is the smallest
            # eligible thickness meeting the targets. Excluded intervals lack
            # a required output but may also have a known failed check.
            if slack(interval_lower) >= 0.0:
                opening_sample = interval_lower
                break
            if slack(interval_upper) >= 0.0:
                candidate_bracket = (interval_lower, interval_upper)
                break

        if opening_sample is not None:
            selected = opening_sample
            solution_type = "branch_start"
        elif candidate_bracket is None:
            if any(evaluated.eligible for evaluated in cache.values()):
                message = (
                    "no model-eligible thickness meets every target; no fail/pass"
                    f" margin bracket exists within the supplied {bounds_variable} bounds"
                )
            else:
                reasons = (lower_sample.unavailable_details or {}).get("withheld_reasons", ())
                message = "required model outputs are unavailable throughout the supplied bounds"
                if reasons:
                    message += "; lower bound: " + "; ".join(reasons)
            raise CalcCliError(
                "no_reliable_solution", message, failure_details(ordered()),
            )
        else:
            solution_type = "interior_root"
            bracket_lower, bracket_upper = candidate_bracket
            for iteration in range(1, _SIZING_MAX_BISECTION_ITERATIONS + 1):
                if (
                    bracket_upper.thickness_mm - bracket_lower.thickness_mm
                    <= thickness_tolerance(bracket_upper.thickness_mm)
                ):
                    break
                midpoint = bracket_lower.thickness_mm + (
                    bracket_upper.thickness_mm - bracket_lower.thickness_mm
                ) / 2.0
                middle = sample(midpoint)
                if not middle.eligible or middle.branch != bracket_lower.branch:
                    raise CalcCliError(
                        "no_reliable_solution",
                        "a model branch or applicability boundary interrupts the target bracket",
                        failure_details(ordered()),
                    )
                if slack(middle) >= 0.0:
                    bracket_upper = middle
                else:
                    bracket_lower = middle
                bisection_iterations = iteration
            if (
                bracket_upper.thickness_mm - bracket_lower.thickness_mm
                > thickness_tolerance(bracket_upper.thickness_mm)
            ):
                raise CalcCliError(
                    "no_reliable_solution",
                    "thickness bisection did not converge to the reported tolerance",
                    failure_details(ordered()),
                )
            selected = bracket_upper
            bracket = (bracket_lower, bracket_upper)

    samples = ordered()
    if any(
        low.eligible and high.eligible and low.branch == high.branch
        and slack(high) + _SIZING_MARGIN_COMPARISON_TOLERANCE < slack(low)
        for low, high in zip(samples, samples[1:])
    ):
        raise CalcCliError(
            "no_reliable_solution",
            f"evaluated margin decreased against its target within a continuous {branch_label}",
            failure_details(samples),
        )
    return _SizingSolution(
        selected=selected,
        solution_type=solution_type,
        bracket=bracket,
        samples=samples,
        bisection_iterations=bisection_iterations,
        thickness_tolerance_mm=thickness_tolerance(selected.thickness_mm),
        excluded_intervals=tuple(excluded_intervals),
    )


def _excluded_thickness_intervals(solution: _SizingSolution) -> list[ExcludedThicknessInterval]:
    return [
        ExcludedThicknessInterval(
            lower=_millimeters(lower.thickness_mm),
            upper=_millimeters(upper.thickness_mm),
            withheld_reasons=list(dict.fromkeys(
                reason
                for sample in (lower, upper)
                for reason in (sample.unavailable_details or {}).get("withheld_reasons", ())
            )),
            lower_check_margins=dict(lower.check_margins),
            upper_check_margins=dict(upper.check_margins),
        )
        for lower, upper in solution.excluded_intervals
    ]


def _withheld_evaluations(samples: Sequence[_SizingSample]) -> list[dict[str, Any]]:
    # One example per unavailable state is enough to explain a refusal; a
    # floating-point boundary walk should not fill the response with repeats.
    return list({
        sample.branch: sample.unavailable_details
        for sample in reversed(samples)
        if sample.unavailable_details is not None
    }.values())


def _tube_governing_location(
    result: TubeStressResult,
) -> Literal["internal", "external", "mean"]:
    governing = next(
        state for state in result.stress_states if state.radius_mm == result.governing_radius_mm
    )
    return governing.radius_convention


def _tube_sizing_sample(result: TubeStressResult) -> _SizingSample:
    assert result.margin is not None  # Sizing requires positive applied pressure.
    return _SizingSample(
        thickness_mm=result.wall_thickness_mm,
        branch=result.branch,
        states={
            "branch": result.branch,
            "governing_location": _tube_governing_location(result),
        },
        check_margins={TUBE_SIZING_CHECK: result.margin},
    )


def _tube_sizing_point(sample: _SizingSample) -> TubeSizingPoint:
    # The sample's states dict erases the kernel's Literal types; restore them.
    return TubeSizingPoint(
        wall_thickness=_millimeters(sample.thickness_mm),
        branch=cast(Literal["thick"], sample.states["branch"]),
        governing_location=cast(
            Literal["internal"], sample.states["governing_location"],
        ),
        check_margins=dict(sample.check_margins),
        minimum_margin=sample.minimum_margin,
    )


def _tube_state_changes(
    samples: Sequence[_SizingSample],
    *,
    state_name: Literal["branch", "governing_location"],
) -> list[TubeSizingStateChange]:
    return [
        TubeSizingStateChange(
            lower=_tube_sizing_point(change.lower),
            upper=_tube_sizing_point(change.upper),
            from_state=change.from_state,
            to_state=change.to_state,
            margin_jump=change.margin_jump,
        )
        for change in _sizing_state_changes(samples, state_name)
    ]


def _tube_sizing_error_details(
    *,
    lower_bound_mm: float,
    upper_bound_mm: float,
    target_minimum_margin: float,
    samples: tuple[_SizingSample, ...],
) -> list[dict[str, Any]]:
    by_thickness = {sample.thickness_mm: sample for sample in samples}
    return [
        {
            "variable": "wall_thickness",
            "declared_check_set": list(TUBE_SIZING_CHECK_SET),
            "target_minimum_margin": target_minimum_margin,
            "bounds": {
                "lower": _millimeters(lower_bound_mm).model_dump(mode="json"),
                "upper": _millimeters(upper_bound_mm).model_dump(mode="json"),
            },
            "lower_evaluation": _tube_sizing_point(
                by_thickness[lower_bound_mm]
            ).model_dump(mode="json"),
            "upper_evaluation": _tube_sizing_point(
                by_thickness[upper_bound_mm]
            ).model_dump(mode="json"),
            "branch_changes": [
                change.model_dump(mode="json")
                for change in _tube_state_changes(samples, state_name="branch")
            ],
            "governing_location_changes": [
                change.model_dump(mode="json")
                for change in _tube_state_changes(
                    samples,
                    state_name="governing_location",
                )
            ],
        }
    ]


def _solve_tube_wall_thickness(
    *,
    external_pressure_mpa: float,
    internal_radius_mm: float | None,
    lower_bound_mm: float,
    upper_bound_mm: float,
    target_minimum_margin: float,
    material: ResolvedMaterial,
    force_thick: bool,
    external_radius_mm: float | None = None,
    axial_length_mm: float | None = None,
    stock_thicknesses_mm: list[float] | None = None,
) -> tuple[TubeStressResult, TubeSizingMetadata, dict[str, Any]]:
    results: dict[float, TubeStressResult] = {}

    def evaluate(wall_thickness_mm: float) -> _SizingSample:
        try:
            result = _calculate_tube_result(
                external_pressure_mpa=external_pressure_mpa,
                internal_radius_mm=(
                    external_radius_mm - wall_thickness_mm
                    if external_radius_mm is not None else cast(float, internal_radius_mm)
                ),
                wall_thickness_mm=wall_thickness_mm,
                axial_length_mm=axial_length_mm,
                material=material,
                force_thick=force_thick,
            )
            # Admit only forward results that the final JSON response can emit.
            _json_text({"result": _serialize_result(result)}, compact=True)
        except (TypeError, ValueError) as exc:
            raise CalcCliError("unevaluable_model", str(exc)) from exc
        results[wall_thickness_mm] = result
        return _tube_sizing_sample(result)

    # Exact Lamé stresses are continuous at every positive wall thickness.
    solution = _solve_thickness(
        lower_bound_mm=lower_bound_mm,
        upper_bound_mm=upper_bound_mm,
        bounds_variable="wall-thickness",
        stock_thicknesses_mm=stock_thicknesses_mm,
        check_targets=dict.fromkeys(TUBE_SIZING_CHECK_SET, target_minimum_margin),
        evaluate=evaluate,
        partition_thicknesses=(),
        branch_label="tube branch",
        failure_details=lambda samples: _tube_sizing_error_details(
            lower_bound_mm=lower_bound_mm,
            upper_bound_mm=upper_bound_mm,
            target_minimum_margin=target_minimum_margin,
            samples=samples,
        ),
    )

    verified_bracket = None
    if solution.bracket is not None:
        bracket_lower, bracket_upper = solution.bracket
        verified_bracket = TubeSizingBracket(
            lower=_tube_sizing_point(bracket_lower),
            upper=_tube_sizing_point(bracket_upper),
            wall_thickness_width=_millimeters(
                bracket_upper.thickness_mm - bracket_lower.thickness_mm
            ),
        )
    metadata = TubeSizingMetadata(
        operation="wall_thickness_inverse_sizing",
        operation_version=TUBE_SIZE_OPERATION_VERSION,
        variable="wall_thickness",
        declared_check_set=list(TUBE_SIZING_CHECK_SET),
        target_minimum_margin=target_minimum_margin,
        bounds=NormalizedThicknessBounds(
            lower=_millimeters(lower_bound_mm),
            upper=_millimeters(upper_bound_mm),
        ),
        selected_wall_thickness=_millimeters(solution.selected.thickness_mm),
        selected_check_margins=dict(solution.selected.check_margins),
        selected_minimum_margin=solution.selected.minimum_margin,
        solution_type=solution.solution_type,
        algorithm=("stock_candidate_evaluation" if solution.stock_candidates else "known_branch_partition_and_bisection"),
        evaluation_count=len(solution.samples),
        bisection_iterations=solution.bisection_iterations,
        wall_thickness_tolerance=_millimeters(solution.thickness_tolerance_mm),
        verified_bracket=verified_bracket,
        branch_changes=_tube_state_changes(solution.samples, state_name="branch"),
        governing_location_changes=_tube_state_changes(
            solution.samples,
            state_name="governing_location",
        ),
    )
    return results[solution.selected.thickness_mm], metadata, _stock_metadata(solution)


def _evaluate_tube_size(request: TubeSizeRequest, materials_file: MaterialSource) -> dict[str, Any]:
    material = _resolve_material(request.material, materials_file)
    lower_bound_mm = _to_unit(
        request.inputs.wall_thickness_bounds.lower,
        "mm",
        "inputs.wall_thickness_bounds.lower",
    )
    upper_bound_mm = _to_unit(
        request.inputs.wall_thickness_bounds.upper,
        "mm",
        "inputs.wall_thickness_bounds.upper",
    )
    internal_radius_mm, external_radius_mm = _fixed_radius(request.inputs, upper_bound_mm)
    result, sizing, stock = _solve_tube_wall_thickness(
        external_pressure_mpa=_positive_sizing_pressure(_to_unit(
            request.inputs.external_pressure,
            "MPa",
            "inputs.external_pressure",
        )),
        internal_radius_mm=internal_radius_mm,
        external_radius_mm=external_radius_mm,
        axial_length_mm=(
            _to_unit(request.inputs.axial_length, "mm", "inputs.axial_length")
            if request.inputs.axial_length is not None else None
        ),
        stock_thicknesses_mm=_stock_values(request.inputs.stock_thicknesses),
        lower_bound_mm=lower_bound_mm,
        upper_bound_mm=upper_bound_mm,
        target_minimum_margin=request.inputs.minimum_margin,
        material=material,
        force_thick=request.inputs.force_thick,
    )
    response = _response(
        model="tube",
        result=result,
        material=material,
        function="closed_end_tube_stress",
        module="pv_calc.pressure_vessel",
    )
    response.update(
        {
            "operation": "size",
            "sizing": {**sizing.model_dump(mode="json"), **stock},
        }
    )
    return response


def _plate_sizing_point(
    sample: _SizingSample,
    *,
    results: Mapping[float, FlatCircularPlateResult],
    check_targets: Mapping[str, float],
) -> PlateSizingPoint:
    return PlateSizingPoint(
        plate_thickness=_millimeters(sample.thickness_mm),
        # The ratio both evidence floors are stated against, reported so a
        # point can be placed against them without re-running the model.
        free_diameter_over_thickness=results[
            sample.thickness_mm
        ].free_diameter_over_thickness,
        # The sample's states dict erases the kernel's Literal type; restore it.
        governing_check=cast(PlateSizingCheckName, sample.states["governing_check"]),
        check_margins=dict(sample.check_margins),
        minimum_target_slack=_target_slack(sample, check_targets),
    )


def _plate_governing_check_changes(
    samples: Sequence[_SizingSample],
    *,
    results: Mapping[float, FlatCircularPlateResult],
    check_targets: Mapping[str, float],
) -> list[PlateSizingStateChange]:
    return [
        PlateSizingStateChange(
            lower=_plate_sizing_point(
                change.lower,
                results=results,
                check_targets=check_targets,
            ),
            upper=_plate_sizing_point(
                change.upper,
                results=results,
                check_targets=check_targets,
            ),
            from_state=change.from_state,
            to_state=change.to_state,
            target_slack_jump=(
                _target_slack(change.upper, check_targets)
                - _target_slack(change.lower, check_targets)
            ),
        )
        for change in _sizing_state_changes(samples, "governing_check")
    ]


def _plate_sizing_sample(
    result: FlatCircularPlateResult,
    *,
    maximum_deflection_mm: float | None,
    check_targets: Mapping[str, float],
) -> _SizingSample:
    # Only reached for released outputs; the caller refuses a thickness that
    # withholds a needed one.
    if result.margin is None:
        raise CalcCliError(
            "unevaluable_model",
            "released plate bending margin is required for sizing",
        )
    check_margins = {PLATE_SIZING_BENDING_CHECK: result.margin}
    if maximum_deflection_mm is not None:
        # The margin keeps the allowable/actual - 1 form the kernels use, here
        # against the caller's own limit rather than a material strength.
        actual_deflection_mm = result.released_maximum_deflection_mm
        if (
            actual_deflection_mm is None
            or not math.isfinite(actual_deflection_mm)
            or actual_deflection_mm <= 0.0
        ):
            raise CalcCliError(
                "unevaluable_model",
                "released plate deflection must be finite and positive for sizing",
            )
        deflection_margin = maximum_deflection_mm / actual_deflection_mm - 1.0
        if not math.isfinite(deflection_margin):
            raise CalcCliError(
                "unevaluable_model",
                "plate deflection margin cannot be represented as a finite number",
            )
        check_margins[PLATE_SIZING_DEFLECTION_CHECK] = deflection_margin
    return _SizingSample(
        thickness_mm=result.plate_thickness_mm,
        # Both margins rise across the released band. Corrected deflection is
        # the sum of terms proportional to 1/t^3 and 1/t.
        branch="released",
        states={
            "governing_check": min(
                check_targets,
                key=lambda name: (check_margins[name] - check_targets[name], name),
            )
        },
        check_margins=check_margins,
    )


def _plate_withheld_details(
    result: FlatCircularPlateResult,
    *,
    withheld: Sequence[str],
    reasons: Sequence[str],
) -> list[dict[str, Any]]:
    return [
        {
            "plate_thickness": _quantity(result.plate_thickness_mm, "mm"),
            "free_diameter_over_thickness": result.free_diameter_over_thickness,
            "withheld_outputs": list(withheld),
            "withheld_reasons": list(reasons),
            "check_margins": (
                {PLATE_SIZING_BENDING_CHECK: result.margin}
                if result.margin is not None else {}
            ),
            "bending_minimum_free_diameter_over_thickness": (
                result.bending_minimum_free_diameter_over_thickness
            ),
            "deflection_minimum_free_diameter_over_thickness": (
                result.deflection_minimum_free_diameter_over_thickness
            ),
            "shear_corrected_deflection_estimate_over_thickness": (
                result.shear_corrected_deflection_estimate_over_thickness
            ),
        }
    ]


def _plate_sizing_error_details(
    *,
    lower_bound_mm: float,
    upper_bound_mm: float,
    check_targets: Mapping[str, float],
    results: Mapping[float, FlatCircularPlateResult],
    samples: tuple[_SizingSample, ...],
) -> list[dict[str, Any]]:
    by_thickness = {sample.thickness_mm: sample for sample in samples}

    def point(thickness_mm: float) -> dict[str, Any]:
        sample = by_thickness[thickness_mm]
        if sample.unavailable_details is not None:
            return sample.unavailable_details
        return _plate_sizing_point(
            sample,
            results=results,
            check_targets=check_targets,
        ).model_dump(mode="json")

    return [
        {
            "variable": "plate_thickness",
            "declared_check_set": list(check_targets),
            "check_targets": dict(check_targets),
            "bounds": {
                "lower": _millimeters(lower_bound_mm).model_dump(mode="json"),
                "upper": _millimeters(upper_bound_mm).model_dump(mode="json"),
            },
            "lower_evaluation": point(lower_bound_mm),
            "upper_evaluation": point(upper_bound_mm),
            "withheld_evaluations": _withheld_evaluations(samples),
            "governing_check_changes": [
                change.model_dump(mode="json")
                for change in _plate_governing_check_changes(
                    samples,
                    results=results,
                    check_targets=check_targets,
                )
            ],
        }
    ]


def _evaluate_plate_size(
    request: PlateSizeRequest,
    materials_file: MaterialSource,
) -> dict[str, Any]:
    material = _resolve_material(request.material, materials_file)
    # Fail fast, before bounds validation: every sample reads these constants.
    material.elastic_constants_mpa("plate")
    external_pressure_mpa = _positive_sizing_pressure(_to_unit(
        request.inputs.external_pressure,
        "MPa",
        "inputs.external_pressure",
    ))
    free_radius_mm = _to_unit(request.inputs.free_radius, "mm", "inputs.free_radius")
    lower_bound_mm = _to_unit(
        request.inputs.plate_thickness_bounds.lower,
        "mm",
        "inputs.plate_thickness_bounds.lower",
    )
    upper_bound_mm = _to_unit(
        request.inputs.plate_thickness_bounds.upper,
        "mm",
        "inputs.plate_thickness_bounds.upper",
    )
    boundary_condition = request.inputs.boundary_condition
    maximum_deflection_mm: float | None = None
    check_targets = {PLATE_SIZING_BENDING_CHECK: request.inputs.minimum_margin}
    if request.inputs.maximum_deflection is not None:
        maximum_deflection_mm = _to_unit(
            request.inputs.maximum_deflection,
            "mm",
            "inputs.maximum_deflection",
        )
        if maximum_deflection_mm <= 0.0:
            raise CalcCliError(
                "invalid_request",
                "inputs.maximum_deflection must be positive",
                [{"location": "inputs.maximum_deflection"}],
            )
        # A limit, not a margin: it is met exactly at margin zero.
        check_targets[PLATE_SIZING_DEFLECTION_CHECK] = 0.0

    results: dict[float, FlatCircularPlateResult] = {}

    def plate_at(plate_thickness_mm: float) -> FlatCircularPlateResult:
        cached = results.get(plate_thickness_mm)
        if cached is not None:
            return cached
        result = _calculate_plate_result(
            external_pressure_mpa=external_pressure_mpa,
            free_radius_mm=free_radius_mm,
            plate_thickness_mm=plate_thickness_mm,
            material=material,
            boundary_condition=boundary_condition,
            outside_radius_mm=(
                _to_unit(request.inputs.outside_radius, "mm", "inputs.outside_radius")
                if request.inputs.outside_radius is not None else None
            ),
        )
        try:
            # Admit only forward results that the final JSON response can emit.
            _json_text({"result": _serialize_result(result)}, compact=True)
        except (TypeError, ValueError) as exc:
            raise CalcCliError("unevaluable_model", str(exc)) from exc
        results[plate_thickness_mm] = result
        return result

    def evaluate(plate_thickness_mm: float) -> _SizingSample:
        result = plate_at(plate_thickness_mm)
        # The two outputs carry separate evidence floors and both floors move
        # with the thickness, so they are re-read at every candidate rather
        # than resolved once. Only the outputs this request needs are required:
        # without a deflection limit the stricter deflection floor never
        # decides anything.
        withheld: list[str] = []
        reasons: list[str] = []
        if result.bending_status != "released":
            withheld.append(PLATE_SIZING_BENDING_CHECK)
            reasons.extend(result.validity_violations)
        if maximum_deflection_mm is not None and result.deflection_status != "released":
            withheld.append(PLATE_SIZING_DEFLECTION_CHECK)
            reasons.extend(result.deflection_validity_violations)
        if withheld:
            outside_bending_floor = (
                result.free_diameter_over_thickness
                < result.bending_minimum_free_diameter_over_thickness
            )
            outside_deflection_floor = maximum_deflection_mm is not None and (
                result.free_diameter_over_thickness
                < result.deflection_minimum_free_diameter_over_thickness
            )
            return _SizingSample(
                thickness_mm=plate_thickness_mm,
                branch=str((
                    result.bending_status,
                    result.deflection_status if maximum_deflection_mm is not None else None,
                    outside_bending_floor,
                    outside_deflection_floor,
                    result.shear_corrected_deflection_estimate_over_thickness > 0.5,
                    maximum_deflection_mm is not None
                    and result.governing_bending_stress_mpa > result.strength_mpa,
                )),
                states={},
                check_margins=(
                    {PLATE_SIZING_BENDING_CHECK: result.margin}
                    if result.margin is not None else {}
                ),
                unavailable_details=_plate_withheld_details(
                    result, withheld=withheld, reasons=reasons,
                )[0],
            )

        return _plate_sizing_sample(
            result,
            maximum_deflection_mm=maximum_deflection_mm,
            check_targets=check_targets,
        )

    def partition() -> list[float]:
        reference = plate_at(lower_bound_mm)
        boundaries = [
            2.0 * free_radius_mm / reference.bending_minimum_free_diameter_over_thickness,
        ]
        if maximum_deflection_mm is not None:
            boundaries.append(
                2.0 * free_radius_mm / reference.deflection_minimum_free_diameter_over_thickness,
            )
        # The applicability estimate/t is A/t^4 + B/t^2, so its small-deflection
        # condition rises through zero once. The material limit similarly bounds
        # released deflection from below; raw estimates beyond it cannot be sized.
        conditions = [
            lambda thickness: 0.5 - plate_at(
                thickness
            ).shear_corrected_deflection_estimate_over_thickness,
        ]
        if maximum_deflection_mm is not None:
            conditions.append(
                lambda thickness: reference.strength_mpa
                - plate_at(thickness).governing_bending_stress_mpa
            )
        for condition in conditions:
            boundary = _rising_condition_thickness(
                condition, lower_mm=lower_bound_mm, upper_mm=upper_bound_mm,
            )
            if boundary is not None:
                boundaries.append(boundary)
        return boundaries

    solution = _solve_thickness(
        lower_bound_mm=lower_bound_mm,
        upper_bound_mm=upper_bound_mm,
        bounds_variable="plate-thickness",
        stock_thicknesses_mm=_stock_values(request.inputs.stock_thicknesses),
        check_targets=check_targets,
        evaluate=evaluate,
        partition_thicknesses=partition,
        branch_label="released plate-thickness band",
        failure_details=lambda samples: _plate_sizing_error_details(
            lower_bound_mm=lower_bound_mm,
            upper_bound_mm=upper_bound_mm,
            check_targets=check_targets,
            results=results,
            samples=samples,
        ),
    )

    selected = solution.selected
    verified_bracket = None
    if solution.bracket is not None:
        bracket_lower, bracket_upper = solution.bracket
        verified_bracket = PlateSizingBracket(
            lower=_plate_sizing_point(
                bracket_lower,
                results=results,
                check_targets=check_targets,
            ),
            upper=_plate_sizing_point(
                bracket_upper,
                results=results,
                check_targets=check_targets,
            ),
            plate_thickness_width=_millimeters(
                bracket_upper.thickness_mm - bracket_lower.thickness_mm
            ),
        )
    metadata = PlateSizingMetadata(
        operation="plate_thickness_inverse_sizing",
        operation_version=PLATE_SIZE_OPERATION_VERSION,
        variable="plate_thickness",
        boundary_condition=boundary_condition,
        # check_targets is keyed by the two declared plate checks only.
        declared_check_set=cast("list[PlateSizingCheckName]", list(check_targets)),
        check_targets=dict(check_targets),
        maximum_deflection=(
            None if maximum_deflection_mm is None else _millimeters(maximum_deflection_mm)
        ),
        bounds=NormalizedThicknessBounds(
            lower=_millimeters(lower_bound_mm),
            upper=_millimeters(upper_bound_mm),
        ),
        selected_plate_thickness=_millimeters(selected.thickness_mm),
        selected_check_margins=dict(selected.check_margins),
        selected_governing_check=cast(
            PlateSizingCheckName, selected.states["governing_check"]
        ),
        selected_minimum_target_slack=_target_slack(selected, check_targets),
        solution_type=solution.solution_type,
        selection_scope="stock_candidates" if solution.stock_candidates else "model_eligible_thicknesses",
        excluded_thickness_intervals=_excluded_thickness_intervals(solution),
        algorithm=("stock_candidate_evaluation" if solution.stock_candidates else "known_branch_partition_and_bisection"),
        evaluation_count=len(solution.samples),
        bisection_iterations=solution.bisection_iterations,
        plate_thickness_tolerance=_millimeters(solution.thickness_tolerance_mm),
        verified_bracket=verified_bracket,
        governing_check_changes=_plate_governing_check_changes(
            solution.samples,
            results=results,
            check_targets=check_targets,
        ),
    )
    response = _response(
        model="plate",
        result=results[selected.thickness_mm],
        material=material,
        function="flat_circular_plate",
        module="pv_calc.pressure_vessel",
    )
    response.update(
        {
            "operation": "size",
            "sizing": {**metadata.model_dump(mode="json"), **_stock_metadata(solution)},
        }
    )
    return response


_SMOOTH_BUCKLING_THIN_SHELL_BOUNDARY = "buckling_thin_shell_radius_thickness_limit"
# The NASA regime boundaries the buckling kernel applies, each named, then the
# candidate whose gamma*Z the kernel compares, the reported boundary it is
# compared with, and the sign that makes the comparison rise through zero as the
# wall thickens at a fixed internal radius and unsupported length. Z falls with
# thickness because Z = L^2*sqrt(1-v^2)/(r*t) and r*t = (r_i + t/2)*t rises; the
# sign of gamma*Z - 11.8*(r/t)^2*(1-v^2) is the sign of
# gamma*L^2*t/r^3 - 11.8*sqrt(1-v^2), and t/r^3 rises while t < r_i. So each
# boundary has one root in thickness, and none of them is a constant.
_SMOOTH_BUCKLING_REGIME_BOUNDARIES = (
    ("short_regime_gamma_z_limit", "short", "short_regime_gamma_z_boundary", -1.0),
    (
        "moderate_regime_gamma_z_limit",
        "moderate",
        "moderate_gamma_z_lower_boundary",
        -1.0,
    ),
    (
        "moderate_regime_more_than_two_wave_limit",
        "moderate",
        "moderate_long_boundary_parameter",
        1.0,
    ),
    ("long_regime_oval_wave_limit", "long", "moderate_long_boundary_parameter", 1.0),
)


def _rising_condition_thickness(
    condition: Callable[[float], float],
    *,
    lower_mm: float,
    upper_mm: float,
) -> float | None:
    """Bisect a condition that rises through zero once for its wall thickness.

    Returns a thickness at or immediately below the first zero, for snapping
    to the actual forward-state boundary; None if there is no crossing.
    """
    if lower_mm >= upper_mm or condition(lower_mm) > 0.0 or condition(upper_mm) < 0.0:
        return None
    low_mm, high_mm = lower_mm, upper_mm
    while math.nextafter(low_mm, math.inf) < high_mm:
        middle_mm = low_mm + (high_mm - low_mm) / 2.0
        if condition(middle_mm) < 0.0:
            low_mm = middle_mm
        else:
            high_mm = middle_mm
    return low_mm


def _smooth_buckling_regime_condition(
    *,
    regime: str,
    boundary_field: str,
    sign: float,
    buckling_at: Callable[[float], SmoothCylinderBucklingResult],
) -> Callable[[float], float]:
    def condition(wall_thickness_mm: float) -> float:
        result = buckling_at(wall_thickness_mm)
        candidate = next(item for item in result.candidates if item.regime == regime)
        return sign * (candidate.gamma_z - getattr(result, boundary_field))

    return condition


def _smooth_buckling_branch_partition(
    *,
    internal_radius_mm: float | None,
    lower_bound_mm: float,
    upper_bound_mm: float,
    buckling_at: Callable[[float], SmoothCylinderBucklingResult],
    external_radius_mm: float | None = None,
) -> tuple[tuple[str, float], ...]:
    """Derive the wall thickness of every branch boundary that applies here.

    The thin-shell limit is t = r_i / (limit - 0.5). The NASA regime and
    proportional-limit boundaries are bisected on quantities the forward
    kernel reports, inside the thin-shell limit. Each candidate's critical
    hoop stress increases with thickness there: as (t/r)^2 for long shells,
    t^(3/2)/sqrt(r) for moderate shells, and monotonically in the minimized
    short-shell expression: with y = 1 + beta^2 from the continuous mode
    minimization, stationarity gives the membrane/bending ratio
    q = (y - 1)/(3*y - 1) < 1/3 under closed-end loading, and its hoop-stress
    logarithmic derivative is (2 - q*t/r)/(1 + q) > 0.
    These boundaries partition applicability as well
    as the capacity formula; no target is bracketed through a withheld band.
    """
    # At fixed OD, r = R_o - t/2. Across the thin-shell domain t < R_o:
    # Z decreases because r*t rises, while gamma*Z/boundary ~ t/r^3 rises.
    # Consequently the same sign-changing regime tests isolate every crossing.
    # Hoop capacity rises as (t/r)^2 (long), t^(3/2)/sqrt(r) (moderate),
    # and with logarithmic derivative (2 + q*t/r)/(1 + q) > 0 (short),
    # where stationary membrane/bending ratio 0 <= q < 1/3. Pressure adds
    # the increasing t/r factor. Exact fixed-OD Lamé stress decreases for
    # t < R_o. Both margins therefore rise inside each released regime;
    # the solver still splits at every discontinuity and withheld band.
    # The inelastic correction preserves that within-branch direction. At a
    # fixed trial stress eta is independent of geometry in Eqs. 30, 31, and 32;
    # in the interpolated band, increasing thickness lowers gamma*Z and moves
    # eta toward the larger Eq. 30 factor. At a fixed pressure, stress p*r/t
    # also falls as thickness rises. Thus the corrected capacity rises within
    # a branch even though eta evaluated at the solved critical stress can
    # itself decrease as the solution moves to a higher pressure.
    thin_shell_mm = float(_thin_shell_wall_limit(
        external_radius_mm if external_radius_mm is not None else cast(float, internal_radius_mm),
        external=external_radius_mm is not None,
    ))
    boundaries = [(_SMOOTH_BUCKLING_THIN_SHELL_BOUNDARY, thin_shell_mm)]
    for name, regime, boundary_field, sign in _SMOOTH_BUCKLING_REGIME_BOUNDARIES:
        thickness_mm = _rising_condition_thickness(
            _smooth_buckling_regime_condition(
                regime=regime,
                boundary_field=boundary_field,
                sign=sign,
                buckling_at=buckling_at,
            ),
            lower_mm=lower_bound_mm,
            upper_mm=min(upper_bound_mm, thin_shell_mm),
        )
        if thickness_mm is not None:
            boundaries.append((name, thickness_mm))
    lowest = buckling_at(lower_bound_mm)
    proportional_limit = lowest.proportional_limit_mpa
    # A complete compressive curve corrects the capacity continuously through
    # the proportional limit, so that limit no longer starts a withheld band
    # and is not a branch boundary. Without a curve it still is one.
    if lowest.ramberg_osgood_n is None and proportional_limit is not None:
        for regime in ("short", "moderate", "long"):
            def condition(thickness_mm: float) -> float:
                candidate = next(
                    item for item in buckling_at(thickness_mm).candidates
                    if item.regime == regime
                )
                stress = candidate.correlated_critical_circumferential_stress_mpa
                if stress is None:
                    raise CalcCliError(
                        "unevaluable_model", "candidate critical hoop stress is required to bound elastic sizing",
                    )
                return stress - proportional_limit

            thickness_mm = _rising_condition_thickness(
                condition,
                lower_mm=lower_bound_mm,
                upper_mm=min(upper_bound_mm, thin_shell_mm),
            )
            if thickness_mm is not None and regime in {
                buckling_at(thickness_mm).regime,
                buckling_at(math.nextafter(thickness_mm, math.inf)).regime,
            }:
                boundaries.append((f"{regime}_regime_proportional_limit", thickness_mm))
    return tuple(sorted(boundaries, key=lambda item: item[1]))


def _smooth_buckling_sizing_sample(
    tube: TubeStressResult,
    buckling: SmoothCylinderBucklingResult,
) -> _SizingSample:
    assert tube.margin is not None  # Sizing requires positive applied pressure.
    check_margins = {
        TUBE_SIZING_CHECK: tube.margin,
        # Released capacities and reference-only exploratory estimates have a
        # margin; the caller excludes every other status before this point.
        "smooth_cylinder_buckling": cast(float, buckling.margin),
    }
    governing = min(check_margins, key=lambda name: (check_margins[name], name))
    return _SizingSample(
        thickness_mm=tube.wall_thickness_mm,
        branch=f"{buckling.regime}/{buckling.capacity_status}",
        states={
            "tube_branch": tube.branch,
            "buckling_regime": buckling.regime,
            "governing_check": governing,
        },
        check_margins=check_margins,
    )


def _smooth_buckling_sizing_point(sample: _SizingSample) -> SmoothBucklingSizingPoint:
    # The sample's states dict erases the kernels' Literal types; restore them.
    return SmoothBucklingSizingPoint(
        wall_thickness=_millimeters(sample.thickness_mm),
        tube_branch=cast(Literal["thick"], sample.states["tube_branch"]),
        buckling_regime=cast(
            Literal["short", "moderate", "moderate_long_correlation_overlap", "long"],
            sample.states["buckling_regime"],
        ),
        governing_check=cast(SizingCheckName | None, sample.states.get("governing_check")),
        check_margins=dict(sample.check_margins),
        minimum_margin=sample.minimum_margin if sample.eligible else None,
    )


def _smooth_buckling_state_changes(
    samples: Sequence[_SizingSample],
    *,
    state_name: Literal["tube_branch", "buckling_regime", "governing_check"],
) -> list[SmoothBucklingSizingStateChange]:
    return [
        SmoothBucklingSizingStateChange(
            lower=_smooth_buckling_sizing_point(change.lower),
            upper=_smooth_buckling_sizing_point(change.upper),
            from_state=change.from_state,
            to_state=change.to_state,
            margin_jump=(
                change.margin_jump if change.lower.eligible and change.upper.eligible else None
            ),
        )
        for change in _sizing_state_changes(samples, state_name)
    ]


def _derived_branch_partition(
    partition: tuple[tuple[str, float], ...],
    *,
    lower_bound_mm: float,
    upper_bound_mm: float,
) -> list[DerivedBranchBoundary]:
    return [
        DerivedBranchBoundary(
            boundary=name,
            wall_thickness=_millimeters(thickness_mm),
            inside_bounds=lower_bound_mm < thickness_mm < upper_bound_mm,
        )
        for name, thickness_mm in partition
    ]


def _smooth_buckling_sizing_error_details(
    *,
    lower_bound_mm: float,
    upper_bound_mm: float,
    target_minimum_margin: float,
    partition: tuple[tuple[str, float], ...],
    samples: tuple[_SizingSample, ...],
) -> list[dict[str, Any]]:
    by_thickness = {sample.thickness_mm: sample for sample in samples}

    def point(thickness_mm: float) -> dict[str, Any]:
        sample = by_thickness[thickness_mm]
        return sample.unavailable_details or _smooth_buckling_sizing_point(
            sample
        ).model_dump(mode="json")

    return [
        {
            "variable": "wall_thickness",
            "declared_check_set": list(SMOOTH_BUCKLING_SIZING_CHECK_SET),
            "target_minimum_margin": target_minimum_margin,
            "bounds": {
                "lower": _millimeters(lower_bound_mm).model_dump(mode="json"),
                "upper": _millimeters(upper_bound_mm).model_dump(mode="json"),
            },
            "lower_evaluation": point(lower_bound_mm),
            "upper_evaluation": point(upper_bound_mm),
            "withheld_evaluations": _withheld_evaluations(samples),
            "derived_branch_partition": [
                boundary.model_dump(mode="json")
                for boundary in _derived_branch_partition(
                    partition,
                    lower_bound_mm=lower_bound_mm,
                    upper_bound_mm=upper_bound_mm,
                )
            ],
            "tube_branch_changes": [
                change.model_dump(mode="json")
                for change in _smooth_buckling_state_changes(
                    samples,
                    state_name="tube_branch",
                )
            ],
            "buckling_regime_changes": [
                change.model_dump(mode="json")
                for change in _smooth_buckling_state_changes(
                    samples,
                    state_name="buckling_regime",
                )
            ],
            "governing_check_changes": [
                change.model_dump(mode="json")
                for change in _smooth_buckling_state_changes(
                    samples,
                    state_name="governing_check",
                )
            ],
        }
    ]


def _evaluate_smooth_buckling_size(
    request: SmoothBucklingSizeRequest,
    materials_file: MaterialSource,
) -> dict[str, Any]:
    material = _resolve_material(request.material, materials_file)
    # Fail fast, before bounds validation: every sample reads these constants.
    material.elastic_constants_mpa("smooth-buckling")
    external_pressure_mpa = _positive_sizing_pressure(_to_unit(
        request.inputs.external_pressure,
        "MPa",
        "inputs.external_pressure",
    ))
    unsupported_length_mm = _to_unit(
        request.inputs.unsupported_length,
        "mm",
        "inputs.unsupported_length",
    )
    lower_bound_mm = _to_unit(
        request.inputs.wall_thickness_bounds.lower,
        "mm",
        "inputs.wall_thickness_bounds.lower",
    )
    upper_bound_mm = _to_unit(
        request.inputs.wall_thickness_bounds.upper,
        "mm",
        "inputs.wall_thickness_bounds.upper",
    )
    internal_radius_mm, external_radius_mm = _fixed_radius(request.inputs, upper_bound_mm)
    target_minimum_margin = request.inputs.minimum_margin
    stock_thicknesses_mm = _stock_values(request.inputs.stock_thicknesses)
    # Checked before the boundaries are derived, because the derivation runs the
    # buckling kernel at thicknesses inside the bounds.
    _validate_thickness_bounds(
        lower_bound_mm,
        upper_bound_mm,
        variable="wall-thickness",
    )

    evaluations: dict[float, tuple[TubeStressResult, SmoothCylinderBucklingResult]] = {}
    buckling_results: dict[float, SmoothCylinderBucklingResult] = {}

    def buckling_at(wall_thickness_mm: float) -> SmoothCylinderBucklingResult:
        cached = buckling_results.get(wall_thickness_mm)
        if cached is not None:
            return cached
        result = _calculate_smooth_buckling_result(
            external_pressure_mpa=external_pressure_mpa,
            # One cylinder: the buckling model's shell mid-surface radius is the
            # tube model's mean radius at this same wall thickness.
            shell_mid_surface_radius_mm=shell_mid_surface_radius(
                external_radius_mm if external_radius_mm is not None else cast(float, internal_radius_mm),
                wall_thickness_mm, external=external_radius_mm is not None,
            ),
            wall_thickness_mm=wall_thickness_mm,
            unsupported_length_mm=unsupported_length_mm,
            material=material,
            load_case=SMOOTH_BUCKLING_SIZING_LOAD_CASE,
        )
        buckling_results[wall_thickness_mm] = result
        return result

    partition = _smooth_buckling_branch_partition(
        internal_radius_mm=internal_radius_mm,
        lower_bound_mm=lower_bound_mm,
        upper_bound_mm=upper_bound_mm,
        buckling_at=buckling_at,
        external_radius_mm=external_radius_mm,
    ) if stock_thicknesses_mm is None else ()

    def evaluate(wall_thickness_mm: float) -> _SizingSample:
        tube = _calculate_tube_result(
            external_pressure_mpa=external_pressure_mpa,
            internal_radius_mm=(
                external_radius_mm - wall_thickness_mm
                if external_radius_mm is not None else cast(float, internal_radius_mm)
            ),
            wall_thickness_mm=wall_thickness_mm,
            material=material,
            force_thick=False,
        )
        buckling = buckling_at(wall_thickness_mm)
        assert tube.margin is not None  # Sizing requires positive applied pressure.
        try:
            # Admit only forward results that the final JSON response can emit.
            _json_text(
                {"results": [_serialize_result(tube), _serialize_result(buckling)]},
                compact=True,
            )
        except (TypeError, ValueError) as exc:
            raise CalcCliError("unevaluable_model", str(exc)) from exc
        if buckling.capacity_status not in {
            "released",
            "released_unqualified_material",
        }:
            # An elastic upper bound is not a sizing capacity, and its reason is
            # stated in the result's notes rather than in either violation tuple.
            pending = buckling.capacity_status == "released_pending_plasticity"
            reasons = [
                *buckling.validity_violations,
                *buckling.release_gate_violations,
            ]
            if pending:
                reasons.append(
                    SMOOTH_CYLINDER_PLASTICITY_PENDING_REASON.format(
                        stress=buckling.correlated_critical_circumferential_stress_mpa,
                        limit=buckling.proportional_limit_mpa,
                    )
                )
            return _SizingSample(
                thickness_mm=wall_thickness_mm,
                branch=f"{buckling.regime}/{buckling.capacity_status}",
                states={"tube_branch": tube.branch, "buckling_regime": buckling.regime},
                check_margins={TUBE_SIZING_CHECK: tube.margin},
                unavailable_details={
                    "wall_thickness": _quantity(wall_thickness_mm, "mm"),
                    "buckling_regime": buckling.regime,
                    "capacity_status": buckling.capacity_status,
                    "withheld_reasons": reasons,
                    "check_margins": {TUBE_SIZING_CHECK: tube.margin},
                },
            )
        evaluations[wall_thickness_mm] = (tube, buckling)
        return _smooth_buckling_sizing_sample(tube, buckling)

    solution = _solve_thickness(
        lower_bound_mm=lower_bound_mm,
        upper_bound_mm=upper_bound_mm,
        bounds_variable="wall-thickness",
        stock_thicknesses_mm=stock_thicknesses_mm,
        check_targets=dict.fromkeys(
            SMOOTH_BUCKLING_SIZING_CHECK_SET,
            target_minimum_margin,
        ),
        evaluate=evaluate,
        partition_thicknesses=tuple(thickness for _, thickness in partition),
        branch_label="numerically available buckling regime",
        failure_details=lambda samples: _smooth_buckling_sizing_error_details(
            lower_bound_mm=lower_bound_mm,
            upper_bound_mm=upper_bound_mm,
            target_minimum_margin=target_minimum_margin,
            partition=partition,
            samples=samples,
        ),
    )

    selected = solution.selected
    tube_result, buckling_result = evaluations[selected.thickness_mm]
    verified_bracket = None
    if solution.bracket is not None:
        bracket_lower, bracket_upper = solution.bracket
        verified_bracket = SmoothBucklingSizingBracket(
            lower=_smooth_buckling_sizing_point(bracket_lower),
            upper=_smooth_buckling_sizing_point(bracket_upper),
            wall_thickness_width=_millimeters(
                bracket_upper.thickness_mm - bracket_lower.thickness_mm
            ),
        )
    metadata = SmoothBucklingSizingMetadata(
        operation="wall_thickness_inverse_sizing",
        operation_version=SMOOTH_BUCKLING_SIZE_OPERATION_VERSION,
        variable="wall_thickness",
        declared_check_set=list(SMOOTH_BUCKLING_SIZING_CHECK_SET),
        load_case=SMOOTH_BUCKLING_SIZING_LOAD_CASE,
        shell_mid_surface_radius_convention=(
            "external_radius_minus_half_wall_thickness" if external_radius_mm is not None
            else SMOOTH_BUCKLING_SIZING_RADIUS_CONVENTION
        ),
        buckling_data_qualification=material.buckling_data_qualification,
        target_minimum_margin=target_minimum_margin,
        bounds=NormalizedThicknessBounds(
            lower=_millimeters(lower_bound_mm),
            upper=_millimeters(upper_bound_mm),
        ),
        selected_wall_thickness=_millimeters(selected.thickness_mm),
        selected_shell_mid_surface_radius=_millimeters(
            buckling_result.shell_mid_surface_radius_mm
        ),
        selected_check_margins=dict(selected.check_margins),
        selected_minimum_margin=selected.minimum_margin,
        # The sample's states dict erases the kernel's Literal type; restore it.
        selected_governing_check=cast(
            SizingCheckName, selected.states["governing_check"]
        ),
        solution_type=solution.solution_type,
        selection_scope="stock_candidates" if solution.stock_candidates else "model_eligible_thicknesses",
        excluded_thickness_intervals=_excluded_thickness_intervals(solution),
        algorithm=("stock_candidate_evaluation" if solution.stock_candidates else "known_branch_partition_and_bisection"),
        evaluation_count=len(solution.samples),
        bisection_iterations=solution.bisection_iterations,
        wall_thickness_tolerance=_millimeters(solution.thickness_tolerance_mm),
        derived_branch_partition=_derived_branch_partition(
            partition,
            lower_bound_mm=lower_bound_mm,
            upper_bound_mm=upper_bound_mm,
        ),
        verified_bracket=verified_bracket,
        tube_branch_changes=_smooth_buckling_state_changes(
            solution.samples,
            state_name="tube_branch",
        ),
        buckling_regime_changes=_smooth_buckling_state_changes(
            solution.samples,
            state_name="buckling_regime",
        ),
        governing_check_changes=_smooth_buckling_state_changes(
            solution.samples,
            state_name="governing_check",
        ),
    )
    return {
        "model": "smooth-buckling",
        "operation": "size",
        "schema_version": CALC_SCHEMA_VERSION,
        "selected_results": {
            "smooth-buckling": _response(
                model="smooth-buckling",
                result=buckling_result,
                material=material,
                function="smooth_cylinder_external_pressure_buckling",
                module="pv_calc.pressure_vessel",
            ),
            "tube": _response(
                model="tube",
                result=tube_result,
                material=material,
                function="closed_end_tube_stress",
                module="pv_calc.pressure_vessel",
            ),
        },
        "sizing": {**metadata.model_dump(mode="json"), **_stock_metadata(solution)},
    }
