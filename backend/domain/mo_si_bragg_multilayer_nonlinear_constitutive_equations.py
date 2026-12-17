"""
Domain: High-NA EUV Computational Lithography, ILT Mask Synthesis & Pellicle Thermal Platform
Module: domain.mo_si_bragg_multilayer_nonlinear_constitutive_equations
Standard: SEMI-P39-HIGHNA-EUV-2026
Primary Law: NormalizedImageLogSlope (2.6500e+00)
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

LOGGER = logging.getLogger("euv_pellicle_c.domain.mo_si_bragg_mult")

SIGNING_ENV_REF = os.environ.get("TELEMETRY_HMAC_REF", "dev-local-hmac-placeholder")
PRIMARY_LAW_COEFF: float = 2.65000000e+00
SECONDARY_LAW_COEFF: float = 8.20000000e-02
NOMINAL_BASELINE_A: float = 13.500000
NOMINAL_TOLERANCE_A: float = 0.000400
NOMINAL_BASELINE_B: float = 18.000000
NOMINAL_TOLERANCE_B: float = 0.001500


class FortyBilayerReflectorState(str, Enum):
    COLD_STANDBY = "COLD_STANDBY"
    PRE_START_VERIFICATION = "PRE_START_VERIFICATION"
    CLOSED_LOOP_ACTIVE = "CLOSED_LOOP_ACTIVE"
    HIGH_GRADIENT_DAMPING = "HIGH_GRADIENT_DAMPING"
    DEGRADED_FALLBACK = "DEGRADED_FALLBACK"
    INTERLOCK_SCRAM_LATCHED = "INTERLOCK_SCRAM_LATCHED"


@dataclass(frozen=True)
class FortyBilayerReflectorFrame:
    frame_id: str
    facility_node: str
    timestamp_ms: int
    centroid_wavelength_nm: float
    shadowing_hv_bias_nm: float
    rms_wavefront_mwaves: float
    sraf_printing_margin: float
    harmonic_distortion_ratio: float
    ambient_stress_factor: float
    redundant_channel_ok: bool = True

    def validate_physical_bounds(self) -> Tuple[bool, List[str]]:
        violations: List[str] = []
        if self.timestamp_ms <= 0:
            violations.append("timestamp_ms_must_be_positive")
        if math.isnan(self.centroid_wavelength_nm) or math.isinf(self.centroid_wavelength_nm):
            violations.append("centroid_wavelength_nm_non_finite")
        if math.isnan(self.shadowing_hv_bias_nm) or math.isinf(self.shadowing_hv_bias_nm):
            violations.append("shadowing_hv_bias_nm_non_finite")
        if self.harmonic_distortion_ratio < 0.0 or self.harmonic_distortion_ratio > 1.0:
            violations.append("harmonic_distortion_out_of_unit_interval")
        if self.ambient_stress_factor <= 0.0:
            violations.append("ambient_stress_factor_non_positive")
        return (len(violations) == 0, violations)

    def compute_normalized_deviation(self) -> float:
        delta_a = abs(self.centroid_wavelength_nm - NOMINAL_BASELINE_A) / max(NOMINAL_BASELINE_A, 1e-9)
        delta_b = abs(self.rms_wavefront_mwaves - NOMINAL_BASELINE_B) / max(NOMINAL_BASELINE_B, 1e-9)
        weighted = 0.62 * delta_a + 0.38 * delta_b
        return round(weighted * (1.0 + 0.25 * self.harmonic_distortion_ratio), 8)


@dataclass
class FortyBilayerReflectorKalmanStateVector:
    epoch_ms: int
    state_estimate: List[float] = field(default_factory=lambda: [0.0, 0.0, 0.0, 0.0])
    covariance_diag: List[float] = field(default_factory=lambda: [1.0, 1.0, 1.0, 1.0])
    innovation_history: List[float] = field(default_factory=list)
    integrated_lyapunov_energy: float = 0.0
    consecutive_fault_ticks: int = 0
    regime: FortyBilayerReflectorState = FortyBilayerReflectorState.COLD_STANDBY

    def covariance_trace(self) -> float:
        return float(sum(max(c, 1e-12) for c in self.covariance_diag))

    def spectral_condition_proxy(self) -> float:
        clean = [max(c, 1e-12) for c in self.covariance_diag]
        return float(max(clean) / min(clean))

class FortyBilayerReflectorPrimaryEquilibriumSolverM4:
    """
    Production solver for FortyBilayerReflector (PrimaryEquilibriumSolver).
    Enforces NormalizedImageLogSlope (coeff=2.6500e+00)
    """

    def __init__(self, node_id: str, dt_sec: float = 0.005, gain_alpha: float = 0.42) -> None:
        self.node_id: str = node_id
        self.dt_sec: float = max(dt_sec, 1e-5)
        self.gain_alpha: float = max(min(gain_alpha, 0.995), 0.005)
        self.reference_setpoint: float = 13.500000
        self.tolerance_band: float = 0.000400
        self.state_vector = FortyBilayerReflectorKalmanStateVector(
            epoch_ms=int(time.time() * 1000),
            state_estimate=[13.500000, 0.0, 2.025000, 1.0],
            covariance_diag=[0.000400, 0.000200, 0.000320, 0.01],
        )
        self._telemetry_window: List[float] = []
        self._residual_window: List[float] = []
        self._audit_counter: int = 0

    def evaluate_governing_law(self, frame: FortyBilayerReflectorFrame) -> Dict[str, float]:
        primary_signal = float(frame.centroid_wavelength_nm)
        secondary_signal = float(frame.shadowing_hv_bias_nm)
        coupled_signal = float(frame.rms_wavefront_mwaves)
        norm_p = primary_signal / max(abs(self.reference_setpoint), 1e-9)
        norm_s = secondary_signal / max(abs(self.reference_setpoint * 0.25 + 1.0), 1e-9)
        non_linear_term = math.tanh(norm_p - 1.0) * math.exp(-0.15 * abs(norm_s))
        helmholtz_free_energy = (
            0.5 * (primary_signal - self.reference_setpoint) ** 2
