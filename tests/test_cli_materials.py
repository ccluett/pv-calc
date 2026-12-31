"""Material selection, failure categories, and the calc material loader through the CLI."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
from pydantic import ValidationError

from pv_calc.cli import app
from pv_calc.contracts import CALC_SCHEMA_VERSION
from pv_calc.materials import (
    BUNDLED_MATERIAL_DATABASE, CalcMaterial, list_materials, load_calc_materials,
    material_capabilities, show_material,
)
from pv_calc.units import Q_, magnitude

from _cli_helpers import (
    EXAMPLES,
    MATERIALS_FILE,
    _error_payload,
    runner,
)


def _quantity(value: float, unit: str = "mm") -> dict[str, float | str]:
    return {"value": value, "unit": unit}


def _qualified_curve_material() -> dict[str, object]:
    return {
        "type": "explicit",
        "name": "Qualified shell curve",
        "provenance": "Shell curve provenance for the regression fixture.",
        "properties": {
            "failure_category": "ductile_metal",
            "yield_strength": _quantity(250.0, "MPa"),
            "elastic_modulus": _quantity(70_000.0, "MPa"),
            "poisson_ratio": 0.3,
            "ramberg_osgood_n": 20.0,
            "compressive_proof_stress": _quantity(250.0, "MPa"),
        },
    }


def test_named_material_returns_only_values_used_by_model() -> None:
    result = runner.invoke(
        app,
        [
            "plate",
            "--external-pressure",
            "1MPa",
            "--free-radius",
            "50mm",
            "--plate-thickness",
            "10mm",
            "--boundary-condition",
            "fixed",
            "--material",
            "Al-6061-T6",
            "--materials-file",
            str(MATERIALS_FILE),
            "--json",
        ],
    )

    assert result.exit_code == 0, result.output
    material = json.loads(result.stdout)["material"]
    assert material["source"]["type"] == "named"
    assert material["source"]["name"] == "Al-6061-T6"
    assert material["source"]["provenance"].startswith(
        "ASTM B221 and ASTM B241 specification minimums for wrought aluminum 6061-T6"
    )
    assert material["properties_used"] == {
        "elastic_modulus": {"unit": "MPa", "value": 68900.0},
        "failure_category": "ductile_metal",
        "poisson_ratio": 0.33,
        "yield_strength": {"unit": "MPa", "value": 241.0},
    }
    # The plate does not read the database's derived proportional limit.
    assert "property_sources" not in material


def test_bundled_materials_work_outside_checkout_and_explicit_override_wins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    records = list_materials()
    assert len(records) == 10
    assert all(record["database"] == BUNDLED_MATERIAL_DATABASE for record in records)
    aluminium = show_material("Al-6061-T6")
    assert aluminium["properties"]["proportional_limit_mpa"] == 183.4
    assert aluminium["properties"]["ramberg_osgood_n"] == 28.0
    assert aluminium["properties"]["buckling_data_qualification"] == "reference_only"
    assert aluminium["capabilities"]["cylinder"] == {
        "available": True,
        "missing_properties": [],
        "buckling_data_qualification": "reference_only",
    }
    titanium = show_material("Ti-6Al-4V")
    assert titanium["properties"]["proportional_limit_mpa"] == 602.0
    assert titanium["properties"]["ramberg_osgood_n"] == 21.0
    assert titanium["properties"]["buckling_data_qualification"] == "reference_only"
    assert titanium["capabilities"]["smooth_cylinder_buckling_capacity"] == {
        "available": True,
        "missing_properties": [],
        "buckling_data_qualification": "reference_only",
    }
    for name, limit, exponent, proof in (
        ("Al-7075-T6", 228.8, 16.0, 352.0), ("Ni-625", 302.4, 26.0, 414.0),
    ):
        properties = show_material(name)["properties"]
        assert properties["proportional_limit_mpa"] == limit
        assert properties["ramberg_osgood_n"] == exponent
        assert properties["compressive_proof_stress_mpa"] == proof
        assert properties["buckling_data_qualification"] == "reference_only"
    other = show_material("SS-316-316L")
    assert other["properties"]["yield_strength_mpa"] == 207.0
    assert other["capabilities"]["smooth_cylinder_buckling_capacity"] == {
        "available": False, "missing_properties": ["proportional_limit_mpa"],
    }
    options = ["tube", "--external-pressure", "1MPa", "--internal-radius", "50mm",
               "--wall-thickness", "1mm", "--material", "Al-6061-T6", "--json"]
    result = runner.invoke(app, options)
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["material"]["source"]["database"] == BUNDLED_MATERIAL_DATABASE
    database = tmp_path / "override.yaml"
    database.write_text("materials:\n  Al-6061-T6:\n    source: Local override\n    failure_category: ductile_metal\n    yield_strength_mpa: 123\n")
    override = runner.invoke(app, [*options, "--materials-file", str(database)])
    assert override.exit_code == 0, override.output
    assert json.loads(override.stdout)["result"]["strength_mpa"]["value"] == 123
    database.unlink()
    missing = runner.invoke(app, [*options, "--materials-file", str(database)])
    assert _error_payload(missing)["error"]["code"] == "invalid_material_database"


@pytest.mark.parametrize(("overrides", "match"), [
    ({"ramberg_osgood_n": 1.0, "compressive_proof_stress_mpa": 241.0}, "greater than 1"),
    ({"ramberg_osgood_n": 28.0}, "must be given together"),
    ({"compressive_proof_stress_mpa": 241.0}, "must be given together"),
])
def test_material_records_reject_incomplete_or_flat_curves(
    overrides: dict[str, float], match: str,
) -> None:
    with pytest.raises(ValidationError, match=match):
        CalcMaterial(
            source="curve fixture", failure_category="ductile_metal",
            yield_strength_mpa=241.0, elastic_modulus_mpa=68900.0, poisson_ratio=0.33,
            **overrides,
        )


def test_generic_7075_uses_the_lowest_documented_common_wrought_floor() -> None:
    request = {
        "schema_version": CALC_SCHEMA_VERSION,
        "model": "tube",
        "inputs": {
            "external_pressure": {"value": 40.0, "unit": "MPa"},
            "internal_radius": {"value": 1000.0, "unit": "mm"},
            "wall_thickness": {"value": 100.0, "unit": "mm"},
        },
        "material": {"type": "named", "name": "Al-7075-T6"},
    }

    result = runner.invoke(
        app,
        ["check", "--input", "-", "--format", "json"],
        input=json.dumps(request),
    )

    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    check = payload["assessment"]["checks"][0]
    assert check["status"] == "fail"
    assert check["demand"]["value"] == pytest.approx(399.19647183968414)
    assert check["capacity"] == {"unit": "MPa", "value": 372.0}
    assert payload["material"]["source"]["name"] == "Al-7075-T6"
    assert "54 ksi" in payload["material"]["source"]["provenance"]
    assert payload["material"]["properties_used"]["yield_strength"] == {
        "unit": "MPa", "value": 372.0,
    }


def test_cylinder_check_keeps_each_component_material_record() -> None:
    plate_material = {
        "type": "explicit",
        "name": "Closure plate A",
        "provenance": "Distinct plate provenance for the regression fixture.",
        "properties": {
            # Missing tensile strength makes plate bending indeterminate, but
            # this compressive strength still drives a known seat failure.
            "failure_category": "brittle",
            "ultimate_compressive_strength": _quantity(1.0, "MPa"),
            "elastic_modulus": _quantity(69_000.0, "MPa"),
            "poisson_ratio": 0.31,
        },
    }
    hemisphere_material = {
        "type": "explicit",
        "name": "Closure hemisphere B",
        "provenance": "Distinct hemisphere provenance for the regression fixture.",
        "properties": {
            "failure_category": "ductile_metal",
            "yield_strength": _quantity(300.0, "MPa"),
            "elastic_modulus": _quantity(75_000.0, "MPa"),
            "poisson_ratio": 0.29,
            "proportional_limit": _quantity(200.0, "MPa"),
        },
    }
    request = {
        "schema_version": CALC_SCHEMA_VERSION,
        "model": "cylinder",
        "inputs": {
            "external_pressure": _quantity(0.1, "MPa"),
            "internal_radius": _quantity(50.0),
            "wall_thickness": _quantity(1.0),
            "unsupported_length": _quantity(300.0),
            "closures": [
                {
                    "model": "plate",
                    "plate_thickness": _quantity(4.0),
                    "boundary_condition": "fixed",
                    "material": plate_material,
                },
                {"model": "hemisphere", "material": hemisphere_material},
            ],
        },
        "material": _qualified_curve_material(),
    }

    result = runner.invoke(
        app, ["check", "--input", "-", "--format", "json"],
        input=json.dumps(request),
    )

    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert payload["assessment"]["status"] == "fail"
    check_statuses = {
        check["id"]: check["status"] for check in payload["assessment"]["checks"]
    }
    assert check_statuses["closure_1.flat_endcap_bending"] == "indeterminate"
    assert check_statuses["closure_1.seat_bearing"] == "fail"
    components = payload["components"]
    assert set(components) == {"tube", "smooth_buckling", "closures"}
    assert all("result" not in components[name] for name in ("tube", "smooth_buckling"))
    assert components["tube"]["model"] == "tube"
    assert components["smooth_buckling"]["model"] == "smooth-buckling"

    tube_material = components["tube"]["material"]
    buckling_material = components["smooth_buckling"]["material"]
    assert tube_material["source"]["provenance"] == (
        "Shell curve provenance for the regression fixture."
    )
    assert "ramberg_osgood_n" not in tube_material["properties_used"]
    assert buckling_material["properties_used"]["ramberg_osgood_n"] == 20.0
    assert buckling_material["properties_used"]["compressive_proof_stress"] == {
        "unit": "MPa", "value": 250.0,
    }

    closures = components["closures"]
    assert [(item["id"], item["model"]) for item in closures] == [
        ("closure_1", "plate"), ("closure_2", "hemisphere"),
    ]
    assert [item["material"]["source"]["name"] for item in closures] == [
        "Closure plate A", "Closure hemisphere B",
    ]
    assert [item["material"]["source"]["provenance"] for item in closures] == [
        "Distinct plate provenance for the regression fixture.",
        "Distinct hemisphere provenance for the regression fixture.",
    ]
    assert closures[0]["material"]["properties_used"][
        "ultimate_compressive_strength"
    ] == {"unit": "MPa", "value": 1.0}
    assert "ultimate_tensile_strength" not in closures[0]["material"]["properties_used"]
    assert all("result" not in item for item in closures)


def test_combined_buckling_size_check_keeps_both_material_records() -> None:
    request = {
        "schema_version": CALC_SCHEMA_VERSION,
        "model": "smooth-buckling",
        "operation": "size",
        "inputs": {
            "external_pressure": _quantity(2.0, "MPa"),
            "internal_radius": _quantity(100.0),
            "unsupported_length": _quantity(700.0),
            "wall_thickness_bounds": {
                "lower": _quantity(2.0),
                "upper": _quantity(9.0),
            },
            "minimum_margin": 0.25,
        },
        "material": _qualified_curve_material(),
    }

    result = runner.invoke(
        app, ["check", "--input", "-", "--format", "json"],
        input=json.dumps(request),
    )

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["assessment"]["status"] == "pass"
    selected = payload["selected_results"]
    assert set(selected) == {"smooth-buckling", "tube"}
    assert all(set(child) == {"model", "material"} for child in selected.values())
    buckling_properties = selected["smooth-buckling"]["material"]["properties_used"]
    tube_properties = selected["tube"]["material"]["properties_used"]
    assert buckling_properties["ramberg_osgood_n"] == 20.0
    assert buckling_properties["compressive_proof_stress"] == {
        "unit": "MPa", "value": 250.0,
    }
    assert "ramberg_osgood_n" not in tube_properties
    assert "compressive_proof_stress" not in tube_properties


def test_material_capability_availability_is_per_calculation() -> None:
    material = CalcMaterial(source="Density only", density_kg_per_m3=2700)
    capabilities = material_capabilities(material)
    assert capabilities["mass_properties"]["available"]
    assert not capabilities["tube_stress"]["available"]
    assert not capabilities["smooth_cylinder_buckling_capacity"]["available"]


def test_plate_capability_names_a_poisson_ratio_outside_its_evidence_band() -> None:
    # Every plate result for PVC-1120 (nu 0.38) is withheld, so say so up front.
    result = runner.invoke(app, ["materials", "show", "PVC-1120", "--format", "text"])
    assert result.exit_code == 0, result.output
    assert "  plate_bending: withheld: poisson_ratio 0.38 is outside the plate's 0.05-0.35 evidence band" in result.stdout.splitlines()
    capabilities = json.loads(runner.invoke(app, ["materials", "show", "Al-6061-T6"]).stdout)["capabilities"]
    assert "withheld_reason" not in capabilities["plate_bending"]


def test_compressive_curve_is_ductile_and_releases_existing_capabilities() -> None:
    material = CalcMaterial(
        source="Compressive curve with a distinct proof stress",
        failure_category="ductile_metal",
        yield_strength_mpa=200.0,
        elastic_modulus_mpa=70_000.0,
        poisson_ratio=0.33,
        ramberg_osgood_n=12.0,
        # Compressive proof may legitimately exceed tensile yield.
        compressive_proof_stress_mpa=240.0,
    )

    capabilities = material_capabilities(material)
    assert capabilities["smooth_cylinder_buckling_capacity"]["available"]
    assert capabilities["cylinder"]["available"]
    assert not capabilities["hemisphere_buckling_capacity"]["available"]
    assert "smooth_cylinder_inelastic_buckling_capacity" not in capabilities

    with pytest.raises(ValidationError, match="apply only to ductile_metal"):
        CalcMaterial(
            source="Unsupported plastic curve",
            failure_category="plastic",
            working_strength_mpa=20.0,
            elastic_modulus_mpa=3_000.0,
            poisson_ratio=0.35,
            ramberg_osgood_n=8.0,
            compressive_proof_stress_mpa=30.0,
        )


def test_explicit_compressive_curve_rejects_non_ductile_category() -> None:
    result = runner.invoke(
        app,
        [
            "smooth-buckling",
            "--external-pressure", "1 MPa",
            "--shell-mid-surface-radius", "100 mm",
            "--wall-thickness", "2 mm",
            "--unsupported-length", "200 mm",
            "--load-case", "lateral_only",
            "--failure-category", "plastic",
            "--elastic-modulus", "3 GPa",
            "--poisson-ratio", "0.35",
            "--ramberg-osgood-n", "8",
            "--compressive-proof-stress", "30 MPa",
            "--json",
        ],
    )

    error = _error_payload(result)["error"]
    assert error["code"] == "invalid_request"
    assert "apply only to ductile_metal" in json.dumps(error["details"])


def test_bundled_materials_are_readable_from_an_installed_zip_package(tmp_path: Path) -> None:
    """No repository-relative path or real data-file path is required."""
    package = Path(__file__).resolve().parents[1] / "pv_calc"
    archive = tmp_path / "package.zip"
    with zipfile.ZipFile(archive, "w") as target:
        for path in [*package.glob("*.py"), package / "data" / "materials.yaml"]:
            target.write(path, path.relative_to(package.parent))
    script = (
        "import os, pv_calc; from pv_calc.materials import load_calc_materials; "
        "assert '.zip' + os.sep in pv_calc.__file__; "
        "assert load_calc_materials()['Al-6061-T6'].yield_strength_mpa == 241; "
        "from pv_calc.resolve import _load_named_material; "
        "assert _load_named_material('Al-6061-T6', None)[1].startswith('bundled:')"
    )
    result = subprocess.run([sys.executable, "-c", script], cwd=tmp_path,
                            env={**os.environ, "PYTHONPATH": str(archive)}, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "model_options",
    [
        ["smooth-buckling", "--shell-mid-surface-radius", "100 mm",
         "--wall-thickness", "1 mm", "--unsupported-length", "100 mm",
         "--load-case", "lateral_only"],
        ["hemisphere", "--internal-radius", "100 mm", "--wall-thickness", "1 mm"],
        ["ring-shell", "--shell-mid-surface-radius", "100 mm",
         "--wall-thickness", "1 mm", "--unsupported-length", "100 mm",
         "--ring-spacing", "10 mm", "--ring-axial-width", "2 mm",
         "--ring-radial-height", "2 mm", "--ring-location", "internal"],
    ],
    ids=["smooth-buckling", "hemisphere", "ring-shell"],
)
def test_scoped_named_proportional_limit_keeps_its_derivation(
    model_options: list[str], tmp_path: Path,
) -> None:
    database = tmp_path / "qualified-materials.yaml"
    database.write_text(
        "materials:\n"
        "  Qualified-6061-T6-Extrusion-LT:\n"
        "    source: Test fixture scoped to 6061-T6 extrusion in LT compression\n"
        "    failure_category: ductile_metal\n"
        "    yield_strength_mpa: 241\n"
        "    elastic_modulus_mpa: 68900\n"
        "    poisson_ratio: 0.33\n"
        "    proportional_limit_mpa: 183.4\n"
        "    ramberg_osgood_n: 28\n"
        "    compressive_proof_stress_mpa: 241\n"
        "    proportional_limit_source: Test derivation at 0.99 E; not a design allowable\n"
        "    compressive_stress_strain_source: Test qualified extrusion LT curve\n"
    )
    result = runner.invoke(
        app,
        [*model_options, "--external-pressure", "0.1 MPa",
         "--material", "Qualified-6061-T6-Extrusion-LT",
         "--materials-file", str(database), "--json"],
    )
    assert result.exit_code == 0, result.output
    material = json.loads(result.stdout)["material"]
    assert material["properties_used"]["proportional_limit"] == {
        "unit": "MPa", "value": 183.4,
    }
    record = load_calc_materials(database)["Qualified-6061-T6-Extrusion-LT"]
    sources = material["property_sources"]
    # Smooth and inter-ring buckling read the compressive curve; hemisphere
    # buckling remains elastic and reports no curve source.
    expected = {"proportional_limit": record.proportional_limit_source}
    if model_options[0] in {"smooth-buckling", "ring-shell"}:
        expected["compressive_stress_strain"] = record.compressive_stress_strain_source
    assert sources == expected
    derivation = sources["proportional_limit"]
    assert "0.99 E" in derivation
    assert "not a design allowable" in derivation
    assert material["source"]["provenance"].startswith("Test fixture scoped")


@pytest.mark.parametrize(
    "model_options",
    [
        ["tube", "--internal-radius", "100 mm", "--wall-thickness", "10 mm"],
        ["plate", "--free-radius", "50 mm", "--plate-thickness", "10 mm",
         "--boundary-condition", "fixed"],
        ["hemisphere", "--internal-radius", "100 mm", "--wall-thickness", "1 mm"],
    ],
    ids=["tube", "plate", "hemisphere"],
)
def test_named_working_strength_keeps_its_derivation(model_options: list[str]) -> None:
    result = runner.invoke(
        app,
        [*model_options, "--external-pressure", "0.1 MPa",
         "--material", "Acrylic-PMMA", "--materials-file", str(MATERIALS_FILE), "--json"],
    )
    assert result.exit_code == 0, result.output
    material = json.loads(result.stdout)["material"]
    assert material["properties_used"]["working_strength"] == {
        "unit": "MPa", "value": 10.3,
    }
    sources = material["property_sources"]
    assert sources == {
        "working_strength": load_calc_materials(MATERIALS_FILE)[
            "Acrylic-PMMA"
        ].working_strength_source,
    }
    derivation = sources["working_strength"]
    assert "same factor of 6 to the 62.1 MPa short-term tensile minimum" in derivation
    assert "pv-calc calculation choice and not a PVHO-1 number" in derivation
    assert "not a design allowable" in derivation
    assert material["source"]["provenance"].startswith("ASME PVHO-1")


@pytest.mark.parametrize("material_name", ["Al-6061-T6", "Acrylic-PMMA"])
def test_mass_properties_omit_unused_strength_derivations(material_name: str) -> None:
    result = runner.invoke(
        app,
        ["mass-properties", "--solid-volume", "2.5 L", "--displaced-volume", "6 L",
         "--fluid-density", "1025 kg/m^3", "--gravity", "9.81 m/s^2",
         "--material", material_name, "--materials-file", str(MATERIALS_FILE), "--json"],
    )
    assert result.exit_code == 0, result.output
    material = json.loads(result.stdout)["material"]
    assert set(material["properties_used"]) == {"density"}
    assert "property_sources" not in material


def test_derivation_without_a_property_value_is_not_reported(tmp_path: Path) -> None:
    database = tmp_path / "materials.yaml"
    database.write_text(
        "materials:\n"
        "  Elastic-only:\n"
        "    failure_category: ductile_metal\n"
        "    elastic_modulus_mpa: 70000\n"
        "    poisson_ratio: 0.33\n"
        "    proportional_limit_source: A derivation without its limit\n"
        "    source: Elastic properties only\n",
        encoding="utf-8",
    )
    result = runner.invoke(
        app,
        ["smooth-buckling", "--external-pressure", "0.1 MPa",
         "--shell-mid-surface-radius", "100 mm", "--wall-thickness", "1 mm",
         "--unsupported-length", "100 mm", "--load-case", "lateral_only",
         "--material", "Elastic-only", "--materials-file", str(database), "--json"],
    )
    assert result.exit_code == 0, result.output
    material = json.loads(result.stdout)["material"]
    assert material["properties_used"]["proportional_limit"]["value"] is None
    assert "property_sources" not in material


def test_calc_material_database_carries_only_what_a_model_reads(tmp_path: Path) -> None:
    """A yield-only database runs the tube model, and only the tube model.

    pv-calc validates what it reads, so no mass or ultimate-strength data is
    needed. The models that do read elasticity say so at the point of use: the
    plate rejects the record, while the tube keeps every stress result and
    reports empty elastic slots beside a withheld displacement.
    """
    calc_only = tmp_path / "materials.yaml"
    calc_only.write_text(
        "materials:\n"
        "  Al-6061-T6:\n"
        "    yield_strength_mpa: 276\n"
        "    failure_category: ductile_metal\n"
        "    source: \"Yield-only calculator property set\"\n",
        encoding="utf-8",
    )
    named = ["--material", "Al-6061-T6", "--materials-file", str(calc_only), "--json"]

    tube = runner.invoke(
        app,
        [
            "tube",
            "--external-pressure",
            "1000psi",
            "--internal-radius",
            "3inch",
            "--wall-thickness",
            "0.470inch",
            *named,
        ],
    )
    assert tube.exit_code == 0, tube.output
    tube_payload = json.loads(tube.stdout)
    tube_material = tube_payload["material"]
    assert tube_material["source"]["name"] == "Al-6061-T6"
    assert tube_material["properties_used"] == {
        "elastic_modulus": {"unit": "MPa", "value": None},
        "failure_category": "ductile_metal",
        "poisson_ratio": None,
        "yield_strength": {"unit": "MPa", "value": 276.0},
    }
    assert tube_payload["result"]["displacement_status"] == (
        "withheld_missing_elastic_properties"
    )
    assert tube_payload["result"]["margin"] is not None

    plate = runner.invoke(
        app,
        [
            "plate",
            "--external-pressure",
            "1MPa",
            "--free-radius",
            "50mm",
            "--plate-thickness",
            "10mm",
            "--boundary-condition",
            "fixed",
            *named,
        ],
    )
    assert _error_payload(plate)["error"]["code"] == "invalid_material"

    # The same omissions in an explicit property set are caught earlier, by the
    # request schema, which requires both fields for the plate model.
    explicit = runner.invoke(
        app,
        [
            "plate",
            "--external-pressure",
            "1MPa",
            "--free-radius",
            "50mm",
            "--plate-thickness",
            "10mm",
            "--boundary-condition",
            "fixed",
            "--yield-strength",
            "276MPa",
            "--failure-category",
            "ductile_metal",
            "--json",
        ],
    )
    assert _error_payload(explicit)["error"]["code"] == "invalid_request"


def test_plastic_tube_options_and_json_agree_and_report_the_working_strength() -> None:
    """The manual's PVC report sample: 3.438 in I.D., 0.531 in wall, at 100 psi."""
    options = [
        "tube",
        "--external-pressure", "100 psi",
        "--internal-radius", "1.719 in",
        "--wall-thickness", "0.531 in",
        "--failure-category", "plastic",
        "--working-strength", "6 ksi",
        "--elastic-modulus", "350000 psi",
        "--poisson-ratio", "0.36",
        "--json",
    ]
    from_options = runner.invoke(app, options)
    assert from_options.exit_code == 0, from_options.output
    request = {
        "schema_version": CALC_SCHEMA_VERSION,
        "model": "tube",
        "inputs": {
            "external_pressure": {"value": 100, "unit": "psi"},
            "internal_radius": {"value": 1.719, "unit": "in"},
            "wall_thickness": {"value": 0.531, "unit": "in"},
        },
        "material": {
            "type": "explicit",
            "properties": {
                "failure_category": "plastic",
                "working_strength": {"value": 6, "unit": "ksi"},
                "elastic_modulus": {"value": 350000, "unit": "psi"},
                "poisson_ratio": 0.36,
            },
        },
    }
    from_json = runner.invoke(app, ["tube", "--input", "-", "--json"], input=json.dumps(request))
    assert from_json.exit_code == 0, from_json.output
    assert json.loads(from_options.stdout) == json.loads(from_json.stdout)

    payload = json.loads(from_json.stdout)
    assert "property_sources" not in payload["material"]
    assert payload["material"]["properties_used"] == {
        "elastic_modulus": {"unit": "MPa", "value": pytest.approx(350_000 * 0.006894757293168361)},
        "failure_category": "plastic",
        "poisson_ratio": 0.36,
        "working_strength": {"unit": "MPa", "value": pytest.approx(6_000 * 0.006894757293168361)},
    }
    result = payload["result"]
    assert result["failure_criterion"] == "maximum_hoop_stress_vs_working_strength"
    assert magnitude(Q_(result["governing_stress_mpa"]["value"], "MPa"), "psi") == pytest.approx(
        480.42, abs=0.005
    )
    assert magnitude(
        Q_(result["theoretical_failure_pressure_mpa"]["value"], "MPa"), "ksi"
    ) == pytest.approx(1.2489, abs=0.00005)


