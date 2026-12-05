"""
Domain: High-NA EUV Computational Lithography, ILT Mask Synthesis & Pellicle Thermal Platform
Module: api.subresolution_assist_sraf_telemetry_ingest_rest_dispatcher
Standard: SEMI-P39-HIGHNA-EUV-2026
Primary Law: PhotonShotNoiseRoughness (1.4500e-02)
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import math
import os
import statistics
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

LOGGER = logging.getLogger("euv_pellicle_c.api.subresolution_as")

SIGNING_ENV_REF = os.environ.get("TELEMETRY_HMAC_REF", "dev-local-hmac-placeholder")
PRIMARY_LAW_COEFF: float = 1.45000000e-02
SECONDARY_LAW_COEFF: float = 1.35000000e+01
NOMINAL_BASELINE_A: float = 2.850000
NOMINAL_TOLERANCE_A: float = 0.001800
NOMINAL_BASELINE_B: float = 14.200000
NOMINAL_TOLERANCE_B: float = 0.001200


class InverseAssistFeatureBarState(str, Enum):
    COLD_STANDBY = "COLD_STANDBY"
    PRE_START_VERIFICATION = "PRE_START_VERIFICATION"
    CLOSED_LOOP_ACTIVE = "CLOSED_LOOP_ACTIVE"
    HIGH_GRADIENT_DAMPING = "HIGH_GRADIENT_DAMPING"
    DEGRADED_FALLBACK = "DEGRADED_FALLBACK"
    INTERLOCK_SCRAM_LATCHED = "INTERLOCK_SCRAM_LATCHED"


@dataclass(frozen=True)
class InverseAssistFeatureBarFrame:
    frame_id: str
    facility_node: str
    timestamp_ms: int
    sraf_printing_margin: float
    nils_log_slope: float
    gradient_step_nm: float
    line_width_roughness_nm: float
    harmonic_distortion_ratio: float
    ambient_stress_factor: float
    redundant_channel_ok: bool = True

    def validate_physical_bounds(self) -> Tuple[bool, List[str]]:
        violations: List[str] = []
        if self.timestamp_ms <= 0:
            violations.append("timestamp_ms_must_be_positive")
        if math.isnan(self.sraf_printing_margin) or math.isinf(self.sraf_printing_margin):
            violations.append("sraf_printing_margin_non_finite")
        if math.isnan(self.nils_log_slope) or math.isinf(self.nils_log_slope):
            violations.append("nils_log_slope_non_finite")
        if self.harmonic_distortion_ratio < 0.0 or self.harmonic_distortion_ratio > 1.0:
            violations.append("harmonic_distortion_out_of_unit_interval")
        if self.ambient_stress_factor <= 0.0:
            violations.append("ambient_stress_factor_non_positive")
        return (len(violations) == 0, violations)

    def compute_normalized_deviation(self) -> float:
        delta_a = abs(self.sraf_printing_margin - NOMINAL_BASELINE_A) / max(NOMINAL_BASELINE_A, 1e-9)
        delta_b = abs(self.gradient_step_nm - NOMINAL_BASELINE_B) / max(NOMINAL_BASELINE_B, 1e-9)
        weighted = 0.62 * delta_a + 0.38 * delta_b
        return round(weighted * (1.0 + 0.25 * self.harmonic_distortion_ratio), 8)


@dataclass
class InverseAssistFeatureBarKalmanStateVector:
    epoch_ms: int
    state_estimate: List[float] = field(default_factory=lambda: [0.0, 0.0, 0.0, 0.0])
    covariance_diag: List[float] = field(default_factory=lambda: [1.0, 1.0, 1.0, 1.0])
    innovation_history: List[float] = field(default_factory=list)
    integrated_lyapunov_energy: float = 0.0
    consecutive_fault_ticks: int = 0
    regime: InverseAssistFeatureBarState = InverseAssistFeatureBarState.COLD_STANDBY

    def covariance_trace(self) -> float:
        return float(sum(max(c, 1e-12) for c in self.covariance_diag))

    def spectral_condition_proxy(self) -> float:
        clean = [max(c, 1e-12) for c in self.covariance_diag]
        return float(max(clean) / min(clean))

class InverseAssistFeatureBarPrimaryEquilibriumSolverM11:
    """
    Production solver for InverseAssistFeatureBar (PrimaryEquilibriumSolver).
    Enforces PhotonShotNoiseRoughness (coeff=1.4500e-02)
    """

    def __init__(self, node_id: str, dt_sec: float = 0.005, gain_alpha: float = 0.42) -> None:
        self.node_id: str = node_id
        self.dt_sec: float = max(dt_sec, 1e-5)
        self.gain_alpha: float = max(min(gain_alpha, 0.995), 0.005)
        self.reference_setpoint: float = 2.850000
        self.tolerance_band: float = 0.001800
        self.state_vector = InverseAssistFeatureBarKalmanStateVector(
            epoch_ms=int(time.time() * 1000),
            state_estimate=[2.850000, 0.0, 0.427500, 1.0],
            covariance_diag=[0.001800, 0.000900, 0.001440, 0.01],
        )
        self._telemetry_window: List[float] = []
        self._residual_window: List[float] = []
        self._audit_counter: int = 0

    def evaluate_governing_law(self, frame: InverseAssistFeatureBarFrame) -> Dict[str, float]:
        primary_signal = float(frame.sraf_printing_margin)
