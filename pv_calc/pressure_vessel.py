from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from fractions import Fraction
from typing import Any, Literal, get_args

from pv_calc.ring_section import rectangular_ring_section_properties
from pv_calc.schemas import (
    BucklingDataQualification,
    MaterialFailureCategory,
    PlateBoundaryCondition,
    PlateFailureCriterion,
    PrincipalStressOrdering,
    PressureLoadCase,
    ShellFailureCriterion,
    StressSignConvention,
    StressStateRadiusConvention,
    TubeEndCondition,
)


BUCKLING_REFERENCE_ONLY_REASON = (
    "Buckling data are reference-only; applicability of the material properties "
    "to this part is unverified."
)
BUCKLING_ELASTIC_UPPER_BOUND_FAILURE_REASON = (
    "The elastic buckling estimate for the supplied elastic properties is below demand "
    "including the required margin; qualified or corrected material data could only "
    "reduce or withhold it."
)
BUCKLING_ELASTIC_UPPER_BOUND_STATUSES = frozenset(
    {"released_pending_plasticity", "released_unqualified_material"}
)


def _validated_buckling_data_qualification(
    value: BucklingDataQualification,
) -> BucklingDataQualification:
    if value not in {"qualified", "reference_only"}:
        raise ValueError(
            "buckling_data_qualification must be qualified or reference_only"
        )
    return value


MATERIAL_FAILURE_SOURCE = (
    "Standard failure criteria by material class: a ductile metal compares the von Mises "
    "distortion-energy stress (shells) or the surface bending stress (plates) to the yield "
    "strength; a plastic compares the maximum hoop stress (shells) or the surface bending "
    "stress (plates) to the designer-selected working strength; a brittle material has no "
    "yield and separate ultimate strengths, so it compares the maximum hoop stress under "
    "external pressure to the ultimate compressive strength (shells) and the surface bending "
    "stress to the ultimate tensile strength (plates)"
)
SHELL_FAILURE_CRITERION: dict[MaterialFailureCategory, ShellFailureCriterion] = {
    "ductile_metal": "von_mises_stress_vs_yield_strength",
    "plastic": "maximum_hoop_stress_vs_working_strength",
    "brittle": "maximum_hoop_stress_vs_ultimate_compressive_strength",
}
PLATE_FAILURE_CRITERION: dict[MaterialFailureCategory, PlateFailureCriterion] = {
    "ductile_metal": "surface_bending_stress_vs_yield_strength",
    "plastic": "surface_bending_stress_vs_working_strength",
    "brittle": "surface_bending_stress_vs_ultimate_tensile_strength",
}
# Neither category is read against a yield strength, so what the margin is
# actually taken against travels with every result that carries one.
PLASTIC_NOTE = (
    "Plastic strength depends on service temperature and load duration (creep); the working "
    "strength is the designer's allowance for both, and the margin is against that allowance."
)
SHELL_CATEGORY_NOTES: dict[MaterialFailureCategory, tuple[str, ...]] = {
    "ductile_metal": (),
    "plastic": (PLASTIC_NOTE,),
    "brittle": (
        "Brittle materials are intended for compression; under external pressure the shell "
        "hoop stress is compressive and is compared to the ultimate compressive strength.",
    ),
}
PLATE_CATEGORY_NOTES: dict[MaterialFailureCategory, tuple[str, ...]] = {
    "ductile_metal": (),
    "plastic": (PLASTIC_NOTE,),
    "brittle": (
        "Brittle materials are intended for compression, but the convex face of a "
        "pressure-loaded plate is in tension, so the surface bending stress is compared to the "
        "ultimate tensile strength; the seat is compressive and is compared to the ultimate "
        "compressive strength.",
    ),
}


FLAT_CIRCULAR_PLATE_SOURCE = (
    "Roark's Formulas for Stress and Strain, 6th ed., Table 24 cases 10a-10b, p. 429; "
    "transverse shear is the average on the support perimeter from equilibrium, "
    "tau = p * D_free / (4 * t), the pressure load over the free area divided by the "
    "cylindrical area pi * D_free * t it crosses; the released center deflection adds the "
    "Reissner transverse-shear term with kappa = 5/6, J. Appl. Mech. 12 (1945) A69-A77"
)
SEAT_BEARING_STRESS_SOURCE = (
    "Equilibrium on the flat annular seat: the total pressure load on the closure's outside "
    "radius, p * pi * R_o^2, is carried by the annulus area pi * (R_o^2 - R_i^2) inside it, "
    "so the average bearing stress is sigma_seat = p * R_o^2 / (R_o^2 - R_i^2), compared to "
    "the material's uniaxial strength"
)


TUBE_STRESS_MODEL_ID = "closed_end_tube_stress"
TUBE_STRESS_MODEL_VERSION = "3.1.0"
# Retained as output metadata for callers of the former thin/thick model.
# Lamé stress and displacement now apply at every radius/thickness ratio.
TUBE_THIN_WALL_MEAN_RADIUS_RATIO = 10.0
TUBE_THICK_SOURCE = (
    "Lamé closed-end thick-cylinder stresses from Roark's Formulas for Stress and Strain, "
    "6th ed., Table 32 cases 1a-1d"
)
TUBE_THICK_DISPLACEMENT_SOURCE = (
    "Boresi and Schmidt, Advanced Mechanics of Materials, 6th ed., 2003, Eq. (11.24), "
    "printed p. 396, for the closed-cylinder radial displacement and Eq. (11.15), printed "
    "p. 394, for the closed-cylinder axial strain, both at sections far from the end-cap "
    "junction"
)
TUBE_DISPLACEMENT_MISSING_MODULUS = (
    "elastic_modulus_mpa is required to calculate radial displacement and axial strain"
)
TUBE_DISPLACEMENT_MISSING_POISSON = (
    "poisson_ratio is required to calculate radial displacement and axial strain"
)
SHELL_DISPLACEMENT_MATERIAL_LIMIT = (
    "governing stress exceeds the supplied material strength; "
    "the displacement is an elastic formula estimate beyond the material limit"
)
# Project release screens, not universal limits of the Lamé solutions.
SHELL_MAXIMUM_DISPLACEMENT_OVER_THICKNESS = 1.0
SHELL_MAXIMUM_ABSOLUTE_STRAIN = 0.01
SHELL_DEFORMATION_SCREEN_NOTE = (
    "Deformation is withheld_applicability when maximum absolute radial displacement / "
    "wall thickness exceeds 1 or maximum absolute principal strain exceeds 0.01. "
    "These are pv-calc release screens, not source-prescribed Lamé limits: the first "
    "conservatively extends the former DTMB thin-cylinder screen, while the second "
    "limits each omitted quadratic Green-strain term to 0.5% of its linear term. "
    "Raw displacement and strain values remain available for inspection. Passing "
    "these screens does not establish stability, material linearity, or solution accuracy."
)
TUBE_SCOPE_NOTES = (
    "Closed ends transmit uniform external-pressure axial load.",
    "Results apply away from the tube/endcap interface.",
    "Compression is negative and tension is positive.",
    "Lamé stresses apply at every wall thickness; branch retains the legacy value 'thick', "
    "force_thick is a compatibility no-op, and the former thin-wall threshold is metadata only.",
    "This result covers material failure under the category's own criterion: von Mises stress "
    "against yield strength for a ductile metal, maximum hoop stress against the working strength "
    "for a plastic or the ultimate compressive strength for a brittle material. Shell stability "
    "and end closures are separate checks.",
    "Radial displacement and axial strain need an elastic modulus and a Poisson ratio; without "
    "both, every stress result is unchanged and displacement is withheld with its reason.",
    "Radial displacement is positive outward, so external pressure gives a negative value, and "
    "each stress state carries the displacement at its own internal or external surface radius.",
    "Axial strain is uniform through the wall and along the tube; the axial "
    "length change is that strain times the caller's gauge length, which is null when no length "
    "is supplied.",
    "Displacement excludes tube/endcap junction effects, local restraint at closures, "
    "ovalization and initial out-of-roundness, instability, plasticity, and ring-frame restraint.",
    SHELL_DEFORMATION_SCREEN_NOTE,
    "When deformation screens pass but governing material stress exceeds the supplied strength, "
    "deformation remains "
    "available as elastic_estimate_material_limit; no plastic deformation is modeled.",
)

HEMISPHERE_MODEL_ID = "roark_nasa_hemispherical_head_external_pressure"
HEMISPHERE_MODEL_VERSION = "5.0.0"
HEMISPHERE_THIN_WALL_MEAN_RADIUS_RATIO = 10.0
HEMISPHERE_NASA_MINIMUM_LAMBDA = 2.0
HEMISPHERE_ROARK_PROBABLE_MINIMUM_COEFFICIENT = 0.365
HEMISPHERE_THICK_STRESS_SOURCE = (
    "Roark's Formulas for Stress and Strain, 6th ed., Table 32 cases 2a-2b, p. 640"
)
HEMISPHERE_BUCKLING_SOURCE = (
    "NASA SP-8032, Buckling of Thin-Walled Doubly Curved Shells, sec. 4.2.1.1, "
    "Eqs. 1-4, pp. 4-6"
)
HEMISPHERE_SOFTWARE_PARITY_SOURCE = (
    "Roark's Formulas for Stress and Strain, 6th ed., Table 35 case 22, p. 691, the table's "
    "probable-minimum external pressure for a thin spherical shell"
)
HEMISPHERE_LAME_DISPLACEMENT_SOURCE = (
    "Coreform IGA for Abaqus verification manual, Thick-walled spherical pressure vessel, "
    "section 6: exact Lamé radial displacement under internal and external pressure; "
    "https://docs.coreform.com/cifa/verification-manual/problems/solid_mechanics/"
    "linear_elastic_stress/pressurized-sphere/pressurized-sphere.html. "
    "The manual cites Timoshenko and Goodier, Theory of Elasticity, 3rd ed. (1970). "
    "Implemented using spherical strain compatibility and three-dimensional Hooke's law: "
    "u(r) = r * ((1 - nu) * sigma_theta - nu * sigma_r) / E."
)
HEMISPHERE_SCOPE_NOTES = (
    "Uniform external pressure acts on a constant-thickness isotropic hemispherical head.",
    "The radius input is internal; stresses and displacement use both wall surfaces, while "
    "both buckling comparisons use the shell mean radius.",
    "Lamé spherical stresses apply at every wall thickness; branch retains the legacy value "
    "'thick' and force_thick is a compatibility no-op. The thin-shell threshold gates buckling only.",
    "The NASA SP-8032 result assumes a clamped equator and a 180-degree included spherical cap.",
    "The SP-8032 correlation is the source's lower bound to clamped-cap test data.",
    "The release gate adopts mean-radius/thickness > 10 from the conventional thin-shell "
    "domain Roark states; NASA SP-8032 does not state that numeric cutoff.",
    "Elastic buckling capacity requires a proportional limit at or above the NASA-correlated "
    "critical membrane stress; no inelastic correction is implemented.",
    "The Roark probable-minimum pressure is reported only as a published comparator and does "
    "not set released capacity.",
    "The seat bearing stress is the average over the flat equator annulus between the internal "
    "and external radii, reported as a positive compressive magnitude with its own failure "
    "pressure and margin; it does not enter the shell stress margin.",
    "Radial displacement is derived from the same Lamé stresses using spherical strain "
    "compatibility and three-dimensional Hooke's law. Each stress state carries the displacement "
    "at its own surface radius, positive outward, so external pressure gives a negative value.",
    "Stress and displacement use the spherically symmetric elastic solution away from the "
    "equator; the clamped equator belongs to the buckling correlation.",
    "The displacement holds away from the equator. A restrained equator suppresses it locally, so "
    "the released value is not the equator's radial closure and not a seal-gap estimate.",
    "Displacement assumes small deformations and excludes junction analysis, plasticity, "
    "post-buckling deformation, and ring-stiffened service displacement.",
    SHELL_DEFORMATION_SCREEN_NOTE,
    "When deformation screens pass but governing material stress exceeds the supplied strength, "
    "displacement remains "
    "available as elastic_estimate_material_limit; no plastic deformation is modeled.",
)

FLAT_CIRCULAR_PLATE_MODEL_ID = "uniformly_loaded_flat_circular_plate"
FLAT_CIRCULAR_PLATE_MODEL_VERSION = "5.0.0"

FLAT_CIRCULAR_PLATE_ENVELOPE_SOURCE = (
    "Mesh-converged CalculiX CAX8R sweep over D_free/t and Poisson ratio; corrected "
    "deflection is qualified by abs(prediction - FEA) / abs(FEA) <= 5%. Results: "
    "https://github.com/ccluett/pv-calc/blob/v0.3.0/validation/fea/results/"
    "plate_sweep_fea_summary.json"
)

# Each floor is the coarsest solved free-diameter/thickness ratio from which
# every thinner solved ratio stays inside the 5% comparison budget at every
# solved Poisson value. The bending floors use the Kirchhoff stress
# comparisons. Deflection uses abs(shear_corrected - FEA) / abs(FEA), which
# gives 4 for a fixed edge and 6 for a simply-supported edge; the fixed
# deflection floor is raised to the fixed bending floor of 10 so that a
# deflection is never released where the bending margin is withheld.
# Releasing between and beyond the solved ratios relies on the observed
# monotone decrease in error with thinness.
FLAT_CIRCULAR_PLATE_BENDING_MINIMUM_RATIO: dict[str, float] = {
    "fixed": 10.0,
    "simply_supported": 4.0,
}
FLAT_CIRCULAR_PLATE_DEFLECTION_MINIMUM_RATIO: dict[str, float] = {
    "fixed": 10.0,
    "simply_supported": 6.0,
}
# The sweep solved Poisson ratios 0.05, 0.30, and 0.35, and every floor above
# holds at all three.  Releasing the band interior is the judgment that a
# smooth error surface stays bounded by the three solved values, not proven
# monotonicity; outside the band nothing is solved at all.
FLAT_CIRCULAR_PLATE_POISSON_EVIDENCE_BAND: tuple[float, float] = (0.05, 0.35)

# The released value and the w <= t/2 gate use a first-order shear-corrected
# deflection. Axisymmetric equilibrium fixes the transverse shear resultant at
# Q = p*r/2 whatever the edge does, so integrating Q/(kappa*G*t) in from the
# edge adds p*a^2/(4*kappa*G*t) at the center, with kappa = 5/6 from
# E. Reissner, "The effect of transverse shear deformation on the bending of
# elastic plates," J. Appl. Mech. 12 (1945) A69-A77. The factor is
# conventional, so the estimate is checked against the solved evidence: it
# sits above the solved deflection at every case and sensitivity point, by
# as little as 0.005% at the thinnest low-Poisson corner, and would fall
# below it only for kappa above about 0.839. Beyond D_free/t = 40 (no upper
# ratio limit is set) release relies on the observed monotone decrease of
# the error with thinness.
FLAT_CIRCULAR_PLATE_SHEAR_CORRECTION_FACTOR = 5.0 / 6.0

FLAT_CIRCULAR_PLATE_SCOPE_NOTES = (
    "The free radius is half the plate free/unsupported diameter at the support or seal line.",
    "Maximum radial and tangential values are absolute surface bending-stress magnitudes; the "
    "opposite plate surfaces carry equal tensile and compressive magnitudes in linear plate theory.",
    "Transverse shear is the average on the support perimeter, tau = p * D_free / (4 * t), "
    "at the free-diameter support boundary.",
    "Transverse shear is reported as plate response and does not replace the existing bending/yield gate.",
    "With an outside radius, the seat bearing stress is the average over the annulus between the "
    "free and outside radii, reported as a positive compressive magnitude with its own failure "
    "pressure and margin; it is independent of thickness and does not enter the bending margin.",
    "Bearing-contact distribution, attachment, seal compression, penetrations, and local edge "
    "details are not evaluated.",
    "The released center deflection and w <= t/2 small-deflection gate use the "
    "shear-corrected prediction (Reissner kappa = 5/6); maximum_deflection_mm retains the "
    "underlying Kirchhoff value.",
    "At released solved ratios, the corrected prediction is within 5% of FEA. Release between "
    "solved points and beyond D_free/t = 40 follows the observed decrease in error with thinness.",
    "The validity floors are evidenced for 0.05 <= poisson_ratio <= 0.35; outside that band "
    "both the bending margin and the deflection are withheld.",
    "When governing bending stress exceeds the supplied material strength, the raw deflection "
    "is an elastic estimate and released_maximum_deflection_mm is null; geometric withholding "
    "takes precedence over the elastic_estimate_material_limit status.",
)

SMOOTH_CYLINDER_BUCKLING_MODEL_ID = "nasa_smooth_cylinder_external_pressure_buckling"
SMOOTH_CYLINDER_BUCKLING_MODEL_VERSION = "5.1.0"
SMOOTH_CYLINDER_BUCKLING_SOURCE = (
    "NASA/SP-8007-2020/REV 2, Eqs. 3-5, 17-29 and 30-32, pp. 22 and 26-29"
)
SMOOTH_CYLINDER_ROARK_OVERLAP_SOURCE = (
    "Roark's Formulas for Stress and Strain, 6th ed., Table 35 case 20, its theoretical "
    "pressure minimized over integer lobe counts and reduced by the table's 0.80 "
    "probable-minimum factor"
)
SMOOTH_CYLINDER_ROARK_PROBABLE_MINIMUM_FACTOR = 0.8
SMOOTH_CYLINDER_MODERATE_GAMMA = 0.75**2
SMOOTH_CYLINDER_LONG_GAMMA = 0.90
SMOOTH_CYLINDER_SHORT_GAMMA_Z_LIMIT = 100.0
SMOOTH_CYLINDER_MORE_THAN_TWO_WAVE_COEFFICIENT = 11.8
SMOOTH_CYLINDER_MIN_RADIUS_THICKNESS_RATIO = 10.0
SMOOTH_CYLINDER_PLASTICITY_EQ30_GAMMA_Z_LIMIT = 5.0
SMOOTH_CYLINDER_PLASTICITY_RELATIVE_TOLERANCE = 1.0e-12
SMOOTH_CYLINDER_PLASTICITY_PENDING_REASON = (
    "correlated critical circumferential membrane stress {stress:.6g} MPa exceeds the "
    "supplied proportional limit {limit:.6g} MPa; the pressure is an elastic upper "
    "bound because no compressive curve was supplied for the NASA correction"
)
SMOOTH_CYLINDER_CORRECTED_STRESS_ABOVE_YIELD_REASON = (
    "corrected critical circumferential membrane stress {stress:.6g} MPa exceeds the "
    "supplied yield strength {limit:.6g} MPa; the compressive curve is read beyond its "
    "anchor, and the separate material check decides whether material failure governs"
)
SMOOTH_CYLINDER_CORRECTED_STRESS_ABOVE_PROOF_REASON = (
    "corrected critical circumferential membrane stress {stress:.6g} MPa exceeds the "
    "curve's compressive proof stress {limit:.6g} MPa, so the shell buckles in the plastic "
    "range; without a yield strength no material or collapse check bounds it, so supply one"
)
SMOOTH_CYLINDER_RING_BAY_STRESS_NOTE = (
    "Circumferential membrane stresses, including the plasticity correction and the "
    "proportional-limit and elastic-applicability screens, use the ring-stiffened bay's "
    "mid-bay membrane stress, {ratio:.6g} times the pressure, in place of "
    "p*r/t = {nominal:.6g} times the pressure: its von Mises stress divided by sqrt(3)/2, "
    "which is p*r/t for an unstiffened shell under hydrostatic load. NASA defines its "
    "factors at p*r/t (Eq. 17); rings carry part of the hoop load but none of the axial "
    "load, so the bay's own stress state replaces it."
)
SMOOTH_CYLINDER_SCOPE_NOTES = (
    "The NASA equations assume a thin, circular, isotropic, unstiffened shell with uniform "
    "thickness, elastic response, membrane prebuckling, and simply supported ends.",
    "Radius is the shell mid-surface radius; callers starting from an internal radius must add "
    "one-half the wall thickness.",
    "Lateral pressure acts on the curved wall only. Hydrostatic pressure also acts on closed "
    "ends and produces axial line load p*r/2.",
    "Circumferential and axial line loads are reported as positive compression magnitudes.",
    "Longitudinal end restraint can increase theoretical capacity, and rotational restraint can "
    "affect short cylinders; those boundary-condition sensitivities are not credited.",
    "NASA Eq. 28 states sqrt(gamma)=0.75 for Eqs. 23-25; because the source adds the gamma^2 "
    "term to Eqs. 20/22 and introduces Eq. 23 as their gamma*Z > 100 reduction, this model "
    "applies the same factor inside Eqs. 20/22 at every gamma*Z. gamma=0.90 belongs to Eqs. "
    "26-27; the moderate/long overlap created by the two factors has no selection rule and "
    "stays withheld from capacity.",
    "The release gate adopts mean-radius/thickness > 10 from the conventional thin-tube "
    "domain Roark states; NASA does not state that numeric cutoff.",
    "A complete compressive Ramberg-Osgood curve applies NASA Eqs. 30-32, solving "
    "p = p_elastic*eta(k*p) by bisection, where k is circumferential_stress_per_unit_pressure, "
    "r/t for a smooth shell. NASA Rev. 2 permits these lateral-pressure "
    "factors for hydrostatic loading when biaxial factors are unavailable, states no factor "
    "for 5 < gamma*Z < 100, and says linear interpolation in Z between Eqs. 30 and 31 may "
    "give satisfactory results there. The corrected pressure, stress, and buckling "
    "coefficient include eta; ideal pressure and regime candidates remain elastic.",
    "Without a curve, a critical stress above the proportional limit retains an elastic "
    "estimate as released_pending_plasticity with a null margin. The correction imposes no "
    "strength limit; material strength is a separate check.",
    "Moderate-regime beta and continuous wave count are Eq. 20/22 mode diagnostics; the released "
    "capacity follows the printed 0.855 coefficient in Eq. 24.",
    "The Roark probable-minimum pressure and its lobe count are reported only as a published "
    "comparator at the mid-surface radius and set no released capacity or margin. It does not "
    "reduce to the classical long-tube E*t^3/(4*R^3*(1-nu^2)), of which it is 4/3 at long "
    "length: it is Roark's own probable-minimum value, not a capacity.",
    "elastic_applicability compares the applied circumferential membrane stress, p*r/t for a "
    "smooth shell, with the proportional limit, falling back to yield strength. It sets "
    "neither capacity nor margin.",
)


@dataclass(frozen=True)
class TubeStressState:
    radius_mm: float
    radius_convention: StressStateRadiusConvention
    radial_stress_mpa: float
    hoop_stress_mpa: float
    axial_stress_mpa: float
    principal_stresses_mpa: tuple[float, float, float]
    von_mises_stress_mpa: float
    radial_displacement_mm: float | None