def test_brittle_plate_reads_both_ultimate_strengths_and_the_shells_read_one(
    tmp_path: Path,
) -> None:
    database = tmp_path / "materials.yaml"
    database.write_text(
        "materials:\n"
        "  Glass-brittle-both-ultimates:\n"
        "    failure_category: brittle\n"
        "    ultimate_tensile_strength_mpa: 34.5\n"
        "    ultimate_compressive_strength_mpa: 1448\n"
        "    elastic_modulus_mpa: 82000\n"
        "    poisson_ratio: 0.206\n"
        "    source: \"Illustrative brittle record with both ultimates\"\n"
        "  Sapphire-no-tensile:\n"
        "    failure_category: brittle\n"
        "    ultimate_compressive_strength_mpa: 2000\n"
        "    elastic_modulus_mpa: 345000\n"
        "    poisson_ratio: 0.29\n"
        "    source: \"Compressive-only brittle record\"\n",
        encoding="utf-8",
    )
    plate_options = [
        "plate",
        "--external-pressure", "1000 psi",
        "--free-radius", "2.5 in",
        "--plate-thickness", "0.625 in",
        "--boundary-condition", "simply_supported",
        "--outside-radius", "3 in",
        "--materials-file", str(database),
        "--json",
    ]
    plate = runner.invoke(
        app, [*plate_options, "--material", "Glass-brittle-both-ultimates"]
    )
    assert plate.exit_code == 0, plate.output
    payload = json.loads(plate.stdout)
    assert payload["material"]["properties_used"] == {
        "elastic_modulus": {"unit": "MPa", "value": 82000.0},
        "failure_category": "brittle",
        "poisson_ratio": 0.206,
        "ultimate_compressive_strength": {"unit": "MPa", "value": 1448.0},
        "ultimate_tensile_strength": {"unit": "MPa", "value": 34.5},
    }
    result = payload["result"]
    assert result["failure_criterion"] == "surface_bending_stress_vs_ultimate_tensile_strength"
    assert result["strength_mpa"] == {"unit": "MPa", "value": 34.5}
    assert result["compressive_strength_mpa"] == {"unit": "MPa", "value": 1448.0}
    seat_mpa = result["seat_bearing_stress_mpa"]["value"]
    assert result["seat_margin"] == pytest.approx(1448.0 / seat_mpa - 1.0)

    # The plate alone needs the tensile strength; the tube runs on the
    # compressive one and reports only what it read.
    missing = runner.invoke(app, [*plate_options, "--material", "Sapphire-no-tensile"])
    error = _error_payload(missing)["error"]
    assert error["code"] == "invalid_material"
    assert "ultimate_tensile_strength" in error["message"]
    tube = runner.invoke(
        app,
        [
            "tube",
            "--external-pressure", "1000 psi",
            "--internal-radius", "3 in",
            "--wall-thickness", "0.25 in",
            "--material", "Glass-brittle-both-ultimates",
            "--materials-file", str(database),
            "--json",
        ],
    )
    assert tube.exit_code == 0, tube.output
    tube_payload = json.loads(tube.stdout)
    assert set(tube_payload["material"]["properties_used"]) == {
        "elastic_modulus",
        "failure_category",
        "poisson_ratio",
        "ultimate_compressive_strength",
    }
    assert tube_payload["result"]["failure_criterion"] == (
        "maximum_hoop_stress_vs_ultimate_compressive_strength"
    )
    assert any("compression" in note for note in tube_payload["result"]["notes"])


