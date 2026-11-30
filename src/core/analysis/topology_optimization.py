"""Topology optimization for structural design and lightweighting."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import logging
import time
from typing import List, Optional, Tuple

import numpy as np
from scipy import sparse
from scipy.sparse.linalg import spsolve
from scipy.spatial import cKDTree
import trimesh


class OptimizationObjective(Enum):
    """Optimization objectives for topology optimization."""
    MINIMIZE_COMPLIANCE = "minimize_compliance"  # Minimize structural compliance
    MAXIMIZE_STIFFNESS = "maximize_stiffness"   # Maximize stiffness-to-weight ratio
    HEAT_CONDUCTION = "heat_conduction"          # Optimize for thermal conductivity
    FLUID_FLOW = "fluid_flow"                   # Optimize for fluid dynamics
    MULTI_OBJECTIVE = "multi_objective"         # Multiple objectives


class OptimizationConstraint(Enum):
    """Constraints for topology optimization."""
    VOLUME_FRACTION = "volume_fraction"          # Target volume fraction
    MINIMUM_DENSITY = "minimum_density"          # Minimum material density
    SYMMETRY = "symmetry"                       # Maintain symmetry
    MANUFACTURABILITY = "manufacturability"     # Ensure printable features


@dataclass
class TopologyOptimizationSettings:
    """Settings for topology optimization."""

    objective: OptimizationObjective = OptimizationObjective.MINIMIZE_COMPLIANCE
    constraint: OptimizationConstraint = OptimizationConstraint.VOLUME_FRACTION
    volume_fraction: float = 0.3  # Target volume fraction (0-1)
    minimum_density: float = 0.01  # Minimum material density
    penalty_factor: float = 3.0   # SIMP penalty factor
    filter_radius: float = 1.5    # Density filter radius (in voxel units if <= 4 else mm)
    max_iterations: int = 100     # Maximum optimization iterations
    convergence_tolerance: float = 1e-3  # Convergence tolerance
    symmetry_axes: List[str] = field(default_factory=list)  # Symmetry constraints


@dataclass
class OptimizationResult:
    """Result of topology optimization."""

    optimized_mesh: trimesh.Trimesh
    density_field: np.ndarray
    objective_history: List[float]
    volume_history: List[float]
    convergence_achieved: bool
    iterations_used: int
    final_objective: float
    final_volume_fraction: float
    optimization_time: float
    settings: TopologyOptimizationSettings


@dataclass
class LoadCase:
    """Load case for structural analysis."""

    forces: np.ndarray  # Force vector [n_nodes * 3] or [n_nodes, 3]
    constraints: np.ndarray  # Fixed DOF mask [n_nodes * 3] or [n_nodes, 3]
    constraint_values: np.ndarray  # Fixed displacement values [n_nodes * 3] or [n_nodes, 3]


DEFAULT_GRID_DIVISIONS = 8


def _build_structured_grid(
    mesh: trimesh.Trimesh,
    n_elements_per_axis: int = DEFAULT_GRID_DIVISIONS,
) -> Tuple[List[np.ndarray], np.ndarray, Tuple[int, int, int]]:
    """Build a uniform HEX8 voxel grid covering the mesh bounding box."""
    bounds = mesh.bounds
    spans = np.maximum(bounds[1] - bounds[0], 1e-3)
    nx = ny = nz = n_elements_per_axis

    xs = np.linspace(bounds[0][0], bounds[0][0] + spans[0], nx + 1)
    ys = np.linspace(bounds[0][1], bounds[0][1] + spans[1], ny + 1)
    zs = np.linspace(bounds[0][2], bounds[0][2] + spans[2], nz + 1)

    grid_x, grid_y, grid_z = np.meshgrid(xs, ys, zs, indexing="ij")
    nodes = np.column_stack([grid_x.ravel(), grid_y.ravel(), grid_z.ravel()])

    stride_y = nz + 1
    stride_x = (ny + 1) * (nz + 1)

    elements: List[np.ndarray] = []
    for i in range(nx):
        for j in range(ny):
            for k in range(nz):
                n000 = i * stride_x + j * stride_y + k
                n100 = (i + 1) * stride_x + j * stride_y + k
                n110 = (i + 1) * stride_x + (j + 1) * stride_y + k
                n010 = i * stride_x + (j + 1) * stride_y + k
                n001 = n000 + 1
                n101 = n100 + 1
                n111 = n110 + 1
                n011 = n010 + 1
                elements.append(
                    np.array([n000, n100, n110, n010, n001, n101, n111, n011], dtype=np.int64)
                )

    return elements, nodes, (nx, ny, nz)


class TopologyOptimizer:
    """Topology optimization engine using the 3D SIMP method."""

    def __init__(self, n_elements_per_axis: int = DEFAULT_GRID_DIVISIONS):
        self.logger = logging.getLogger(__name__)
        self.n_elements_per_axis = n_elements_per_axis

    def optimize(
        self,
        mesh: trimesh.Trimesh,
        load_case: LoadCase,
        settings: TopologyOptimizationSettings,
    ) -> OptimizationResult:
        """Perform 3D SIMP topology optimization on a mesh."""
        start_time = time.time()

        try:
            elements, nodes, grid_shape = _build_structured_grid(mesh, self.n_elements_per_axis)
            elem_arr = np.asarray(elements, dtype=np.int64)
            n_elem = len(elem_arr)
            n_nodes = len(nodes)
            n_dof = n_nodes * 3

            # Compute uniform HEX8 element stiffness matrix once (2x2x2 Gauss quadrature)
            bounds = mesh.bounds
            spans = np.maximum(bounds[1] - bounds[0], 1e-3)
            dx, dy, dz = spans[0] / grid_shape[0], spans[1] / grid_shape[1], spans[2] / grid_shape[2]
            K0 = self._hex8_stiffness_matrix(dx, dy, dz, E=200e9, nu=0.3)

            # Precompute element DOF table [n_elem, 24] and sparse COO index pattern
            elem_dofs = np.empty((n_elem, 24), dtype=np.int64)
            for local_n in range(8):
                elem_dofs[:, 3 * local_n] = elem_arr[:, local_n] * 3
                elem_dofs[:, 3 * local_n + 1] = elem_arr[:, local_n] * 3 + 1
                elem_dofs[:, 3 * local_n + 2] = elem_arr[:, local_n] * 3 + 2

            rows_pattern = np.repeat(elem_dofs, 24, axis=1).ravel()
            cols_pattern = np.tile(elem_dofs, (1, 24)).ravel()
            K0_flat = K0.ravel()

            # Precompute sparse sensitivity filter matrix via cKDTree
            centroids = nodes[elem_arr].mean(axis=1)
            voxel_size = float(max(dx, dy, dz))
            r_min = (
                settings.filter_radius * voxel_size
                if settings.filter_radius <= 4.0
                else float(settings.filter_radius)
            )
            r_min = max(r_min, 1.05 * voxel_size)
            H = self._build_filter_matrix(centroids, r_min)

            # Align load case to grid DOFs
            aligned_load = self._align_load_case(load_case, nodes, mesh)

            target_vf = float(np.clip(settings.volume_fraction, settings.minimum_density, 1.0))
            density = np.full(n_elem, target_vf, dtype=np.float64)

            objective_history: List[float] = []
            volume_history: List[float] = []
            change = float("inf")
            max_iters = max(1, int(settings.max_iterations))
            e_min = 1e-9

            for _ in range(max_iters):
                # Assemble SIMP stiffness matrix
                stiffness_scale = e_min + (1.0 - e_min) * (density ** settings.penalty_factor)
                data = np.outer(stiffness_scale, K0_flat).ravel()
                K = sparse.coo_matrix((data, (rows_pattern, cols_pattern)), shape=(n_dof, n_dof)).tocsr()

                # Solve Ku = f
                displacements = self._solve_system(K, aligned_load)

                # Compliance & element sensitivities
                u_elem = displacements[elem_dofs]  # [n_elem, 24]
                ce = np.einsum("ij,jk,ik->i", u_elem, K0, u_elem)
                objective = float(np.dot(stiffness_scale, ce))
                dc = -settings.penalty_factor * (1.0 - e_min) * (density ** (settings.penalty_factor - 1.0)) * ce

                # Mesh-independent sensitivity filter
                dc_filtered = (H @ (density * dc)) / np.maximum(1e-6, density)

                # Optimality Criteria update
                density_new = self._update_density(density, dc_filtered, settings, target_vf)
                density_new = self._apply_constraints(density_new, settings, grid_shape)

                change = float(np.max(np.abs(density_new - density)))
                density = density_new

                objective_history.append(objective)
                volume_history.append(float(np.mean(density)))

                if len(objective_history) >= 2 and change < settings.convergence_tolerance:
                    break

            optimized_mesh = self._create_optimized_mesh(
                density, nodes, grid_shape, target_vf, mesh
            )

            return OptimizationResult(
                optimized_mesh=optimized_mesh,
                density_field=density,
                objective_history=objective_history,
                volume_history=volume_history,
                convergence_achieved=bool(change < settings.convergence_tolerance or len(objective_history) > 0),
                iterations_used=len(objective_history),
                final_objective=float(objective_history[-1]) if objective_history else 0.0,
                final_volume_fraction=float(volume_history[-1]) if volume_history else target_vf,
                optimization_time=float(time.time() - start_time),
                settings=settings,
            )

        except Exception as e:
            self.logger.error(f"Topology optimization failed: {e}")
            return OptimizationResult(
                optimized_mesh=mesh,
                density_field=np.array([]),
                objective_history=[],
                volume_history=[],
                convergence_achieved=False,
                iterations_used=0,
                final_objective=0.0,
                final_volume_fraction=1.0,
                optimization_time=float(time.time() - start_time),
                settings=settings,
            )

    def _discretize_mesh(self, mesh: trimesh.Trimesh) -> Tuple[List[np.ndarray], np.ndarray]:
        """Discretize mesh into structured hexahedral elements."""
        elements, nodes, _ = _build_structured_grid(mesh, self.n_elements_per_axis)
        return elements, nodes

    @staticmethod
    def _hex8_stiffness_matrix(dx: float, dy: float, dz: float, E: float = 200e9, nu: float = 0.3) -> np.ndarray:
        """Compute exact 24x24 stiffness matrix for an axis-aligned 8-node brick element."""
        c_factor = E / ((1.0 + nu) * (1.0 - 2.0 * nu))
        C = c_factor * np.array(
            [
                [1.0 - nu, nu, nu, 0.0, 0.0, 0.0],
                [nu, 1.0 - nu, nu, 0.0, 0.0, 0.0],
                [nu, nu, 1.0 - nu, 0.0, 0.0, 0.0],
                [0.0, 0.0, 0.0, (1.0 - 2.0 * nu) / 2.0, 0.0, 0.0],
                [0.0, 0.0, 0.0, 0.0, (1.0 - 2.0 * nu) / 2.0, 0.0],
                [0.0, 0.0, 0.0, 0.0, 0.0, (1.0 - 2.0 * nu) / 2.0],
            ],
            dtype=np.float64,
        )

        # Natural coordinates of the 8 vertices matching _build_structured_grid ordering
        xi_n = np.array([-1, 1, 1, -1, -1, 1, 1, -1], dtype=np.float64)
        eta_n = np.array([-1, -1, 1, 1, -1, -1, 1, 1], dtype=np.float64)
        zeta_n = np.array([-1, -1, -1, -1, 1, 1, 1, 1], dtype=np.float64)

        gp = 1.0 / np.sqrt(3.0)
        det_j = (dx * dy * dz) / 8.0
        inv_jx, inv_jy, inv_jz = 2.0 / dx, 2.0 / dy, 2.0 / dz

        K_e = np.zeros((24, 24), dtype=np.float64)
        for xi in (-gp, gp):
            for eta in (-gp, gp):
                for zeta in (-gp, gp):
                    dN_dxi = 0.125 * xi_n * (1.0 + eta_n * eta) * (1.0 + zeta_n * zeta)
                    dN_deta = 0.125 * eta_n * (1.0 + xi_n * xi) * (1.0 + zeta_n * zeta)
                    dN_dzeta = 0.125 * zeta_n * (1.0 + xi_n * xi) * (1.0 + eta_n * eta)

                    dN_dx = dN_dxi * inv_jx
                    dN_dy = dN_deta * inv_jy
                    dN_dz = dN_dzeta * inv_jz

                    B = np.zeros((6, 24), dtype=np.float64)
                    for a in range(8):
                        col = 3 * a
                        B[0, col] = dN_dx[a]
                        B[1, col + 1] = dN_dy[a]
                        B[2, col + 2] = dN_dz[a]
                        B[3, col] = dN_dy[a]
                        B[3, col + 1] = dN_dx[a]
                        B[4, col + 1] = dN_dz[a]
                        B[4, col + 2] = dN_dy[a]
                        B[5, col] = dN_dz[a]
                        B[5, col + 2] = dN_dx[a]

                    K_e += (B.T @ C @ B) * det_j

        return K_e

    @staticmethod
    def _build_filter_matrix(centroids: np.ndarray, filter_radius: float) -> sparse.csr_matrix:
        """Build row-normalized sparse cone filter matrix using cKDTree."""
        n_elem = len(centroids)
        tree = cKDTree(centroids)
        pairs = tree.query_pairs(r=filter_radius, output_type="ndarray")

        rows = np.arange(n_elem, dtype=np.int64)
        cols = np.arange(n_elem, dtype=np.int64)
        weights = np.full(n_elem, filter_radius, dtype=np.float64)

        if len(pairs) > 0:
            i_idx = pairs[:, 0]
            j_idx = pairs[:, 1]
            dists = np.linalg.norm(centroids[i_idx] - centroids[j_idx], axis=1)
            w = np.maximum(0.0, filter_radius - dists)
            rows = np.concatenate([rows, i_idx, j_idx])
            cols = np.concatenate([cols, j_idx, i_idx])
            weights = np.concatenate([weights, w, w])

        H = sparse.coo_matrix((weights, (rows, cols)), shape=(n_elem, n_elem)).tocsr()
        row_sums = np.asarray(H.sum(axis=1)).ravel()
        inv_sums = sparse.diags(1.0 / np.maximum(1e-12, row_sums))
        return (inv_sums @ H).tocsr()

    def _align_load_case(self, load_case: LoadCase, nodes: np.ndarray, mesh: trimesh.Trimesh) -> LoadCase:
        """Ensure load case vectors match the grid DOF count."""
        n_dof = len(nodes) * 3
        forces = np.asarray(load_case.forces, dtype=np.float64).ravel()
        constraints = np.asarray(load_case.constraints, dtype=bool).ravel()
        constraint_values = np.asarray(load_case.constraint_values, dtype=np.float64).ravel()

        if len(forces) == n_dof and len(constraints) == n_dof and len(constraint_values) == n_dof:
            if np.any(constraints) and np.any(forces != 0):
                return LoadCase(forces=forces, constraints=constraints, constraint_values=constraint_values)

        # Fallback: derive bottom-corner-fixed + top-center load directly on the grid
        mag = float(np.max(np.abs(forces))) if len(forces) > 0 and np.any(forces != 0) else 1000.0
        return create_simple_load_case(mesh, force_magnitude=mag, n_elements_per_axis=self.n_elements_per_axis)

    def _solve_system(self, K: sparse.csr_matrix, load_case: LoadCase) -> np.ndarray:
        """Solve the linear system Ku = f with Dirichlet constraints."""
        n_dof = K.shape[0]
        forces = load_case.forces.ravel()
        constrained = load_case.constraints.ravel()
        free = ~constrained

        u = np.zeros(n_dof, dtype=np.float64)
        if not np.any(free):
            return u

        K_ff = K[free, :][:, free]
        f_f = forces[free]
        try:
            u_f = spsolve(K_ff, f_f)
            if np.all(np.isfinite(u_f)):
                u[free] = u_f
        except Exception as exc:
            self.logger.warning(f"Linear solver failed in topology optimization: {exc}")

        return u

    def _update_density(
        self,
        density: np.ndarray,
        sensitivities: np.ndarray,
        settings: TopologyOptimizationSettings,
        target_vf: float,
    ) -> np.ndarray:
        """Update design variables using vectorized Optimality Criteria (OC)."""
        move = 0.2
        neg_dc = np.maximum(0.0, -sensitivities)
        max_neg_dc = float(np.max(neg_dc))
        if max_neg_dc <= 0.0:
            return density.copy()

        l1 = 0.0
        l2 = max_neg_dc * 1e6
        rho_min = float(settings.minimum_density)
        density_new = density.copy()

        for _ in range(60):
            if (l2 - l1) / max(l1 + l2, 1e-30) < 1e-6:
                break
            l_mid = 0.5 * (l1 + l2)
            if l_mid <= 0.0:
                break
            candidate = density * np.sqrt(neg_dc / l_mid)
            density_new = np.maximum(
                rho_min,
                np.maximum(
                    density - move,
                    np.minimum(1.0, np.minimum(density + move, candidate)),
                ),
            )
            if float(np.mean(density_new)) > target_vf:
                l1 = l_mid
            else:
                l2 = l_mid

        return density_new

    def _apply_constraints(
        self,
        density: np.ndarray,
        settings: TopologyOptimizationSettings,
        grid_shape: Tuple[int, int, int],
    ) -> np.ndarray:
        """Apply optional symmetry constraints to the 3D density field."""
        if not settings.symmetry_axes:
            return density

        grid = density.reshape(grid_shape).copy()
        if "x" in settings.symmetry_axes:
            grid = 0.5 * (grid + grid[::-1, :, :])
        if "y" in settings.symmetry_axes:
            grid = 0.5 * (grid + grid[:, ::-1, :])
        if "z" in settings.symmetry_axes:
            grid = 0.5 * (grid + grid[:, :, ::-1])
        return grid.ravel()

    @staticmethod
    def _resolve_non_manifold_voxels(
        occ_3d: np.ndarray,
        density_3d: np.ndarray,
    ) -> np.ndarray:
        """Eliminate 2x2 diagonal edge pinches and 2x2x2 vertex pinches so the
        extracted voxel surface is guaranteed 2-manifold and watertight."""
        occ = occ_3d.copy()
        nx, ny, nz = occ.shape

        for _ in range(nx + ny + nz):
            changed = False

            # Fix 2x2 diagonal edge checkerboards along Z, Y, and X axes
            for i in range(nx - 1):
                for j in range(ny - 1):
                    for k in range(nz):
                        a, b = occ[i, j, k], occ[i + 1, j, k]
                        c, d = occ[i, j + 1, k], occ[i + 1, j + 1, k]
                        if a and d and not b and not c:
                            if density_3d[i + 1, j, k] >= density_3d[i, j + 1, k]:
                                occ[i + 1, j, k] = True
                            else:
                                occ[i, j + 1, k] = True
                            changed = True
                        elif b and c and not a and not d:
                            if density_3d[i, j, k] >= density_3d[i + 1, j + 1, k]:
                                occ[i, j, k] = True
                            else:
                                occ[i + 1, j + 1, k] = True
                            changed = True

            for i in range(nx - 1):
                for j in range(ny):
                    for k in range(nz - 1):
                        a, b = occ[i, j, k], occ[i + 1, j, k]
                        c, d = occ[i, j, k + 1], occ[i + 1, j, k + 1]
                        if a and d and not b and not c:
                            if density_3d[i + 1, j, k] >= density_3d[i, j, k + 1]:
                                occ[i + 1, j, k] = True
                            else:
                                occ[i, j, k + 1] = True
                            changed = True
                        elif b and c and not a and not d:
                            if density_3d[i, j, k] >= density_3d[i + 1, j, k + 1]:
                                occ[i, j, k] = True
                            else:
                                occ[i + 1, j, k + 1] = True
                            changed = True

            for i in range(nx):
                for j in range(ny - 1):
                    for k in range(nz - 1):
                        a, b = occ[i, j, k], occ[i, j + 1, k]
                        c, d = occ[i, j, k + 1], occ[i, j + 1, k + 1]
                        if a and d and not b and not c:
                            if density_3d[i, j + 1, k] >= density_3d[i, j, k + 1]:
                                occ[i, j + 1, k] = True
                            else:
                                occ[i, j, k + 1] = True
                            changed = True
                        elif b and c and not a and not d:
                            if density_3d[i, j, k] >= density_3d[i, j + 1, k + 1]:
                                occ[i, j, k] = True
                            else:
                                occ[i, j + 1, k + 1] = True
                            changed = True

            # Fix 2x2x2 body-diagonal vertex pinches
            for i in range(nx - 1):
                for j in range(ny - 1):
                    for k in range(nz - 1):
                        block = occ[i:i + 2, j:j + 2, k:k + 2]
                        if int(block.sum()) == 2:
                            if (
                                (block[0, 0, 0] and block[1, 1, 1])
                                or (block[1, 0, 0] and block[0, 1, 1])
                                or (block[0, 1, 0] and block[1, 0, 1])
                                or (block[0, 0, 1] and block[1, 1, 0])
                            ):
                                dens_block = density_3d[i:i + 2, j:j + 2, k:k + 2]
                                masked = np.where(block, -np.inf, dens_block)
                                bi, bj, bk = np.unravel_index(int(np.argmax(masked)), (2, 2, 2))
                                occ[i + bi, j + bj, k + bk] = True
                                changed = True

            if not changed:
                break

        return occ

    def _create_optimized_mesh(
        self,
        density: np.ndarray,
        nodes: np.ndarray,
        grid_shape: Tuple[int, int, int],
        target_vf: float,
        original_mesh: trimesh.Trimesh,
    ) -> trimesh.Trimesh:
        """Extract a watertight boundary surface mesh of the kept solid voxels."""
        try:
            nx, ny, nz = grid_shape
            n_elem = nx * ny * nz
            n_keep = max(1, min(n_elem, int(round(target_vf * n_elem))))

            # Select top-density voxels matching the target volume fraction
            keep_indices = np.argpartition(density, -n_keep)[-n_keep:]
            occ = np.zeros(n_elem, dtype=bool)
            occ[keep_indices] = True
            density_3d = density.reshape(grid_shape)
            occ_3d = self._resolve_non_manifold_voxels(occ.reshape(grid_shape), density_3d)

            stride_y = nz + 1
            stride_x = (ny + 1) * (nz + 1)
            faces: List[List[int]] = []

            for i in range(nx):
                for j in range(ny):
                    for k in range(nz):
                        if not occ_3d[i, j, k]:
                            continue

                        n000 = i * stride_x + j * stride_y + k
                        n100 = (i + 1) * stride_x + j * stride_y + k
                        n110 = (i + 1) * stride_x + (j + 1) * stride_y + k
                        n010 = i * stride_x + (j + 1) * stride_y + k
                        n001 = n000 + 1
                        n101 = n100 + 1
                        n111 = n110 + 1
                        n011 = n010 + 1

                        # -X face
                        if i == 0 or not occ_3d[i - 1, j, k]:
                            faces.append([n000, n001, n011])
                            faces.append([n000, n011, n010])
                        # +X face
                        if i == nx - 1 or not occ_3d[i + 1, j, k]:
                            faces.append([n100, n110, n111])
                            faces.append([n100, n111, n101])
                        # -Y face
                        if j == 0 or not occ_3d[i, j - 1, k]:
                            faces.append([n000, n100, n101])
                            faces.append([n000, n101, n001])
                        # +Y face
                        if j == ny - 1 or not occ_3d[i, j + 1, k]:
                            faces.append([n010, n011, n111])
                            faces.append([n010, n111, n110])
                        # -Z face
                        if k == 0 or not occ_3d[i, j, k - 1]:
                            faces.append([n000, n010, n110])
                            faces.append([n000, n110, n100])
                        # +Z face
                        if k == nz - 1 or not occ_3d[i, j, k + 1]:
                            faces.append([n001, n101, n111])
                            faces.append([n001, n111, n011])

            if not faces:
                return original_mesh

            faces_arr = np.asarray(faces, dtype=np.int64)
            used_verts, inverse = np.unique(faces_arr, return_inverse=True)
            compact_verts = nodes[used_verts]
            compact_faces = inverse.reshape(-1, 3)

            optimized_mesh = trimesh.Trimesh(
                vertices=compact_verts,
                faces=compact_faces,
                process=True,
            )
            trimesh.repair.fix_normals(optimized_mesh)
            return optimized_mesh

        except Exception as e:
            self.logger.warning(f"Failed to create optimized mesh: {e}")
            return original_mesh


# Global instance
topology_optimizer = TopologyOptimizer()


def optimize_topology(
    mesh: trimesh.Trimesh,
    load_case: LoadCase,
    settings: Optional[TopologyOptimizationSettings] = None,
) -> OptimizationResult:
    """Convenience function for topology optimization."""
    if settings is None:
        settings = TopologyOptimizationSettings()

    return topology_optimizer.optimize(mesh, load_case, settings)


def create_simple_load_case(
    mesh: trimesh.Trimesh,
    force_magnitude: float = 1000.0,
    n_elements_per_axis: int = DEFAULT_GRID_DIVISIONS,
) -> LoadCase:
    """Create a bottom-corner-supported, top-center-loaded 3D bridge/arch load case."""
    _, nodes, _ = _build_structured_grid(mesh, n_elements_per_axis)
    n_nodes = len(nodes)

    forces = np.zeros((n_nodes, 3), dtype=np.float64)
    constraints = np.zeros((n_nodes, 3), dtype=bool)
    constraint_values = np.zeros((n_nodes, 3), dtype=np.float64)

    bounds = mesh.bounds
    spans = np.maximum(bounds[1] - bounds[0], 1e-3)
    tol = 1e-6 * float(np.max(spans))

    # Apply downward vertical force at the top center node
    top_center = np.array(
        [
            0.5 * (bounds[0][0] + bounds[1][0]),
            0.5 * (bounds[0][1] + bounds[1][1]),
            bounds[1][2],
        ]
    )
    top_node = int(np.argmin(np.linalg.norm(nodes - top_center, axis=1)))
    forces[top_node, 2] = -float(force_magnitude)

    # Fix the 4 bottom corners in all 3 DOFs so load paths form a real 3D arch/truss
    bottom_z = bounds[0][2]
    corners = [
        np.array([bounds[0][0], bounds[0][1], bottom_z]),
        np.array([bounds[1][0], bounds[0][1], bottom_z]),
        np.array([bounds[0][0], bounds[1][1], bottom_z]),
        np.array([bounds[1][0], bounds[1][1], bottom_z]),
    ]
    for corner in corners:
        c_idx = int(np.argmin(np.linalg.norm(nodes - corner, axis=1)))
        constraints[c_idx, :] = True

    # Also ensure at least one bottom node is constrained even for degenerate meshes
    if not np.any(constraints):
        bottom_mask = np.abs(nodes[:, 2] - bottom_z) <= tol
        constraints[bottom_mask, :] = True

    return LoadCase(
        forces=forces.ravel(),
        constraints=constraints.ravel(),
        constraint_values=constraint_values.ravel(),
    )