@dataclass(frozen=True)
class TubeStressResult:
    model_id: str
    model_version: str
    source_reference: str
    displacement_source_reference: str
    material_failure_category: MaterialFailureCategory
    failure_criterion: ShellFailureCriterion
    load_case: PressureLoadCase
    end_condition: TubeEndCondition
    stress_sign_convention: StressSignConvention
    principal_stress_ordering: PrincipalStressOrdering
    branch: Literal["thick"]
    force_thick: bool
    thin_wall_threshold_mean_radius_over_thickness: float
    internal_radius_mm: float
    external_radius_mm: float
    mean_radius_mm: float
    wall_thickness_mm: float
    mean_radius_over_thickness: float
    external_pressure_mpa: float
    strength_mpa: float
    elastic_modulus_mpa: float | None
    poisson_ratio: float | None
    axial_length_mm: float | None
    stress_states: tuple[TubeStressState, ...]
    governing_radius_mm: float
    governing_stress_mpa: float
    theoretical_failure_pressure_mpa: float
    margin: float | None
    maximum_radial_displacement_over_thickness: float | None
    maximum_absolute_strain: float | None
    displacement_status: Literal[
        "released",
        "withheld_missing_elastic_properties",
        "withheld_applicability",
        "elastic_estimate_material_limit",
    ]
    displacement_validity_violations: tuple[str, ...]
    axial_strain: float | None
    axial_length_change_mm: float | None
    validity_violations: tuple[str, ...]
    notes: tuple[str, ...]


@dataclass(frozen=True)
class HemisphereStressState:
    radius_mm: float
    radius_convention: StressStateRadiusConvention
    radial_stress_mpa: float
    meridional_stress_mpa: float
    hoop_stress_mpa: float
    principal_stresses_mpa: tuple[float, float, float]
    von_mises_stress_mpa: float
    radial_displacement_mm: float | None


@dataclass(frozen=True)
class HemisphereResult:
    model_id: str
    model_version: str
    stress_source_reference: str
    buckling_source_reference: str
    software_parity_source_reference: str
    displacement_source_reference: str
    seat_source_reference: str
    material_failure_category: MaterialFailureCategory
    failure_criterion: ShellFailureCriterion
    load_case: Literal["uniform_external_pressure"]
    buckling_boundary_condition: Literal["clamped_equator"]
    radius_convention: Literal["internal_input_mean_surface_analysis"]
    stress_sign_convention: StressSignConvention
    principal_stress_ordering: PrincipalStressOrdering
    branch: Literal["thick"]
    force_thick: bool
    thin_wall_threshold_mean_radius_over_thickness: float
    internal_radius_mm: float
    external_radius_mm: float
    mean_radius_mm: float
    wall_thickness_mm: float
    mean_radius_over_thickness: float
    included_angle_degrees: float
    half_included_angle_degrees: float
    external_pressure_mpa: float
    elastic_modulus_mpa: float
    poisson_ratio: float
    strength_mpa: float
    proportional_limit_mpa: float | None
    buckling_data_qualification: BucklingDataQualification
    stress_states: tuple[HemisphereStressState, ...]
    governing_radius_mm: float
    governing_stress_mpa: float
    theoretical_stress_failure_pressure_mpa: float
    stress_margin: float | None
    seat_bearing_stress_mpa: float
    theoretical_seat_failure_pressure_mpa: float
    seat_margin: float | None
    classical_critical_pressure_mpa: float
    nasa_geometry_parameter_lambda: float
    nasa_minimum_lambda: float
    nasa_correlation_factor: float | None
    nasa_candidate_design_pressure_mpa: float | None
    nasa_candidate_critical_membrane_stress_mpa: float | None
    roark_probable_minimum_coefficient: float
    roark_probable_minimum_pressure_mpa: float
    buckling_capacity_status: Literal[
        "released", "released_unqualified_material", "withheld_applicability"
    ]
    released_buckling_pressure_mpa: float | None
    released_buckling_critical_membrane_stress_mpa: float | None
    buckling_margin: float | None
    buckling_validity_violations: tuple[str, ...]
    maximum_radial_displacement_over_thickness: float
    maximum_absolute_strain: float
    displacement_status: Literal[
        "released", "withheld_applicability", "elastic_estimate_material_limit"
    ]
    displacement_validity_violations: tuple[str, ...]
    notes: tuple[str, ...]


@dataclass(frozen=True)
class FlatCircularPlateResult:
    model_id: str
    model_version: str
    source_reference: str
    seat_source_reference: str
    source_equation_case: Literal["Roark Table 24 case 10a", "Roark Table 24 case 10b"]
    material_failure_category: MaterialFailureCategory
    failure_criterion: PlateFailureCriterion
    load_type: Literal["uniform_transverse_pressure"]
    boundary_condition: PlateBoundaryCondition
    external_pressure_mpa: float
    free_radius_mm: float
    free_diameter_mm: float
    outside_radius_mm: float | None
    plate_thickness_mm: float
    free_diameter_over_thickness: float
    elastic_modulus_mpa: float
    poisson_ratio: float
    strength_mpa: float
    compressive_strength_mpa: float | None
    flexural_rigidity_n_mm: float
    radial_bending_stress_coefficient: float
    tangential_bending_stress_coefficient: float
    deflection_coefficient: float
    maximum_radial_bending_stress_mpa: float
    maximum_radial_stress_location: Literal["center", "free_diameter"]
    maximum_tangential_bending_stress_mpa: float
    maximum_tangential_stress_location: Literal["center"]
    governing_bending_direction: Literal["radial", "tangential"]
    governing_bending_stress_mpa: float
    transverse_shear_stress_mpa: float
    transverse_shear_location: Literal["free_diameter"]
    maximum_deflection_mm: float
    maximum_deflection_location: Literal["center"]
    maximum_deflection_over_thickness: float
    shear_corrected_deflection_estimate_mm: float
    shear_corrected_deflection_estimate_over_thickness: float
    deflection_status: Literal[
        "released", "elastic_estimate_material_limit", "withheld_applicability"
    ]
    released_maximum_deflection_mm: float | None
    deflection_validity_violations: tuple[str, ...]
    bending_minimum_free_diameter_over_thickness: float
    deflection_minimum_free_diameter_over_thickness: float
    poisson_ratio_evidence_band: tuple[float, float]
    envelope_source_reference: str
    theoretical_radial_failure_pressure_mpa: float
    theoretical_tangential_failure_pressure_mpa: float
    theoretical_failure_pressure_mpa: float
    bending_status: Literal["released", "withheld_applicability"]
    margin: float | None
    seat_bearing_stress_mpa: float | None
    theoretical_seat_failure_pressure_mpa: float | None
    seat_margin: float | None
    validity_violations: tuple[str, ...]
    notes: tuple[str, ...]


@dataclass(frozen=True)
class SmoothCylinderBucklingCandidate:
    regime: Literal["short", "moderate", "long"]
    source_equations: tuple[str, ...]
    correlation_factor_gamma: float
    sqrt_correlation_factor: float
    gamma_z: float
    applicable: bool
    critical_buckling_coefficient: float
    critical_aspect_ratio_beta: float | None
    continuous_circumferential_wave_count: float
    circumferential_wave_count_n: int | None
    ideal_critical_pressure_mpa: float
    correlated_critical_pressure_mpa: float | None
    correlated_critical_circumferential_stress_mpa: float | None
    eq25_simplified_critical_pressure_mpa: float | None
    applicability_conditions: tuple[str, ...]


@dataclass(frozen=True)
class SmoothCylinderBucklingResult:
    model_id: str
    model_version: str
    source_reference: str
    comparison_source_reference: str
    load_case: PressureLoadCase
    boundary_condition: Literal["simply_supported"]
    radius_convention: Literal["shell_mid_surface"]
    regime: Literal[
        "short",
        "moderate",
        "moderate_long_correlation_overlap",
        "long",
    ]
    capacity_status: Literal[
        "released",
        "released_unqualified_material",
        "released_pending_plasticity",
        "withheld_correlation_overlap",
        "withheld_applicability",
    ]
    source_equations: tuple[str, ...]
    external_pressure_mpa: float
    shell_mid_surface_radius_mm: float
    wall_thickness_mm: float
    unsupported_length_mm: float
    shell_mid_surface_radius_over_thickness: float
    unsupported_length_over_radius: float
    elastic_modulus_mpa: float
    poisson_ratio: float
    yield_strength_mpa: float | None
    proportional_limit_mpa: float | None
    buckling_data_qualification: BucklingDataQualification
    ramberg_osgood_n: float | None
    compressive_proof_stress_mpa: float | None
    plasticity_factor: float | None
    secant_modulus_at_critical_stress_mpa: float | None
    tangent_modulus_at_critical_stress_mpa: float | None
    flexural_rigidity_n_mm: float
    curvature_parameter_z: float
    geometry_mode_parameter: float
    line_load_sign_convention: Literal["positive_compression_magnitude"]
    circumferential_line_load_n_per_mm: float
    axial_line_load_n_per_mm: float
    short_regime_gamma_z_boundary: float
    moderate_gamma_z_lower_boundary: float
    moderate_long_boundary_parameter: float
    moderate_long_overlap_start_z: float
    moderate_long_overlap_end_z: float
    correlation_factor_gamma: float | None
    sqrt_correlation_factor: float | None
    critical_buckling_coefficient: float | None
    critical_aspect_ratio_beta: float | None
    continuous_circumferential_wave_count: float | None
    circumferential_wave_count_n: int | None
    ideal_critical_pressure_mpa: float | None
    correlated_critical_pressure_mpa: float | None
    correlated_critical_circumferential_stress_mpa: float | None
    circumferential_stress_basis: Literal[
        "unstiffened_membrane_p_r_over_t",
        "ring_stiffened_mid_bay_membrane_equivalent",
    ]
    circumferential_stress_per_unit_pressure: float
    working_circumferential_membrane_stress_mpa: float
    elastic_applicability_limit_mpa: float | None
    elastic_applicability_limit_basis: Literal[
        "proportional_limit",
        "yield_strength",
        "unavailable",
    ]
    elastic_applicability: Literal["within", "exceeded", "undetermined"]
    margin: float | None
    roark_probable_minimum_factor: float
    roark_probable_minimum_pressure_mpa: float
    roark_probable_minimum_lobes_n: int
    candidates: tuple[SmoothCylinderBucklingCandidate, ...]
    validity_violations: tuple[str, ...]
    release_gate_violations: tuple[str, ...]
    boundary_assumptions: tuple[str, ...]
    notes: tuple[str, ...]


RING_SHELL_MODEL_ID = "nasa_ring_stiffened_shell_external_pressure"
RING_SHELL_MODEL_VERSION = "6.0.0"
RING_SHELL_EQ64_ADJUSTMENT_FACTOR = 0.75
RING_SHELL_MIN_RADIUS_THICKNESS_RATIO = 10.0
RING_SHELL_DEFAULT_MAX_MODE_EVALUATIONS = 2_000_000
# Smeared ring stiffness stands for rings averaged over a buckle. Sampled at
# the rings, a sine of any half-wave longer than one spacing gives the rings
# the smeared strain energy on average, so such a wave moves the rings as the
# smeared model assumes. At exactly one spacing the rings can sit at the
# nodes, and a shorter wave falls between rings: both are the inter-ring bay's
# deformation, checked separately, not a global mode. The search therefore
# admits half-waves longer than one ring spacing, and always m = 1. This is a
# pv-calc screen; NASA says only that the smeared theory's adequacy should be
# investigated for sufficiently large stiffener spacing (SP-8007 Rev. 2,
# printed p. 34).
RING_SHELL_AXIAL_HALF_WAVE_BINDING_NOTE = (
    "The smeared global minimum lies at the shortest admissible axial half-wave, "
    "{spacings:.3g} ring spacings, and shorter waves would be lower. The global pressure "
    "reported is the lowest over half-waves longer than one spacing."
)
RING_SHELL_SOURCE = (
    "NASA/SP-8007-2020/REV 2, Eqs. 64-65 and 82-91, pp. 37 and 40-42"
)
RING_SHELL_SECTION_SOURCE = (
    "NASA/TP-2011-216882, Appendix A, Eq. A16, p. 100"
)
RING_SHELL_BENCHMARK_SOURCE = (
    "DTMB Report 1324, Figure 2 and Table 2: cylinder 4-A at ten internal-bulkhead spacings"
)
RING_SHELL_BOUNDARY_ASSUMPTIONS = (
    "Global ends are restrained against radial displacement and free to rotate; "
    "closed-end pressure supplies the axial compression in NASA Eq. 65.",
    "Global ends are free to warp axially (the incremental axial resultant N_x vanishes "
    "at the supports); the prebuckling closed-end load is still applied.",
    "Closure stiffness, contact, and shell continuing beyond a support are not modeled.",
    "Inter-ring bays assume ideal circular supports at ring center lines.",
)
RING_SHELL_PARTIAL_SCOPE_REASON = (
    "Global buckling is elastic: lobar modes (n >= 2) with ideal simple supports. "
    "Interframe collapse of an imperfect shell, ring tripping, ring spacing, axisymmetric "
    "elastic buckling (n=0), and the long-cylinder Eq. 66 transition are not checked; "
    "axisymmetric collapse is a perfect-shell estimate."
)
RING_SHELL_YIELD_SOURCE = (
    "von Sanden and Guenther periodic-bay solution (DTMB Report 1497, Pulos and Salerno, "
    "1961) without the beam-column term, in the Wilson and PD 5500 Pc5 form printed by "
    "Morandi (1994, University of Glasgow PhD thesis), Eqs. 48-53; effective ring area "
    "from DTMB Report 1639 (Pulos, 1963), Eq. (9); ring stress from DTMB 1497 Eq. [58] "
    "and DTMB 1639 Eq. (175), at the ring centroid radius"
)
RING_SHELL_BEAM_COLUMN_SOURCE = (
    "Pulos and Salerno periodic-bay solution with the beam-column term (DTMB Report 1497), "
    "as documented for DAPS4 by Renzi, NSWC Indian Head IHTR 2944 (2008), Eqs. 7 and 43-64"
)
RING_SHELL_COLLAPSE_SOURCE = (
    "Lunchick's plastic reserve factor on first yield for axisymmetric collapse, as documented "
    "for DAPS4 by Renzi, IHTR 2944 (2008), Eqs. 65-66"
)
RING_SHELL_COLLAPSE_NOTE = (
    "Axisymmetric collapse is Lunchick's plastic reserve on the pressure at which the outer "
    "surface at mid-bay first yields (von Mises), from the beam-column periodic bay: a perfect "
    "shell of elastic-perfectly plastic material between identical rings, without end bays. "
    "It enters the lowest pressure."
)
RING_SHELL_COLLAPSE_THETA_NOTE = (
    "The bay parameter theta is {theta:.3g}, outside the 1.0 to 2.5 that DAPS4's comparison of "
    "axisymmetric collapse with machined aluminium models (Boichot and Reynolds) covers."
)
RING_BAY_FIRST_YIELD_GRID_STEPS = 256
RING_SHELL_COLLAPSE_REVERSED_BENDING_NOTE = (
    "At first yield the mid-bay bending relieves the outer surface, as in a long bay; "
    "Lunchick's derivation assumes it adds compression there, so phi3 falls just below 1 "
    "and the collapse pressure is about the first-yield pressure."
)
RING_SHELL_BEAM_COLUMN_LIMIT_NOTE = (
    "The applied pressure is at or above {limit:.6g} MPa, where the beam-column parameter "
    "gamma reaches 1 and the periodic-bay closed form ends, so bay surface stresses are not "
    "reported."
)
RING_SHELL_YIELD_NOTE = (
    "Pc5 and ring yield are the pressures at which the mean hoop stress in the shell at "
    "mid-bay, and in the ring at its centroid, reaches the yield strength in a perfect "
    "periodic bay; ring first yield is where the ring's largest hoop stress, at its "
    "smallest radius, does (hoop stress only, perfect shell). They are not collapse "
    "pressures. As in the PD 5500 form, and as DAPS4 takes the hoop load, the pressure acts "
    "at the shell mid-surface radius; on the outer surface, exact equilibrium would raise "
    "the unstiffened mean hoop stress by R_o/R = 1 + t/(2R) and the bay's slightly less."
)
RING_SHELL_ADJUSTED_VALUE_NOTE = (
    "The global buckling pressure includes the 0.75 factor recommended by NASA "
    "SP-8007, printed p. 38, and enters the governing-pressure comparison."
)
GENERAL_INSTABILITY_SMEARED_NOTE = (
    "The smeared-ring model assumes closely and uniformly spaced rings. The global search "
    "admits axial half-waves longer than one ring spacing, and always m = 1: a longer wave "
    "moves the rings as the smeared stiffness assumes, and a shorter one falls between rings, "
    "where the inter-ring check applies. NASA notes that its orthotropic "
    "equations lose accuracy against Love or Sanders theory for n <= 4 (printed p. 35) and "
    "that a more accurate discrete-ring theory gives somewhat lower pressures (p. 38), so "
    "widely spaced or deep eccentric rings still need a discrete-ring or code-rule check."
)
RING_SHELL_GOVERNING_NOT_ESTABLISHED_REASON = (
    "The inter-ring bay capacity is {status}, so the lowest buckling pressure is not "
    "established: a minimum without the bay would report the global mode however far "
    "below it the bay lies. inter_ring_shell_buckling gives the bay's reasons and "
    "candidates; global_with_ring_torsion keeps the global pressure."
)
RING_SHELL_GLOBAL_PLASTICITY_PENDING_REASON = (
    "the global Eq. 64/65 capacity implies a shell circumferential membrane stress "
    "{stress:.6g} MPa above the supplied {basis} {limit:.6g} MPa; this pressure is an "
    "elastic upper bound because NASA provides no plasticity correction for the "
    "smeared orthotropic mode"
)
RingShellAdvisoryStatus = Literal[
    "advisory",
    "advisory_unqualified_material",
    "advisory_pending_plasticity",
    "advisory_plasticity_undetermined",
]
RING_SHELL_ADVISORY_STATUS_BY_INTER_RING_STATUS: dict[str, RingShellAdvisoryStatus] = {
    "released": "advisory",
    "released_unqualified_material": "advisory_unqualified_material",
    "released_pending_plasticity": "advisory_pending_plasticity",
}


def capacity_status_not_withheld(capacity_status: str) -> bool:
    """Every status outside the ``withheld_*`` family produced a pressure; a
    withheld one has no number to report."""
    return not capacity_status.startswith("withheld")


def _elastic_applicability_screen(
    stress_mpa: float | None,
    proportional_mpa: float | None,
    yield_mpa: float | None,
) -> tuple[
    float | None,
    Literal["proportional_limit", "yield_strength", "unavailable"],
    Literal["within", "exceeded", "undetermined"],
]:
    """Resolve the elastic-applicability limit and compare a stress with it.

    The limit is the proportional limit, falling back to the yield strength.
    Because ``proportional_limit_mpa <= yield_mpa``, a stress above yield is
    above every admissible proportional limit; a stress at or below yield
    shows nothing about the proportional limit. Returns ``(limit_mpa, basis,
    verdict)`` with basis one of ``proportional_limit`` / ``yield_strength`` /
    ``unavailable`` and verdict one of ``within`` / ``exceeded`` /
    ``undetermined``.
    """
    limit: float | None
    basis: Literal["proportional_limit", "yield_strength", "unavailable"]
    verdict: Literal["within", "exceeded", "undetermined"]
    if proportional_mpa is not None:
        limit, basis = proportional_mpa, "proportional_limit"
    elif yield_mpa is not None:
        limit, basis = yield_mpa, "yield_strength"
    else:
        limit, basis = None, "unavailable"
    if stress_mpa is None or limit is None:
        verdict = "undetermined"
    elif stress_mpa > limit:
        verdict = "exceeded"
    else:
        verdict = "within"
    return limit, basis, verdict


def _ring_advisory_status(
    verdict: Literal["within", "exceeded", "undetermined"],
    basis: Literal["proportional_limit", "yield_strength", "unavailable"],
) -> RingShellAdvisoryStatus:
    """Label a ring mode pressure from its elastic-applicability screen.

    Only a supplied proportional limit shows a pressure is elastic. With the
    yield strength alone, a stress above yield marks an elastic upper bound and
    a stress below it stays undetermined.
    """
    if verdict == "exceeded":
        return "advisory_pending_plasticity"
    if verdict == "within" and basis == "proportional_limit":
        return "advisory"
    return "advisory_plasticity_undetermined"


@dataclass(frozen=True)
class RingModeSearchIteration:
    axial_half_wave_bound: int
    circumferential_lobe_bound: int
    newly_evaluated_modes: int
    cumulative_evaluated_modes: int
    critical_axial_half_waves_m: int
    critical_circumferential_lobes_n: int
    ideal_critical_pressure_mpa: float
    relative_pressure_change: float | None
    governing_mode_stable: bool
    governing_mode_below_frontier: bool
    frontier_minimum_pressure_mpa: float
    frontier_above_governing: bool


@dataclass(frozen=True)
class RingGlobalBucklingResult:
    ring_torsion_included: bool
    mode_domain: Literal["1<=m<=maximum_axial_half_waves_m,n>=2"]
    maximum_axial_half_waves_m: int
    axial_half_wave_limit_binding: bool | None
    critical_half_wave_over_ring_spacing: float | None
    converged: bool
    termination_reason: Literal[
        "stable_interior_governing_mode",
        "mode_evaluation_limit",
        "no_positive_mode",
    ]
    ideal_critical_pressure_mpa: float | None
    adjusted_critical_pressure_mpa: float | None
    adjustment_factor: float
    critical_axial_half_waves_m: int | None
    critical_circumferential_lobes_n: int | None
    evaluated_axial_half_waves: int
    evaluated_circumferential_lobes: int
    evaluated_mode_count: int
    iterations: tuple[RingModeSearchIteration, ...]
    ring_eccentricity_from_shell_mid_surface_mm: float
    ring_torsion_contribution_n_mm: float
    orthotropic_extensional_x_n_per_mm: float
    orthotropic_extensional_y_n_per_mm: float
    orthotropic_extensional_xy_n_per_mm: float
    orthotropic_shear_xy_n_per_mm: float
    orthotropic_bending_x_n_mm: float
    orthotropic_bending_y_n_mm: float
    orthotropic_bending_xy_n_mm: float
    orthotropic_coupling_y_n: float


@dataclass(frozen=True)
class RingModeDisposition:
    mode: str
    disposition: Literal[
        "implemented_advisory",
        "not_implemented",
        "not_applicable",
        "external_blocker",
    ]
    source_reference: str
    basis: str


@dataclass(frozen=True)
class RingAxisymmetricStressResult:
    """Periodic-bay axisymmetric solution; hoop stresses are compressive magnitudes."""

    source_reference: str
    clear_bay_mm: float
    clear_bay_parameter: float
    n_function: float
    g_function: float
    effective_ring_area_mm2: float
    frame_parameter_gamma: float
    midbay_shell_hoop_stress_per_unit_pressure: float
    ring_hoop_stress_per_unit_pressure: float
    ring_maximum_hoop_stress_radius_mm: float
    ring_maximum_hoop_stress_per_unit_pressure: float


@dataclass(frozen=True)
class RingBaySurfaceStress:
    """Stresses and deflection at one station of the periodic bay, tension positive."""

    axial_outer_mpa: float
    axial_inner_mpa: float
    hoop_outer_mpa: float
    hoop_inner_mpa: float
    hoop_membrane_mpa: float
    von_mises_outer_mpa: float
    von_mises_inner_mpa: float
    radial_deflection_mm: float