def test_explicit_strengths_must_match_the_failure_category() -> None:
    base = [
        "tube",
        "--external-pressure", "1000 psi",
        "--internal-radius", "3 in",
        "--wall-thickness", "0.470 in",
        "--json",
    ]
    wrong_strength = runner.invoke(
        app, [*base, "--failure-category", "ductile_metal", "--working-strength", "20 MPa"]
    )
    error = _error_payload(wrong_strength)["error"]
    assert error["code"] == "invalid_request"
    assert "ductile_metal requires yield_strength" in json.dumps(error["details"])

    foreign_strength = runner.invoke(
        app,
        [
            *base,
            "--failure-category", "plastic",
            "--working-strength", "20 MPa",
            "--yield-strength", "200 MPa",
        ],
    )
    error = _error_payload(foreign_strength)["error"]
    assert error["code"] == "invalid_request"
    assert "plastic does not carry yield_strength" in json.dumps(error["details"])


def test_buckling_requires_no_strength_and_the_stress_models_ask_at_the_point_of_use(
    tmp_path: Path,
) -> None:
    database = tmp_path / "materials.yaml"
    database.write_text(
        "materials:\n"
        "  Elastic-only-plastic:\n"
        "    failure_category: plastic\n"
        "    elastic_modulus_mpa: 2830\n"
        "    poisson_ratio: 0.35\n"
        "    proportional_limit_mpa: 30\n"
        "    source: \"A plastic record with no working strength\"\n",
        encoding="utf-8",
    )
    named = ["--material", "Elastic-only-plastic", "--materials-file", str(database), "--json"]
    geometry = [
        "--external-pressure", "50 psi",
        "--shell-mid-surface-radius", "2.62 in",
        "--wall-thickness", "0.24 in",
        "--unsupported-length", "10 in",
    ]
    smooth = runner.invoke(app, ["smooth-buckling", *geometry, "--load-case", "lateral_only", *named])
    assert smooth.exit_code == 0, smooth.output
    assert "working_strength" not in json.loads(smooth.stdout)["material"]["properties_used"]
    ring = runner.invoke(
        app,
        [
            "ring-shell", *geometry,
            "--ring-spacing", "2 in", "--ring-axial-width", "0.2 in",
            "--ring-radial-height", "0.3 in", "--ring-location", "internal",
            *named,
        ],
    )
    assert ring.exit_code == 0, ring.output

    # The same record cannot run a stress model, and the message names the gap.
    tube = runner.invoke(
        app,
        ["tube", "--external-pressure", "50 psi", "--internal-radius", "2.5 in",
         "--wall-thickness", "0.24 in", *named],
    )
    error = _error_payload(tube)["error"]
    assert error["code"] == "invalid_material"
    assert "plastic requires working_strength" in error["message"]

    # An explicit buckling record needs no strength either, but still rejects a
    # foreign one; the sizing operation's record stays strict.
    explicit = [
        "--failure-category", "ductile_metal", "--elastic-modulus", "70 GPa",
        "--poisson-ratio", "0.33", "--proportional-limit", "200 MPa", "--json",
    ]
    no_yield = runner.invoke(app, ["smooth-buckling", *geometry, "--load-case", "lateral_only", *explicit])
    assert no_yield.exit_code == 0, no_yield.output
    assert json.loads(no_yield.stdout)["result"]["yield_strength_mpa"] == {"unit": "MPa", "value": None}
    assert "property_sources" not in json.loads(no_yield.stdout)["material"]
    foreign = {
        "schema_version": CALC_SCHEMA_VERSION,
        "model": "ring-shell",
        "inputs": {
            "external_pressure": {"value": 50, "unit": "psi"},
            "shell_mid_surface_radius": {"value": 2.62, "unit": "in"},
            "wall_thickness": {"value": 0.24, "unit": "in"},
            "unsupported_length": {"value": 10, "unit": "in"},
            "ring_spacing": {"value": 2, "unit": "in"},
            "ring_axial_width": {"value": 0.2, "unit": "in"},
            "ring_radial_height": {"value": 0.3, "unit": "in"},
            "ring_location": "internal",
        },
        "material": {
            "type": "explicit",
            "properties": {
                "failure_category": "ductile_metal",
                "working_strength": {"value": 20, "unit": "MPa"},
                "elastic_modulus": {"value": 70, "unit": "GPa"},
                "poisson_ratio": 0.33,
            },
        },
    }
    rejected = runner.invoke(app, ["ring-shell", "--input", "-", "--json"], input=json.dumps(foreign))
    assert _error_payload(rejected)["error"]["code"] == "invalid_request"
    sizing = runner.invoke(
        app,
        [
            "smooth-buckling", "size",
            "--external-pressure", "50 psi", "--internal-radius", "2.5 in",
            "--unsupported-length", "10 in",
            "--wall-thickness-lower", "0.1 in", "--wall-thickness-upper", "0.5 in",
            *explicit,
        ],
    )
    error = _error_payload(sizing)["error"]
    assert error["code"] == "invalid_request"
    assert "ductile_metal requires yield_strength" in json.dumps(error["details"])


