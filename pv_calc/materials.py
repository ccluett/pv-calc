"""Named-material loading for the pv-calc surface.

Shared databases can carry unrelated metadata. Qualification fields and
category-specific strengths are checked even when a calculation needs only
part of a record.
"""

from __future__ import annotations

import math
from collections.abc import Hashable
from importlib.resources import files
from pathlib import Path
from typing import Any, get_args

import yaml
from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from pv_calc.contracts import CATEGORY_STRENGTHS, STRENGTH_FIELDS
from pv_calc.pressure_vessel import FLAT_CIRCULAR_PLATE_POISSON_EVIDENCE_BAND
from pv_calc.schemas import BucklingDataQualification, MaterialFailureCategory


BUNDLED_MATERIAL_DATABASE = "bundled:pv_calc/data/materials.yaml"


class _MaterialLoader(yaml.SafeLoader):
    """Reject duplicate keys before PyYAML reduces a mapping to a dictionary."""

    def __init__(self, stream: Any) -> None:
        super().__init__(stream)
        self._flattened: set[yaml.MappingNode] = set()

    def flatten_mapping(self, node: yaml.MappingNode) -> None:
        # PyYAML expands merges in place. An alias can revisit a mapping
        # whose inherited defaults now appear alongside explicit overrides.
        if node in self._flattened:
            return
        self._flattened.add(node)
        # Keep only the original keys, but let SafeLoader resolve special
        # scalar tags such as '=' before constructing their Python values.
        explicit_keys = [key for key, _ in node.value]
        super().flatten_mapping(node)
        seen: set[tuple[bool, Hashable]] = set()
        for key_node in explicit_keys:
            # A quoted '<<' is an ordinary string, distinct from a merge.
            is_merge = key_node.tag == "tag:yaml.org,2002:merge"
            key = "<<" if is_merge else self.construct_object(key_node)
            if not isinstance(key, Hashable):
                raise ValueError("material database keys must be hashable")
            if (is_merge, key) in seen:
                raise ValueError(f"duplicate YAML key {key!r} on line {key_node.start_mark.line + 1}")
            seen.add((is_merge, key))