@dataclass(frozen=True)
class RingBeamColumnBayResult:
    """Pulos-Salerno periodic bay at one pressure, as Renzi documents for DAPS4."""

    source_reference: str
    bay_parameter_theta: float
    pressure_parameter_gamma: float
    midbay: RingBaySurfaceStress
    frame: RingBaySurfaceStress
    midbay_von_mises_membrane_mpa: float
    ring_hoop_stress_mpa: float


@dataclass(frozen=True)
class RingAxisymmetricCollapseResult:
    """Lunchick axisymmetric collapse of the periodic bay, as Renzi documents for DAPS4."""

    source_reference: str
    status: Literal["advisory", "withheld_beam_column_limit"]
    beam_column_limit_pressure_mpa: float
    first_yield_pressure_mpa: float | None
    outer_midbay_bending_compressive: bool | None
    plastic_reserve_factor_phi3: float | None
    collapse_pressure_mpa: float | None


@dataclass(frozen=True)
class RingShellResult:
    model_id: str
    model_version: str
    source_reference: str
    section_source_reference: str
    benchmark_source_reference: str
    capacity_status: Literal[
        "advisory",
        "withheld_invalid_applicability",
        "withheld_nonconvergence",
    ]
    load_case: Literal["hydrostatic_closed_end"]
    boundary_condition: Literal["simply_supported"]
    boundary_assumptions: tuple[str, ...]
    radius_convention: Literal["shell_mid_surface"]
    external_pressure_mpa: float
    shell_mid_surface_radius_mm: float
    wall_thickness_mm: float
    unsupported_length_mm: float
    ring_spacing_mm: float
    ring_location: Literal["internal", "external"]
    elastic_modulus_mpa: float
    poisson_ratio: float
    yield_strength_mpa: float | None
    proportional_limit_mpa: float | None
    buckling_data_qualification: BucklingDataQualification
    ring_section_type: Literal["solid_rectangle"]
    ring_axial_width_mm: float
    ring_radial_height_mm: float
    ring_area_mm2: float
    ring_centroid_from_shell_surface_mm: float
    ring_centroidal_inertia_mm4: float
    ring_torsional_constant_mm4: float
    ring_eccentricity_from_shell_mid_surface_mm: float
    global_without_ring_torsion: RingGlobalBucklingResult
    global_with_ring_torsion: RingGlobalBucklingResult
    torsion_ideal_pressure_effect_mpa: float | None
    torsion_adjusted_pressure_effect_mpa: float | None
    torsion_relative_pressure_effect: float | None
    torsion_changes_governing_mode: bool | None
    global_critical_circumferential_membrane_stress_mpa: float | None
    elastic_applicability_limit_mpa: float | None
    elastic_applicability_limit_basis: Literal[
        "proportional_limit",
        "yield_strength",
        "unavailable",
    ]
    global_elastic_applicability: Literal["within", "exceeded", "undetermined"]
    inter_ring_shell_buckling: SmoothCylinderBucklingResult
    axisymmetric_stress: RingAxisymmetricStressResult | None
    shell_yield_between_rings_pressure_mpa: float | None
    ring_yield_pressure_mpa: float | None
    ring_first_yield_pressure_mpa: float | None
    beam_column_bay: RingBeamColumnBayResult | None
    axisymmetric_collapse: RingAxisymmetricCollapseResult | None
    advisory_candidate_modes: tuple[str, ...]
    advisory_governing_mode: str | None
    advisory_governing_status: (
        Literal[
            "advisory",
            "advisory_unqualified_material",
            "advisory_pending_plasticity",
            "advisory_plasticity_undetermined",
        ]
        | None
    )
    advisory_governing_pressure_mpa: float | None
    advisory_margin: float | None
    validity_violations: tuple[str, ...]
    mode_dispositions: tuple[RingModeDisposition, ...]
    notes: tuple[str, ...]


def _validated_poisson_ratio(poisson_ratio: float) -> float:
    if isinstance(poisson_ratio, bool):
        raise ValueError("poisson_ratio must be numeric")
    try:
        value = float(poisson_ratio)
    except (TypeError, ValueError) as exc:
        raise ValueError("poisson_ratio must be numeric") from exc
    if not math.isfinite(value) or not 0 < value < 0.5:
        raise ValueError("poisson_ratio must be finite and between 0 and 0.5")
    return value


def _geometry_ratio(length: float, thickness: float, *limits: float) -> float:
    """Recognize exact decimal equality at a geometric limit.

    For example, 4.7 / 0.47 rounds above 10 in binary. Check only nearby
    quotients and leave computed dimensions such as 100 / 6 in their native
    precision unless their decimal values give exact equality.
    """
    ratio = length / thickness
    for limit in limits:
        if abs(ratio - limit) <= 4 * math.ulp(limit):
            if Fraction(str(length)) == Fraction(limit) * Fraction(str(thickness)):
                return limit
    return ratio


def _thin_shell_wall_limit(radius_mm: float, *, external: bool) -> Fraction:
    """Use the same exact decimal wall limit for forward checks and sizing."""
    ratio = SMOOTH_CYLINDER_MIN_RADIUS_THICKNESS_RATIO + (0.5 if external else -0.5)
    return Fraction(str(radius_mm)) / Fraction(ratio)


def shell_mid_surface_radius(
    radius_mm: float, wall_mm: float, *, external: bool = False,
) -> float:
    """Derive the mean radius without moving a shell across the thin-wall gate."""
    offset = -0.5 if external else 0.5
    radius = radius_mm + offset * wall_mm
    limit = SMOOTH_CYLINDER_MIN_RADIUS_THICKNESS_RATIO
    if abs(radius / wall_mm - limit) <= 4 * math.ulp(limit):
        wall = Fraction(str(wall_mm))
        if wall == _thin_shell_wall_limit(radius_mm, external=external):
            return float(Fraction(limit) * wall)
    return radius