def test_buckling_reads_no_strength_and_every_category_sizes(tmp_path: Path) -> None:
    database = tmp_path / "materials.yaml"
    database.write_text(
        "materials:\n"
        "  Acetal:\n"
        "    failure_category: plastic\n"
        "    working_strength_mpa: 20.7\n"
        "    working_strength_source: Project working strength for this test\n"
        "    elastic_modulus_mpa: 2830\n"
        "    poisson_ratio: 0.35\n"
        "    proportional_limit_mpa: 30\n"
        "    proportional_limit_source: Project elastic limit for this test\n"
        "    source: \"Manual acetal record with a working strength raised to 3 ksi\"\n",
        encoding="utf-8",
    )
    named = ["--material", "Acetal", "--materials-file", str(database), "--json"]
    smooth = runner.invoke(
        app,
        [
            "smooth-buckling",
            "--external-pressure", "50 psi",
            "--shell-mid-surface-radius", "2.62 in",
            "--wall-thickness", "0.24 in",
            "--unsupported-length", "10 in",
            "--load-case", "hydrostatic_closed_end",
            *named,
        ],
    )
    assert smooth.exit_code == 0, smooth.output
    smooth_payload = json.loads(smooth.stdout)
    # A plastic has no yield strength to bound the proportional limit with, and
    # nothing else in buckling reads a strength.
    assert smooth_payload["material"]["properties_used"] == {
        "elastic_modulus": {"unit": "MPa", "value": 2830.0},
        "failure_category": "plastic",
        "poisson_ratio": 0.35,
        "proportional_limit": {"unit": "MPa", "value": 30.0},
        # This record carries no compressive curve, so the inelastic correction
        # is unavailable and both curve properties report as absent.
        "ramberg_osgood_n": None,
        "compressive_proof_stress": {"unit": "MPa", "value": None},
    }
    assert smooth_payload["result"]["yield_strength_mpa"] == {"unit": "MPa", "value": None}
    assert smooth_payload["material"]["property_sources"] == {
        "proportional_limit": "Project elastic limit for this test",
    }

    # The cylinder sizing operations size the plastic under the shell stress
    # check, whose criterion the selected forward result names.
    tube_size = runner.invoke(
        app,
        [
            "tube", "size",
            "--external-pressure", "50 psi",
            "--internal-radius", "2.5 in",
            "--wall-thickness-lower", "0.1 in",
            "--wall-thickness-upper", "0.5 in",
            *named,
        ],
    )
    assert tube_size.exit_code == 0, tube_size.output
    tube_size_payload = json.loads(tube_size.stdout)
    assert tube_size_payload["material"]["property_sources"] == {
        "working_strength": "Project working strength for this test",
    }
    assert tube_size_payload["sizing"]["declared_check_set"] == ["cylindrical_shell_stress"]
    assert set(tube_size_payload["sizing"]["selected_check_margins"]) == {"cylindrical_shell_stress"}
    assert tube_size_payload["result"]["failure_criterion"] == "maximum_hoop_stress_vs_working_strength"
    assert any("creep" in note for note in tube_size_payload["result"]["notes"])

    # A plastic's working strength is not ordered against its proportional
    # limit, so unlike a ductile metal its shell stress can govern the coupled
    # search: at 3 MPa working strength the governing check crosses over.
    # Exact surface hoop stress needs 9.5445 mm here; the former 9 mm upper
    # bound could satisfy only the approximate membrane check.
    coupled = runner.invoke(
        app,
        [
            "smooth-buckling", "size",
            "--external-pressure", "0.2 MPa",
            "--internal-radius", "100 mm",
            "--unsupported-length", "700 mm",
            "--wall-thickness-lower", "2 mm",
            "--wall-thickness-upper", "10 mm",
            "--minimum-margin", "0.25",
            "--failure-category", "plastic",
            "--working-strength", "3 MPa",
            "--proportional-limit", "30 MPa",
            "--elastic-modulus", "2830 MPa",
            "--poisson-ratio", "0.35",
            "--json",
        ],
    )
    assert coupled.exit_code == 0, coupled.output
    sizing = json.loads(coupled.stdout)["sizing"]
    assert sizing["declared_check_set"] == ["cylindrical_shell_stress", "smooth_cylinder_buckling"]
    assert sizing["selected_governing_check"] == "cylindrical_shell_stress"
    assert sizing["selected_check_margins"]["cylindrical_shell_stress"] == pytest.approx(0.25, abs=1e-6)
    assert [(c["from_state"], c["to_state"]) for c in sizing["governing_check_changes"]] == [
        ("smooth_cylinder_buckling", "cylindrical_shell_stress")
    ]

    # The plate's declared check is category-neutral, so it sizes a plastic.
    plate_size = runner.invoke(
        app,
        [
            "plate", "size",
            "--external-pressure", "20 psi",
            "--free-radius", "2.5 in",
            "--boundary-condition", "simply_supported",
            "--plate-thickness-lower", "0.5 in",
            "--plate-thickness-upper", "1 in",
            "--minimum-margin", "0.5",
            *named,
        ],
    )
    assert plate_size.exit_code == 0, plate_size.output
    assert json.loads(plate_size.stdout)["result"]["failure_criterion"] == (
        "surface_bending_stress_vs_working_strength"
    )


