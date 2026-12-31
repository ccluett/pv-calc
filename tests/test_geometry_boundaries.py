"""Unit conversions preserve strict shell cutoffs and inclusive plate limits."""

from __future__ import annotations

import json

import pytest

from pv_calc.api import calculate
from pv_calc.assessment import assess_response
from pv_calc.cli import app

from _cli_helpers import EXAMPLES, runner


def q(value: float, unit: str = "mm") -> dict[str, float | str]:
    return {"value": value, "unit": unit}


@pytest.mark.parametrize(("radius", "wall", "unit"), [
    (21.717, 2.286, "mm"),
    (0.855, 0.09, "in"),
    (0.07125, 0.0075, "ft"),
])
def test_cylinder_withholds_at_the_strict_thin_shell_limit(radius, wall, unit) -> None:
    request = json.loads((EXAMPLES / "cylinder_check.json").read_text())
    request["inputs"].update(
        internal_radius=q(radius, unit), wall_thickness=q(wall, unit), unsupported_length=q(500),
    )
    response = calculate(request)
    buckling = response["components"]["smooth_buckling"]["result"]
    assert buckling["shell_mid_surface_radius_over_thickness"] == 10
    assert buckling["capacity_status"] == "withheld_applicability"
    checked = runner.invoke(app, ["check", "--input", "-"], input=json.dumps(request))
    assert checked.exit_code == 3
    assert json.loads(checked.stdout)["assessment"]["status"] == "indeterminate"


@pytest.mark.parametrize(("radius", "status"), [
    (4.464999, "indeterminate"), (4.465, "indeterminate"), (4.465001, "pass"),
])
def test_cylinder_uses_the_correct_side_of_the_limit(radius: float, status: str) -> None:
    request = json.loads((EXAMPLES / "cylinder_check.json").read_text())
    request["inputs"].update(
        internal_radius=q(radius), wall_thickness=q(0.47), unsupported_length=q(500),
    )
    assert calculate(request)["assessment"]["status"] == status


@pytest.mark.parametrize(("example", "radius_field", "radius"), [
    ("smooth_buckling_moderate_nasa", "shell_mid_surface_radius", 4.7),
    ("ring_shell_dtmb_17_spaces", "shell_mid_surface_radius", 4.7),
    ("hemisphere_subsea_screen", "internal_radius", 4.465),
])
def test_decimal_dimensions_at_the_shell_cutoff(example, radius_field, radius) -> None:
    # The ordinary float quotient 4.7 / 0.47 exceeds ten by one ULP.
    request = json.loads((EXAMPLES / f"{example}.json").read_text())
    request["inputs"][radius_field] = q(radius)
    request["inputs"]["wall_thickness"] = q(0.47)
    result = calculate(request)["result"]
    violations = result.get("buckling_validity_violations", result.get("validity_violations"))
    assert any("must be > 10" in message for message in violations)


@pytest.mark.parametrize(("radius", "wall", "unit", "status"), [
    (8.89, 1.778, "mm", "pass"),
    (0.35, 0.07, "in", "pass"),
    (0.349999, 0.07, "in", "indeterminate"),
    (0.350001, 0.07, "in", "pass"),
])
def test_plate_bending_includes_the_diameter_ratio_floor(radius, wall, unit, status) -> None:
    request = json.loads((EXAMPLES / "plate_size_deflection_limited.json").read_text())
    del request["operation"]
    request["inputs"] = {
        "free_radius": q(radius, unit), "plate_thickness": q(wall, unit),
        "boundary_condition": "fixed", "external_pressure": q(1, "MPa"),
    }
    assert assess_response(calculate(request))["status"] == status