def _positive_finite(value: Any, name: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be numeric")
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be numeric") from exc
    if not math.isfinite(result) or result <= 0.0:
        raise ValueError(f"{name} must be finite and positive")
    return result


def _non_negative_pressure(value: Any, name: str = "external_pressure_mpa") -> float:
    """Zero load is evaluable; its capacity/demand margin is undefined."""
    if isinstance(value, bool):
        raise ValueError(f"{name} must be numeric")
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be numeric") from exc
    if not math.isfinite(result) or result < 0.0:
        raise ValueError(f"{name} must be finite and non-negative")
    return result


def _validated_failure_category(value: Any) -> MaterialFailureCategory:
    categories = get_args(MaterialFailureCategory)
    if value not in categories:
        raise ValueError(
            "material_failure_category must be one of " + ", ".join(categories)
        )
    return value


def _shell_governing_state(
    states: Sequence[TubeStressState | HemisphereStressState],
    category: MaterialFailureCategory,
) -> tuple[TubeStressState | HemisphereStressState, float]:
    """Return the state and stress magnitude the category's shell criterion compares.

    A ductile metal is governed by the largest von Mises stress; a plastic or
    brittle material, neither of which yields, by the largest hoop stress
    magnitude.
    """
    if category == "ductile_metal":
        governing = max(states, key=lambda state: state.von_mises_stress_mpa)
        return governing, governing.von_mises_stress_mpa
    governing = max(states, key=lambda state: abs(state.hoop_stress_mpa))
    return governing, abs(governing.hoop_stress_mpa)


def _principal_and_von_mises(
    stresses: tuple[float, float, float],
) -> tuple[tuple[float, float, float], float]:
    s1, s2, s3 = sorted(stresses, reverse=True)
    von_mises = math.sqrt(0.5 * ((s1 - s2) ** 2 + (s2 - s3) ** 2 + (s3 - s1) ** 2))
    return (s1, s2, s3), von_mises


def _shell_deformation_screen(
    states: Sequence[TubeStressState | HemisphereStressState],
    thickness: float,
    elastic_modulus: float,
    poisson: float,
) -> tuple[float, float, tuple[str, ...]]:
    # In these Lamé fields |u| is convex and each strain is affine in 1/r^n;
    # the maximum absolute displacement and strain therefore occur at a surface.
    displacements = []
    strains = []
    for state in states:
        assert state.radial_displacement_mm is not None
        displacements.append(abs(state.radial_displacement_mm))
        principal = state.principal_stresses_mpa
        for i, stress in enumerate(principal):
            strains.append(abs(
                (stress - poisson * (principal[(i + 1) % 3] + principal[(i + 2) % 3]))
                / elastic_modulus
            ))
    displacement_ratio = max(displacements) / thickness
    maximum_strain = max(strains)
    violations = []
    if displacement_ratio > SHELL_MAXIMUM_DISPLACEMENT_OVER_THICKNESS:
        violations.append(
            "maximum absolute radial displacement exceeds one wall thickness; "
            "outside the pv-calc conservative deformation release screen"
        )
    if maximum_strain > SHELL_MAXIMUM_ABSOLUTE_STRAIN:
        violations.append(
            "maximum absolute principal strain exceeds 0.01; "
            "outside the pv-calc small-strain release screen"
        )
    return displacement_ratio, maximum_strain, tuple(violations)


def _seat_bearing(
    *,
    pressure_mpa: float,
    outside_radius_mm: float,
    inside_radius_mm: float,
    strength_mpa: float,
) -> tuple[float, float, float | None]:
    """Return the average seat bearing stress, its failure pressure, and margin.

    The pressure load on the closure's outside radius is carried by the flat
    annulus between the inside and outside radii; the stress is a positive
    compressive magnitude compared to the uniaxial strength.
    """
    bearing_stress = (
        pressure_mpa * outside_radius_mm**2 / (outside_radius_mm**2 - inside_radius_mm**2)
    )
    if pressure_mpa == 0.0:
        failure_pressure = strength_mpa * (
            outside_radius_mm**2 - inside_radius_mm**2
        ) / outside_radius_mm**2
        return bearing_stress, failure_pressure, None
    margin = strength_mpa / bearing_stress - 1.0
    return bearing_stress, pressure_mpa * (margin + 1.0), margin


def _tube_stress_state(
    *,
    radius_mm: float,
    radius_convention: StressStateRadiusConvention,
    radial_stress_mpa: float,
    hoop_stress_mpa: float,
    axial_stress_mpa: float,
    radial_displacement_mm: float | None,
) -> TubeStressState:
    principal, von_mises = _principal_and_von_mises(
        (radial_stress_mpa, hoop_stress_mpa, axial_stress_mpa)
    )
    return TubeStressState(
        radius_mm=radius_mm,
        radius_convention=radius_convention,
        radial_stress_mpa=radial_stress_mpa,
        hoop_stress_mpa=hoop_stress_mpa,
        axial_stress_mpa=axial_stress_mpa,
        principal_stresses_mpa=principal,
        von_mises_stress_mpa=von_mises,
        radial_displacement_mm=radial_displacement_mm,
    )


def closed_end_tube_stress(
    *,
    external_pressure_mpa: float,
    internal_radius_mm: float,
    wall_thickness_mm: float,
    material_failure_category: MaterialFailureCategory,
    strength_mpa: float,
    elastic_modulus_mpa: float | None = None,
    poisson_ratio: float | None = None,
    axial_length_mm: float | None = None,
    force_thick: bool = False,
) -> TubeStressResult:
    """Calculate closed-end tube stress, material failure pressure, and displacement.

    Numeric inputs are explicitly MPa and mm. The exact Lamé solution applies
    at every wall thickness. ``branch`` retains the legacy value ``"thick"``;
    ``force_thick`` remains accepted and echoed as a compatibility no-op.

    ``strength_mpa`` is the uniaxial strength the category's criterion compares
    against: the yield strength of a ``ductile_metal``, read against the von
    Mises stress; the working strength of a ``plastic`` or the ultimate
    compressive strength of a ``brittle`` material, each read against the
    largest hoop stress magnitude. The result names the criterion applied.

    ``elastic_modulus_mpa`` and ``poisson_ratio`` are optional and change no
    stress result. Supplied together they release the exact radial
    displacement, positive outward and reported at each stress state's own
    radius, and its axial strain, positive in extension and uniform through
    the wall; ``axial_length_mm`` converts that strain to a length change over
    the caller's gauge length. Without both elastic properties, displacement is
    withheld and the reason is reported.
    """
    pressure = _non_negative_pressure(external_pressure_mpa)
    internal_radius = _positive_finite(internal_radius_mm, "internal_radius_mm")
    thickness = _positive_finite(wall_thickness_mm, "wall_thickness_mm")
    category = _validated_failure_category(material_failure_category)
    strength = _positive_finite(strength_mpa, "strength_mpa")
    elastic_modulus = (
        _positive_finite(elastic_modulus_mpa, "elastic_modulus_mpa")
        if elastic_modulus_mpa is not None
        else None
    )
    poisson = (
        _validated_poisson_ratio(poisson_ratio) if poisson_ratio is not None else None
    )
    axial_length = (
        _positive_finite(axial_length_mm, "axial_length_mm")
        if axial_length_mm is not None
        else None
    )
    if not isinstance(force_thick, bool):
        raise ValueError("force_thick must be a boolean")

    displacement_violations: list[str] = []
    if elastic_modulus is None:
        displacement_violations.append(TUBE_DISPLACEMENT_MISSING_MODULUS)
    if poisson is None:
        displacement_violations.append(TUBE_DISPLACEMENT_MISSING_POISSON)
    missing_elastic_properties = bool(displacement_violations)

    external_radius = internal_radius + thickness
    mean_radius = shell_mid_surface_radius(internal_radius, thickness)
    radius_ratio = _geometry_ratio(mean_radius, thickness, TUBE_THIN_WALL_MEAN_RADIUS_RATIO)
    # Factoring the difference avoids subtracting nearly equal squared radii
    # as the wall thins. Lamé's solution has no thin-wall branch boundary.
    radius_squared_difference = thickness * (external_radius + internal_radius)
    lame_a = -pressure * external_radius**2 / radius_squared_difference
    lame_b = lame_a * internal_radius**2
    axial_strain: float | None = None
    if elastic_modulus is not None and poisson is not None:
        # Boresi and Schmidt Eq. (11.15) with no temperature change and no
        # separately applied axial load.
        axial_strain = (1.0 - 2.0 * poisson) * lame_a / elastic_modulus

    def displacement_at(radius: float) -> float | None:
        # Boresi and Schmidt Eq. (11.24) under external pressure only.
        if elastic_modulus is None or poisson is None:
            return None
        return (
            (1.0 - 2.0 * poisson) * lame_a * radius
            + (1.0 + poisson) * lame_b / radius
        ) / elastic_modulus

    def state_at(radius: float, convention: StressStateRadiusConvention) -> TubeStressState:
        return _tube_stress_state(
            radius_mm=radius,
            radius_convention=convention,
            radial_stress_mpa=lame_a - lame_b / radius**2,
            hoop_stress_mpa=lame_a + lame_b / radius**2,
            axial_stress_mpa=lame_a,
            radial_displacement_mm=displacement_at(radius),
        )

    states = (
        state_at(internal_radius, "internal"),
        state_at(external_radius, "external"),
    )

    displacement_ratio = maximum_strain = None
    deformation_violations: tuple[str, ...] = ()
    if elastic_modulus is not None and poisson is not None:
        displacement_ratio, maximum_strain, deformation_violations = _shell_deformation_screen(
            states, thickness, elastic_modulus, poisson
        )
        displacement_violations.extend(deformation_violations)

    axial_length_change = (
        axial_strain * axial_length
        if axial_strain is not None and axial_length is not None
        else None
    )

    governing, governing_stress = _shell_governing_state(states, category)
    margin = strength / governing_stress - 1.0 if pressure > 0.0 else None
    # Under unit pressure, the inner-surface stress magnitude is sqrt(3)*b²/(b²-a²)
    # for von Mises and 2*b²/(b²-a²) for the maximum-hoop criterion.
    failure_pressure = (
        pressure * (margin + 1.0) if margin is not None else
        strength * radius_squared_difference / (
            (math.sqrt(3.0) if category == "ductile_metal" else 2.0) * external_radius**2
        )
    )
    if not missing_elastic_properties and governing_stress > strength:
        displacement_violations.append(SHELL_DISPLACEMENT_MATERIAL_LIMIT)
    return TubeStressResult(
        model_id=TUBE_STRESS_MODEL_ID,
        model_version=TUBE_STRESS_MODEL_VERSION,
        source_reference=TUBE_THICK_SOURCE,
        displacement_source_reference=TUBE_THICK_DISPLACEMENT_SOURCE,
        material_failure_category=category,
        failure_criterion=SHELL_FAILURE_CRITERION[category],
        load_case="hydrostatic_closed_end",
        end_condition="closed",
        stress_sign_convention="tension_positive",
        principal_stress_ordering="descending_algebraic",
        branch="thick",
        force_thick=force_thick,
        thin_wall_threshold_mean_radius_over_thickness=TUBE_THIN_WALL_MEAN_RADIUS_RATIO,
        internal_radius_mm=internal_radius,
        external_radius_mm=external_radius,
        mean_radius_mm=mean_radius,
        wall_thickness_mm=thickness,
        mean_radius_over_thickness=radius_ratio,
        external_pressure_mpa=pressure,
        strength_mpa=strength,
        elastic_modulus_mpa=elastic_modulus,
        poisson_ratio=poisson,
        axial_length_mm=axial_length,
        stress_states=states,
        governing_radius_mm=governing.radius_mm,
        governing_stress_mpa=governing_stress,
        theoretical_failure_pressure_mpa=failure_pressure,
        margin=margin,
        maximum_radial_displacement_over_thickness=displacement_ratio,
        maximum_absolute_strain=maximum_strain,
        displacement_status=(
            "released"
            if not displacement_violations
            else (
                "withheld_missing_elastic_properties"
                if missing_elastic_properties
                else (
                    "withheld_applicability"
                    if deformation_violations
                    else "elastic_estimate_material_limit"
                )
            )
        ),
        displacement_validity_violations=tuple(displacement_violations),
        axial_strain=axial_strain,
        axial_length_change_mm=axial_length_change,
        validity_violations=(),
        notes=(*TUBE_SCOPE_NOTES, *SHELL_CATEGORY_NOTES[category]),
    )


def _hemisphere_stress_state(
    *,
    radius_mm: float,
    radius_convention: StressStateRadiusConvention,
    radial_stress_mpa: float,
    meridional_stress_mpa: float,
    hoop_stress_mpa: float,
    radial_displacement_mm: float | None,
) -> HemisphereStressState:
    principal, von_mises = _principal_and_von_mises(
        (radial_stress_mpa, meridional_stress_mpa, hoop_stress_mpa)
    )
    return HemisphereStressState(
        radius_mm=radius_mm,
        radius_convention=radius_convention,
        radial_stress_mpa=radial_stress_mpa,
        meridional_stress_mpa=meridional_stress_mpa,
        hoop_stress_mpa=hoop_stress_mpa,
        principal_stresses_mpa=principal,
        von_mises_stress_mpa=von_mises,
        radial_displacement_mm=radial_displacement_mm,
    )


def hemispherical_head_external_pressure(
    *,
    external_pressure_mpa: float,
    internal_radius_mm: float,
    wall_thickness_mm: float,
    elastic_modulus_mpa: float,
    poisson_ratio: float,
    material_failure_category: MaterialFailureCategory,
    strength_mpa: float,
    proportional_limit_mpa: float | None = None,
    buckling_data_qualification: BucklingDataQualification = "qualified",
    force_thick: bool = False,
) -> HemisphereResult:
    """Calculate hemispherical-head stress, material failure, buckling, and displacement.

    Numeric inputs are explicitly MPa and mm. Stress and displacement use the
    exact spherical Lamé solution at every wall thickness. ``branch`` retains
    the legacy value ``"thick"``; ``force_thick`` is an echoed compatibility
    no-op. Buckling capacity is released only when
    the NASA SP-8032 clamped-cap recommendation is in its stated ``lambda > 2``
    range, the geometry remains in the thin-shell domain, and the correlated
    response remains elastic. ``buckling_data_qualification='reference_only'``
    retains an otherwise released number as a preliminary estimate that cannot
    support acceptance.

    ``strength_mpa`` is the uniaxial strength the category's criterion compares
    against, as for the tube: yield strength against von Mises stress for a
    ``ductile_metal``, working strength (``plastic``) or ultimate compressive
    strength (``brittle``) against the largest hoop stress magnitude. The seat
    bearing stress is compared to the same strength. A ductile metal's
    proportional limit may not exceed its yield strength; no ordering is
    asserted for the other categories.

    Radial displacement follows from spherical strain compatibility and the
    three-dimensional isotropic Hooke law applied to the same Lamé stresses.
    It is reported at the internal and external surfaces, positive outward,
    and applies away from the equator and its local restraint.
    """
    pressure = _non_negative_pressure(external_pressure_mpa)
    internal_radius = _positive_finite(internal_radius_mm, "internal_radius_mm")
    thickness = _positive_finite(wall_thickness_mm, "wall_thickness_mm")
    elastic_modulus = _positive_finite(elastic_modulus_mpa, "elastic_modulus_mpa")
    poisson = _validated_poisson_ratio(poisson_ratio)
    category = _validated_failure_category(material_failure_category)
    strength = _positive_finite(strength_mpa, "strength_mpa")
    proportional_limit = (
        _positive_finite(proportional_limit_mpa, "proportional_limit_mpa")
        if proportional_limit_mpa is not None
        else None
    )
    data_qualification = _validated_buckling_data_qualification(
        buckling_data_qualification
    )
    if (
        category == "ductile_metal"
        and proportional_limit is not None
        and proportional_limit > strength
    ):
        raise ValueError(
            "proportional_limit_mpa must be <= strength_mpa (the yield strength) for ductile_metal"
        )
    if not isinstance(force_thick, bool):
        raise ValueError("force_thick must be a boolean")

    external_radius = internal_radius + thickness
    mean_radius = shell_mid_surface_radius(internal_radius, thickness)
    radius_ratio = _geometry_ratio(mean_radius, thickness, HEMISPHERE_THIN_WALL_MEAN_RADIUS_RATIO)
    # Factor b^3 - a^3 so the exact solution also remains well conditioned
    # at geometries formerly sent to the membrane approximation.
    denominator = thickness * (
        external_radius**2 + external_radius * internal_radius + internal_radius**2
    )
    lame_a = -pressure * external_radius**3 / denominator
    lame_b = lame_a * internal_radius**3

    def state_at(
        radius: float,
        convention: StressStateRadiusConvention,
    ) -> HemisphereStressState:
        radial_stress = lame_a - lame_b / radius**3
        tangential_stress = lame_a + lame_b / (2.0 * radius**3)
        # Spherical symmetry gives epsilon_theta = epsilon_phi = u/r.
        # The 3D Hooke law then gives u/r = ((1-nu)*sigma_theta - nu*sigma_r)/E.
        radial_displacement = (
            radius * ((1.0 - poisson) * tangential_stress - poisson * radial_stress)
            / elastic_modulus
        )
        return _hemisphere_stress_state(
            radius_mm=radius,
            radius_convention=convention,
            radial_stress_mpa=radial_stress,
            meridional_stress_mpa=tangential_stress,
            hoop_stress_mpa=tangential_stress,
            radial_displacement_mm=radial_displacement,
        )

    stress_states = (
        state_at(internal_radius, "internal"),
        state_at(external_radius, "external"),
    )

    displacement_ratio, maximum_strain, deformation_violations = _shell_deformation_screen(
        stress_states, thickness, elastic_modulus, poisson
    )

    governing, governing_stress = _shell_governing_state(stress_states, category)
    displacement_violations = list(deformation_violations)
    if governing_stress > strength:
        displacement_violations.append(SHELL_DISPLACEMENT_MATERIAL_LIMIT)
    stress_margin = strength / governing_stress - 1.0 if pressure > 0.0 else None
    stress_failure_pressure = (
        pressure * (stress_margin + 1.0) if stress_margin is not None else
        strength * denominator / (1.5 * external_radius**3)
    )
    seat_stress, seat_failure_pressure, seat_margin = _seat_bearing(
        pressure_mpa=pressure,
        outside_radius_mm=external_radius,
        inside_radius_mm=internal_radius,
        strength_mpa=strength,
    )

    one_minus_poisson_squared = 1.0 - poisson**2
    classical_pressure = (
        2.0
        * elastic_modulus
        / math.sqrt(3.0 * one_minus_poisson_squared)
        * (thickness / mean_radius) ** 2
    )
    half_included_angle_radians = math.pi / 2.0
    nasa_lambda = (
        (12.0 * one_minus_poisson_squared) ** 0.25
        * math.sqrt(radius_ratio)
        * 2.0
        * math.sin(half_included_angle_radians / 2.0)
    )
    roark_pressure = (
        HEMISPHERE_ROARK_PROBABLE_MINIMUM_COEFFICIENT
        * elastic_modulus
        * (thickness / mean_radius) ** 2
    )
    if not all(
        math.isfinite(value)
        for value in (classical_pressure, nasa_lambda, roark_pressure)
    ):
        raise ValueError("hemisphere buckling parameters must be finite")

    nasa_factor = (
        0.14 + 3.2 / nasa_lambda**2
        if nasa_lambda > HEMISPHERE_NASA_MINIMUM_LAMBDA
        else None
    )
    nasa_candidate_pressure = (
        nasa_factor * classical_pressure if nasa_factor is not None else None
    )
    nasa_candidate_stress = (
        nasa_candidate_pressure * mean_radius / (2.0 * thickness)
        if nasa_candidate_pressure is not None
        else None
    )

    buckling_violations: list[str] = []
    if radius_ratio <= HEMISPHERE_THIN_WALL_MEAN_RADIUS_RATIO:
        buckling_violations.append(
            "mean_radius_mm / wall_thickness_mm must be > 10 for the "
            "Roark thin-shell buckling gate"
        )
    if nasa_lambda <= HEMISPHERE_NASA_MINIMUM_LAMBDA:
        buckling_violations.append(
            "NASA SP-8032 Eq. 4 is stated only for geometry parameter lambda > 2"
        )
    if nasa_candidate_stress is not None:
        if proportional_limit is None:
            buckling_violations.append(
                "proportional_limit_mpa is required to establish elastic buckling applicability"
            )
        elif nasa_candidate_stress > proportional_limit:
            buckling_violations.append(
                "NASA-correlated critical membrane stress exceeds the supplied proportional limit; "
                "no inelastic correction is implemented"
            )

    capacity_released = not buckling_violations and nasa_candidate_pressure is not None
    if capacity_released and data_qualification == "reference_only":
        buckling_violations.append(BUCKLING_REFERENCE_ONLY_REASON)
    released_pressure = nasa_candidate_pressure if capacity_released else None
    released_stress = nasa_candidate_stress if capacity_released else None
    buckling_margin = (
        released_pressure / pressure - 1.0
        if released_pressure is not None and pressure > 0.0 else None
    )

    return HemisphereResult(
        model_id=HEMISPHERE_MODEL_ID,
        model_version=HEMISPHERE_MODEL_VERSION,
        stress_source_reference=HEMISPHERE_THICK_STRESS_SOURCE,
        buckling_source_reference=HEMISPHERE_BUCKLING_SOURCE,
        software_parity_source_reference=HEMISPHERE_SOFTWARE_PARITY_SOURCE,
        displacement_source_reference=HEMISPHERE_LAME_DISPLACEMENT_SOURCE,
        seat_source_reference=SEAT_BEARING_STRESS_SOURCE,
        material_failure_category=category,
        failure_criterion=SHELL_FAILURE_CRITERION[category],
        load_case="uniform_external_pressure",
        buckling_boundary_condition="clamped_equator",
        radius_convention="internal_input_mean_surface_analysis",
        stress_sign_convention="tension_positive",
        principal_stress_ordering="descending_algebraic",
        branch="thick",
        force_thick=force_thick,
        thin_wall_threshold_mean_radius_over_thickness=(
            HEMISPHERE_THIN_WALL_MEAN_RADIUS_RATIO
        ),
        internal_radius_mm=internal_radius,
        external_radius_mm=external_radius,
        mean_radius_mm=mean_radius,
        wall_thickness_mm=thickness,
        mean_radius_over_thickness=radius_ratio,
        included_angle_degrees=180.0,
        half_included_angle_degrees=90.0,
        external_pressure_mpa=pressure,
        elastic_modulus_mpa=elastic_modulus,
        poisson_ratio=poisson,
        strength_mpa=strength,
        proportional_limit_mpa=proportional_limit,
        buckling_data_qualification=data_qualification,
        stress_states=stress_states,
        governing_radius_mm=governing.radius_mm,
        governing_stress_mpa=governing_stress,
        theoretical_stress_failure_pressure_mpa=stress_failure_pressure,
        stress_margin=stress_margin,
        seat_bearing_stress_mpa=seat_stress,
        theoretical_seat_failure_pressure_mpa=seat_failure_pressure,
        seat_margin=seat_margin,
        classical_critical_pressure_mpa=classical_pressure,
        nasa_geometry_parameter_lambda=nasa_lambda,
        nasa_minimum_lambda=HEMISPHERE_NASA_MINIMUM_LAMBDA,
        nasa_correlation_factor=nasa_factor,
        nasa_candidate_design_pressure_mpa=nasa_candidate_pressure,
        nasa_candidate_critical_membrane_stress_mpa=nasa_candidate_stress,
        roark_probable_minimum_coefficient=(
            HEMISPHERE_ROARK_PROBABLE_MINIMUM_COEFFICIENT
        ),
        roark_probable_minimum_pressure_mpa=roark_pressure,
        buckling_capacity_status=(
            (
                "released_unqualified_material"
                if data_qualification == "reference_only"
                else "released"
            )
            if capacity_released
            else "withheld_applicability"
        ),
        released_buckling_pressure_mpa=released_pressure,
        released_buckling_critical_membrane_stress_mpa=released_stress,
        buckling_margin=buckling_margin,
        buckling_validity_violations=tuple(buckling_violations),
        maximum_radial_displacement_over_thickness=displacement_ratio,
        maximum_absolute_strain=maximum_strain,
        displacement_status=(
            "withheld_applicability" if deformation_violations else (
                "elastic_estimate_material_limit" if governing_stress > strength else "released"
            )
        ),
        displacement_validity_violations=tuple(displacement_violations),
        notes=(*HEMISPHERE_SCOPE_NOTES, *SHELL_CATEGORY_NOTES[category]),
    )


def flat_circular_plate(
    *,
    external_pressure_mpa: float,
    free_radius_mm: float,
    plate_thickness_mm: float,
    elastic_modulus_mpa: float,
    poisson_ratio: float,
    material_failure_category: MaterialFailureCategory,
    strength_mpa: float,
    boundary_condition: PlateBoundaryCondition,
    outside_radius_mm: float | None = None,
    compressive_strength_mpa: float | None = None,
) -> FlatCircularPlateResult:
    """Calculate a uniformly pressure-loaded flat circular plate.

    Numeric inputs are explicitly MPa and mm. ``boundary_condition`` is
    required so a simply-supported plate can never be evaluated implicitly as
    fixed. The result reports linear bending, Kirchhoff and shear-corrected
    center deflection, and the average transverse shear on the support perimeter.
    The bending margin and the released deflection are each withheld, with
    their reasons, outside their evidence floors or past the small-deflection
    limit; the formula values themselves stay published.

    ``strength_mpa`` is the uniaxial strength the surface bending stress is
    compared against: the yield strength of a ``ductile_metal``, the working
    strength of a ``plastic``, or the ultimate tensile strength of a
    ``brittle`` material, whose convex face is in tension. The seat bearing
    stress is compared to the same strength except for a brittle material,
    which must supply its ultimate compressive strength as
    ``compressive_strength_mpa``; the other categories reject that argument.

    ``outside_radius_mm`` is optional and changes no bending result. Supplied,
    it releases the average seat bearing stress on the annulus between the free
    and outside radii, with its own failure pressure and margin; without it the
    three seat values are ``None``.
    """
    pressure = _non_negative_pressure(external_pressure_mpa)
    free_radius = _positive_finite(free_radius_mm, "free_radius_mm")
    thickness = _positive_finite(plate_thickness_mm, "plate_thickness_mm")
    elastic_modulus = _positive_finite(elastic_modulus_mpa, "elastic_modulus_mpa")
    poisson = _validated_poisson_ratio(poisson_ratio)
    category = _validated_failure_category(material_failure_category)
    strength = _positive_finite(strength_mpa, "strength_mpa")
    outside_radius = (
        _positive_finite(outside_radius_mm, "outside_radius_mm")
        if outside_radius_mm is not None
        else None
    )
    if category == "brittle":
        if compressive_strength_mpa is None:
            raise ValueError(
                "compressive_strength_mpa is required for brittle: the seat is compared to the "
                "ultimate compressive strength while strength_mpa is the ultimate tensile strength"
            )
        compressive_strength: float | None = _positive_finite(
            compressive_strength_mpa, "compressive_strength_mpa"
        )
    elif compressive_strength_mpa is not None:
        raise ValueError(
            "compressive_strength_mpa applies only to brittle; ductile_metal and plastic compare "
            "the seat to strength_mpa"
        )
    else:
        compressive_strength = None
    if boundary_condition not in ("fixed", "simply_supported"):
        raise ValueError("boundary_condition must be fixed or simply_supported")
    if outside_radius is not None and outside_radius <= free_radius:
        raise ValueError("outside_radius_mm must exceed free_radius_mm")

    free_diameter = 2.0 * free_radius
    bending_minimum_ratio = FLAT_CIRCULAR_PLATE_BENDING_MINIMUM_RATIO[boundary_condition]
    deflection_minimum_ratio = FLAT_CIRCULAR_PLATE_DEFLECTION_MINIMUM_RATIO[boundary_condition]
    diameter_thickness_ratio = _geometry_ratio(
        free_diameter, thickness, bending_minimum_ratio, deflection_minimum_ratio,
    )
    flexural_rigidity = elastic_modulus * thickness**3 / (12.0 * (1.0 - poisson**2))
    radius_thickness_squared = (free_radius / thickness) ** 2

    if boundary_condition == "fixed":
        source_equation_case: Literal[
            "Roark Table 24 case 10a", "Roark Table 24 case 10b"
        ] = "Roark Table 24 case 10b"
        radial_coefficient = 3.0 / 4.0
        tangential_coefficient = 3.0 * (1.0 + poisson) / 8.0
        deflection_coefficient = 3.0 * (1.0 - poisson**2) / 16.0
        radial_location: Literal["center", "free_diameter"] = "free_diameter"
        boundary_note = (
            "boundary_condition: fixed edge prevents radial rotation and transverse deflection "
            "while allowing radial displacement."
        )
    else:
        source_equation_case = "Roark Table 24 case 10a"
        radial_coefficient = 3.0 * (3.0 + poisson) / 8.0
        tangential_coefficient = radial_coefficient
        deflection_coefficient = 3.0 * (1.0 - poisson) * (5.0 + poisson) / 16.0
        radial_location = "center"
        boundary_note = (
            "boundary_condition: simply-supported edge prevents transverse deflection while "
            "allowing radial rotation and displacement."
        )

    radial_stress = radial_coefficient * pressure * radius_thickness_squared
    tangential_stress = tangential_coefficient * pressure * radius_thickness_squared
    maximum_deflection = (
        deflection_coefficient
        * pressure
        * free_radius**4
        / (elastic_modulus * thickness**3)
    )
    transverse_shear = pressure * free_diameter / (4.0 * thickness)
    shear_modulus = elastic_modulus / (2.0 * (1.0 + poisson))
    shear_corrected_deflection = maximum_deflection + pressure * free_radius**2 / (
        4.0 * FLAT_CIRCULAR_PLATE_SHEAR_CORRECTION_FACTOR * shear_modulus * thickness
    )

    if radial_stress >= tangential_stress:
        governing_direction: Literal["radial", "tangential"] = "radial"
        governing_stress = radial_stress
    else:
        governing_direction = "tangential"
        governing_stress = tangential_stress

    radial_failure_pressure = (
        pressure * strength / radial_stress if pressure > 0.0 else
        strength / (radial_coefficient * radius_thickness_squared)
    )
    tangential_failure_pressure = (
        pressure * strength / tangential_stress if pressure > 0.0 else
        strength / (tangential_coefficient * radius_thickness_squared)
    )
    theoretical_failure_pressure = min(radial_failure_pressure, tangential_failure_pressure)
    seat_stress = seat_failure_pressure = seat_margin = None
    if outside_radius is not None:
        seat_stress, seat_failure_pressure, seat_margin = _seat_bearing(
            pressure_mpa=pressure,
            outside_radius_mm=outside_radius,
            inside_radius_mm=free_radius,
            strength_mpa=strength if compressive_strength is None else compressive_strength,
        )
    deflection_thickness_ratio = maximum_deflection / thickness
    estimate_thickness_ratio = shear_corrected_deflection / thickness
    poisson_band_low, poisson_band_high = FLAT_CIRCULAR_PLATE_POISSON_EVIDENCE_BAND
    poisson_in_band = poisson_band_low <= poisson <= poisson_band_high
    poisson_band_violation = (
        f"poisson_ratio is outside the swept evidence band "
        f"{poisson_band_low} <= poisson_ratio <= {poisson_band_high}"
    )
    small_deflection_violation = (
        "shear_corrected_deflection_estimate_mm exceeds plate_thickness_mm / 2, "
        "the small-deflection limit"
    )
    violations: list[str] = []
    if diameter_thickness_ratio < bending_minimum_ratio:
        violations.append(
            f"free_diameter_mm / plate_thickness_mm is below {bending_minimum_ratio}, "
            f"the {boundary_condition} bending-stress evidence floor"
        )
    if not poisson_in_band:
        violations.append(poisson_band_violation)
    # Past the small-deflection limit membrane action invalidates the bending
    # result too, so this gates the whole result wherever it trips — including
    # the band below the deflection floor, where the Kirchhoff deflection is
    # not fit to publish but the applicability question still has to be asked.
    if estimate_thickness_ratio > 0.5:
        violations.append(small_deflection_violation)

    deflection_violations: list[str] = []
    if diameter_thickness_ratio < deflection_minimum_ratio:
        deflection_violations.append(
            f"free_diameter_mm / plate_thickness_mm is below {deflection_minimum_ratio}, "
            f"the {boundary_condition} center-deflection evidence floor"
        )
    if not poisson_in_band:
        deflection_violations.append(poisson_band_violation)
    # A deflection beyond the small-deflection limit is itself invalid, not
    # merely a gate on the stress result, so it withholds the deflection too.
    if estimate_thickness_ratio > 0.5:
        deflection_violations.append(small_deflection_violation)
    deflection_status: Literal[
        "released", "elastic_estimate_material_limit", "withheld_applicability"
    ] = "withheld_applicability" if deflection_violations else "released"
    if governing_stress > strength:
        deflection_violations.append(
            "governing bending stress exceeds the supplied material strength; "
            "the deflection is an elastic formula estimate beyond the material limit"
        )
        if deflection_status == "released":
            deflection_status = "elastic_estimate_material_limit"
    deflection_released = deflection_status == "released"
    # The Kirchhoff stresses and their theoretical failure pressures are
    # published as the formula's own values; the margin is the verdict, and
    # like the released deflection it is withheld outside the evidence.
    bending_released = not violations

    return FlatCircularPlateResult(
        model_id=FLAT_CIRCULAR_PLATE_MODEL_ID,
        model_version=FLAT_CIRCULAR_PLATE_MODEL_VERSION,
        source_reference=FLAT_CIRCULAR_PLATE_SOURCE,
        seat_source_reference=SEAT_BEARING_STRESS_SOURCE,
        source_equation_case=source_equation_case,
        material_failure_category=category,
        failure_criterion=PLATE_FAILURE_CRITERION[category],
        load_type="uniform_transverse_pressure",
        boundary_condition=boundary_condition,
        external_pressure_mpa=pressure,
        free_radius_mm=free_radius,
        free_diameter_mm=free_diameter,
        outside_radius_mm=outside_radius,
        plate_thickness_mm=thickness,
        free_diameter_over_thickness=diameter_thickness_ratio,
        elastic_modulus_mpa=elastic_modulus,
        poisson_ratio=poisson,
        strength_mpa=strength,
        compressive_strength_mpa=compressive_strength,
        flexural_rigidity_n_mm=flexural_rigidity,
        radial_bending_stress_coefficient=radial_coefficient,
        tangential_bending_stress_coefficient=tangential_coefficient,
        deflection_coefficient=deflection_coefficient,
        maximum_radial_bending_stress_mpa=radial_stress,
        maximum_radial_stress_location=radial_location,
        maximum_tangential_bending_stress_mpa=tangential_stress,
        maximum_tangential_stress_location="center",
        governing_bending_direction=governing_direction,
        governing_bending_stress_mpa=governing_stress,
        transverse_shear_stress_mpa=transverse_shear,
        transverse_shear_location="free_diameter",
        maximum_deflection_mm=maximum_deflection,
        maximum_deflection_location="center",
        maximum_deflection_over_thickness=deflection_thickness_ratio,
        shear_corrected_deflection_estimate_mm=shear_corrected_deflection,
        shear_corrected_deflection_estimate_over_thickness=estimate_thickness_ratio,
        deflection_status=deflection_status,
        released_maximum_deflection_mm=(
            shear_corrected_deflection if deflection_released else None
        ),
        deflection_validity_violations=tuple(deflection_violations),
        bending_minimum_free_diameter_over_thickness=bending_minimum_ratio,
        deflection_minimum_free_diameter_over_thickness=deflection_minimum_ratio,
        poisson_ratio_evidence_band=FLAT_CIRCULAR_PLATE_POISSON_EVIDENCE_BAND,
        envelope_source_reference=FLAT_CIRCULAR_PLATE_ENVELOPE_SOURCE,
        theoretical_radial_failure_pressure_mpa=radial_failure_pressure,
        theoretical_tangential_failure_pressure_mpa=tangential_failure_pressure,
        theoretical_failure_pressure_mpa=theoretical_failure_pressure,
        bending_status="released" if bending_released else "withheld_applicability",
        margin=strength / governing_stress - 1.0 if bending_released and pressure > 0.0 else None,
        seat_bearing_stress_mpa=seat_stress,
        theoretical_seat_failure_pressure_mpa=seat_failure_pressure,
        seat_margin=seat_margin,
        validity_violations=tuple(violations),
        notes=(boundary_note, *FLAT_CIRCULAR_PLATE_SCOPE_NOTES, *PLATE_CATEGORY_NOTES[category]),
    )


def _smooth_continuous_mode(
    gamma_z: float,
    load_case: PressureLoadCase,
) -> tuple[float, float]:
    """Minimize NASA Eqs. 20/22 over continuous beta using their stationary polynomial."""
    coefficient = 12.0 * gamma_z**2 / math.pi**4
    if not math.isfinite(coefficient) or coefficient <= 0.0:
        raise ValueError("gamma * Z is outside the finite smooth-cylinder solution range")

    if load_case == "lateral_only":
        def stationarity(y: float) -> float:
            return y**5 - 2.0 * y**4 - 3.0 * coefficient * y + 2.0 * coefficient
    else:
        def stationarity(y: float) -> float:
            return y**5 - y**4 - 3.0 * coefficient * y + coefficient

    lower = 1.0
    upper = 2.0
    while stationarity(upper) <= 0.0:
        upper *= 2.0
        if not math.isfinite(upper):
            raise ValueError("smooth-cylinder mode minimization did not find a finite bracket")
    for _ in range(180):
        midpoint = lower + (upper - lower) / 2.0
        if stationarity(midpoint) <= 0.0:
            lower = midpoint
        else:
            upper = midpoint
    y = lower + (upper - lower) / 2.0
    beta_squared = y - 1.0
    beta = math.sqrt(beta_squared)
    bracket = y**2 + coefficient / y**2
    denominator = beta_squared if load_case == "lateral_only" else beta_squared + 0.5
    return beta, bracket / denominator


def _smooth_short_candidate(
    *,
    load_case: PressureLoadCase,
    curvature_parameter_z: float,
    flexural_rigidity_n_mm: float,
    shell_mid_surface_radius_mm: float,
    unsupported_length_mm: float,
    circumferential_stress_per_unit_pressure: float,
) -> SmoothCylinderBucklingCandidate:
    """Eqs. 20/22 minimized over beta, with the Eq. 28 correlation factor inside.

    NASA/SP-8007-2020/REV 2 states between Eq. 22 and Eq. 23 that "The term
    gamma^2 has been added to Eq. 20 and Eq. 22 as a correction for the
    difference between theory and test", and Eq. 28 supplies that factor as
    sqrt(gamma) = 0.75. Eq. 23 is introduced as what ky and kp reduce to "For
    gamma*Z > 100", so it is the large-gamma*Z simplification of this branch,
    not the only place the factor applies. Figure 4-3 plots the minimized
    coefficients across gamma*Z, so this branch carries the correlated capacity
    below that boundary rather than a theoretical-only result.
    """
    gamma = SMOOTH_CYLINDER_MODERATE_GAMMA
    gamma_z = gamma * curvature_parameter_z
    _, ideal_coefficient = _smooth_continuous_mode(curvature_parameter_z, load_case)
    beta, coefficient = _smooth_continuous_mode(gamma_z, load_case)
    scale = (
        math.pi**2
        * flexural_rigidity_n_mm
        / (shell_mid_surface_radius_mm * unsupported_length_mm**2)
    )
    ideal_pressure = ideal_coefficient * scale
    correlated_pressure = coefficient * scale
    continuous_waves = (
        beta * math.pi * shell_mid_surface_radius_mm / unsupported_length_mm
    )
    return SmoothCylinderBucklingCandidate(
        regime="short",
        source_equations=("NASA Eq. 19" if load_case == "lateral_only" else "NASA Eq. 21",
                          "NASA Eq. 20" if load_case == "lateral_only" else "NASA Eq. 22",
                          "NASA Eq. 28"),
        correlation_factor_gamma=gamma,
        sqrt_correlation_factor=math.sqrt(gamma),
        gamma_z=gamma_z,
        applicable=gamma_z <= SMOOTH_CYLINDER_SHORT_GAMMA_Z_LIMIT,
        critical_buckling_coefficient=coefficient,
        critical_aspect_ratio_beta=beta,
        continuous_circumferential_wave_count=continuous_waves,
        circumferential_wave_count_n=None,
        ideal_critical_pressure_mpa=ideal_pressure,
        correlated_critical_pressure_mpa=correlated_pressure,
        correlated_critical_circumferential_stress_mpa=(
            correlated_pressure * circumferential_stress_per_unit_pressure
        ),
        eq25_simplified_critical_pressure_mpa=None,
        applicability_conditions=(
            "gamma*Z <= 100, below the Eq. 23 simplification boundary",
            "sqrt(gamma)=0.75 from NASA Eq. 28, applied inside Eqs. 20/22",
        ),
    )


def _smooth_moderate_candidate(
    *,
    load_case: PressureLoadCase,
    curvature_parameter_z: float,
    geometry_mode_parameter: float,
    elastic_modulus_mpa: float,
    poisson_ratio: float,
    shell_mid_surface_radius_mm: float,
    wall_thickness_mm: float,
    unsupported_length_mm: float,
    circumferential_stress_per_unit_pressure: float,
) -> SmoothCylinderBucklingCandidate:
    gamma = SMOOTH_CYLINDER_MODERATE_GAMMA
    gamma_z = gamma * curvature_parameter_z
    beta, _ = _smooth_continuous_mode(gamma_z, load_case)
    continuous_waves = (
        beta * math.pi * shell_mid_surface_radius_mm / unsupported_length_mm
    )
    radius_thickness = shell_mid_surface_radius_mm / wall_thickness_mm
    length_radius = unsupported_length_mm / shell_mid_surface_radius_mm
    ideal_pressure = (
        0.855
        * elastic_modulus_mpa
        / (
            (1.0 - poisson_ratio**2) ** 0.75
            * radius_thickness**2.5
            * length_radius
        )
    )
    correlated_pressure = ideal_pressure * math.sqrt(gamma)
    # NASA/SP-8007-2020/REV 2, printed p. 27, introduces Eq. 25 with "For
    # nu = 0.316, Eq. 24 further simplifies to", so both the 0.926 coefficient
    # and the single Poisson ratio it is stated for are the source's own; the
    # sqrt(gamma) is printed inside Eq. 25 as it is inside Eq. 24. The source
    # rounds: at nu = 0.316 the Eq. 24 coefficient is 0.855/(1-nu^2)^0.75 =
    # 0.92519, which NASA prints as 0.926, so Eq. 25 stands 0.0873% above
    # Eq. 24 at the one ratio it is stated for. Reporting it beside the Eq. 24
    # capacity keeps that printed value traceable without letting the rounding
    # move a released number, so this is a comparator only and no nu branch.
    eq25_pressure = (
        0.926
        * elastic_modulus_mpa
        * math.sqrt(gamma)
        / (radius_thickness**2.5 * length_radius)
        if math.isclose(poisson_ratio, 0.316, rel_tol=0.0, abs_tol=1.0e-12)
        else None
    )
    boundary = (
        SMOOTH_CYLINDER_MORE_THAN_TWO_WAVE_COEFFICIENT
        * geometry_mode_parameter**2
    )
    return SmoothCylinderBucklingCandidate(
        regime="moderate",
        source_equations=(
            "NASA Eq. 23",
            "NASA Eq. 24",
            *(("NASA Eq. 25",) if eq25_pressure is not None else ()),
            "NASA Eq. 28",
        ),
        correlation_factor_gamma=gamma,
        sqrt_correlation_factor=math.sqrt(gamma),
        gamma_z=gamma_z,
        applicable=(
            gamma_z > SMOOTH_CYLINDER_SHORT_GAMMA_Z_LIMIT
            and gamma_z <= boundary
        ),
        critical_buckling_coefficient=1.04 * math.sqrt(gamma_z),
        critical_aspect_ratio_beta=beta,
        continuous_circumferential_wave_count=continuous_waves,
        circumferential_wave_count_n=None,
        ideal_critical_pressure_mpa=ideal_pressure,
        correlated_critical_pressure_mpa=correlated_pressure,
        correlated_critical_circumferential_stress_mpa=(
            correlated_pressure * circumferential_stress_per_unit_pressure
        ),
        eq25_simplified_critical_pressure_mpa=eq25_pressure,
        applicability_conditions=(
            "gamma*Z > 100 for NASA Eq. 23",
            "gamma*Z <= 11.8*(r/t)^2*(1-v^2) for the more-than-two-wave branch",
            "sqrt(gamma)=0.75 from NASA Eq. 28",
        ),
    )


def _smooth_long_candidate(
    *,
    curvature_parameter_z: float,
    geometry_mode_parameter: float,
    elastic_modulus_mpa: float,
    poisson_ratio: float,
    shell_mid_surface_radius_mm: float,
    wall_thickness_mm: float,
    circumferential_stress_per_unit_pressure: float,
) -> SmoothCylinderBucklingCandidate:
    gamma = SMOOTH_CYLINDER_LONG_GAMMA
    gamma_z = gamma * curvature_parameter_z
    ideal_pressure = (
        elastic_modulus_mpa
        / (4.0 * (1.0 - poisson_ratio**2))
        * (wall_thickness_mm / shell_mid_surface_radius_mm) ** 3
    )
    correlated_pressure = gamma * ideal_pressure
    boundary = (
        SMOOTH_CYLINDER_MORE_THAN_TWO_WAVE_COEFFICIENT
        * geometry_mode_parameter**2
    )
    return SmoothCylinderBucklingCandidate(
        regime="long",
        source_equations=("NASA Eq. 26", "NASA Eq. 27", "NASA Eq. 29"),
        correlation_factor_gamma=gamma,
        sqrt_correlation_factor=math.sqrt(gamma),
        gamma_z=gamma_z,
        applicable=gamma_z >= boundary,
        critical_buckling_coefficient=(
            3.0 * gamma_z / (math.pi**2 * geometry_mode_parameter)
        ),
        critical_aspect_ratio_beta=None,
        continuous_circumferential_wave_count=2.0,
        circumferential_wave_count_n=2,
        ideal_critical_pressure_mpa=ideal_pressure,
        correlated_critical_pressure_mpa=correlated_pressure,
        correlated_critical_circumferential_stress_mpa=(
            correlated_pressure * circumferential_stress_per_unit_pressure
        ),
        eq25_simplified_critical_pressure_mpa=None,
        applicability_conditions=(
            "gamma*Z >= 11.8*(r/t)^2*(1-v^2) for the oval n=2 branch",
            "gamma=0.90 from NASA Eq. 29",
        ),
    )


def _ramberg_osgood_stiffness_ratios(
    stress_mpa: float,
    *,
    elastic_modulus_mpa: float,
    ramberg_osgood_n: float,
    compressive_proof_stress_mpa: float,
) -> tuple[float, float, float]:
    """Return ``E_sec/E``, ``E_tan/E``, and ``E_tan/E_sec`` stably.

    For ``x = 0.002 E/s0 (s/s0)^(n-1)``, the three ratios are
    ``1/(1+x)``, ``1/(1+n*x)``, and ``(1+x)/(1+n*x)``. Log space avoids
    constructing a high-exponent curve's very large trial power.
    """
    e_mpa = _positive_finite(elastic_modulus_mpa, "elastic_modulus_mpa")
    n = _positive_finite(ramberg_osgood_n, "ramberg_osgood_n")
    if n <= 1.0:
        raise ValueError("ramberg_osgood_n must be > 1")
    s0 = _positive_finite(
        compressive_proof_stress_mpa, "compressive_proof_stress_mpa"
    )
    if isinstance(stress_mpa, bool):
        raise ValueError("stress_mpa must be numeric")
    s = float(stress_mpa)
    if not math.isfinite(s) or s < 0.0:
        raise ValueError("stress_mpa must be finite and non-negative")
    if s == 0.0:
        return 1.0, 1.0, 1.0

    log_x = (
        math.log(0.002)
        + math.log(e_mpa)
        - math.log(s0)
        + (n - 1.0) * (math.log(s) - math.log(s0))
    )
    if log_x >= 0.0:
        inverse_x = math.exp(-log_x)
        secant_ratio = inverse_x / (1.0 + inverse_x)
        tangent_ratio = inverse_x / (n + inverse_x)
        tangent_over_secant = (1.0 + inverse_x) / (n + inverse_x)
    else:
        x = math.exp(log_x)
        secant_ratio = 1.0 / (1.0 + x)
        tangent_ratio = 1.0 / (1.0 + n * x)
        tangent_over_secant = (1.0 + x) / (1.0 + n * x)
    return secant_ratio, tangent_ratio, tangent_over_secant


def ramberg_osgood_moduli(
    stress_mpa: float,
    *,
    elastic_modulus_mpa: float,
    ramberg_osgood_n: float,
    compressive_proof_stress_mpa: float,
) -> tuple[float, float]:
    """Return ``(secant, tangent)`` moduli of the 0.2% Ramberg-Osgood curve.

    Both moduli equal ``E`` at zero stress. At extreme stresses a modulus may
    round to zero after its stiffness ratio falls below the floating-point
    range; the plasticity factor remains well defined in that limit.
    """
    secant_ratio, tangent_ratio, _ = _ramberg_osgood_stiffness_ratios(
        stress_mpa,
        elastic_modulus_mpa=elastic_modulus_mpa,
        ramberg_osgood_n=ramberg_osgood_n,
        compressive_proof_stress_mpa=compressive_proof_stress_mpa,
    )
    return (
        elastic_modulus_mpa * secant_ratio,
        elastic_modulus_mpa * tangent_ratio,
    )


def smooth_cylinder_plasticity_factor(
    stress_mpa: float,
    *,
    elastic_modulus_mpa: float,
    ramberg_osgood_n: float,
    compressive_proof_stress_mpa: float,
    gamma_z: float,
    more_than_two_wave_boundary: float,
) -> tuple[float, str]:
    """Return ``(eta, basis)`` from NASA Eqs. 30-32 at a critical stress.

    NASA states Eq. 30 for ``gamma*Z < 5``, Eq. 31 for
    ``100 < gamma*Z < 11.8 (r/t)^2 (1-v^2)``, and Eq. 32 above that boundary,
    with no factor available for ``5 < gamma*Z < 100``; there the source says
    linear interpolation in ``Z`` between Eq. 30 and Eq. 31 may give
    satisfactory results. Each caller holds ``gamma`` fixed inside one branch,
    so interpolating linearly in ``gamma*Z`` is that interpolation in ``Z``.
    """
    gamma_z_value = _positive_finite(gamma_z, "gamma_z")
    wave_boundary = _positive_finite(
        more_than_two_wave_boundary,
        "more_than_two_wave_boundary",
    )
    secant_ratio, _, tangent_over_secant = _ramberg_osgood_stiffness_ratios(
        stress_mpa,
        elastic_modulus_mpa=elastic_modulus_mpa,
        ramberg_osgood_n=ramberg_osgood_n,
        compressive_proof_stress_mpa=compressive_proof_stress_mpa,
    )

    def eq30() -> float:
        return secant_ratio * (
            0.5 + 0.5 * math.sqrt(0.25 + 0.75 * tangent_over_secant)
        )

    def eq31() -> float:
        return secant_ratio * math.sqrt(
            math.sqrt(tangent_over_secant)
            * (0.25 + 0.75 * tangent_over_secant)
        )

    def eq32() -> float:
        return secant_ratio * (0.25 + 0.75 * tangent_over_secant)

    if gamma_z_value <= SMOOTH_CYLINDER_PLASTICITY_EQ30_GAMMA_Z_LIMIT:
        return eq30(), "NASA Eq. 30"
    if gamma_z_value > wave_boundary:
        return eq32(), "NASA Eq. 32"
    if gamma_z_value >= SMOOTH_CYLINDER_SHORT_GAMMA_Z_LIMIT:
        return eq31(), "NASA Eq. 31"
    span = (
        SMOOTH_CYLINDER_SHORT_GAMMA_Z_LIMIT
        - SMOOTH_CYLINDER_PLASTICITY_EQ30_GAMMA_Z_LIMIT
    )
    weight = (
        gamma_z_value - SMOOTH_CYLINDER_PLASTICITY_EQ30_GAMMA_Z_LIMIT
    ) / span
    return (
        (1.0 - weight) * eq30() + weight * eq31(),
        "NASA Eqs. 30-31 interpolated in Z",
    )


def solve_inelastic_critical_pressure(
    *,
    elastic_critical_pressure_mpa: float,
    radius_over_thickness: float,
    elastic_modulus_mpa: float,
    ramberg_osgood_n: float,
    compressive_proof_stress_mpa: float,
    gamma_z: float,
    more_than_two_wave_boundary: float,
) -> tuple[float, str]:
    """Bracketed solve of ``p = p_elastic * eta(p * r/t)``.

    ``radius_over_thickness`` is the circumferential membrane stress per unit
    pressure: ``r/t`` for an unstiffened shell, or the equivalent mid-bay
    membrane stress of a ring-stiffened bay divided by the pressure. ``eta``
    is 1 at zero stress
    and decreases as stress rises, so the residual
    ``p - p_elastic*eta(p*r/t)`` is negative at ``p=0`` and non-negative at
    ``p=p_elastic``. That brackets a root on ``[0, p_elastic]`` for every
    admissible curve. Bisection converges even when fixed-point iteration
    oscillates.
    """
    p_elastic = _positive_finite(
        elastic_critical_pressure_mpa, "elastic_critical_pressure_mpa"
    )
    ratio = _positive_finite(radius_over_thickness, "radius_over_thickness")

    def eta(pressure: float) -> tuple[float, str]:
        return smooth_cylinder_plasticity_factor(
            pressure * ratio,
            elastic_modulus_mpa=elastic_modulus_mpa,
            ramberg_osgood_n=ramberg_osgood_n,
            compressive_proof_stress_mpa=compressive_proof_stress_mpa,
            gamma_z=gamma_z,
            more_than_two_wave_boundary=more_than_two_wave_boundary,
        )

    def residual(pressure: float) -> float:
        return pressure - p_elastic * eta(pressure)[0]

    if residual(p_elastic) <= 0.0:
        # eta is exactly 1 at the elastic pressure, so the curve is elastic
        # over the whole interval and the elastic pressure is the answer.
        return p_elastic, eta(p_elastic)[1]
    # `lower` only ever moves to a point whose residual is still <= 0. The
    # budget exceeds the halvings a double can take, so the stall test below
    # ends the loop first.
    lower = 0.0
    upper = p_elastic
    for _ in range(1100):
        midpoint = lower + (upper - lower) / 2.0
        if math.isclose(
            lower,
            upper,
            rel_tol=SMOOTH_CYLINDER_PLASTICITY_RELATIVE_TOLERANCE,
            abs_tol=1.0e-15,
        ):
            break
        if midpoint <= lower or midpoint >= upper:
            break
        if residual(midpoint) > 0.0:
            upper = midpoint
        else:
            lower = midpoint
    else:
        raise ValueError("inelastic critical pressure solve did not converge")
    pressure = lower + (upper - lower) / 2.0
    if not math.isfinite(pressure) or pressure <= 0.0:
        raise ValueError("inelastic critical pressure must be finite and positive")
    return pressure, eta(pressure)[1]


def _roark_case20_probable_minimum(
    *,
    elastic_modulus_mpa: float,
    poisson_ratio: float,
    mean_radius_mm: float,
    wall_thickness_mm: float,
    unsupported_length_mm: float,
) -> tuple[float, int]:
    """Return the Roark case 20 probable-minimum pressure and its lobe count.

    Roark Table 35 case 20 gives the theoretical external pressure of a tube
    with ends held circular as a function of the circumferential lobe count
    ``n``; the theoretical minimum over integer ``n >= 2`` is scaled by the 0.80
    probable-minimum factor. The pressure falls with ``n`` and then rises, so
    the walk stops at the first increase.
    """
    ratio = math.pi * mean_radius_mm / unsupported_length_mm
    stiffness = wall_thickness_mm**2 / (
        12.0 * mean_radius_mm**2 * (1.0 - poisson_ratio**2)
    )

    def pressure(lobes: int) -> float:
        lambda_over_n = ratio / lobes
        n_over_lambda = lobes / ratio
        return (
            elastic_modulus_mpa
            * wall_thickness_mm
            / mean_radius_mm
            / (1.0 + 0.5 * lambda_over_n**2)
            * (
                1.0 / (lobes**2 * (1.0 + n_over_lambda**2) ** 2)
                + lobes**2 * stiffness * (1.0 + lambda_over_n**2) ** 2
            )
        )

    lobes = 2
    minimum = pressure(lobes)
    while (candidate := pressure(lobes + 1)) < minimum:
        minimum = candidate
        lobes += 1
    return SMOOTH_CYLINDER_ROARK_PROBABLE_MINIMUM_FACTOR * minimum, lobes


def _det2(a11: float, a12: float, a21: float, a22: float) -> float:
    return a11 * a22 - a12 * a21


def _det3(
    a11: float,
    a12: float,
    a13: float,
    a21: float,
    a22: float,
    a23: float,
    a31: float,
    a32: float,
    a33: float,
) -> float:
    return (
        a11 * (a22 * a33 - a23 * a32)
        - a12 * (a21 * a33 - a23 * a31)
        + a13 * (a21 * a32 - a22 * a31)
    )


def _ring_stiffened_orthotropic_external_pressure_pcr(
    *,
    shell_mid_surface_radius_mm: float,
    wall_thickness_mm: float,
    unsupported_length_mm: float,
    ring_spacing_mm: float,
    ring_area_mm2: float,
    ring_centroid_from_shell_surface_mm: float,
    ring_centroidal_inertia_mm4: float,
    ring_torsional_constant_mm4: float,
    ring_location: str,
    elastic_modulus_mpa: float,
    poisson_ratio: float,
    include_ring_torsion: bool,
    max_mode_evaluations: int = RING_SHELL_DEFAULT_MAX_MODE_EVALUATIONS,
) -> RingGlobalBucklingResult:
    """Evaluate NASA Eq. 64/65 over every admissible m and an expanding, evidenced n >= 2.

    ``m`` runs to the largest count whose axial half-wave is longer than one
    ring spacing, and always includes ``m = 1``. The circumferential bound
    doubles until the governing mode is stable and lies below the newly added
    lobes. When the minimum sits on that limit and the next shorter wave is
    lower, the result says the limit binds.
    """
    e_mpa = elastic_modulus_mpa
    v = poisson_ratio
    r_mm = shell_mid_surface_radius_mm
    t_mm = wall_thickness_mm
    length_mm = unsupported_length_mm
    z_sign = 1.0 if ring_location == "external" else -1.0
    z_ring_mm = z_sign * (0.5 * t_mm + ring_centroid_from_shell_surface_mm)
    ring_shear_modulus_mpa = e_mpa / (2.0 * (1.0 + v))
    ring_torsion_contribution_n_mm = (
        ring_shear_modulus_mpa * ring_torsional_constant_mm4 / ring_spacing_mm
        if include_ring_torsion
        else 0.0
    )

    extensional_x = e_mpa * t_mm / (1.0 - v**2)
    extensional_y = extensional_x + e_mpa * ring_area_mm2 / ring_spacing_mm
    extensional_xy = v * e_mpa * t_mm / (1.0 - v**2)
    shear_xy = e_mpa * t_mm / (2.0 * (1.0 + v))

    bending_x = e_mpa * t_mm**3 / (12.0 * (1.0 - v**2))
    bending_y = (
        bending_x
        + e_mpa * ring_centroidal_inertia_mm4 / ring_spacing_mm
        + z_ring_mm**2 * e_mpa * ring_area_mm2 / ring_spacing_mm
    )
    bending_xy = (
        v * e_mpa * t_mm**3 / (6.0 * (1.0 - v**2))
        + e_mpa * t_mm**3 / (6.0 * (1.0 + v))
        + ring_torsion_contribution_n_mm
    )
    # coupling_x, coupling_xy, and shear_coupling_xy are structurally zero for
    # a smeared ring set on one shell surface; they are carried so the
    # determinant terms below stay isomorphic to NASA Eqs. 82-91 as printed.
    coupling_x = 0.0
    coupling_y = z_ring_mm * e_mpa * ring_area_mm2 / ring_spacing_mm
    coupling_xy = 0.0
    shear_coupling_xy = 0.0

    def mode_pressure(axial_half_waves: int, circumferential_lobes: int) -> float | None:
        alpha = axial_half_waves * math.pi / length_mm
        hydrostatic_axial_term = 0.5 * (axial_half_waves * math.pi * r_mm / length_mm) ** 2
        beta = circumferential_lobes / r_mm
        a11 = extensional_x * alpha**2 + shear_xy * beta**2
        a22 = extensional_y * beta**2 + shear_xy * alpha**2
        a33 = (
            bending_x * alpha**4
            + bending_xy * alpha**2 * beta**2
            + bending_y * beta**4
            + extensional_y / r_mm**2
            + 2.0 * coupling_y * beta**2 / r_mm
            + 2.0 * coupling_xy * alpha**2 / r_mm
        )
        a12 = (extensional_xy + shear_xy) * alpha * beta
        a21 = a12
        a13 = (
            extensional_xy * alpha / r_mm
            + coupling_x * alpha**3
            + (coupling_xy + 2.0 * shear_coupling_xy) * alpha * beta**2
        )
        a31 = a13
        a23 = (
            (coupling_xy + 2.0 * shear_coupling_xy) * alpha**2 * beta
            + extensional_y * beta / r_mm
            + coupling_y * beta**3
        )
        a32 = a23
        denominator = _det2(a11, a12, a21, a22)
        if denominator <= 0.0:
            return None
        numerator = _det3(a11, a12, a13, a21, a22, a23, a31, a32, a33)
        mode_term = circumferential_lobes**2 + hydrostatic_axial_term
        pcr_mpa = (r_mm / mode_term) * numerator / denominator
        return pcr_mpa if math.isfinite(pcr_mpa) and pcr_mpa > 0.0 else None

    # Every admissible m is evaluated from the first pass: m < L / spacing, so
    # each half-wave is longer than one spacing. The relative allowance keeps a
    # length that is an exact multiple of the spacing, rounded in its last
    # digit, from admitting the one-spacing wave. The circumferential bound
    # starts from the shell slenderness, and stability is not considered until
    # the winner is away from the newly added lobes.
    axial_bound = max(
        1, math.ceil(length_mm / ring_spacing_mm * (1.0 - 1.0e-12)) - 1
    )
    circumferential_bound = max(8, int(math.ceil(2.0 * math.sqrt(r_mm / t_mm))))
    evaluated: dict[tuple[int, int], float] = {}
    iterations: list[RingModeSearchIteration] = []
    previous_best: tuple[int, int, float] | None = None
    stable_confirmations = 0
    best: tuple[int, int, float] | None = None

    while True:
        projected_count = axial_bound * (circumferential_bound - 1)
        if projected_count > max_mode_evaluations:
            termination_reason: Literal[
                "stable_interior_governing_mode",
                "mode_evaluation_limit",
                "no_positive_mode",
            ] = "mode_evaluation_limit"
            converged = False
            break

        newly_evaluated = 0
        for axial_half_waves in range(1, axial_bound + 1):
            for circumferential_lobes in range(2, circumferential_bound + 1):
                key = (axial_half_waves, circumferential_lobes)
                if key in evaluated:
                    continue
                pressure = mode_pressure(axial_half_waves, circumferential_lobes)
                if pressure is not None:
                    evaluated[key] = pressure
                newly_evaluated += 1

        if not evaluated:
            termination_reason = "no_positive_mode"
            converged = False
            break

        (best_m, best_n), best_pressure = min(evaluated.items(), key=lambda item: item[1])
        best = (best_m, best_n, best_pressure)
        frontier_n_start = max(2, int(math.floor(0.75 * circumferential_bound)) + 1)
        frontier_pressures = [
            pressure
            for (_, mode_n), pressure in evaluated.items()
            if mode_n >= frontier_n_start
        ]
        frontier_minimum = min(frontier_pressures)
        governing_mode_below_frontier = best_n < frontier_n_start
        frontier_above = frontier_minimum > best_pressure * (1.0 + 1.0e-10)
        if previous_best is None:
            relative_change = None
            mode_stable = False
        else:
            previous_m, previous_n, previous_pressure = previous_best
            relative_change = abs(best_pressure - previous_pressure) / best_pressure
            mode_stable = best_m == previous_m and best_n == previous_n
        stable_iteration = (
            mode_stable
            and relative_change is not None
            and relative_change <= 1.0e-10
            and governing_mode_below_frontier
            and frontier_above
        )
        stable_confirmations = stable_confirmations + 1 if stable_iteration else 0
        iterations.append(
            RingModeSearchIteration(
                axial_half_wave_bound=axial_bound,
                circumferential_lobe_bound=circumferential_bound,
                newly_evaluated_modes=newly_evaluated,
                cumulative_evaluated_modes=projected_count,
                critical_axial_half_waves_m=best_m,
                critical_circumferential_lobes_n=best_n,
                ideal_critical_pressure_mpa=best_pressure,
                relative_pressure_change=relative_change,
                governing_mode_stable=mode_stable,
                governing_mode_below_frontier=governing_mode_below_frontier,
                frontier_minimum_pressure_mpa=frontier_minimum,
                frontier_above_governing=frontier_above,
            )
        )
        if stable_confirmations >= 2:
            termination_reason = "stable_interior_governing_mode"
            converged = True
            break
        previous_best = best
        circumferential_bound *= 2

    ideal_pressure = best[2] if converged and best is not None else None
    limit_binding: bool | None = None
    if converged and best is not None:
        # Evidence only: the next shorter wave is outside the admitted domain,
        # and it never enters the pressure reported.
        shorter = [
            mode_pressure(axial_bound + 1, lobes)
            for lobes in range(2, iterations[-1].circumferential_lobe_bound + 1)
        ]
        shorter_minimum = min(
            (value for value in shorter if value is not None), default=math.inf
        )
        limit_binding = best[0] == axial_bound and shorter_minimum < best[2]
    return RingGlobalBucklingResult(
        ring_torsion_included=include_ring_torsion,
        mode_domain="1<=m<=maximum_axial_half_waves_m,n>=2",
        maximum_axial_half_waves_m=axial_bound,
        axial_half_wave_limit_binding=limit_binding,
        critical_half_wave_over_ring_spacing=(
            length_mm / (best[0] * ring_spacing_mm)
            if converged and best is not None
            else None
        ),
        converged=converged,
        termination_reason=termination_reason,
        ideal_critical_pressure_mpa=ideal_pressure,
        adjusted_critical_pressure_mpa=(
            ideal_pressure * RING_SHELL_EQ64_ADJUSTMENT_FACTOR
            if ideal_pressure is not None
            else None
        ),
        adjustment_factor=RING_SHELL_EQ64_ADJUSTMENT_FACTOR,
        critical_axial_half_waves_m=best[0] if converged and best is not None else None,
        critical_circumferential_lobes_n=best[1] if converged and best is not None else None,
        evaluated_axial_half_waves=iterations[-1].axial_half_wave_bound if iterations else 0,
        evaluated_circumferential_lobes=(
            iterations[-1].circumferential_lobe_bound if iterations else 0
        ),
        evaluated_mode_count=len(evaluated),
        iterations=tuple(iterations),
        ring_eccentricity_from_shell_mid_surface_mm=z_ring_mm,
        ring_torsion_contribution_n_mm=ring_torsion_contribution_n_mm,
        orthotropic_extensional_x_n_per_mm=extensional_x,
        orthotropic_extensional_y_n_per_mm=extensional_y,
        orthotropic_extensional_xy_n_per_mm=extensional_xy,
        orthotropic_shear_xy_n_per_mm=shear_xy,
        orthotropic_bending_x_n_mm=bending_x,
        orthotropic_bending_y_n_mm=bending_y,
        orthotropic_bending_xy_n_mm=bending_xy,
        orthotropic_coupling_y_n=coupling_y,
    )


def smooth_cylinder_external_pressure_buckling(
    *,
    external_pressure_mpa: float,
    shell_mid_surface_radius_mm: float,
    wall_thickness_mm: float,
    unsupported_length_mm: float,
    elastic_modulus_mpa: float,
    poisson_ratio: float,
    load_case: PressureLoadCase,
    proportional_limit_mpa: float | None = None,
    yield_strength_mpa: float | None = None,
    ramberg_osgood_n: float | None = None,
    compressive_proof_stress_mpa: float | None = None,
    buckling_data_qualification: BucklingDataQualification = "qualified",
    ring_stiffened_mid_bay_stress_per_unit_pressure: float | None = None,
) -> SmoothCylinderBucklingResult:
    """Calculate external-pressure buckling of a smooth cylinder.

    ``yield_strength_mpa`` is optional and, when given, only bounds the
    proportional limit; a plastic or brittle material has no yield strength to
    give. Supplying a complete compressive curve -- ``ramberg_osgood_n`` with
    ``compressive_proof_stress_mpa`` -- applies the NASA Eq. 30-32 inelastic
    correction and releases a corrected capacity; supplying only a
    proportional limit keeps the elastic result, released when the correlated
    critical stress stays under that limit and reported as an upper bound
    otherwise. Reference-only material data retain the numerical estimate and
    margin but label it ``released_unqualified_material``.

    ``ring_stiffened_mid_bay_stress_per_unit_pressure`` is for the bay of a
    ring-stiffened shell under hydrostatic load: the mid-bay membrane von
    Mises stress divided by sqrt(3)/2 and by the pressure, which is ``r/t``
    without rings. Given, it replaces ``r/t`` in every stress this result
    compares with material data: the plasticity correction, the
    proportional-limit and elastic-applicability screens, and the reported
    critical stresses. Pressures without a curve are unchanged.
    """
    p_mpa = _non_negative_pressure(external_pressure_mpa)
    r_mm = _positive_finite(
        shell_mid_surface_radius_mm,
        "shell_mid_surface_radius_mm",
    )
    t_mm = _positive_finite(wall_thickness_mm, "wall_thickness_mm")
    length_mm = _positive_finite(unsupported_length_mm, "unsupported_length_mm")
    e_mpa = _positive_finite(elastic_modulus_mpa, "elastic_modulus_mpa")
    yield_mpa = (
        _positive_finite(yield_strength_mpa, "yield_strength_mpa")
        if yield_strength_mpa is not None
        else None
    )
    proportional_mpa = (
        _positive_finite(proportional_limit_mpa, "proportional_limit_mpa")
        if proportional_limit_mpa is not None
        else None
    )
    if proportional_mpa is not None and yield_mpa is not None and proportional_mpa > yield_mpa:
        raise ValueError("proportional_limit_mpa must be <= yield_strength_mpa")
    data_qualification = _validated_buckling_data_qualification(
        buckling_data_qualification
    )
    curve_parts = (ramberg_osgood_n, compressive_proof_stress_mpa)
    if any(part is not None for part in curve_parts) and None in curve_parts:
        raise ValueError(
            "ramberg_osgood_n and compressive_proof_stress_mpa must be supplied together"
        )
    curve: tuple[float, float] | None = None
    if ramberg_osgood_n is not None and compressive_proof_stress_mpa is not None:
        hardening = _positive_finite(ramberg_osgood_n, "ramberg_osgood_n")
        if hardening <= 1.0:
            raise ValueError("ramberg_osgood_n must be > 1")
        curve = (
            hardening,
            _positive_finite(
                compressive_proof_stress_mpa, "compressive_proof_stress_mpa"
            ),
        )
    v = _validated_poisson_ratio(poisson_ratio)
    if load_case not in {"lateral_only", "hydrostatic_closed_end"}:
        raise ValueError("load_case must be lateral_only or hydrostatic_closed_end")

    radius_thickness = _geometry_ratio(r_mm, t_mm, SMOOTH_CYLINDER_MIN_RADIUS_THICKNESS_RATIO)
    length_radius = length_mm / r_mm
    stress_basis: Literal[
        "unstiffened_membrane_p_r_over_t",
        "ring_stiffened_mid_bay_membrane_equivalent",
    ]
    if ring_stiffened_mid_bay_stress_per_unit_pressure is not None:
        stress_per_pressure = _positive_finite(
            ring_stiffened_mid_bay_stress_per_unit_pressure,
            "ring_stiffened_mid_bay_stress_per_unit_pressure",
        )
        stress_basis = "ring_stiffened_mid_bay_membrane_equivalent"
    else:
        stress_per_pressure = radius_thickness
        stress_basis = "unstiffened_membrane_p_r_over_t"
    one_minus_v_squared = 1.0 - v**2
    # Products, not powers: an extreme input overflows to inf, which the check
    # below rejects, where ** would raise OverflowError instead.
    flexural_rigidity = e_mpa * (t_mm * t_mm * t_mm) / (12.0 * one_minus_v_squared)
    z = length_mm * length_mm / (r_mm * t_mm) * math.sqrt(one_minus_v_squared)
    geometry_mode_parameter = radius_thickness * math.sqrt(one_minus_v_squared)
    if not all(
        math.isfinite(value)
        for value in (flexural_rigidity, z, geometry_mode_parameter)
    ):
        raise ValueError("smooth-cylinder dimensionless parameters must be finite")

    boundary = (
        SMOOTH_CYLINDER_MORE_THAN_TWO_WAVE_COEFFICIENT
        * geometry_mode_parameter
        * geometry_mode_parameter
    )
    short_candidate = _smooth_short_candidate(
        load_case=load_case,
        curvature_parameter_z=z,
        flexural_rigidity_n_mm=flexural_rigidity,
        shell_mid_surface_radius_mm=r_mm,
        unsupported_length_mm=length_mm,
        circumferential_stress_per_unit_pressure=stress_per_pressure,
    )
    moderate_candidate = _smooth_moderate_candidate(
        load_case=load_case,
        curvature_parameter_z=z,
        geometry_mode_parameter=geometry_mode_parameter,
        elastic_modulus_mpa=e_mpa,
        poisson_ratio=v,
        shell_mid_surface_radius_mm=r_mm,
        wall_thickness_mm=t_mm,
        unsupported_length_mm=length_mm,
        circumferential_stress_per_unit_pressure=stress_per_pressure,
    )
    long_candidate = _smooth_long_candidate(
        curvature_parameter_z=z,
        geometry_mode_parameter=geometry_mode_parameter,
        elastic_modulus_mpa=e_mpa,
        poisson_ratio=v,
        shell_mid_surface_radius_mm=r_mm,
        wall_thickness_mm=t_mm,
        circumferential_stress_per_unit_pressure=stress_per_pressure,
    )
    candidates = (short_candidate, moderate_candidate, long_candidate)

    selected: SmoothCylinderBucklingCandidate | None = None
    release_gate_violations: list[str] = []
    regime: Literal["short", "moderate", "moderate_long_correlation_overlap", "long"]
    gate_status: Literal["released", "withheld_correlation_overlap"]
    if short_candidate.applicable:
        regime = "short"
        source_equations = short_candidate.source_equations
        gate_status = "released"
        selected = short_candidate
    elif moderate_candidate.applicable and long_candidate.applicable:
        regime = "moderate_long_correlation_overlap"
        source_equations = (
            *moderate_candidate.source_equations,
            *long_candidate.source_equations,
        )
        gate_status = "withheld_correlation_overlap"
        release_gate_violations.append(
            "NASA gives no selection or blending rule for the overlap created by gamma=0.5625 "
            "in Eqs. 23-25 and gamma=0.90 in Eqs. 26-27"
        )
    elif moderate_candidate.applicable:
        regime = "moderate"
        source_equations = moderate_candidate.source_equations
        gate_status = "released"
        selected = moderate_candidate
    else:
        # Short and moderate share gamma=0.5625, so they tile gamma*Z with no gap:
        # short holds gamma*Z <= 100, moderate holds 100 < gamma*Z <= boundary, and
        # anything above that has 0.90*Z >= boundary, which is the long branch.
        regime = "long"
        source_equations = long_candidate.source_equations
        gate_status = "released"
        selected = long_candidate

    validity_violations: list[str] = []
    plasticity_pending: str | None = None
    inelastic_pressure: float | None = None
    plasticity_factor: float | None = None
    secant_modulus: float | None = None
    tangent_modulus: float | None = None
    if radius_thickness <= SMOOTH_CYLINDER_MIN_RADIUS_THICKNESS_RATIO:
        validity_violations.append(
            "shell_mid_surface_radius_mm / wall_thickness_mm must be > 10 for the "
            "Roark thin-tube overlap gate"
        )
    if selected is not None:
        if curve is not None and selected.correlated_critical_pressure_mpa is not None:
            if not validity_violations:
                # A complete curve corrects every capacity, not only one already past
                # the proportional limit: eta is 1 in the elastic range, so applying it
                # throughout avoids a step at that limit. A record withheld on
                # geometry is left uncorrected.
                hardening, proof_mpa = curve
                inelastic_pressure, plasticity_equation = (
                    solve_inelastic_critical_pressure(
                        elastic_critical_pressure_mpa=(
                            selected.correlated_critical_pressure_mpa
                        ),
                        radius_over_thickness=stress_per_pressure,
                        elastic_modulus_mpa=e_mpa,
                        ramberg_osgood_n=hardening,
                        compressive_proof_stress_mpa=proof_mpa,
                        gamma_z=selected.gamma_z,
                        more_than_two_wave_boundary=boundary,
                    )
                )
                plasticity_factor = (
                    inelastic_pressure / selected.correlated_critical_pressure_mpa
                )
                secant_modulus, tangent_modulus = ramberg_osgood_moduli(
                    inelastic_pressure * stress_per_pressure,
                    elastic_modulus_mpa=e_mpa,
                    ramberg_osgood_n=hardening,
                    compressive_proof_stress_mpa=proof_mpa,
                )
                source_equations = (*source_equations, plasticity_equation)
        elif proportional_mpa is None:
            validity_violations.append(
                "a released capacity needs either proportional_limit_mpa or a complete "
                "compressive curve (ramberg_osgood_n with compressive_proof_stress_mpa)"
            )
        elif (
            selected.correlated_critical_circumferential_stress_mpa is not None
            and selected.correlated_critical_circumferential_stress_mpa > proportional_mpa
        ):
            if validity_violations:
                # Withheld on the geometry gate, the exceedance is one more
                # violation on the withheld record, not a pending release.
                validity_violations.append(
                    "correlated critical circumferential membrane stress exceeds the "
                    "supplied proportional limit and no compressive curve is available "
                    "for the NASA correction"
                )
            else:
                plasticity_pending = SMOOTH_CYLINDER_PLASTICITY_PENDING_REASON.format(
                    stress=selected.correlated_critical_circumferential_stress_mpa,
                    limit=proportional_mpa,
                )

    capacity_status: Literal[
        "released",
        "released_unqualified_material",
        "released_pending_plasticity",
        "withheld_correlation_overlap",
        "withheld_applicability",
    ]
    reference_only_estimate = (
        not validity_violations
        and gate_status == "released"
        and data_qualification == "reference_only"
    )
    if reference_only_estimate:
        release_gate_violations.append(BUCKLING_REFERENCE_ONLY_REASON)
    if validity_violations:
        capacity_status = "withheld_applicability"
    elif plasticity_pending is not None:
        capacity_status = "released_pending_plasticity"
    elif reference_only_estimate:
        capacity_status = "released_unqualified_material"
    else:
        capacity_status = gate_status
    correlated_pressure: float | None = None
    correlated_stress: float | None = None
    if capacity_status_not_withheld(capacity_status) and selected is not None:
        if inelastic_pressure is not None:
            correlated_pressure = inelastic_pressure
            correlated_stress = inelastic_pressure * stress_per_pressure
        else:
            correlated_pressure = selected.correlated_critical_pressure_mpa
            correlated_stress = selected.correlated_critical_circumferential_stress_mpa
    margin = (
        correlated_pressure / p_mpa - 1.0
        if capacity_status in {"released", "released_unqualified_material"}
        and correlated_pressure is not None
        and p_mpa > 0.0
        else None
    )
    # Past its anchor the curve is extrapolated. A yield strength bounds that
    # through the material check; without one, the proof stress is the limit.
    corrected_stress_above_yield: str | None = None
    if inelastic_pressure is not None and correlated_stress is not None and curve is not None:
        if yield_mpa is not None and correlated_stress > yield_mpa:
            corrected_stress_above_yield = (
                SMOOTH_CYLINDER_CORRECTED_STRESS_ABOVE_YIELD_REASON.format(
                    stress=correlated_stress, limit=yield_mpa
                )
            )
        elif yield_mpa is None and correlated_stress > curve[1]:
            corrected_stress_above_yield = (
                SMOOTH_CYLINDER_CORRECTED_STRESS_ABOVE_PROOF_REASON.format(
                    stress=correlated_stress, limit=curve[1]
                )
            )
    working_stress = p_mpa * stress_per_pressure
    applicability_limit, applicability_basis, elastic_applicability = (
        _elastic_applicability_screen(working_stress, proportional_mpa, yield_mpa)
    )
    roark_pressure, roark_lobes = _roark_case20_probable_minimum(
        elastic_modulus_mpa=e_mpa,
        poisson_ratio=v,
        mean_radius_mm=r_mm,
        wall_thickness_mm=t_mm,
        unsupported_length_mm=length_mm,
    )
    if not math.isfinite(roark_pressure):
        raise ValueError("Roark case 20 probable-minimum pressure must be finite")
    boundary_assumptions = (
        "Simply supported ends: zero radial deflection and zero bending moment.",
        "Eqs. 20/22 use the source's continuous beta minimization with axial half-wave m=1.",
        "Eq. 27 long-cylinder capacity is the axial-invariant oval mode n=2.",
        "Unsupported length is the distance between the idealized circular end supports.",
        "No capacity increase from longitudinal or rotational end restraint is credited.",
    )
    notes = (
        *SMOOTH_CYLINDER_SCOPE_NOTES,
        *(
            (
                SMOOTH_CYLINDER_RING_BAY_STRESS_NOTE.format(
                    ratio=stress_per_pressure, nominal=radius_thickness
                ),
            )
            if stress_basis == "ring_stiffened_mid_bay_membrane_equivalent"
            else ()
        ),
        *release_gate_violations,
        *((plasticity_pending,) if plasticity_pending is not None else ()),
        *(
            (corrected_stress_above_yield,)
            if corrected_stress_above_yield is not None
            else ()
        ),
    )
    return SmoothCylinderBucklingResult(
        model_id=SMOOTH_CYLINDER_BUCKLING_MODEL_ID,
        model_version=SMOOTH_CYLINDER_BUCKLING_MODEL_VERSION,
        source_reference=SMOOTH_CYLINDER_BUCKLING_SOURCE,
        comparison_source_reference=SMOOTH_CYLINDER_ROARK_OVERLAP_SOURCE,
        load_case=load_case,
        boundary_condition="simply_supported",
        radius_convention="shell_mid_surface",
        regime=regime,
        capacity_status=capacity_status,
        source_equations=source_equations,
        external_pressure_mpa=p_mpa,
        shell_mid_surface_radius_mm=r_mm,
        wall_thickness_mm=t_mm,
        unsupported_length_mm=length_mm,
        shell_mid_surface_radius_over_thickness=radius_thickness,
        unsupported_length_over_radius=length_radius,
        elastic_modulus_mpa=e_mpa,
        poisson_ratio=v,
        yield_strength_mpa=yield_mpa,
        proportional_limit_mpa=proportional_mpa,
        buckling_data_qualification=data_qualification,
        ramberg_osgood_n=curve[0] if curve is not None else None,
        compressive_proof_stress_mpa=curve[1] if curve is not None else None,
        plasticity_factor=plasticity_factor,
        secant_modulus_at_critical_stress_mpa=secant_modulus,
        tangent_modulus_at_critical_stress_mpa=tangent_modulus,
        flexural_rigidity_n_mm=flexural_rigidity,
        curvature_parameter_z=z,
        geometry_mode_parameter=geometry_mode_parameter,
        line_load_sign_convention="positive_compression_magnitude",
        circumferential_line_load_n_per_mm=p_mpa * r_mm,
        axial_line_load_n_per_mm=(
            0.0 if load_case == "lateral_only" else p_mpa * r_mm / 2.0
        ),
        short_regime_gamma_z_boundary=SMOOTH_CYLINDER_SHORT_GAMMA_Z_LIMIT,
        moderate_gamma_z_lower_boundary=SMOOTH_CYLINDER_SHORT_GAMMA_Z_LIMIT,
        moderate_long_boundary_parameter=boundary,
        moderate_long_overlap_start_z=boundary / SMOOTH_CYLINDER_LONG_GAMMA,
        moderate_long_overlap_end_z=boundary / SMOOTH_CYLINDER_MODERATE_GAMMA,
        correlation_factor_gamma=(
            selected.correlation_factor_gamma if selected is not None else None
        ),
        sqrt_correlation_factor=(
            selected.sqrt_correlation_factor if selected is not None else None
        ),
        critical_buckling_coefficient=(
            selected.critical_buckling_coefficient
            * (plasticity_factor if plasticity_factor is not None else 1.0)
            if selected is not None
            else None
        ),
        critical_aspect_ratio_beta=(
            selected.critical_aspect_ratio_beta if selected is not None else None
        ),
        continuous_circumferential_wave_count=(
            selected.continuous_circumferential_wave_count
            if selected is not None
            else None
        ),
        circumferential_wave_count_n=(
            selected.circumferential_wave_count_n if selected is not None else None
        ),
        ideal_critical_pressure_mpa=(
            selected.ideal_critical_pressure_mpa if selected is not None else None
        ),
        correlated_critical_pressure_mpa=correlated_pressure,
        correlated_critical_circumferential_stress_mpa=correlated_stress,
        circumferential_stress_basis=stress_basis,
        circumferential_stress_per_unit_pressure=stress_per_pressure,
        working_circumferential_membrane_stress_mpa=working_stress,
        elastic_applicability_limit_mpa=applicability_limit,
        elastic_applicability_limit_basis=applicability_basis,
        elastic_applicability=elastic_applicability,
        margin=margin,
        roark_probable_minimum_factor=SMOOTH_CYLINDER_ROARK_PROBABLE_MINIMUM_FACTOR,
        roark_probable_minimum_pressure_mpa=roark_pressure,
        roark_probable_minimum_lobes_n=roark_lobes,
        candidates=candidates,
        validity_violations=tuple(validity_violations),
        release_gate_violations=tuple(release_gate_violations),
        boundary_assumptions=boundary_assumptions,
        notes=notes,
    )


def _ring_axisymmetric_stress(
    *,
    shell_mid_surface_radius_mm: float,
    wall_thickness_mm: float,
    ring_spacing_mm: float,
    ring_axial_width_mm: float,
    ring_radial_height_mm: float,
    ring_location: str,
    poisson_ratio: float,
) -> RingAxisymmetricStressResult:
    """Mid-bay shell and ring mean hoop stresses per unit pressure.

    The shell between two identical rings is a beam on an elastic foundation
    with zero slope at each ring face. Each ring, with the shell strip under
    it, deflects radially as a whole, so its hoop strain at radius r is
    w_ring / r. The caller passes valid geometry: a positive clear bay and a
    positive ring centroid radius.
    """
    r_mm = shell_mid_surface_radius_mm
    t_mm = wall_thickness_mm
    v = poisson_ratio
    clear_bay_mm = ring_spacing_mm - ring_axial_width_mm
    ring_sign = 1.0 if ring_location == "external" else -1.0
    centroid_radius_mm = r_mm + ring_sign * 0.5 * (t_mm + ring_radial_height_mm)
    # The ring's smallest radius carries its largest hoop strain w_ring / r:
    # the free edge of an internal ring, the base of an external one.
    innermost_radius_mm = (
        r_mm + 0.5 * t_mm
        if ring_location == "external"
        else r_mm - 0.5 * t_mm - ring_radial_height_mm
    )

    beta_per_mm = (3.0 * (1.0 - v * v)) ** 0.25 / math.sqrt(r_mm * t_mm)
    x = beta_per_mm * clear_bay_mm
    # N = (cosh x - cos x) / (sinh x + sin x) and
    # G = 2 [sinh(x/2) cos(x/2) + cosh(x/2) sin(x/2)] / (sinh x + sin x),
    # each numerator and the shared denominator multiplied by exp(-x) so that
    # long bays cannot overflow; expm1 keeps short bays accurate.
    decay = math.exp(-x)
    denominator = -0.5 * math.expm1(-2.0 * x) + decay * math.sin(x)
    n_function = (
        0.5 * math.expm1(-x) ** 2 + 2.0 * decay * math.sin(0.5 * x) ** 2
    ) / denominator
    g_function = (
        math.exp(-0.5 * x)
        * (-math.expm1(-x) * math.cos(0.5 * x) + (1.0 + decay) * math.sin(0.5 * x))
        / denominator
    )

    # DTMB 1639 Eq. (9) assigns A_r (R/R_c)^2 to an external ring and
    # A_r (R/R_c) to an internal one: in each case the smaller of the two
    # DTMB 1497 frame rigidities.
    exponent = 2 if ring_location == "external" else 1
    effective_area_mm2 = (
        ring_axial_width_mm * ring_radial_height_mm * (r_mm / centroid_radius_mm) ** exponent
    )
    # Shell acting with the ring: the strip under it plus N/beta on each side.
    shell_length_mm = ring_axial_width_mm + 2.0 * n_function / beta_per_mm
    gamma = effective_area_mm2 * (1.0 - 0.5 * v) / (
        effective_area_mm2 + shell_length_mm * t_mm
    )
    # The ring deflects (1 - gamma / (1 - nu/2)) times the free-shell deflection
    # p R^2 (1 - nu/2) / (E t), and its hoop stress at radius r is E w_ring / r;
    # the centroid radius gives the section's mean stress and the smallest
    # radius its largest.
    ring_deflection_share = 1.0 - 0.5 * v - gamma
    return RingAxisymmetricStressResult(
        source_reference=RING_SHELL_YIELD_SOURCE,
        clear_bay_mm=clear_bay_mm,
        clear_bay_parameter=x,
        n_function=n_function,
        g_function=g_function,
        effective_ring_area_mm2=effective_area_mm2,
        frame_parameter_gamma=gamma,
        midbay_shell_hoop_stress_per_unit_pressure=r_mm / t_mm * (1.0 - gamma * g_function),
        ring_hoop_stress_per_unit_pressure=(
            r_mm / t_mm * (r_mm / centroid_radius_mm) * ring_deflection_share
        ),
        ring_maximum_hoop_stress_radius_mm=innermost_radius_mm,
        ring_maximum_hoop_stress_per_unit_pressure=(
            r_mm / t_mm * (r_mm / innermost_radius_mm) * ring_deflection_share
        ),
    )


def _von_mises_plane(axial_mpa: float, hoop_mpa: float) -> float:
    return math.sqrt(axial_mpa * axial_mpa - axial_mpa * hoop_mpa + hoop_mpa * hoop_mpa)


def _ring_bay_inputs(
    shell_mid_surface_radius_mm: float,
    wall_thickness_mm: float,
    ring_spacing_mm: float,
    ring_faying_width_mm: float,
    ring_area_mm2: float,
    ring_centroid_radius_mm: float,
    elastic_modulus_mpa: float,
    poisson_ratio: float,
) -> tuple[float, float, float, float, float, float, float, float]:
    r_mm = _positive_finite(shell_mid_surface_radius_mm, "shell_mid_surface_radius_mm")
    t_mm = _positive_finite(wall_thickness_mm, "wall_thickness_mm")
    spacing_mm = _positive_finite(ring_spacing_mm, "ring_spacing_mm")
    width_mm = _positive_finite(ring_faying_width_mm, "ring_faying_width_mm")
    area_mm2 = _positive_finite(ring_area_mm2, "ring_area_mm2")
    centroid_mm = _positive_finite(ring_centroid_radius_mm, "ring_centroid_radius_mm")
    e_mpa = _positive_finite(elastic_modulus_mpa, "elastic_modulus_mpa")
    v = _validated_poisson_ratio(poisson_ratio)
    if width_mm >= spacing_mm:
        raise ValueError("ring_faying_width_mm must be less than ring_spacing_mm")
    if t_mm >= 2.0 * r_mm:
        raise ValueError("wall_thickness_mm must be less than the shell diameter")
    return r_mm, t_mm, spacing_mm, width_mm, area_mm2, centroid_mm, e_mpa, v


def _ring_bay_limit_pressure(r_mm: float, t_mm: float, e_mpa: float, v: float) -> float:
    """Pressure at which Renzi's gamma (Eq. 64) reaches 1 and the closed form ends."""
    alpha = (r_mm + 0.5 * t_mm) / r_mm
    rigidity = e_mpa * t_mm**3 / (12.0 * (1.0 - v * v))
    return 4.0 * math.sqrt(rigidity * e_mpa * t_mm) / (r_mm * r_mm * alpha * alpha)


def ring_bay_beam_column_stress(
    *,
    pressure_mpa: float,
    shell_mid_surface_radius_mm: float,
    wall_thickness_mm: float,
    ring_spacing_mm: float,
    ring_faying_width_mm: float,
    ring_area_mm2: float,
    ring_centroid_radius_mm: float,
    elastic_modulus_mpa: float,
    poisson_ratio: float,
    ring_stress_radius_mm: float,
) -> RingBeamColumnBayResult:
    """Stresses of a periodic bay between identical rings, with the beam-column term.

    Renzi (IHTR 2944, 2008) documents the Pulos-Salerno solution DAPS4 uses;
    this is its isotropic case. Eq. 43 takes the hoop load at the mean radius
    R and the axial load p R alpha^2 / 2 with alpha = R_o / R; Eq. 7 gives the
    effective ring area A_f (R / R_cg)^2, the bay parameter theta over the
    clear bay, and the frame parameter beta; Eqs. 49-62 give the mid-bay and
    frame stresses on both surfaces and Eq. 55 the ring's deflection, all
    through the functions F1-F6. The solution needs gamma < 1 (Eq. 64). The
    ring enters through its area, centroid radius, and faying width. Stresses
    are tension positive; von Mises is the plane-stress value DAPS4 prints,
    without the radial stress. The ring hoop stress is E w_ring / r at
    ``ring_stress_radius_mm``: the ring model passes the ring's smallest
    radius, where it is largest, and DAPS4 prints it at R.
    """
    p_mpa = _non_negative_pressure(pressure_mpa, "pressure_mpa")
    r_mm, t_mm, spacing_mm, width_mm, area_mm2, centroid_mm, e_mpa, v = _ring_bay_inputs(
        shell_mid_surface_radius_mm,
        wall_thickness_mm,
        ring_spacing_mm,
        ring_faying_width_mm,
        ring_area_mm2,
        ring_centroid_radius_mm,
        elastic_modulus_mpa,
        poisson_ratio,
    )
    stress_radius_mm = _positive_finite(ring_stress_radius_mm, "ring_stress_radius_mm")
    alpha = (r_mm + 0.5 * t_mm) / r_mm
    membrane = e_mpa * t_mm  # C_phi (1 - nu^2) for an isotropic wall
    rigidity = e_mpa * t_mm**3 / (12.0 * (1.0 - v * v))  # D_x
    effective_area = area_mm2 * (r_mm / centroid_mm) ** 2
    clear_bay = spacing_mm - width_mm
    theta = (membrane / (4.0 * rigidity * r_mm * r_mm)) ** 0.25 * clear_bay
    beta = (
        effective_area * (1.0 - 0.5 * v * alpha * alpha) / t_mm
        + 0.5 * width_mm * alpha * (v - v * alpha)
    )
    root = math.sqrt(rigidity * membrane)
    gamma = p_mpa * r_mm * r_mm * alpha * alpha / (4.0 * root)
    if not gamma < 1.0:
        raise ValueError("the periodic-bay closed form needs gamma < 1 (Renzi Eq. 64)")
    eta_1 = 0.5 * math.sqrt(1.0 - gamma)
    eta_2 = 0.5 * math.sqrt(1.0 + gamma)
    x = theta * eta_1
    y = theta * eta_2
    # cosh x and sinh x times exp(-x); Omega and each F scaled by exp(-2x), so a
    # long bay cannot overflow and expm1 keeps a short one accurate.
    decay = math.exp(-x)
    ch = 0.5 * (1.0 + decay * decay)
    sh = -0.5 * math.expm1(-2.0 * x)
    co, si = math.cos(y), math.sin(y)
    omega = ch * sh / eta_1 + decay * decay * co * si / eta_2
    f1 = 4.0 / theta * (ch * ch - decay * decay * co * co) / omega
    f2 = decay * (ch * si / eta_2 + sh * co / eta_1) / omega
    f3 = (decay * decay * co * si / eta_2 - ch * sh / eta_1) / omega
    f4 = decay * (ch * si / eta_2 - sh * co / eta_1) / omega
    # F2 cosh(x) cos(y) + F5 sinh(x) sin(y) at the frame (Eq. 46); the exp(-x)
    # in F2 and F5 cancels the growth of cosh and sinh.
    frame_shape = (
        (ch * si / eta_2 + sh * co / eta_1) * ch * co
        + (ch * si / eta_1 - sh * co / eta_2) * sh * si
    ) / omega
    delta = e_mpa * effective_area + membrane * (width_mm + clear_bay * f1)
    sigma_u = -p_mpa * r_mm / t_mm
    sigma_mf = sigma_u * beta * membrane / delta
    midbay_bending = 6.0 * sigma_u * beta * f4 * root / (t_mm * delta)
    frame_bending = 6.0 * sigma_mf * f3 * math.sqrt(rigidity / membrane) / t_mm
    axial = 0.5 * sigma_u * alpha * alpha
    free_deflection = -p_mpa * r_mm * r_mm / membrane * (1.0 - 0.5 * v * alpha * alpha)
    ring_deflection_scale = p_mpa * r_mm * r_mm * beta / delta

    def station(bending: float, hoop: float, deflection: float) -> RingBaySurfaceStress:
        return RingBaySurfaceStress(
            axial_outer_mpa=axial + bending,
            axial_inner_mpa=axial - bending,
            hoop_outer_mpa=hoop + v * bending,
            hoop_inner_mpa=hoop - v * bending,
            hoop_membrane_mpa=hoop,
            von_mises_outer_mpa=_von_mises_plane(axial + bending, hoop + v * bending),
            von_mises_inner_mpa=_von_mises_plane(axial - bending, hoop - v * bending),
            radial_deflection_mm=deflection,
        )

    midbay_hoop = sigma_u - sigma_mf * f2
    return RingBeamColumnBayResult(
        source_reference=RING_SHELL_BEAM_COLUMN_SOURCE,
        bay_parameter_theta=theta,
        pressure_parameter_gamma=gamma,
        midbay=station(
            midbay_bending,
            midbay_hoop,
            free_deflection + ring_deflection_scale * f2,
        ),
        frame=station(
            frame_bending,
            sigma_u - sigma_mf,
            free_deflection + ring_deflection_scale * frame_shape,
        ),
        midbay_von_mises_membrane_mpa=_von_mises_plane(axial, midbay_hoop),
        # Eq. 55 is E w_ring / R; the ring's hoop stress at radius r is E w_ring / r.
        ring_hoop_stress_mpa=(
            (-p_mpa * width_mm * (1.0 - 0.5 * v * alpha) + sigma_mf * t_mm * clear_bay * f1 / r_mm)
            * r_mm
            / (effective_area + width_mm * t_mm)
            * (r_mm / stress_radius_mm)
        ),
    )


def _yield_near_peak(
    stress: Callable[[float], float], strength: float, low: float, high: float,
) -> float | None:
    """Narrow a local maximum until we reach yield or the probes round together."""
    while True:
        third = (high - low) / 3.0
        left, right = low + third, high - third
        if not low < left < right < high:
            return None
        left_stress = stress(left)
        if left_stress >= strength:
            return left
        right_stress = stress(right)
        if right_stress >= strength:
            return right
        if left_stress < right_stress:
            low = left
        else:
            high = right


def _first_yield_bracket(
    stress: Callable[[float], float], strength: float, limit_mpa: float,
) -> tuple[float, float] | None:
    """Find a rising crossing, resolving local maxima in pressure order.

    A long bay can reach yield and unload between successive pressure samples.
    Refine each sampled maximum before moving on to a later crossing. The last
    interval can also contain a peak with no following sample.
    """
    step = limit_mpa * (1.0 - 1.0e-9) / RING_BAY_FIRST_YIELD_GRID_STEPS
    previous = 0.0
    rising = False
    for index in range(1, RING_BAY_FIRST_YIELD_GRID_STEPS + 1):
        pressure = index * step
        current = stress(pressure)
        if current >= strength:
            return (index - 1) * step, pressure
        if rising and current <= previous:
            start = (index - 2) * step
            upper = _yield_near_peak(stress, strength, start, pressure)
            if upper is not None:
                return start, upper
        rising = current > previous
        previous = current

    start = (RING_BAY_FIRST_YIELD_GRID_STEPS - 1) * step
    upper = _yield_near_peak(stress, strength, start, RING_BAY_FIRST_YIELD_GRID_STEPS * step)
    return (start, upper) if upper is not None else None


def ring_bay_axisymmetric_collapse(
    *,
    yield_strength_mpa: float,
    shell_mid_surface_radius_mm: float,
    wall_thickness_mm: float,
    ring_spacing_mm: float,
    ring_faying_width_mm: float,
    ring_area_mm2: float,
    ring_centroid_radius_mm: float,
    elastic_modulus_mpa: float,
    poisson_ratio: float,
) -> RingAxisymmetricCollapseResult:
    """Lunchick axisymmetric collapse of a periodic bay (Renzi IHTR 2944, Eqs. 65-66).

    P_y is the pressure at which the outer-surface von Mises stress at
    mid-bay, from ``ring_bay_beam_column_stress``, reaches the yield strength;
    the stresses are nonlinear in pressure through gamma, so it is solved by
    bisection. Lunchick's phi3, evaluated with the mid-bay stresses at P_y as
    DAPS4 does, carries the plastic reserve to three hinges: P_c = phi3 P_y.
    The derivation assumes the mid-bay bending adds compression at the outer
    surface, and phi3 >= 1 there; a long bay, beyond about theta = 7, reverses
    that bending and phi3 falls just below 1, which the result flags. The
    collapse pressure is withheld if no crossing is found below gamma = 1.
    """
    fy_mpa = _positive_finite(yield_strength_mpa, "yield_strength_mpa")
    r_mm, t_mm, spacing_mm, width_mm, area_mm2, centroid_mm, e_mpa, v = _ring_bay_inputs(
        shell_mid_surface_radius_mm,
        wall_thickness_mm,
        ring_spacing_mm,
        ring_faying_width_mm,
        ring_area_mm2,
        ring_centroid_radius_mm,
        elastic_modulus_mpa,
        poisson_ratio,
    )
    limit_mpa = _ring_bay_limit_pressure(r_mm, t_mm, e_mpa, v)

    def bay(pressure: float) -> RingBeamColumnBayResult:
        return ring_bay_beam_column_stress(
            pressure_mpa=pressure,
            shell_mid_surface_radius_mm=r_mm,
            wall_thickness_mm=t_mm,
            ring_spacing_mm=spacing_mm,
            ring_faying_width_mm=width_mm,
            ring_area_mm2=area_mm2,
            ring_centroid_radius_mm=centroid_mm,
            elastic_modulus_mpa=e_mpa,
            poisson_ratio=v,
            ring_stress_radius_mm=r_mm,  # the ring stress is not used here
        )

    bracket = _first_yield_bracket(
        lambda pressure: bay(pressure).midbay.von_mises_outer_mpa, fy_mpa, limit_mpa,
    )
    if bracket is None:
        return RingAxisymmetricCollapseResult(
            source_reference=RING_SHELL_COLLAPSE_SOURCE,
            status="withheld_beam_column_limit",
            beam_column_limit_pressure_mpa=limit_mpa,
            first_yield_pressure_mpa=None,
            outer_midbay_bending_compressive=None,
            plastic_reserve_factor_phi3=None,
            collapse_pressure_mpa=None,
        )
    lower, upper = bracket
    for _ in range(200):
        middle = lower + 0.5 * (upper - lower)
        if middle <= lower or middle >= upper:
            break
        if bay(middle).midbay.von_mises_outer_mpa < fy_mpa:
            lower = middle
        else:
            upper = middle
    first_yield = lower + 0.5 * (upper - lower)
    state = bay(first_yield)
    # Eq. 66 from the mid-bay stresses at first yield; B_x = B_phi / (nu r).
    # The membrane stress is the mean of the two surfaces.
    axial_membrane = 0.5 * (state.midbay.axial_outer_mpa + state.midbay.axial_inner_mpa)
    ratio = axial_membrane / state.midbay.hoop_membrane_mpa
    b_phi = (state.midbay.hoop_outer_mpa - state.midbay.hoop_membrane_mpa) / (
        6.0 * state.midbay.hoop_membrane_mpa
    )
    b_x = b_phi / (v * ratio)
    theta_1 = b_phi**2 - b_x * b_phi * ratio + b_x**2 * ratio**2
    theta_2 = b_phi - 0.5 * (b_phi + b_x) * ratio + b_x * ratio**2
    theta_4 = 1.0 - ratio + ratio**2
    phi_1, phi_2 = theta_1 / theta_4, theta_2 / theta_4
    phi_3 = math.sqrt(
        (1.0 + 36.0 * phi_1 + 12.0 * phi_2)
        / (1.0 + 8.0 * phi_1 + 4.0 * math.sqrt(4.0 * phi_1**2 + phi_2**2))
    )
    return RingAxisymmetricCollapseResult(
        source_reference=RING_SHELL_COLLAPSE_SOURCE,
        status="advisory",
        beam_column_limit_pressure_mpa=limit_mpa,
        first_yield_pressure_mpa=first_yield,
        outer_midbay_bending_compressive=(
            state.midbay.axial_outer_mpa < axial_membrane
        ),
        plastic_reserve_factor_phi3=phi_3,
        collapse_pressure_mpa=phi_3 * first_yield,
    )


def ring_stiffened_shell_external_pressure(
    *,
    external_pressure_mpa: float,
    shell_mid_surface_radius_mm: float,
    wall_thickness_mm: float,
    unsupported_length_mm: float,
    ring_spacing_mm: float,
    ring_axial_width_mm: float,
    ring_radial_height_mm: float,
    ring_location: Literal["internal", "external"],
    elastic_modulus_mpa: float,
    poisson_ratio: float,
    proportional_limit_mpa: float | None = None,
    yield_strength_mpa: float | None = None,
    ramberg_osgood_n: float | None = None,
    compressive_proof_stress_mpa: float | None = None,
    buckling_data_qualification: BucklingDataQualification = "qualified",
    max_mode_evaluations: int = RING_SHELL_DEFAULT_MAX_MODE_EVALUATIONS,
) -> RingShellResult:
    """Return the source-gated rectangular-ring external-pressure calculation.

    ``yield_strength_mpa`` is optional. It bounds the proportional limit as for
    the smooth cylinder, and it stands in as the elastic-applicability limit the
    global mode is screened against when no proportional limit is supplied. It
    also sets the shell and ring mean hoop yield pressures, which are reported
    beside the buckling pressures and do not enter their minimum. A complete
    compressive curve corrects only the smooth inter-ring bay model; the
    orthotropic global model remains elastic.
    """

    p_mpa = _non_negative_pressure(external_pressure_mpa)
    r_mm = _positive_finite(
        shell_mid_surface_radius_mm,
        "shell_mid_surface_radius_mm",
    )
    t_mm = _positive_finite(wall_thickness_mm, "wall_thickness_mm")
    length_mm = _positive_finite(unsupported_length_mm, "unsupported_length_mm")
    spacing_mm = _positive_finite(ring_spacing_mm, "ring_spacing_mm")
    width_mm = _positive_finite(ring_axial_width_mm, "ring_axial_width_mm")
    height_mm = _positive_finite(ring_radial_height_mm, "ring_radial_height_mm")
    e_mpa = _positive_finite(elastic_modulus_mpa, "elastic_modulus_mpa")
    yield_mpa = (
        _positive_finite(yield_strength_mpa, "yield_strength_mpa")
        if yield_strength_mpa is not None
        else None
    )
    proportional_mpa = (
        _positive_finite(proportional_limit_mpa, "proportional_limit_mpa")
        if proportional_limit_mpa is not None
        else None
    )
    if proportional_mpa is not None and yield_mpa is not None and proportional_mpa > yield_mpa:
        raise ValueError("proportional_limit_mpa must be <= yield_strength_mpa")
    data_qualification = _validated_buckling_data_qualification(
        buckling_data_qualification
    )
    v = _validated_poisson_ratio(poisson_ratio)
    if ring_location not in {"internal", "external"}:
        raise ValueError("ring_location must be internal or external")
    if (
        isinstance(max_mode_evaluations, bool)
        or not isinstance(max_mode_evaluations, int)
        or max_mode_evaluations < 1
    ):
        raise ValueError("max_mode_evaluations must be a positive integer")

    section = rectangular_ring_section_properties(
        axial_width_mm=width_mm,
        radial_height_mm=height_mm,
    )
    area_mm2 = float(section["ring_area_mm2"])
    centroid_mm = float(section["ring_centroid_from_shell_surface_mm"])
    inertia_mm4 = float(section["ring_centroidal_inertia_mm4"])
    torsional_constant_mm4 = float(section["ring_torsional_constant_mm4"])

    validity_violations: list[str] = []
    radius_ratio = _geometry_ratio(r_mm, t_mm, RING_SHELL_MIN_RADIUS_THICKNESS_RATIO)
    if radius_ratio <= RING_SHELL_MIN_RADIUS_THICKNESS_RATIO:
        validity_violations.append(
            "shell_mid_surface_radius_mm / wall_thickness_mm must be > 10 for the "
            "shared Roark thin-shell overlap gate; NASA states a thin-shell "
            "assumption but no lower t/r cutoff"
        )
    if width_mm >= spacing_mm:
        validity_violations.append(
            "ring_axial_width_mm must be less than ring_spacing_mm so adjacent physical "
            "rectangular rings do not overlap"
        )
    if spacing_mm > length_mm:
        validity_violations.append(
            "ring_spacing_mm must not exceed unsupported_length_mm so at least one ring "
            "bay fits between the supports; the smeared ring stiffness and the inter-ring "
            "check both read the spacing as a bay length inside that span"
        )
    shell_internal_radius_mm = r_mm - 0.5 * t_mm
    if ring_location == "internal" and height_mm >= shell_internal_radius_mm:
        validity_violations.append(
            "ring_radial_height_mm must be less than the shell internal radius "
            "shell_mid_surface_radius_mm - wall_thickness_mm / 2 so an internal "
            "rectangular ring preserves a positive clear bore"
        )

    ring_global_inputs: dict[str, Any] = dict(
        shell_mid_surface_radius_mm=r_mm,
        wall_thickness_mm=t_mm,
        unsupported_length_mm=length_mm,
        ring_spacing_mm=spacing_mm,
        ring_area_mm2=area_mm2,
        ring_centroid_from_shell_surface_mm=centroid_mm,
        ring_centroidal_inertia_mm4=inertia_mm4,
        ring_torsional_constant_mm4=torsional_constant_mm4,
        ring_location=ring_location,
        elastic_modulus_mpa=e_mpa,
        poisson_ratio=v,
        max_mode_evaluations=max_mode_evaluations,
    )
    without_torsion = _ring_stiffened_orthotropic_external_pressure_pcr(
        include_ring_torsion=False, **ring_global_inputs
    )
    with_torsion = _ring_stiffened_orthotropic_external_pressure_pcr(
        include_ring_torsion=True, **ring_global_inputs
    )
    axisymmetric: RingAxisymmetricStressResult | None = None
    shell_yield_pressure: float | None = None
    ring_yield_pressure: float | None = None
    ring_first_yield_pressure: float | None = None
    if not validity_violations:
        axisymmetric = _ring_axisymmetric_stress(
            shell_mid_surface_radius_mm=r_mm,
            wall_thickness_mm=t_mm,
            ring_spacing_mm=spacing_mm,
            ring_axial_width_mm=width_mm,
            ring_radial_height_mm=height_mm,
            ring_location=ring_location,
            poisson_ratio=v,
        )
        if yield_mpa is not None:
            shell_yield_pressure = (
                yield_mpa / axisymmetric.midbay_shell_hoop_stress_per_unit_pressure
            )
            ring_yield_pressure = yield_mpa / axisymmetric.ring_hoop_stress_per_unit_pressure
            ring_first_yield_pressure = (
                yield_mpa / axisymmetric.ring_maximum_hoop_stress_per_unit_pressure
            )
    beam_column_bay: RingBeamColumnBayResult | None = None
    collapse: RingAxisymmetricCollapseResult | None = None
    beam_column_limit: float | None = None
    bay_theta = math.nan
    if not validity_violations:
        bay_geometry = dict(
            shell_mid_surface_radius_mm=r_mm,
            wall_thickness_mm=t_mm,
            ring_spacing_mm=spacing_mm,
            ring_faying_width_mm=width_mm,
            ring_area_mm2=area_mm2,
            ring_centroid_radius_mm=r_mm + (
                1.0 if ring_location == "external" else -1.0
            ) * (0.5 * t_mm + centroid_mm),
            elastic_modulus_mpa=e_mpa,
            poisson_ratio=v,
        )
        beam_column_limit = _ring_bay_limit_pressure(r_mm, t_mm, e_mpa, v)
        bay_theta = (3.0 * (1.0 - v * v)) ** 0.25 * (spacing_mm - width_mm) / math.sqrt(r_mm * t_mm)
        if p_mpa < beam_column_limit:
            # The ring's smallest radius carries its largest hoop stress.
            beam_column_bay = ring_bay_beam_column_stress(
                pressure_mpa=p_mpa,
                ring_stress_radius_mm=(
                    r_mm + 0.5 * t_mm
                    if ring_location == "external"
                    else r_mm - 0.5 * t_mm - height_mm
                ),
                **bay_geometry,
            )
        if yield_mpa is not None:
            collapse = ring_bay_axisymmetric_collapse(
                yield_strength_mpa=yield_mpa, **bay_geometry
            )
    # NASA defines its plasticity factors at the circumferential stress of an
    # unstiffened shell, p*r/t, where the axial stress is half of it. Rings
    # relieve the bay's hoop stress but not its axial stress, so the bay's
    # material comparisons read its mid-bay membrane von Mises stress over
    # sqrt(3)/2, which is p*r/t without rings. An invalid record has no bay
    # solution and keeps p*r/t.
    bay_stress_per_pressure: float | None = None
    if axisymmetric is not None:
        hoop = axisymmetric.midbay_shell_hoop_stress_per_unit_pressure
        axial = 0.5 * r_mm / t_mm
        bay_stress_per_pressure = math.sqrt(
            axial * axial - axial * hoop + hoop * hoop
        ) / (0.5 * math.sqrt(3.0))
    inter_ring = smooth_cylinder_external_pressure_buckling(
        external_pressure_mpa=p_mpa,
        shell_mid_surface_radius_mm=r_mm,
        wall_thickness_mm=t_mm,
        unsupported_length_mm=spacing_mm,
        elastic_modulus_mpa=e_mpa,
        poisson_ratio=v,
        yield_strength_mpa=yield_mpa,
        proportional_limit_mpa=proportional_mpa,
        ramberg_osgood_n=ramberg_osgood_n,
        compressive_proof_stress_mpa=compressive_proof_stress_mpa,
        buckling_data_qualification=data_qualification,
        load_case="hydrostatic_closed_end",
        ring_stiffened_mid_bay_stress_per_unit_pressure=bay_stress_per_pressure,
    )

    capacity_status: Literal[
        "advisory",
        "withheld_invalid_applicability",
        "withheld_nonconvergence",
    ]
    if validity_violations:
        capacity_status = "withheld_invalid_applicability"
    elif not with_torsion.converged or not without_torsion.converged:
        capacity_status = "withheld_nonconvergence"
    else:
        capacity_status = "advisory"

    torsion_ideal_effect: float | None = None
    torsion_adjusted_effect: float | None = None
    torsion_relative_effect: float | None = None
    torsion_mode_change: bool | None = None
    if (
        without_torsion.ideal_critical_pressure_mpa is not None
        and with_torsion.ideal_critical_pressure_mpa is not None
        and without_torsion.adjusted_critical_pressure_mpa is not None
        and with_torsion.adjusted_critical_pressure_mpa is not None
    ):
        torsion_ideal_effect = (
            with_torsion.ideal_critical_pressure_mpa
            - without_torsion.ideal_critical_pressure_mpa
        )
        torsion_adjusted_effect = (
            with_torsion.adjusted_critical_pressure_mpa
            - without_torsion.adjusted_critical_pressure_mpa
        )
        torsion_relative_effect = (
            torsion_ideal_effect / without_torsion.ideal_critical_pressure_mpa
        )
        torsion_mode_change = (
            with_torsion.critical_axial_half_waves_m,
            with_torsion.critical_circumferential_lobes_n,
        ) != (
            without_torsion.critical_axial_half_waves_m,
            without_torsion.critical_circumferential_lobes_n,
        )

    # The global mode's counterpart of the smooth kernel's plasticity gate. NASA
    # gives plasticity factors for unstiffened cylinders only, so an over-limit
    # smeared-orthotropic capacity is labelled an elastic upper bound rather than
    # corrected or withheld; this model releases nothing either way.
    global_pressure = with_torsion.adjusted_critical_pressure_mpa
    global_stress = None if global_pressure is None else global_pressure * r_mm / t_mm
    applicability_limit, applicability_basis, global_applicability = (
        _elastic_applicability_screen(global_stress, proportional_mpa, yield_mpa)
    )
    global_plasticity_pending: str | None = None
    if global_applicability == "exceeded":
        if capacity_status == "advisory":
            global_plasticity_pending = RING_SHELL_GLOBAL_PLASTICITY_PENDING_REASON.format(
                stress=global_stress,
                basis=applicability_basis.replace("_", " "),
                limit=applicability_limit,
            )
        elif validity_violations:
            # The record is withheld on another gate, so the exceedance is one
            # more violation on the withheld record -- not a pending-validation
            # label on an advisory pressure this result does not publish. The
            # smooth kernel applies the same rule to its release gate.
            validity_violations.append(
                "the global Eq. 64/65 capacity implies a shell circumferential membrane "
                "stress above the supplied elastic applicability limit; NASA inelastic "
                "corrections are not implemented for the smeared orthotropic mode"
            )

    # Compare every available mode pressure and retain the selected mode's
    # material status. Modes outside the calculation are not represented.
    advisory_candidates: list[tuple[str, float, RingShellAdvisoryStatus]] = []
    if capacity_status == "advisory" and global_pressure is not None:
        advisory_candidates.append(
            (
                "global_eq64_with_eq91_ring_torsion",
                global_pressure,
                _ring_advisory_status(global_applicability, applicability_basis),
            )
        )
    inter_ring_pressure = inter_ring.correlated_critical_pressure_mpa
    inter_ring_status: RingShellAdvisoryStatus | None = None
    if inter_ring_pressure is not None:
        # A KeyError here is a new non-withheld status the advisory taxonomy
        # has not classified yet; fail loudly over mislabeling.
        inter_ring_status = RING_SHELL_ADVISORY_STATUS_BY_INTER_RING_STATUS[
            inter_ring.capacity_status
        ]
    elif proportional_mpa is None and ramberg_osgood_n is None:
        # The bay's own release gate withholds it without a proportional limit
        # or curve. It enters at its elastic pressure instead, screened like
        # the global mode, so the minimum never drops a buckling mode for want
        # of material data.
        bay_candidate = next(
            (item for item in inter_ring.candidates if item.regime == inter_ring.regime),
            None,
        )
        if bay_candidate is not None:
            inter_ring_pressure = bay_candidate.correlated_critical_pressure_mpa
            _, bay_basis, bay_applicability = _elastic_applicability_screen(
                bay_candidate.correlated_critical_circumferential_stress_mpa,
                proportional_mpa,
                yield_mpa,
            )
            inter_ring_status = _ring_advisory_status(bay_applicability, bay_basis)
    # A valid record whose bay still has no pressure forms no minimum. The
    # bay's NASA moderate/long overlap is the one gate that can leave it
    # without one here: every other bay withholding also invalidates the ring
    # record or is replaced by the elastic pressure above.
    governing_not_established: str | None = None
    if capacity_status == "advisory" and inter_ring_pressure is None:
        governing_not_established = RING_SHELL_GOVERNING_NOT_ESTABLISHED_REASON.format(
            status=inter_ring.capacity_status
        )
        advisory_candidates.clear()
    elif (
        capacity_status == "advisory"
        and inter_ring_pressure is not None
        and inter_ring_status is not None
    ):
        advisory_candidates.append(
            ("inter_ring_smooth_shell", inter_ring_pressure, inter_ring_status)
        )
    # Axisymmetric collapse, a yield-driven mode, competes with the buckling
    # modes as DAPS4's minimum over modes does.
    if (
        governing_not_established is None
        and capacity_status == "advisory"
        and collapse is not None
        and collapse.collapse_pressure_mpa is not None
    ):
        advisory_candidates.append(
            ("axisymmetric_collapse_lunchick", collapse.collapse_pressure_mpa, "advisory")
        )
    if advisory_candidates:
        advisory_mode, advisory_pressure, advisory_status = min(
            advisory_candidates, key=lambda item: item[1]
        )
        advisory_margin = advisory_pressure / p_mpa - 1.0 if p_mpa > 0.0 else None
    else:
        advisory_mode = None
        advisory_status = None
        advisory_pressure = None
        advisory_margin = None

    mode_dispositions = (
        RingModeDisposition(
            mode="global_ring_stiffened_shell_eq64_eq91",
            disposition="implemented_advisory",
            source_reference=RING_SHELL_SOURCE,
            basis=(
                "NASA Eq. 64/65 with Eqs. 82-91 ring stiffnesses and Eq. 91 ring torsion."
            ),
        ),
        RingModeDisposition(
            mode="axisymmetric_hydrostatic_buckling",
            disposition="not_implemented",
            source_reference="NASA TN D-3647, pp. 6-7; NASA/SP-8007-2020/REV 2 Eqs. 64-65",
            basis=(
                "The n=0 branch driven by axial end compression is outside the n >= 2 "
                "search; NASA TN D-3647 shows it can govern when the axial wavelength "
                "approaches the ring spacing."
            ),
        ),
        RingModeDisposition(
            mode="axisymmetric_collapse",
            disposition="implemented_advisory",
            source_reference=RING_SHELL_COLLAPSE_SOURCE,
            basis=(
                "Lunchick's plastic reserve on first yield at the outer surface at mid-bay, from "
                "the Pulos-Salerno beam-column periodic bay; needs a yield strength and "
                "gamma < 1 at first yield. Perfect shell, elastic-perfectly plastic material, "
                "identical rings; imperfections and end bays are not included."
            ),
        ),
        RingModeDisposition(
            mode="physical_end_restraint",
            disposition="external_blocker",
            source_reference=(
                "DTMB Report 1324, Figs. 3 and 6 and Tables 1-2, pp. 5-10; NASA/SP-8007-2020/"
                "REV 2, pp. 28 and 36"
            ),
            basis=(
                "The equation uses ideal simple supports with freely warping ends. "
                "Actual closure stiffness, contact, and shell continuing beyond a support "
                "are not inputs to this calculation; no additional restraint is credited."
            ),
        ),
        RingModeDisposition(
            mode="inter_ring_shell_buckling",
            disposition="implemented_advisory",
            source_reference=SMOOTH_CYLINDER_BUCKLING_SOURCE,
            basis=(
                "The source-gated smooth-shell method is evaluated over ring center-to-center "
                "spacing with ideal simply supported circular lines, and on a valid record its "
                "material stress is the periodic bay's mid-bay membrane stress; its own "
                f"capacity_status is {inter_ring.capacity_status}."
            ),
        ),
        RingModeDisposition(
            mode="long_cylinder_global_eq66_transition",
            disposition="external_blocker",
            source_reference="NASA/SP-8007-2020/REV 2 Eq. 66, p. 37",
            basis=(
                "NASA says Eq. 66 replaces Eq. 64 for long cylinders but supplies no numeric "
                "transition criterion; the calculation therefore does not claim all-length coverage."
            ),
        ),
        RingModeDisposition(
            mode="separate_frame_inertia_rule",
            disposition="not_applicable",
            source_reference="NASA/SP-8007-2020/REV 2 Eq. 90, p. 42",
            basis=(
                "The selected NASA basis uses the physical ring's centroidal I_r plus z_r^2 A_r "
                "directly in global stiffness and does not prescribe a separate minimum-inertia rule."
            ),
        ),
        RingModeDisposition(
            mode="web_and_flange_local_slenderness",
            disposition="not_applicable",
            source_reference=RING_SHELL_SECTION_SOURCE,
            basis="The only supported ring is a solid rectangle; it has no separate web or flange.",
        ),
        RingModeDisposition(
            mode="classification_inter_stiffener_strength",
            disposition="not_applicable",
            source_reference="classification-society rules, no edition retained",
            basis=(
                "No classification-society route is retained because no exact edition, clause, "
                "equation, and applicability basis was established."
            ),
        ),
        RingModeDisposition(
            mode="ring_material_strength_and_crippling",
            disposition="external_blocker",
            source_reference="NASA/SP-8007-2020/REV 2, orthotropic-cylinder scope, p. 34",
            basis=(
                "Ring mean hoop yield is reported as ring_yield_pressure_mpa. NASA also requires "
                "stiffener crippling to be investigated; a source-verified criterion and "
                "attachment restraint are not available for the current geometry."
            ),
        ),
        RingModeDisposition(
            mode="frame_tripping_or_out_of_plane_rolling",
            disposition="external_blocker",
            source_reference="NASA/SP-8007-2020/REV 2, ring-frame guidance, p. 58",
            basis="Discrete nonlinear shell/frame analysis or test evidence is required.",
        ),
        RingModeDisposition(
            mode="attachment_weld_and_fabrication_effects",
            disposition="external_blocker",
            source_reference="NASA/SP-8007-2020/REV 2, joints and discontinuities, p. 57",
            basis=(
                "The request has no weld profile, heat-affected-zone properties, residual "
                "stress, or fabrication-tolerance inputs."
            ),
        ),
        RingModeDisposition(
            mode="local_global_interaction",
            disposition="external_blocker",
            source_reference="NASA/SP-8007-2020/REV 2, smeared-stiffener limitations, pp. 44 and 58",
            basis="NASA directs detailed nonlinear analysis or tests for interaction effects.",
        ),
    )
    notes = (
        RING_SHELL_ADJUSTED_VALUE_NOTE,
        "Each buckling pressure is labelled by comparing its shell circumferential membrane "
        "stress with the proportional limit: on a valid record, the periodic bay's mid-bay "
        "membrane stress for the inter-ring bay, and nominal p*r/t for the global mode. With only a "
        "yield strength, a "
        "pressure is an elastic upper bound when that stress exceeds yield and undetermined "
        "otherwise.",
        RING_SHELL_PARTIAL_SCOPE_REASON,
        GENERAL_INSTABILITY_SMEARED_NOTE,
        *((RING_SHELL_YIELD_NOTE,) if shell_yield_pressure is not None else ()),
        *((BUCKLING_REFERENCE_ONLY_REASON,) if data_qualification == "reference_only" else ()),
        *((global_plasticity_pending,) if global_plasticity_pending is not None else ()),
        *(
            (
                RING_SHELL_AXIAL_HALF_WAVE_BINDING_NOTE.format(
                    spacings=with_torsion.critical_half_wave_over_ring_spacing
                ),
            )
            if with_torsion.axial_half_wave_limit_binding
            else ()
        ),
        *(
            (RING_SHELL_COLLAPSE_NOTE,)
            if collapse is not None and collapse.collapse_pressure_mpa is not None
            else ()
        ),
        *(
            (RING_SHELL_COLLAPSE_THETA_NOTE.format(theta=bay_theta),)
            if collapse is not None
            and collapse.collapse_pressure_mpa is not None
            and not 1.0 <= bay_theta <= 2.5
            else ()
        ),
        *(
            (RING_SHELL_COLLAPSE_REVERSED_BENDING_NOTE,)
            if collapse is not None and collapse.outer_midbay_bending_compressive is False
            else ()
        ),
        *(
            (RING_SHELL_BEAM_COLUMN_LIMIT_NOTE.format(limit=beam_column_limit),)
            if beam_column_limit is not None and beam_column_bay is None
            else ()
        ),
        *((governing_not_established,) if governing_not_established is not None else ()),
    )
    return RingShellResult(
        model_id=RING_SHELL_MODEL_ID,
        model_version=RING_SHELL_MODEL_VERSION,
        source_reference=RING_SHELL_SOURCE,
        section_source_reference=RING_SHELL_SECTION_SOURCE,
        benchmark_source_reference=RING_SHELL_BENCHMARK_SOURCE,
        capacity_status=capacity_status,
        load_case="hydrostatic_closed_end",
        boundary_condition="simply_supported",
        boundary_assumptions=RING_SHELL_BOUNDARY_ASSUMPTIONS,
        radius_convention="shell_mid_surface",
        external_pressure_mpa=p_mpa,
        shell_mid_surface_radius_mm=r_mm,
        wall_thickness_mm=t_mm,
        unsupported_length_mm=length_mm,
        ring_spacing_mm=spacing_mm,
        ring_location=ring_location,
        elastic_modulus_mpa=e_mpa,
        poisson_ratio=v,
        yield_strength_mpa=yield_mpa,
        proportional_limit_mpa=proportional_mpa,
        buckling_data_qualification=data_qualification,
        ring_section_type="solid_rectangle",
        ring_axial_width_mm=width_mm,
        ring_radial_height_mm=height_mm,
        ring_area_mm2=area_mm2,
        ring_centroid_from_shell_surface_mm=centroid_mm,
        ring_centroidal_inertia_mm4=inertia_mm4,
        ring_torsional_constant_mm4=torsional_constant_mm4,
        ring_eccentricity_from_shell_mid_surface_mm=(
            without_torsion.ring_eccentricity_from_shell_mid_surface_mm
        ),
        global_without_ring_torsion=without_torsion,
        global_with_ring_torsion=with_torsion,
        torsion_ideal_pressure_effect_mpa=torsion_ideal_effect,
        torsion_adjusted_pressure_effect_mpa=torsion_adjusted_effect,
        torsion_relative_pressure_effect=torsion_relative_effect,
        torsion_changes_governing_mode=torsion_mode_change,
        global_critical_circumferential_membrane_stress_mpa=global_stress,
        elastic_applicability_limit_mpa=applicability_limit,
        elastic_applicability_limit_basis=applicability_basis,
        global_elastic_applicability=global_applicability,
        inter_ring_shell_buckling=inter_ring,
        axisymmetric_stress=axisymmetric,
        shell_yield_between_rings_pressure_mpa=shell_yield_pressure,
        ring_yield_pressure_mpa=ring_yield_pressure,
        ring_first_yield_pressure_mpa=ring_first_yield_pressure,
        beam_column_bay=beam_column_bay,
        axisymmetric_collapse=collapse,
        advisory_candidate_modes=tuple(mode for mode, _, _ in advisory_candidates),
        advisory_governing_mode=advisory_mode,
        advisory_governing_status=advisory_status,
        advisory_governing_pressure_mpa=advisory_pressure,
        advisory_margin=advisory_margin,
        validity_violations=tuple(validity_violations),
        mode_dispositions=mode_dispositions,
        notes=notes,
    )