def test_shipped_materials_file_runs_every_record_through_its_models() -> None:
    """Every record in the shipped database resolves and evaluates.

    The database is small enough to exercise whole: each record runs through
    the tube model, whatever its failure category, and the one record that
    carries an ultimate tensile strength also runs through the plate, which is
    the only model that reads it.
    """
    database = MATERIALS_FILE
    named = ["--materials-file", str(database), "--json"]
    records = load_calc_materials(database)
    assert len(records) == 10
    categories = sorted(record.failure_category for record in records.values())
    assert categories == [
        "brittle",
        *["ductile_metal"] * 7,
        *["plastic"] * 2,
    ]
    for name in records:
        tube = runner.invoke(
            app,
            [
                "tube",
                "--external-pressure", "100 psi",
                "--internal-radius", "2 in",
                "--wall-thickness", "0.25 in",
                "--material", name,
                *named,
            ],
        )
        assert tube.exit_code == 0, (name, tube.output)
        assert json.loads(tube.stdout)["result"]["margin"] is not None
    brittle = [
        name
        for name, record in records.items()
        if record.ultimate_tensile_strength_mpa is not None
    ]
    assert brittle == ["Glass-Fused-Silica"]
    for name in brittle:
        plate = runner.invoke(
            app,
            [
                "plate",
                "--external-pressure", "100 psi",
                "--free-radius", "2 in",
                "--plate-thickness", "0.5 in",
                "--boundary-condition", "simply_supported",
                "--material", name,
                *named,
            ],
        )
        assert plate.exit_code == 0, (name, plate.output)
        assert json.loads(plate.stdout)["result"]["failure_criterion"] == (
            "surface_bending_stress_vs_ultimate_tensile_strength"
        )