class CalcMaterial(BaseModel):
    """The material properties the pv-calc models read, and nothing else.

    Every strength is optional because each failure category reads its own:
    ``yield_strength_mpa`` for ``ductile_metal``, ``working_strength_mpa`` for
    ``plastic``, and ``ultimate_compressive_strength_mpa`` for ``brittle``, whose
    ``ultimate_tensile_strength_mpa`` only the plate reads. ``elastic_modulus_mpa``,
    ``poisson_ratio``, and ``density_kg_per_m3`` are optional because no model
    reads all of them: tube displacement reads both elastic constants when they
    are available, while only the mass-properties operation reads density, so a
    yield-only database still runs the tube stress model with displacement
    withheld. A named material missing what its model needs reaches the
    per-model `invalid_material` error at the point of use. That is a different
    path from an explicit property set, which the request schema rejects up
    front with `invalid_request` because each request model requires the fields
    its own model reads.
    """

    model_config = ConfigDict(extra="ignore")

    failure_category: MaterialFailureCategory | None = None
    source: str
    yield_strength_mpa: float | None = None
    working_strength_mpa: float | None = None
    working_strength_source: str | None = None
    ultimate_tensile_strength_mpa: float | None = None
    ultimate_compressive_strength_mpa: float | None = None
    elastic_modulus_mpa: float | None = None
    poisson_ratio: float | None = None
    proportional_limit_mpa: float | None = None
    proportional_limit_source: str | None = None
    # The two values form one compressive Ramberg-Osgood curve.
    ramberg_osgood_n: float | None = None
    compressive_proof_stress_mpa: float | None = None
    compressive_stress_strain_source: str | None = None
    buckling_data_qualification: BucklingDataQualification | None = None
    density_kg_per_m3: float | None = None

    @field_validator(
        "yield_strength_mpa",
        "working_strength_mpa",
        "ultimate_tensile_strength_mpa",
        "ultimate_compressive_strength_mpa",
        "elastic_modulus_mpa",
        "poisson_ratio",
        "proportional_limit_mpa",
        "ramberg_osgood_n",
        "compressive_proof_stress_mpa",
        "density_kg_per_m3",
        mode="before",
    )
    @classmethod
    def numeric_not_bool(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("must be numeric")
        return value

    @field_validator(
        "yield_strength_mpa",
        "working_strength_mpa",
        "ultimate_tensile_strength_mpa",
        "ultimate_compressive_strength_mpa",
        "elastic_modulus_mpa",
        "proportional_limit_mpa",
        "compressive_proof_stress_mpa",
        "density_kg_per_m3",
    )
    @classmethod
    def positive(cls, value: float | None) -> float | None:
        if value is None:
            return None
        if not math.isfinite(value) or value <= 0:
            raise ValueError("value must be finite and positive")
        return value

    @field_validator("ramberg_osgood_n")
    @classmethod
    def hardening_exponent(cls, value: float | None) -> float | None:
        if value is None:
            return None
        if not math.isfinite(value) or value <= 1:
            raise ValueError("ramberg_osgood_n must be finite and greater than 1")
        return value

    @field_validator("poisson_ratio")
    @classmethod
    def poisson_range(cls, value: float | None) -> float | None:
        if value is None:
            return None
        if not math.isfinite(value) or not 0 < value < 0.5:
            raise ValueError("poisson_ratio must be between 0 and 0.5")
        return value

    @field_validator(
        "source",
        "working_strength_source",
        "proportional_limit_source",
        "compressive_stress_strain_source",
    )
    @classmethod
    def source_present(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("source must not be empty")
        return value

    @model_validator(mode="after")
    def material_relationships(self) -> "CalcMaterial":
        if self.failure_category is not None:
            allowed = CATEGORY_STRENGTHS[self.failure_category]
            for strength in STRENGTH_FIELDS:
                field = f"{strength}_mpa"
                if strength not in allowed and getattr(self, field) is not None:
                    raise ValueError(f"{self.failure_category} does not carry {field}")
        if (
            self.proportional_limit_mpa is not None
            and self.yield_strength_mpa is not None
            and self.proportional_limit_mpa > self.yield_strength_mpa
        ):
            raise ValueError("proportional_limit_mpa must be <= yield_strength_mpa")
        curve = (self.ramberg_osgood_n, self.compressive_proof_stress_mpa)
        if any(value is not None for value in curve) and None in curve:
            raise ValueError(
                "ramberg_osgood_n and compressive_proof_stress_mpa must be given together"
            )
        if curve[0] is not None and self.failure_category != "ductile_metal":
            raise ValueError(
                "ramberg_osgood_n and compressive_proof_stress_mpa apply only to ductile_metal"
            )
        return self


def load_calc_materials(
    path: str | Path | None = None, *, strict: bool = False,
) -> dict[str, CalcMaterial]:
    """Load an explicit database, or the package's reference records.

    The default is independent of the working directory. Supplying a path
    always selects that file; an unreadable override never falls back.
    Strict validation also reports fields unrelated to the calculator.
    """
    source = Path(path) if path is not None else files("pv_calc").joinpath("data/materials.yaml")
    with source.open("r", encoding="utf-8") as handle:
        data = yaml.load(handle, Loader=_MaterialLoader) or {}
    if not isinstance(data, dict):
        raise ValueError("materials file must contain a mapping")
    if strict and data.keys() - {"materials"}:
        raise ValueError("only 'materials' is allowed at the top level")
    raw_materials = data.get("materials", {})
    if not isinstance(raw_materials, dict) or not raw_materials:
        raise ValueError("materials file must contain a non-empty materials mapping")
    materials: dict[str, CalcMaterial] = {}
    for name, raw in raw_materials.items():
        # YAML reads an unquoted 316 as a number and an unquoted on as a
        # boolean, and a record under such a name could never be found by the
        # string every lookup sends.
        if not isinstance(name, str):
            raise ValueError(
                f"material name {name!r} must be a string; quote it in the file"
            )
        if isinstance(raw, dict):
            for key, value in raw.items():
                if key in CalcMaterial.model_fields:
                    continue
                # An unknown qualification must never take the default for
                # an absent one. Other consumers can still store metadata.
                qualification = isinstance(value, str) and value.strip().lower() in get_args(
                    BucklingDataQualification
                )
                if str(key).lower().startswith("buckling_") or qualification:
                    raise ValueError(
                        f"material {name!r} has unknown field {key!r}, "
                        "use 'buckling_data_qualification' for buckling data"
                    )
                if strict and key != "ultimate_strength_mpa":
                    raise ValueError(f"material {name!r} has unknown field {key!r}")
        materials[name] = CalcMaterial.model_validate(raw)
    return materials


def material_capabilities(material: CalcMaterial) -> dict[str, dict[str, Any]]:
    """Material-property availability, before geometry and load applicability.

    ``available`` means the inputs for the named calculation are present. It
    does not promise that a capacity will be released at a particular geometry
    or load, or qualify the reference properties as design allowables. Buckling
    capabilities carry ``buckling_data_qualification`` when the record declares
    one, and plate capabilities ``withheld_reason`` when the record's Poisson
    ratio lies outside the plate's evidence band, which withholds every result.
    """
    strength_field = {
        "ductile_metal": "yield_strength_mpa",
        "plastic": "working_strength_mpa",
        "brittle": "ultimate_compressive_strength_mpa",
    }.get(material.failure_category or "")
    shell = ["failure_category", strength_field or "failure_category"]
    elastic = ["elastic_modulus_mpa", "poisson_ratio"]
    bending = shell if material.failure_category != "brittle" else [
        "failure_category", "ultimate_tensile_strength_mpa", "ultimate_compressive_strength_mpa",
    ]
    curve_complete = (
        material.ramberg_osgood_n is not None
        and material.compressive_proof_stress_mpa is not None
    )
    buckling = [
        "failure_category",
        *elastic,
        *([] if curve_complete else ["proportional_limit_mpa"]),
    ]
    requirements = {
        "tube_stress": shell,
        "tube_displacement": [*shell, *elastic],
        "plate_bending": [*bending, *elastic],
        "plate_deflection": [*bending, *elastic],
        "hemisphere_stress": [*shell, *elastic],
        # Hemispherical buckling has no Ramberg-Osgood correction and still
        # requires its proportional limit even when the record carries a curve.
        "hemisphere_buckling_capacity": [
            *shell, *elastic, "proportional_limit_mpa",
        ],
        "smooth_cylinder_buckling_capacity": buckling,
        "cylinder": [*shell, *buckling],
        "mass_properties": ["density_kg_per_m3"],
    }
    capabilities = {
        name: {
            "available": not (missing := sorted({
                field for field in required if getattr(material, field) is None
            })),
            "missing_properties": missing,
        }
        for name, required in requirements.items()
    }
    if material.buckling_data_qualification is not None:
        for name in (
            "hemisphere_buckling_capacity",
            "smooth_cylinder_buckling_capacity",
            "cylinder",
        ):
            capabilities[name]["buckling_data_qualification"] = (
                material.buckling_data_qualification
            )
    low, high = FLAT_CIRCULAR_PLATE_POISSON_EVIDENCE_BAND
    if material.poisson_ratio is not None and not low <= material.poisson_ratio <= high:
        for name in ("plate_bending", "plate_deflection"):
            capabilities[name]["withheld_reason"] = (
                f"poisson_ratio {material.poisson_ratio:g} is outside the plate's "
                f"{low:g}-{high:g} evidence band"
            )
    return capabilities


def _material_record(name: str, material: CalcMaterial, database: str) -> dict[str, Any]:
    return {
        "name": name,
        "database": database,
        "properties": material.model_dump(exclude_none=True),
        "capabilities": material_capabilities(material),
        "capability_scope": (
            "Property availability only; buckling data qualification and a plate Poisson "
            "ratio outside its evidence band are reported on the affected capabilities, and "
            "geometry, load, and source applicability must still be evaluated."
        ),
    }


def list_materials(materials_file: str | Path | None = None) -> list[dict[str, Any]]:
    """List named records and calculation-property availability in name order."""
    database = str(materials_file) if materials_file is not None else BUNDLED_MATERIAL_DATABASE
    return [
        {
            "name": name,
            "database": database,
            "failure_category": material.failure_category,
            "capabilities": material_capabilities(material),
        }
        for name, material in sorted(load_calc_materials(materials_file).items())
    ]


def material_records(materials_file: str | Path | None = None) -> list[dict[str, Any]]:
    """Every record as :func:`show_material` returns it, in name order."""
    materials = load_calc_materials(materials_file)
    database = str(materials_file) if materials_file is not None else BUNDLED_MATERIAL_DATABASE
    return [_material_record(name, materials[name], database) for name in sorted(materials)]


def show_material(name: str, materials_file: str | Path | None = None) -> dict[str, Any]:
    """Return one record, its property sources, and capability availability.

    Unknown names raise ``KeyError``; malformed or unreadable databases raise
    the same exceptions as :func:`load_calc_materials`.
    """
    materials = load_calc_materials(materials_file)
    database = str(materials_file) if materials_file is not None else BUNDLED_MATERIAL_DATABASE
    return _material_record(name, materials[name], database)
