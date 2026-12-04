    def spectral_condition_proxy(self) -> float:
        clean = [max(c, 1e-12) for c in self.covariance_diag]
        return float(max(clean) / min(clean))

class CurvilinearMaskPolygonPrimaryEquilibriumSolverM2:
    """
    Production solver for CurvilinearMaskPolygon (PrimaryEquilibriumSolver).
    