def test_published_example_failure_pressures_reproduce_at_the_displayed_precision() -> None:
    """Two worked examples from the UnderPressure 4.0 User Manual (DeepSea Power & Light).

    Both run on explicit properties rather than a database record, because the
    displayed values are only reproducible against the property set that tool
    evaluated.
    """
    # Example 1: 6061-T6 at 35 ksi yield, 3 in bore, 1.03 in wall, thick branch.
    example_1 = runner.invoke(
        app,
        [
            "tube",
            "--external-pressure", "4500 psi",
            "--internal-radius", "3 in",
            "--wall-thickness", "1.03 in",
            "--force-thick",
            "--failure-category", "ductile_metal",
            "--yield-strength", "35 ksi",
            "--json",
        ],
    )
    assert example_1.exit_code == 0, example_1.output
    assert magnitude(
        Q_(json.loads(example_1.stdout)["result"]["theoretical_failure_pressure_mpa"]["value"], "MPa"),
        "psi",
    ) == pytest.approx(9009.3, abs=0.5)
    # Example 2: 7075-T6 at 62 ksi yield, 3 in free radius, 1.28 in thick.
    example_2 = runner.invoke(
        app,
        [
            "plate",
            "--external-pressure", "4500 psi",
            "--free-radius", "3 in",
            "--outside-radius", "3.47 in",
            "--plate-thickness", "1.28 in",
            "--boundary-condition", "simply_supported",
            "--failure-category", "ductile_metal",
            "--yield-strength", "62 ksi",
            "--elastic-modulus", "10.3 Mpsi",
            "--poisson-ratio", "0.33",
            "--json",
        ],
    )
    assert example_2.exit_code == 0, example_2.output
    result = json.loads(example_2.stdout)["result"]
    assert magnitude(Q_(result["theoretical_failure_pressure_mpa"]["value"], "MPa"), "psi") == (
        pytest.approx(9038.0, abs=0.5)
    )
    assert magnitude(Q_(result["theoretical_seat_failure_pressure_mpa"]["value"], "MPa"), "psi") == (
        pytest.approx(15_658.0, abs=0.5)
    )


