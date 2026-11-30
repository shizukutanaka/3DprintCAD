"""Simulation-based design assistance with FEA integration."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Optional, Tuple, Dict, Any, Union
import numpy as np
import trimesh
from enum import Enum
import logging
import time


class AnalysisType(Enum):
    """Types of structural analysis."""
    STATIC = "static"              # Static structural analysis
    MODAL = "modal"               # Modal analysis (natural frequencies)
    THERMAL = "thermal"           # Thermal analysis
    BUCKLING = "buckling"         # Buckling analysis
    FATIGUE = "fatigue"           # Fatigue analysis
    DYNAMIC = "dynamic"           # Dynamic analysis


class MaterialModel(Enum):
    """Material constitutive models."""
    LINEAR_ELASTIC = "linear_elastic"
    NONLINEAR_ELASTIC = "nonlinear_elastic"
    PLASTIC = "plastic"
    VISCOELASTIC = "viscoelastic"
    HYPERELASTIC = "hyperelastic"


@dataclass
class MaterialProperties:
    """Material properties for analysis."""

    name: str
    density: float  # kg/m³
    youngs_modulus: float  # Pa
    poisson_ratio: float
    yield_strength: Optional[float] = None  # Pa
    ultimate_strength: Optional[float] = None  # Pa
    thermal_expansion: float = 1e-5  # 1/K
    thermal_conductivity: float = 0.0  # W/(m·K)
    specific_heat: float = 0.0  # J/(kg·K)

    @classmethod
    def common_materials(cls) -> Dict[str, 'MaterialProperties']:
        """Get common engineering materials."""
        return {
            "steel": cls(
                name="Steel",
                density=7850,
                youngs_modulus=200e9,
                poisson_ratio=0.3,
                yield_strength=250e6,
                ultimate_strength=400e6,
                thermal_expansion=1.2e-5,
                thermal_conductivity=50.0,
                specific_heat=470.0
            ),
            "aluminum": cls(
                name="Aluminum",
                density=2700,
                youngs_modulus=70e9,
                poisson_ratio=0.33,
                yield_strength=100e6,
                ultimate_strength=200e6,
                thermal_expansion=2.3e-5,
                thermal_conductivity=237.0,
                specific_heat=897.0
            ),
            "pla": cls(
                name="PLA",
                density=1250,
                youngs_modulus=3.5e9,
                poisson_ratio=0.35,
                yield_strength=50e6,
                ultimate_strength=70e6,
                thermal_expansion=5e-5,
                thermal_conductivity=0.13,
                specific_heat=1800.0
            ),
            "abs": cls(
                name="ABS",
                density=1050,
                youngs_modulus=2.2e9,
                poisson_ratio=0.35,
                yield_strength=40e6,
                ultimate_strength=60e6,
                thermal_expansion=7e-5,
                thermal_conductivity=0.25,
                specific_heat=1500.0
            ),
            "petg": cls(
                name="PETG",
                density=1270,
                youngs_modulus=2.1e9,
                poisson_ratio=0.38,
                yield_strength=50e6,
                ultimate_strength=53e6,
                thermal_expansion=6.8e-5,
                thermal_conductivity=0.20,
                specific_heat=1200.0
            ),
            "nylon": cls(
                name="Nylon (PA12)",
                density=1010,
                youngs_modulus=1.7e9,
                poisson_ratio=0.40,
                yield_strength=48e6,
                ultimate_strength=70e6,
                thermal_expansion=8.5e-5,
                thermal_conductivity=0.24,
                specific_heat=1700.0
            ),
            "tpu": cls(
                name="TPU (95A)",
                density=1210,
                youngs_modulus=0.06e9,
                poisson_ratio=0.45,
                yield_strength=15e6,
                ultimate_strength=35e6,
                thermal_expansion=1.5e-4,
                thermal_conductivity=0.19,
                specific_heat=1500.0
            ),
            "resin": cls(
                name="Standard Resin",
                density=1150,
                youngs_modulus=2.4e9,
                poisson_ratio=0.36,
                yield_strength=45e6,
                ultimate_strength=60e6,
                thermal_expansion=6e-5,
                thermal_conductivity=0.20,
                specific_heat=1400.0
            )
        }


@dataclass
class LoadCondition:
    """Load condition for analysis."""

    load_type: str  # "force", "pressure", "gravity", "thermal", "displacement"
    magnitude: Union[float, np.ndarray]
    direction: Optional[np.ndarray] = None
    location: Optional[np.ndarray] = None  # Point of application
    distribution: str = "uniform"  # "uniform", "linear", "custom"


@dataclass
class BoundaryCondition:
    """Boundary condition for analysis."""

    condition_type: str  # "fixed", "roller", "pinned", "symmetry"
    location: np.ndarray
    constraints: List[str]  # ["ux", "uy", "uz", "rx", "ry", "rz"]


@dataclass
class AnalysisResult:
    """Result of structural analysis."""

    analysis_type: AnalysisType
    displacements: np.ndarray
    stresses: np.ndarray
    strains: np.ndarray
    reaction_forces: np.ndarray
    natural_frequencies: Optional[np.ndarray] = None
    mode_shapes: Optional[np.ndarray] = None
    temperatures: Optional[np.ndarray] = None
    safety_factors: Optional[np.ndarray] = None
    converged: bool = True
    iterations: int = 0
    error_estimate: float = 0.0
    mesh_quality: float = 1.0
    nodes: Optional[np.ndarray] = None
    elements: Optional[List[np.ndarray]] = None


@dataclass
class DesignRecommendation:
    """Design improvement recommendation based on analysis."""

    issue_type: str  # "stress", "displacement", "stability", "fatigue"
    severity: str   # "low", "medium", "high", "critical"
    location: np.ndarray
    description: str
    suggested_fix: str
    quantitative_impact: Optional[Dict[str, float]] = None


class SimulationBasedDesigner:
    """Simulation-based design assistance with FEA integration."""

    def __init__(self):
        self.logger = logging.getLogger(__name__)
        self.materials = MaterialProperties.common_materials()

    def analyze_design(self, mesh: trimesh.Trimesh,
                      material: MaterialProperties,
                      loads: List[LoadCondition],
                      boundaries: List[BoundaryCondition],
                      analysis_type: AnalysisType = AnalysisType.STATIC,
                      length_unit_scale: float = 1e-3) -> AnalysisResult:
        """Perform structural analysis on a design.

        Mesh coordinates, load locations, and boundary locations are interpreted in
        millimeters by default (`length_unit_scale=1e-3`) and converted to SI meters
        before assembling stiffness/mass matrices and computing stress/strain so that
        outputs are in SI units (meters for displacement, Pascals for stress).
        """

        try:
            # Discretize mesh for analysis (in mesh coordinates, typically mm)
            elements, nodes = self._create_analysis_mesh(mesh)

            # Convert nodal coordinates to SI meters for constitutive & strain math
            nodes_si = nodes * float(length_unit_scale)

            # Assemble system matrices in SI units (N/m, kg)
            K, M = self._assemble_matrices(elements, nodes_si, material)

            # Apply boundary conditions & loads (matching locations in mesh coordinates)
            K_reduced, M_reduced, load_vector = self._apply_boundary_conditions(
                K, M, loads, boundaries, nodes,
                elements=elements,
                length_unit_scale=float(length_unit_scale),
            )

            # Solve system
            if analysis_type == AnalysisType.STATIC:
                result = self._solve_static_analysis(K_reduced, load_vector)
            elif analysis_type == AnalysisType.MODAL:
                result = self._solve_modal_analysis(K_reduced, M_reduced)
            elif analysis_type == AnalysisType.THERMAL:
                result = self._solve_thermal_analysis(K_reduced, load_vector)
            else:
                # Default to static analysis
                result = self._solve_static_analysis(K_reduced, load_vector)

            # Calculate derived quantities in SI units (Pa, dimensionless strain)
            result.stresses = self._calculate_stresses(result.displacements, elements, nodes_si, material)
            result.strains = self._calculate_strains(result.displacements, elements, nodes_si)
            result.safety_factors = self._calculate_safety_factors(result.stresses, material)
            result.nodes = nodes
            result.elements = elements

            return result

        except Exception as e:
            self.logger.error(f"Analysis failed: {e}")
            # Return empty result
            return AnalysisResult(
                analysis_type=analysis_type,
                displacements=np.array([]),
                stresses=np.array([]),
                strains=np.array([]),
                reaction_forces=np.array([]),
                converged=False
            )

    def generate_recommendations(self, analysis_result: AnalysisResult,
                               material: MaterialProperties,
                               mesh: trimesh.Trimesh) -> List[DesignRecommendation]:
        """Generate design improvement recommendations based on analysis."""

        recommendations = []

        try:
            # Analyze stress concentrations
            stress_recommendations = self._analyze_stress_concentrations(
                analysis_result, material, mesh
            )
            recommendations.extend(stress_recommendations)

            # Analyze displacement issues
            displacement_recommendations = self._analyze_displacements(
                analysis_result, mesh
            )
            recommendations.extend(displacement_recommendations)

            # Analyze stability (if buckling analysis available)
            if analysis_result.natural_frequencies is not None:
                stability_recommendations = self._analyze_stability(
                    analysis_result, material
                )
                recommendations.extend(stability_recommendations)

            # Analyze fatigue (simplified)
            fatigue_recommendations = self._analyze_fatigue(
                analysis_result, material
            )
            recommendations.extend(fatigue_recommendations)

            # Sort by severity
            severity_order = {"critical": 4, "high": 3, "medium": 2, "low": 1}
            recommendations.sort(key=lambda x: severity_order.get(x.severity, 0), reverse=True)

        except Exception as e:
            self.logger.error(f"Recommendation generation failed: {e}")

        return recommendations

    def optimize_design(self, mesh: trimesh.Trimesh,
                       material: MaterialProperties,
                       loads: List[LoadCondition],
                       boundaries: List[BoundaryCondition],
                       optimization_target: str = "weight") -> Dict[str, Any]:
        """Optimize design based on analysis results."""

        optimization_result = {
            "original_mesh": mesh,
            "optimized_mesh": mesh,  # Placeholder
            "improvement_metrics": {},
            "iterations": 0,
            "converged": False
        }

        try:
            # Run initial analysis
            initial_analysis = self.analyze_design(mesh, material, loads, boundaries)

            if not initial_analysis.converged:
                return optimization_result

            # Simple optimization: reduce material where stress is low
            # In practice, this would be much more sophisticated

            # Calculate stress-based density distribution
            avg_stress = np.mean(np.abs(initial_analysis.stresses))
            stress_ratio = np.abs(initial_analysis.stresses) / (avg_stress + 1e-6)

            # Areas with low stress can be reduced
            reduction_factor = np.clip(1.0 - stress_ratio * 0.3, 0.1, 1.0)

            # Apply optimization (simplified)
            # In practice, this would modify the mesh topology

            optimization_result.update({
                "improvement_metrics": {
                    "weight_reduction": np.mean(1.0 - reduction_factor) * 100,
                    "max_stress_change": 0.0,  # Would calculate actual change
                    "stiffness_change": 0.0
                },
                "iterations": 1,
                "converged": True
            })

        except Exception as e:
            self.logger.error(f"Design optimization failed: {e}")

        return optimization_result

    def _create_analysis_mesh(self, mesh: trimesh.Trimesh) -> Tuple[List[np.ndarray], np.ndarray]:
        """Create analysis-suitable mesh (tetrahedral elements)."""

        # For simplicity, convert to tetrahedral mesh
        # In practice, you'd use proper meshing algorithms

        try:
            # Use trimesh's tetrahedralization if available
            if hasattr(mesh, 'tetrahedralize'):
                tetrahedral_mesh = mesh.tetrahedralize()
                # Extract tetrahedral elements
                elements = []
                if hasattr(tetrahedral_mesh, 'tetrahedra'):
                    elements = tetrahedral_mesh.tetrahedra.tolist()

                nodes = tetrahedral_mesh.vertices

                return elements, nodes
            else:
                # Fallback: create simple tetrahedral mesh
                return self._create_simple_tetrahedral_mesh(mesh)

        except Exception as e:
            self.logger.warning(f"Tetrahedralization failed, using simplified mesh: {e}")
            return self._create_simple_tetrahedral_mesh(mesh)

    def _create_simple_tetrahedral_mesh(self, mesh: trimesh.Trimesh) -> Tuple[List[np.ndarray], np.ndarray]:
        """Create simplified tetrahedral mesh for analysis."""

        # Very simplified tetrahedral mesh generation
        bounds = mesh.bounds
        n_divisions = 5

        # Create structured grid
        x = np.linspace(bounds[0][0], bounds[1][0], n_divisions)
        y = np.linspace(bounds[0][1], bounds[1][1], n_divisions)
        z = np.linspace(bounds[0][2], bounds[1][2], n_divisions)

        nodes = []
        for i in x:
            for j in y:
                for k in z:
                    nodes.append([i, j, k])

        nodes = np.array(nodes)

        # Create 5-tetrahedron decomposition per voxel cell so every grid node is connected
        elements = []
        n2 = n_divisions * n_divisions
        for i in range(n_divisions - 1):
            for j in range(n_divisions - 1):
                for k in range(n_divisions - 1):
                    v000 = i * n2 + j * n_divisions + k
                    v001 = v000 + 1
                    v010 = v000 + n_divisions
                    v011 = v010 + 1
                    v100 = v000 + n2
                    v101 = v100 + 1
                    v110 = v100 + n_divisions
                    v111 = v110 + 1

                    if (i + j + k) % 2 == 0:
                        elements.extend([
                            [v000, v100, v110, v101],
                            [v000, v110, v010, v011],
                            [v000, v001, v101, v011],
                            [v111, v110, v101, v011],
                            [v000, v110, v101, v011],
                        ])
                    else:
                        elements.extend([
                            [v100, v000, v010, v001],
                            [v100, v010, v110, v111],
                            [v100, v101, v001, v111],
                            [v011, v010, v001, v111],
                            [v100, v010, v001, v111],
                        ])

        return elements, nodes

    def _assemble_matrices(self, elements: List[np.ndarray], nodes: np.ndarray,
                          material: MaterialProperties) -> Tuple[np.ndarray, np.ndarray]:
        """Assemble stiffness and mass matrices."""

        n_nodes = len(nodes)
        n_dof = n_nodes * 3

        # Initialize matrices
        K = np.zeros((n_dof, n_dof))  # Stiffness matrix
        M = np.zeros((n_dof, n_dof))  # Mass matrix

        for element in elements:
            if len(element) >= 4:  # Tetrahedral element
                element_nodes = nodes[element[:4]]
                K_element, M_element = self._calculate_element_matrices(element_nodes, material)

                # Assemble into global matrices
                for i in range(12):  # 4 nodes * 3 DOF
                    for j in range(12):
                        global_i = element[i // 3] * 3 + (i % 3)
                        global_j = element[j // 3] * 3 + (j % 3)

                        K[global_i, global_j] += K_element[i, j]
                        M[global_i, global_j] += M_element[i, j]

        return K, M

    def _calculate_element_matrices(self, element_nodes: np.ndarray,
                                  material: MaterialProperties) -> Tuple[np.ndarray, np.ndarray]:
        """Calculate element stiffness and mass matrices for tetrahedral element."""

        # Simplified tetrahedral element formulation
        # In practice, this would use proper finite element theory

        # Volume calculation
        v1, v2, v3, v4 = element_nodes
        volume = abs(np.dot(v4 - v1, np.cross(v2 - v1, v3 - v1))) / 6.0

        if volume < 1e-18:
            return np.zeros((12, 12)), np.zeros((12, 12))

        # Material matrix (3D isotropic)
        C = self._compute_material_matrix(material)
        B = self._compute_tet4_b_matrix(element_nodes)
        if B is None:
            return np.zeros((12, 12)), np.zeros((12, 12))

        K_element = volume * (B.T @ C @ B)

        # Mass matrix (lumped)
        density = material.density
        M_element = np.eye(12) * (density * volume / 4.0)  # Lumped mass

        return K_element, M_element

    @staticmethod
    def _compute_material_matrix(material: MaterialProperties) -> np.ndarray:
        """Return 6x6 isotropic linear-elastic constitutive matrix."""
        E = material.youngs_modulus
        nu = material.poisson_ratio
        return (E / ((1 + nu) * (1 - 2 * nu))) * np.array([
            [1 - nu, nu, nu, 0, 0, 0],
            [nu, 1 - nu, nu, 0, 0, 0],
            [nu, nu, 1 - nu, 0, 0, 0],
            [0, 0, 0, (1 - 2 * nu) / 2, 0, 0],
            [0, 0, 0, 0, (1 - 2 * nu) / 2, 0],
            [0, 0, 0, 0, 0, (1 - 2 * nu) / 2],
        ])

    @staticmethod
    def _compute_tet4_b_matrix(element_nodes: np.ndarray) -> Optional[np.ndarray]:
        """Compute 6x12 linear tetrahedral (TET4) strain-displacement matrix."""
        coords = np.column_stack([np.ones(4), element_nodes])
        try:
            inv_coords = np.linalg.inv(coords)
        except np.linalg.LinAlgError:
            return None

        B = np.zeros((6, 12))
        for a in range(4):
            bx, by, bz = inv_coords[1, a], inv_coords[2, a], inv_coords[3, a]
            col = 3 * a
            B[0, col] = bx
            B[1, col + 1] = by
            B[2, col + 2] = bz
            B[3, col] = by
            B[3, col + 1] = bx
            B[4, col + 1] = bz
            B[4, col + 2] = by
            B[5, col] = bz
            B[5, col + 2] = bx
        return B

    def _apply_boundary_conditions(self, K: np.ndarray, M: np.ndarray,
                                 loads: List[LoadCondition],
                                 boundaries: List[BoundaryCondition],
                                 nodes: np.ndarray,
                                 elements: Optional[List[np.ndarray]] = None,
                                 length_unit_scale: float = 1e-3) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
        """Apply boundary conditions and loads."""

        n_dof = K.shape[0]
        load_vector = np.zeros(n_dof)

        # Apply loads
        for load in loads:
            if load.load_type == "force" and load.location is not None:
                # Find closest node
                distances = np.linalg.norm(nodes - load.location, axis=1)
                node_idx = np.argmin(distances)

                if load.direction is not None:
                    # Apply force in specified direction
                    for i, component in enumerate(load.direction):
                        if component != 0:
                            dof_idx = node_idx * 3 + i
                            load_vector[dof_idx] += load.magnitude * component
                else:
                    # Apply force in z-direction by default
                    load_vector[node_idx * 3 + 2] += load.magnitude
            elif load.load_type == "pressure" and load.location is not None:
                # Consistent FEM surface traction: integrate pressure (Pa) over all
                # tetrahedral boundary triangles lying on the loaded plane (A_tri / 3 per vertex).
                direction = (
                    np.asarray(load.direction, dtype=float)
                    if load.direction is not None
                    else np.array([0.0, 0.0, -1.0])
                )
                norm = float(np.linalg.norm(direction))
                if norm > 0:
                    direction = direction / norm
                axis = int(np.argmax(np.abs(direction)))
                loc = np.asarray(load.location, dtype=float)
                axis_span = float(np.ptp(nodes[:, axis]))
                tol = max(axis_span * 1e-4, 1e-6)
                on_plane = set(int(i) for i in np.where(np.abs(nodes[:, axis] - loc[axis]) <= tol)[0])
                if elements and len(on_plane) >= 3:
                    nodes_si = nodes * length_unit_scale
                    seen_faces = set()
                    for elem in elements:
                        if len(elem) < 4:
                            continue
                        tet = [int(elem[0]), int(elem[1]), int(elem[2]), int(elem[3])]
                        for face in (
                            (tet[0], tet[1], tet[2]),
                            (tet[0], tet[1], tet[3]),
                            (tet[0], tet[2], tet[3]),
                            (tet[1], tet[2], tet[3]),
                        ):
                            if face[0] in on_plane and face[1] in on_plane and face[2] in on_plane:
                                key = tuple(sorted(face))
                                if key in seen_faces:
                                    continue
                                seen_faces.add(key)
                                p0, p1, p2 = nodes_si[face[0]], nodes_si[face[1]], nodes_si[face[2]]
                                tri_area = 0.5 * float(np.linalg.norm(np.cross(p1 - p0, p2 - p0)))
                                nodal_force = float(load.magnitude) * tri_area / 3.0
                                for nid in face:
                                    for comp_idx, comp in enumerate(direction):
                                        if comp != 0:
                                            load_vector[nid * 3 + comp_idx] += nodal_force * comp

        # Apply boundary conditions (simplified)
        # In practice, this would modify the system matrices
        constrained_dof = set()

        for boundary in boundaries:
            if boundary.condition_type == "fixed":
                # Find nodes in boundary region
                distances = np.linalg.norm(nodes - boundary.location, axis=1)
                close_nodes = np.where(distances < 1.0)[0]  # Within 1 unit

                for node_idx in close_nodes:
                    for constraint in boundary.constraints:
                        if constraint == "ux":
                            constrained_dof.add(node_idx * 3)
                        elif constraint == "uy":
                            constrained_dof.add(node_idx * 3 + 1)
                        elif constraint == "uz":
                            constrained_dof.add(node_idx * 3 + 2)

        # Remove constrained DOF from system and record mapping for full displacement expansion
        free_dof = [i for i in range(n_dof) if i not in constrained_dof]
        self._last_total_dof = n_dof
        self._last_free_dof = free_dof

        K_reduced = K[np.ix_(free_dof, free_dof)]
        M_reduced = M[np.ix_(free_dof, free_dof)]
        load_vector_reduced = load_vector[free_dof]

        return K_reduced, M_reduced, load_vector_reduced

    def _solve_static_analysis(self, K: np.ndarray, load_vector: np.ndarray) -> AnalysisResult:
        """Solve static structural analysis."""

        try:
            # Solve Ku = f
            displacements_reduced = np.linalg.solve(K, load_vector)

            # Expand to full DOF vector using recorded free DOF indices
            total_dof = getattr(self, "_last_total_dof", len(displacements_reduced))
            free_dof = getattr(self, "_last_free_dof", list(range(len(displacements_reduced))))
            if len(free_dof) != len(displacements_reduced) or total_dof < len(displacements_reduced):
                total_dof = len(displacements_reduced)
                free_dof = list(range(len(displacements_reduced)))
            displacements = np.zeros(total_dof)
            displacements[free_dof] = displacements_reduced

            return AnalysisResult(
                analysis_type=AnalysisType.STATIC,
                displacements=displacements,
                stresses=np.array([]),  # Will be calculated later
                strains=np.array([]),
                reaction_forces=np.array([]),
                converged=True,
                iterations=1
            )

        except np.linalg.LinAlgError:
            # Matrix is singular
            return AnalysisResult(
                analysis_type=AnalysisType.STATIC,
                displacements=np.zeros(K.shape[0]),
                stresses=np.array([]),
                strains=np.array([]),
                reaction_forces=np.array([]),
                converged=False,
                iterations=0
            )

    def _solve_modal_analysis(self, K: np.ndarray, M: np.ndarray) -> AnalysisResult:
        """Solve modal analysis (natural frequencies and mode shapes)."""

        # Simplified modal analysis
        try:
            # Solve generalized eigenvalue problem: Kφ = λMφ
            eigenvalues, eigenvectors = np.linalg.eigh(K, M)

            # Natural frequencies (simplified)
            natural_frequencies = np.sqrt(np.abs(eigenvalues)) / (2 * np.pi)

            return AnalysisResult(
                analysis_type=AnalysisType.MODAL,
                displacements=np.array([]),
                stresses=np.array([]),
                strains=np.array([]),
                reaction_forces=np.array([]),
                natural_frequencies=natural_frequencies,
                mode_shapes=eigenvectors,
                converged=True,
                iterations=1
            )

        except Exception:
            return AnalysisResult(
                analysis_type=AnalysisType.MODAL,
                displacements=np.array([]),
                stresses=np.array([]),
                strains=np.array([]),
                reaction_forces=np.array([]),
                converged=False,
                iterations=0
            )

    def _solve_thermal_analysis(self, K: np.ndarray, load_vector: np.ndarray) -> AnalysisResult:
        """Solve thermal analysis."""

        # Simplified thermal analysis
        try:
            temperatures = np.linalg.solve(K, load_vector)

            return AnalysisResult(
                analysis_type=AnalysisType.THERMAL,
                displacements=np.array([]),
                stresses=np.array([]),
                strains=np.array([]),
                reaction_forces=np.array([]),
                temperatures=temperatures,
                converged=True,
                iterations=1
            )

        except Exception:
            return AnalysisResult(
                analysis_type=AnalysisType.THERMAL,
                displacements=np.array([]),
                stresses=np.array([]),
                strains=np.array([]),
                reaction_forces=np.array([]),
                converged=False,
                iterations=0
            )

    def _calculate_stresses(self, displacements: np.ndarray, elements: List[np.ndarray],
                          nodes: np.ndarray, material: MaterialProperties) -> np.ndarray:
        """Calculate von Mises element stresses from nodal displacements."""

        stresses = []
        C = self._compute_material_matrix(material)

        for element in elements:
            if len(element) >= 4:
                node_ids = element[:4]
                B = self._compute_tet4_b_matrix(nodes[node_ids])
                if B is None:
                    stresses.append(0.0)
                    continue
                dof_indices = [int(n) * 3 + d for n in node_ids for d in range(3)]
                if max(dof_indices) >= len(displacements):
                    stresses.append(0.0)
                    continue
                u_e = displacements[dof_indices]
                strain = B @ u_e
                sigma = C @ strain
                sx, sy, sz, txy, tyz, tzx = sigma
                von_mises = float(np.sqrt(0.5 * (
                    (sx - sy) ** 2 + (sy - sz) ** 2 + (sz - sx) ** 2
                    + 6.0 * (txy ** 2 + tyz ** 2 + tzx ** 2)
                )))
                stresses.append(von_mises)

        return np.array(stresses)

    def _calculate_strains(self, displacements: np.ndarray, elements: List[np.ndarray],
                         nodes: np.ndarray) -> np.ndarray:
        """Calculate element strain magnitudes from nodal displacements."""

        strains = []

        for element in elements:
            if len(element) >= 4:
                node_ids = element[:4]
                B = self._compute_tet4_b_matrix(nodes[node_ids])
                if B is None:
                    strains.append(0.0)
                    continue
                dof_indices = [int(n) * 3 + d for n in node_ids for d in range(3)]
                if max(dof_indices) >= len(displacements):
                    strains.append(0.0)
                    continue
                u_e = displacements[dof_indices]
                strain = B @ u_e
                strains.append(float(np.max(np.abs(strain))))

        return np.array(strains)

    def _calculate_safety_factors(self, stresses: np.ndarray,
                               material: MaterialProperties) -> Optional[np.ndarray]:
        """Calculate safety factors."""

        if material.yield_strength is None:
            return None

        # Safety factor = yield strength / max stress
        safety_factors = material.yield_strength / (stresses + 1e-6)  # Avoid division by zero

        return safety_factors

    def _analyze_stress_concentrations(self, result: AnalysisResult,
                                     material: MaterialProperties,
                                     mesh: trimesh.Trimesh) -> List[DesignRecommendation]:
        """Analyze stress concentrations and generate recommendations."""

        recommendations = []

        if len(result.stresses) == 0:
            return recommendations

        # Find high stress regions
        mean_stress = np.mean(result.stresses)
        high_stress_threshold = mean_stress * 2.0

        high_stress_elements = np.where(result.stresses > high_stress_threshold)[0]

        for element_idx in high_stress_elements[:5]:  # Limit to top 5
            stress_ratio = result.stresses[element_idx] / (material.yield_strength or 1e9)

            if stress_ratio > 0.8:
                severity = "critical"
            elif stress_ratio > 0.6:
                severity = "high"
            elif stress_ratio > 0.4:
                severity = "medium"
            else:
                severity = "low"

            recommendations.append(DesignRecommendation(
                issue_type="stress",
                severity=severity,
                location=np.array([0, 0, 0]),  # Would calculate actual location
                description=f"High stress concentration detected (stress ratio: {stress_ratio:.2f})",
                suggested_fix="Add fillets or increase cross-section in high stress areas",
                quantitative_impact={"stress_reduction": 20.0, "weight_increase": 5.0}
            ))

        return recommendations

    def _analyze_displacements(self, result: AnalysisResult,
                            mesh: trimesh.Trimesh) -> List[DesignRecommendation]:
        """Analyze excessive displacements."""

        recommendations = []

        if len(result.displacements) == 0:
            return recommendations

        # Calculate maximum displacement
        max_displacement = np.max(np.abs(result.displacements))

        bounds = mesh.bounds
        characteristic_length = np.max(bounds[1] - bounds[0])

        displacement_ratio = max_displacement / characteristic_length

        if displacement_ratio > 0.1:  # More than 10% of characteristic length
            recommendations.append(DesignRecommendation(
                issue_type="displacement",
                severity="high",
                location=np.array([0, 0, 0]),
                description=f"Excessive displacement detected (ratio: {displacement_ratio:.2f})",
                suggested_fix="Add support structures or increase stiffness",
                quantitative_impact={"displacement_reduction": 30.0, "stiffness_increase": 25.0}
            ))

        return recommendations

    def _analyze_stability(self, result: AnalysisResult,
                         material: MaterialProperties) -> List[DesignRecommendation]:
        """Analyze structural stability."""

        recommendations = []

        if result.natural_frequencies is not None:
            # Check for low natural frequencies (potential for resonance)
            min_frequency = np.min(result.natural_frequencies)

            if min_frequency < 10:  # Hz
                recommendations.append(DesignRecommendation(
                    issue_type="stability",
                    severity="medium",
                    location=np.array([0, 0, 0]),
                    description=f"Low natural frequency detected ({min_frequency:.1f} Hz) - potential resonance risk",
                    suggested_fix="Increase stiffness or add damping features",
                    quantitative_impact={"frequency_increase": 50.0}
                ))

        return recommendations

    def _analyze_fatigue(self, result: AnalysisResult,
                       material: MaterialProperties) -> List[DesignRecommendation]:
        """Analyze fatigue life."""

        recommendations = []

        # Simplified fatigue analysis
        if len(result.stresses) > 0 and material.ultimate_strength:
            stress_amplitude = np.max(result.stresses) * 0.5  # Assume 50% amplitude

            # Simplified S-N curve (log-log relationship)
            fatigue_limit = material.ultimate_strength * 0.4  # Conservative estimate

            if stress_amplitude > fatigue_limit:
                life_cycles = 1e6 * (fatigue_limit / stress_amplitude) ** 3  # Simplified

                if life_cycles < 1e5:  # Less than 100k cycles
                    recommendations.append(DesignRecommendation(
                        issue_type="fatigue",
                        severity="high",
                        location=np.array([0, 0, 0]),
                        description=".0f",
                        suggested_fix="Reduce stress concentrations or use fatigue-resistant material",
                        quantitative_impact={"fatigue_life_increase": 200.0}
                    ))

        return recommendations


class AdvancedThermalAnalyzer:
    """Advanced thermal analysis for 3D printed parts."""

    def __init__(self):
        self.logger = logging.getLogger(__name__)

    def perform_thermal_analysis(self, mesh: trimesh.Trimesh, material: MaterialProperties,
                                boundary_conditions: Dict[str, Any]) -> Dict[str, Any]:
        """Perform advanced thermal analysis."""
        # Simplified thermal analysis for demonstration
        analysis_result = {
            'max_temperature': 0.0,
            'min_temperature': 0.0,
            'temperature_distribution': None,
            'heat_flux': None,
            'thermal_stress': None,
            'recommendations': []
        }

        # Calculate temperature distribution
        vertices = mesh.vertices
        temperature_field = self._calculate_temperature_field(vertices, material, boundary_conditions)
        analysis_result['temperature_distribution'] = temperature_field

        # Calculate thermal stress if material properties allow
        if material.youngs_modulus and material.thermal_expansion:
            thermal_stress = self._calculate_thermal_stress(temperature_field, material)
            analysis_result['thermal_stress'] = thermal_stress

        # Generate recommendations
        max_temp = np.max(temperature_field)
        min_temp = np.min(temperature_field)

        if max_temp > 100:  # Arbitrary threshold
            analysis_result['recommendations'].append("Consider better cooling for high-temperature areas")

        analysis_result['max_temperature'] = max_temp
        analysis_result['min_temperature'] = min_temp

        return analysis_result

    def _calculate_temperature_field(self, vertices: np.ndarray, material: MaterialProperties,
                                   boundary_conditions: Dict[str, Any]) -> np.ndarray:
        """Calculate temperature distribution across mesh."""
        # Simplified temperature calculation
        # In practice, would solve heat equation using FEA
        base_temp = boundary_conditions.get('ambient_temperature', 25.0)
        heat_source = boundary_conditions.get('heat_source_power', 0.0)

        # Simple linear temperature gradient based on distance from center
        center = np.mean(vertices, axis=0)
        distances = np.linalg.norm(vertices - center, axis=1)

        # Normalize distances
        max_distance = np.max(distances) if np.max(distances) > 0 else 1.0
        normalized_distances = distances / max_distance

        # Calculate temperature based on heat source and distance
        temperature_increase = heat_source * (1 - normalized_distances) * 10  # Arbitrary scaling
        temperatures = base_temp + temperature_increase

        return temperatures

    def _calculate_thermal_stress(self, temperature_field: np.ndarray, material: MaterialProperties) -> np.ndarray:
        """Calculate thermal stress due to temperature variations."""
        # Simplified thermal stress calculation
        # In practice, would use proper thermoelasticity equations

        delta_t = temperature_field - np.mean(temperature_field)
        thermal_strain = material.thermal_expansion * delta_t

        # Hooke's law for thermal stress
        thermal_stress = material.youngs_modulus * thermal_strain / (1 - material.poisson_ratio)

        return thermal_stress


class AdvancedStressAnalyzer:
    """Advanced stress analysis for complex loading conditions."""

    def __init__(self):
        self.logger = logging.getLogger(__name__)

    def perform_stress_analysis(self, mesh: trimesh.Trimesh, material: MaterialProperties,
                               loads: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Perform advanced stress analysis."""
        analysis_result = {
            'von_mises_stress': None,
            'principal_stresses': None,
            'max_stress': 0.0,
            'safety_factor': 0.0,
            'critical_areas': [],
            'recommendations': []
        }

        # Calculate stress distribution
        stress_field = self._calculate_stress_field(mesh, material, loads)
        analysis_result['von_mises_stress'] = stress_field

        # Find critical areas
        max_stress = np.max(stress_field)
        critical_threshold = max_stress * 0.8  # 80% of max stress

        # Identify vertices with high stress
        critical_vertices = np.where(stress_field > critical_threshold)[0]
        analysis_result['critical_areas'] = critical_vertices.tolist()

        # Calculate safety factor
        if material.yield_strength:
            safety_factor = material.yield_strength / max_stress
            analysis_result['safety_factor'] = safety_factor

            if safety_factor < 1.5:
                analysis_result['recommendations'].append("Consider redesign for better stress distribution")
            elif safety_factor < 2.0:
                analysis_result['recommendations'].append("Monitor stress levels during use")

        analysis_result['max_stress'] = max_stress

        return analysis_result

    def _calculate_stress_field(self, mesh: trimesh.Trimesh, material: MaterialProperties,
                              loads: List[Dict[str, Any]]) -> np.ndarray:
        """Calculate stress distribution across mesh."""
        # Simplified stress calculation
        # In practice, would use finite element analysis

        vertices = mesh.vertices
        stress_field = np.zeros(len(vertices))

        for load in loads:
            load_type = load.get('type', 'force')
            magnitude = load.get('magnitude', 0.0)
            direction = load.get('direction', [0, 0, 1])
            application_point = load.get('point', [0, 0, 0])

            if load_type == 'force':
                # Calculate stress due to applied force
                force_vector = np.array(direction) * magnitude
                distances = np.linalg.norm(vertices - application_point, axis=1)

                # Simple stress distribution (inverse distance)
                stress_contribution = magnitude / (distances + 1e-6) * 0.1  # Arbitrary scaling
                stress_field += stress_contribution

        return stress_field