def test_calc_material_loader_ignores_fields_the_models_never_read() -> None:
    material = CalcMaterial.model_validate(
        {
            "density_kg_per_m3": 2700,
            "ultimate_strength_mpa": 310,
            "yield_strength_mpa": 276,
            "failure_category": "ductile_metal",
            "source": "reference properties",
            "some_future_field": "ignored",
        }
    )
    assert not hasattr(material, "ultimate_strength_mpa")
    assert not hasattr(material, "some_future_field")
    assert material.yield_strength_mpa == 276.0
    assert material.elastic_modulus_mpa is None
    assert material.working_strength_source is None
    assert material.proportional_limit_source is None
    # Density is read now that the mass-properties operation consumes it.
    assert material.density_kg_per_m3 == 2700.0


def test_calc_material_still_enforces_the_properties_it_reads() -> None:
    base = {
        "yield_strength_mpa": 276,
        "failure_category": "ductile_metal",
        "source": "reference properties",
    }
    for override in (
        {"yield_strength_mpa": -1},
        {"poisson_ratio": 0.5},
        {"proportional_limit_mpa": 300},
        {"density_kg_per_m3": 0},
        {"density_kg_per_m3": True},
        {"source": "   "},
        {"working_strength_source": "   "},
        {"proportional_limit_source": "\n\t"},
        {"failure_category": "unobtainium"},
    ):
        with pytest.raises(ValidationError):
            CalcMaterial.model_validate({**base, **override})


def test_material_names_yaml_reads_as_non_strings_are_refused(tmp_path: Path) -> None:
    """An unquoted 316 is a number to YAML and an unquoted on is a boolean.

    A record under such a name could never be found by the string every
    lookup sends, so the loader refuses the file with the quoting fix instead
    of failing each later lookup.
    """
    database = tmp_path / "materials.yaml"
    database.write_text(
        "materials:\n"
        "  316:\n"
        "    failure_category: ductile_metal\n"
        "    source: test record\n"
        "    yield_strength_mpa: 276\n",
        encoding="utf-8",
    )
    result = runner.invoke(
        app,
        [
            "tube",
            "--external-pressure",
            "1 ksi",
            "--internal-radius",
            "3 in",
            "--wall-thickness",
            "0.47 in",
            "--material",
            "316",
            "--materials-file",
            str(database),
            "--json",
        ],
    )
    payload = _error_payload(result)
    assert payload["error"]["code"] == "invalid_material_database"
    assert "quote" in payload["error"]["message"]
    assert "316" in payload["error"]["message"]

    database.write_text(
        "materials:\n"
        "  on:\n"
        "    failure_category: ductile_metal\n"
        "    source: test record\n"
        "    yield_strength_mpa: 276\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="material name True"):
        load_calc_materials(database)


def test_batch_check_output_carries_no_material_projection() -> None:
    request = {
        "schema_version": CALC_SCHEMA_VERSION,
        "model": "sweep",
        "inputs": {
            "geometry": "unsupported_length",
            "axis": {
                "type": "range",
                "start": _quantity(200.0), "stop": _quantity(300.0), "count": 2,
            },
        },
        "request": {
            "schema_version": CALC_SCHEMA_VERSION,
            "model": "cylinder",
            "inputs": {
                "external_pressure": _quantity(0.1, "MPa"),
                "internal_radius": _quantity(50.0),
                "wall_thickness": _quantity(1.0),
                "unsupported_length": _quantity(300.0),
            },
            "material": _qualified_curve_material(),
        },
    }

    result = runner.invoke(
        app, ["check", "--input", "-", "--format", "json"], input=json.dumps(request),
    )

    payload = json.loads(result.stdout)
    assert len(payload["assessment"]["entries"]) == 2
    assert "components" not in payload
    assert "selected_results" not in payload


def test_concise_check_formats_omit_the_material_projection() -> None:
    request = {
        "schema_version": CALC_SCHEMA_VERSION,
        "model": "cylinder",
        "inputs": {
            "external_pressure": _quantity(0.1, "MPa"),
            "internal_radius": _quantity(50.0),
            "wall_thickness": _quantity(1.0),
            "unsupported_length": _quantity(300.0),
        },
        "material": _qualified_curve_material(),
    }

    detailed = runner.invoke(
        app, ["check", "--input", "-", "--format", "json"], input=json.dumps(request),
    )
    summary = runner.invoke(
        app, ["check", "--input", "-", "--format", "summary"], input=json.dumps(request),
    )
    text = runner.invoke(
        app, ["check", "--input", "-", "--format", "text"], input=json.dumps(request),
    )

    assert set(json.loads(detailed.stdout)["components"]) == {"tube", "smooth_buckling"}
    summary_payload = json.loads(summary.stdout)
    assert "components" not in summary_payload
    assert summary_payload["assessment"]["status"] == "pass"
    assert "components" not in text.stdout
    assert any(line.split()[:2] == ["cylindrical_shell_stress", "PASS"] for line in text.stdout.splitlines())


@pytest.mark.parametrize("duplicate", [
    "materials:\n  Test: {source: first}\n  Test: {source: second}\n",
    "materials:\n  Test:\n    source: test\n    yield_strength_mpa: 400\n    yield_strength_mpa: 100\n",
    "materials:\n  Test: {<<: {source: base}, source: first, source: second}\n",
    "materials:\n  Test: {<<: {source: first}, <<: {source: second}}\n",
    "materials:\n  Test: {source: test, history: {2025-01-01: first, 2025-01-01: second}}\n",
])
def test_duplicate_yaml_keys_are_database_errors(tmp_path: Path, duplicate: str) -> None:
    path = tmp_path / "materials.yaml"
    path.write_text(duplicate, encoding="utf-8")
    result = runner.invoke(app, ["materials", "list", "--materials-file", str(path)])
    assert result.exit_code == 2
    error = _error_payload(result)["error"]
    assert error["code"] == "invalid_material_database"
    assert "duplicate YAML key" in error["message"]


def test_chained_yaml_merges_preserve_explicit_overrides(tmp_path: Path) -> None:
    path = tmp_path / "materials.yaml"
    path.write_text(
        "materials:\n"
        "  Base: &base\n"
        "    failure_category: ductile_metal\n"
        "    source: Reference\n"
        "    yield_strength_mpa: 200\n"
        "  Tempered: &tempered\n"
        "    <<: *base\n"
        "    yield_strength_mpa: 250\n"
        "  Selected:\n"
        "    <<: *tempered\n"
        "    source: Final stock\n",
        encoding="utf-8",
    )
    materials = load_calc_materials(path, strict=True)
    assert materials["Base"].yield_strength_mpa == 200
    assert materials["Selected"].yield_strength_mpa == 250
    assert materials["Selected"].source == "Final stock"


def test_material_metadata_accepts_yaml_dates_and_timestamps_as_keys(tmp_path: Path) -> None:
    path = tmp_path / "materials.yaml"
    path.write_text(
        "materials:\n"
        "  Test:\n"
        "    source: Reference\n"
        "    history:\n"
        "      2025-01-01: initial\n"
        "      2025-03-02T12:00:00Z: revised\n",
        encoding="utf-8",
    )
    assert load_calc_materials(path)["Test"].source == "Reference"


def test_yaml_merge_directive_is_distinct_from_literal_metadata_keys(tmp_path: Path) -> None:
    path = tmp_path / "materials.yaml"
    path.write_text(
        "materials:\n"
        "  Test:\n"
        "    <<: {source: Reference}\n"
        "    '<<': annotation\n"
        "    =: label\n",
        encoding="utf-8",
    )
    assert load_calc_materials(path)["Test"].source == "Reference"


@pytest.mark.parametrize("key", ["[a, b]", "!!seq malformed"])
def test_unhashable_yaml_keys_are_database_errors(tmp_path: Path, key: str) -> None:
    path = tmp_path / "materials.yaml"
    path.write_text(f"materials:\n  Test:\n    source: sample\n    {key}: invalid\n", encoding="utf-8")
    result = runner.invoke(app, ["materials", "list", "--materials-file", str(path)])
    assert result.exit_code == 2
    assert _error_payload(result)["error"]["code"] == "invalid_material_database"


def test_material_validation_reports_unrecognized_metadata(tmp_path: Path) -> None:
    bundled = runner.invoke(app, ["materials", "validate", "--json"])
    assert bundled.exit_code == 0, bundled.stderr
    assert json.loads(bundled.stdout) == {"valid": True, "record_count": len(load_calc_materials())}
    path = tmp_path / "materials.yaml"
    path.write_text("materials:\n  Test: {source: sample, supplier: mill}\n", encoding="utf-8")
    assert "Test" in load_calc_materials(path)
    strict = runner.invoke(app, ["materials", "validate", "--materials-file", str(path)])
    assert strict.exit_code == 2
    assert "supplier" in _error_payload(strict)["error"]["message"]


def test_misspelled_qualification_cannot_release_buckling(tmp_path: Path) -> None:
    request = json.loads((EXAMPLES / "cylinder_check.json").read_text())
    request["material"] = {"type": "named", "name": "Test"}
    path = tmp_path / "materials.yaml"
    record = {
        "source": "Test data", "failure_category": "ductile_metal",
        "yield_strength_mpa": 250, "elastic_modulus_mpa": 70_000,
        "poisson_ratio": 0.33, "proportional_limit_mpa": 180,
    }
    args = ["check", "--input", "-", "--materials-file", str(path)]
    for key in ("buckling_data_qualification", "buckling_data_qualificaton", "qualification"):
        data = {"materials": {"Test": {**record, key: "reference_only"}}}
        path.write_text(json.dumps(data), encoding="utf-8")
        result = runner.invoke(app, args, input=json.dumps(request))
        if key == "buckling_data_qualification":
            assert result.exit_code == 3
        else:
            assert result.exit_code == 2
            error = _error_payload(result)["error"]
            assert error["code"] == "invalid_material_database"
            assert "buckling_data_qualification" in error["message"]


def test_ring_shell_rejects_a_yield_strength_on_a_brittle_record(tmp_path: Path) -> None:
    request = json.loads((EXAMPLES / "ring_shell_dtmb_17_spaces.json").read_text())
    request["material"] = {"type": "named", "name": "Test"}
    record = {
        "source": "Test data", "failure_category": "brittle",
        "elastic_modulus_mpa": 70_000, "poisson_ratio": 0.17, "yield_strength_mpa": 250,
        "ultimate_compressive_strength_mpa": 1120, "ultimate_tensile_strength_mpa": 42,
    }
    path = tmp_path / "materials.yaml"
    path.write_text(json.dumps({"materials": {"Test": record}}), encoding="utf-8")
    result = runner.invoke(
        app, ["run", "--input", "-", "--materials-file", str(path)], input=json.dumps(request),
    )
    assert result.exit_code == 2
    error = _error_payload(result)["error"]
    assert error["code"] == "invalid_material_database"
    assert "brittle does not carry yield_strength_mpa" in error["message"]