def run_advanced_simulation(mesh: trimesh.Trimesh, material: MaterialProperties,
                          analysis_type: AnalysisType, parameters: Dict[str, Any]) -> Dict[str, Any]:
    """Run advanced simulation with enhanced analysis capabilities."""
    if analysis_type == AnalysisType.THERMAL:
        analyzer = AdvancedThermalAnalyzer()
        return analyzer.perform_thermal_analysis(mesh, material, parameters)
    elif analysis_type in [AnalysisType.STATIC, AnalysisType.DYNAMIC]:
        analyzer = AdvancedStressAnalyzer()
        return analyzer.perform_stress_analysis(mesh, material, parameters.get('loads', []))
    else:
        # Fallback to basic analysis for other types
        return run_basic_simulation(mesh, material, analysis_type, parameters)


# Global instance
simulation_designer = SimulationBasedDesigner()


def analyze_structure(mesh: trimesh.Trimesh, material_name: str = "steel",
                    loads: Optional[List[LoadCondition]] = None,
                    boundaries: Optional[List[BoundaryCondition]] = None,
                    length_unit_scale: float = 1e-3) -> AnalysisResult:
    """Convenience function for structural analysis."""
    key = (material_name or "steel").strip().lower()
    material = simulation_designer.materials.get(key, simulation_designer.materials["steel"])

    if loads is None:
        loads = []

    if boundaries is None:
        boundaries = []

    return simulation_designer.analyze_design(
        mesh, material, loads, boundaries, length_unit_scale=length_unit_scale
    )


def get_design_recommendations(analysis_result: AnalysisResult,
                             material_name: str = "steel",
                             mesh: Optional[trimesh.Trimesh] = None) -> List[DesignRecommendation]:
    """Convenience function for design recommendations."""
    material = simulation_designer.materials.get(material_name, simulation_designer.materials["steel"])

    if mesh is None:
        mesh = trimesh.Trimesh()  # Empty mesh as fallback

    return simulation_designer.generate_recommendations(analysis_result, material, mesh)


def compute_volumetric_fea_field(
    mesh: trimesh.Trimesh,
    material_name: str = "petg",
    load_magnitude: float = 1000.0,
    load_mode: str = "compression",
    length_unit_scale: float = 1e-3,
) -> Dict[str, Any]:
    """Run SI-unit TET4 FEA for a physical load mode and return the full 3D nodal field.

    Supported ``load_mode`` values:
    - ``compression``: bottom face fixed, uniform downward pressure on top face.
    - ``cantilever``: left face (x_min) clamped, downward shear force on right face (x_max).
    - ``tension``: bottom face fixed, uniform upward traction on top face.
    - ``bending_3pt``: bottom end strips supported, downward load along top center strip.
    """
    mode = (load_mode or "compression").strip().lower()
    if mode not in ("compression", "cantilever", "tension", "bending_3pt"):
        raise ValueError(f"Unsupported load_mode '{load_mode}'. Expected compression, cantilever, tension, or bending_3pt.")

    key = (material_name or "petg").strip().lower()
    material = simulation_designer.materials.get(key, simulation_designer.materials["petg"])
    load_n = float(load_magnitude)
    if load_n <= 0:
        raise ValueError("load_magnitude must be positive")

    # Build the analysis mesh first so boundary/load locations snap cleanly to TET4 nodes
    elements, nodes = simulation_designer._create_analysis_mesh(mesh)
    mins = np.min(nodes, axis=0)
    maxs = np.max(nodes, axis=0)
    spans = np.maximum(maxs - mins, 1e-6)
    tol_x = max(spans[0] * 1e-3, 1e-4)
    tol_z = max(spans[2] * 1e-3, 1e-4)

    loads: List[LoadCondition] = []
    boundaries: List[BoundaryCondition] = []

    if mode in ("compression", "tension"):
        bottom_idx = np.where(np.abs(nodes[:, 2] - mins[2]) <= tol_z)[0]
        for ni in bottom_idx:
            boundaries.append(
                BoundaryCondition(
                    condition_type="fixed",
                    location=nodes[int(ni)].copy(),
                    constraints=["ux", "uy", "uz"],
                )
            )
        area_top_m2 = max(
            float(spans[0]) * float(length_unit_scale) * float(spans[1]) * float(length_unit_scale),
            1e-9,
        )
        pressure_pa = load_n / area_top_m2
        direction = np.array([0.0, 0.0, -1.0 if mode == "compression" else 1.0])
        top_center = np.array([(mins[0] + maxs[0]) * 0.5, (mins[1] + maxs[1]) * 0.5, maxs[2]])
        loads.append(
            LoadCondition(
                load_type="pressure",
                magnitude=pressure_pa,
                direction=direction,
                location=top_center,
            )
        )
    elif mode == "cantilever":
        left_idx = np.where(np.abs(nodes[:, 0] - mins[0]) <= tol_x)[0]
        for ni in left_idx:
            boundaries.append(
                BoundaryCondition(
                    condition_type="fixed",
                    location=nodes[int(ni)].copy(),
                    constraints=["ux", "uy", "uz"],
                )
            )
        right_idx = np.where(np.abs(nodes[:, 0] - maxs[0]) <= tol_x)[0]
        per_node_f = load_n / max(len(right_idx), 1)
        for ni in right_idx:
            loads.append(
                LoadCondition(
                    load_type="force",
                    magnitude=per_node_f,
                    direction=np.array([0.0, 0.0, -1.0]),
                    location=nodes[int(ni)].copy(),
                )
            )
    elif mode == "bending_3pt":
        end_band = max(spans[0] * 0.18, tol_x * 2.0)
        support_idx = np.where(
            (np.abs(nodes[:, 2] - mins[2]) <= tol_z)
            & ((nodes[:, 0] <= mins[0] + end_band) | (nodes[:, 0] >= maxs[0] - end_band))
        )[0]
        for ni in support_idx:
            boundaries.append(
                BoundaryCondition(
                    condition_type="fixed",
                    location=nodes[int(ni)].copy(),
                    constraints=["ux", "uy", "uz"],
                )
            )
        mid_x = 0.5 * (mins[0] + maxs[0])
        center_band = max(spans[0] * 0.22, tol_x * 2.0)
        top_center_idx = np.where(
            (np.abs(nodes[:, 2] - maxs[2]) <= tol_z)
            & (np.abs(nodes[:, 0] - mid_x) <= center_band)
        )[0]
        if len(top_center_idx) == 0:
            top_idx = np.where(np.abs(nodes[:, 2] - maxs[2]) <= tol_z)[0]
            nearest = top_idx[np.argmin(np.abs(nodes[top_idx, 0] - mid_x))]
            top_center_idx = np.array([nearest])
        per_node_f = load_n / max(len(top_center_idx), 1)
        for ni in top_center_idx:
            loads.append(
                LoadCondition(
                    load_type="force",
                    magnitude=per_node_f,
                    direction=np.array([0.0, 0.0, -1.0]),
                    location=nodes[int(ni)].copy(),
                )
            )

    result = simulation_designer.analyze_design(
        mesh,
        material,
        loads,
        boundaries,
        analysis_type=AnalysisType.STATIC,
        length_unit_scale=length_unit_scale,
    )

    solved_nodes = result.nodes if result.nodes is not None else nodes
    solved_elements = result.elements if result.elements is not None else elements
    n_nodes = len(solved_nodes)

    # Average per-element von Mises stress onto TET4 nodes
    nodal_stress_sum = np.zeros(n_nodes, dtype=np.float64)
    nodal_stress_cnt = np.zeros(n_nodes, dtype=np.float64)
    elem_stresses = np.asarray(result.stresses, dtype=np.float64) if len(result.stresses) > 0 else np.zeros(len(solved_elements))
    for ei, elem in enumerate(solved_elements):
        s_val = float(elem_stresses[ei]) if ei < len(elem_stresses) else 0.0
        for nid in elem[:4]:
            ni = int(nid)
            if 0 <= ni < n_nodes:
                nodal_stress_sum[ni] += s_val
                nodal_stress_cnt[ni] += 1.0
    nodal_stress_pa = np.where(nodal_stress_cnt > 0, nodal_stress_sum / np.maximum(nodal_stress_cnt, 1.0), 0.0)

    if len(result.displacements) >= n_nodes * 3:
        disp_m = np.asarray(result.displacements[: n_nodes * 3], dtype=np.float64).reshape(n_nodes, 3)
    else:
        disp_m = np.zeros((n_nodes, 3), dtype=np.float64)
    disp_mm = disp_m * 1000.0
    disp_mags_m = np.linalg.norm(disp_m, axis=1)

    max_stress_pa = float(np.max(elem_stresses)) if len(elem_stresses) > 0 else 0.0
    min_stress_pa = float(np.min(elem_stresses)) if len(elem_stresses) > 0 else 0.0
    mean_stress_pa = float(np.mean(elem_stresses)) if len(elem_stresses) > 0 else 0.0
    max_disp_m = float(np.max(disp_mags_m)) if len(disp_mags_m) > 0 else 0.0
    safety_factor = float(material.yield_strength / max_stress_pa) if max_stress_pa > 1e-6 else 999.0

    if safety_factor >= 2.0:
        verdict = "PASS"
    elif safety_factor >= 1.2:
        verdict = "CAUTION"
    else:
        verdict = "FAIL"

    recs = simulation_designer.generate_recommendations(result, material, mesh)
    rec_list = [
        {
            "issue_type": r.issue_type,
            "severity": r.severity,
            "description": r.description,
            "suggested_fix": r.suggested_fix,
        }
        for r in recs
    ]

    return {
        "load_mode": mode,
        "material": key,
        "load_magnitude_n": round(load_n, 2),
        "yield_strength_pa": float(material.yield_strength),
        "yield_strength_mpa": round(float(material.yield_strength) / 1e6, 2),
        "max_stress_pa": round(max_stress_pa, 2),
        "max_stress_mpa": round(max_stress_pa / 1e6, 3),
        "min_stress_pa": round(min_stress_pa, 2),
        "mean_stress_pa": round(mean_stress_pa, 2),
        "max_displacement_m": max_disp_m,
        "max_displacement_mm": round(max_disp_m * 1000.0, 5),
        "safety_factor": round(min(safety_factor, 999.0), 2),
        "verdict": verdict,
        "node_count": n_nodes,
        "element_count": len(solved_elements),
        "converged": bool(result.converged),
        "fea_nodes": [[round(float(v), 3) for v in row] for row in solved_nodes],
        "fea_nodal_stress_pa": [round(float(s), 1) for s in nodal_stress_pa],
        "fea_nodal_disp_mm": [[round(float(v), 5) for v in row] for row in disp_mm],
        "recommendations": rec_list,
    }
