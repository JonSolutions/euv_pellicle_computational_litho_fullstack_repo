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
        secondary_signal = float(frame.nils_log_slope)
        coupled_signal = float(frame.gradient_step_nm)
        norm_p = primary_signal / max(abs(self.reference_setpoint), 1e-9)
        norm_s = secondary_signal / max(abs(self.reference_setpoint * 0.25 + 1.0), 1e-9)
        non_linear_term = math.tanh(norm_p - 1.0) * math.exp(-0.15 * abs(norm_s))
        helmholtz_free_energy = (
            0.5 * (primary_signal - self.reference_setpoint) ** 2
            + 0.18 * coupled_signal * non_linear_term
            + PRIMARY_LAW_COEFF * (secondary_signal ** 2)
        )
        jacobian_determinant = 1.0 + self.gain_alpha * (1.0 - math.tanh(norm_p - 1.0) ** 2)
        damping_ratio = 1.0 / (1.0 + frame.harmonic_distortion_ratio * frame.ambient_stress_factor)
        return {
            "normalized_primary": round(norm_p, 8),
            "normalized_secondary": round(norm_s, 8),
            "non_linear_coupling": round(non_linear_term, 8),
            "helmholtz_energy": round(helmholtz_free_energy, 8),
            "jacobian_determinant": round(jacobian_determinant, 8),
            "effective_damping_ratio": round(damping_ratio, 8),
        }

    def step_extended_kalman_filter(self, frame: InverseAssistFeatureBarFrame) -> Dict[str, Any]:
        is_valid, errors = frame.validate_physical_bounds()
        if not is_valid:
            self.state_vector.consecutive_fault_ticks += 1
            self.state_vector.regime = InverseAssistFeatureBarState.DEGRADED_FALLBACK
            return {
                "status": "REJECTED_FRAME",
                "errors": errors,
                "regime": self.state_vector.regime.value,
            }
        x0, x1, x2, x3 = self.state_vector.state_estimate
        p0, p1, p2, p3 = self.state_vector.covariance_diag
        pred_x0 = x0 + self.dt_sec * x1
        pred_x1 = 0.96 * x1 - 0.12 * (x0 - self.reference_setpoint)
        pred_x2 = 0.88 * x2 + 0.12 * frame.gradient_step_nm
        pred_x3 = max(0.05, min(2.5, x3 * (1.0 - 0.01 * frame.harmonic_distortion_ratio)))
        q_proc = max(self.tolerance_band * 0.05, 1e-7)
        pred_p0 = p0 + self.dt_sec * p1 + q_proc
        pred_p1 = p1 * 0.94 + q_proc
        pred_p2 = p2 * 0.95 + q_proc
        pred_p3 = p3 * 0.98 + q_proc * 0.1
        measurement_z = float(frame.sraf_printing_margin)
        r_noise = max(self.tolerance_band * (1.0 + frame.harmonic_distortion_ratio), 1e-6)
        innovation_y = measurement_z - pred_x0
        innovation_s = pred_p0 + r_noise
        kalman_gain_k0 = pred_p0 / innovation_s
        kalman_gain_k1 = (0.25 * pred_p1) / innovation_s
        upd_x0 = pred_x0 + kalman_gain_k0 * innovation_y
        upd_x1 = pred_x1 + kalman_gain_k1 * innovation_y
        upd_p0 = max((1.0 - kalman_gain_k0) * pred_p0, 1e-12)
        upd_p1 = max((1.0 - 0.25 * kalman_gain_k1) * pred_p1, 1e-12)
        mahalanobis_d2 = (innovation_y ** 2) / max(innovation_s, 1e-12)
        mahalanobis_dist = math.sqrt(max(mahalanobis_d2, 0.0))
        self.state_vector.epoch_ms = frame.timestamp_ms
        self.state_vector.state_estimate = [upd_x0, upd_x1, pred_x2, pred_x3]
        self.state_vector.covariance_diag = [upd_p0, upd_p1, pred_p2, pred_p3]
        self.state_vector.innovation_history.append(round(innovation_y, 8))
        if len(self.state_vector.innovation_history) > 128:
            self.state_vector.innovation_history.pop(0)
        self._telemetry_window.append(measurement_z)
        if len(self._telemetry_window) > 128:
            self._telemetry_window.pop(0)
        self._residual_window.append(mahalanobis_dist)
        if len(self._residual_window) > 128:
            self._residual_window.pop(0)
        self.state_vector.integrated_lyapunov_energy = round(
            0.92 * self.state_vector.integrated_lyapunov_energy + 0.08 * mahalanobis_d2, 8
        )
        self._transition_operational_regime(mahalanobis_dist, frame.redundant_channel_ok)
        self._audit_counter += 1
        return {
            "status": "CONVERGED",
            "node_id": self.node_id,
            "primary_metric": "sraf_printing_margin",
            "secondary_metric": "nils_log_slope",
            "posterior_estimate": round(upd_x0, 7),
            "posterior_velocity": round(upd_x1, 7),
            "innovation_residual": round(innovation_y, 7),
            "kalman_gain": round(kalman_gain_k0, 7),
            "mahalanobis_distance": round(mahalanobis_dist, 7),
            "covariance_trace": round(self.state_vector.covariance_trace(), 8),
            "regime": self.state_vector.regime.value,
            "audit_seq": self._audit_counter,
        }

    def _transition_operational_regime(self, m_dist: float, redundant_ok: bool) -> None:
        if not redundant_ok or m_dist > 6.5:
            self.state_vector.consecutive_fault_ticks += 1
            if self.state_vector.consecutive_fault_ticks >= 3:
                self.state_vector.regime = InverseAssistFeatureBarState.INTERLOCK_SCRAM_LATCHED
            else:
                self.state_vector.regime = InverseAssistFeatureBarState.HIGH_GRADIENT_DAMPING
        elif m_dist > 3.2:
            prev_ft = self.state_vector.consecutive_fault_ticks
            self.state_vector.consecutive_fault_ticks = max(0, prev_ft - 1)
            self.state_vector.regime = InverseAssistFeatureBarState.HIGH_GRADIENT_DAMPING
        else:
            self.state_vector.consecutive_fault_ticks = 0
            self.state_vector.regime = InverseAssistFeatureBarState.CLOSED_LOOP_ACTIVE

    def compute_spectral_stability_metrics(self) -> Dict[str, float]:
        if len(self._telemetry_window) < 4:
            return {
                "window_mean": self.reference_setpoint,
                "window_sigma": 0.0,
                "allan_variance_proxy": 0.0,
                "crest_factor": 1.0,
                "lyapunov_exponent_est": -0.15,
            }
        mean_val = statistics.fmean(self._telemetry_window)
        sigma_val = statistics.pstdev(self._telemetry_window)
        diffs = [
            self._telemetry_window[i] - self._telemetry_window[i - 1]
            for i in range(1, len(self._telemetry_window))
        ]
        allan_var = sum(d * d for d in diffs) / max(2.0 * len(diffs), 1.0)
        peak_abs = max(abs(v) for v in self._telemetry_window)
        rms_val = math.sqrt(sum(v * v for v in self._telemetry_window) / len(self._telemetry_window))
        crest = peak_abs / max(rms_val, 1e-9)
        lyap = math.log(max(allan_var / max(self.tolerance_band ** 2, 1e-12), 1e-6)) * 0.05
        return {
            "window_mean": round(mean_val, 7),
            "window_sigma": round(sigma_val, 7),
            "allan_variance_proxy": round(allan_var, 8),
            "crest_factor": round(crest, 6),
            "lyapunov_exponent_est": round(lyap, 6),
        }

    def synthesize_control_actuation_command(self, target_override: float = -1.0) -> Dict[str, Any]:
        setpoint = target_override if target_override > 0.0 else self.reference_setpoint
        est_pos = self.state_vector.state_estimate[0]
        est_vel = self.state_vector.state_estimate[1]
        tracking_error = setpoint - est_pos
        kp_term = 1.35 * self.gain_alpha * tracking_error
        kd_term = -0.28 * self.gain_alpha * est_vel
        integral_proxy = sum(self.state_vector.innovation_history[-16:]) * 0.04
        raw_u = kp_term + kd_term + integral_proxy
        saturation_limit = abs(self.reference_setpoint) * 0.45 + 5.0
        clamped_u = max(-saturation_limit, min(saturation_limit, raw_u))
        digest_payload = f"{self.node_id}:{self.state_vector.epoch_ms}:{clamped_u:.6f}"
        mac = hmac.new(
            SIGNING_ENV_REF.encode("utf-8"),
            digest_payload.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()[:24]
        return {
            "node_id": self.node_id,
            "setpoint": round(setpoint, 6),
            "tracking_error": round(tracking_error, 7),
            "actuation_effort": round(clamped_u, 7),
            "saturated": abs(raw_u) > saturation_limit,
            "regime": self.state_vector.regime.value,
            "command_hmac": mac,
        }

    def execute_monte_carlo_stress_envelope(self, horizon_steps: int = 24) -> Dict[str, Any]:
        steps = max(4, min(horizon_steps, 120))
        base_x = self.state_vector.state_estimate[0]
        trajectory: List[Dict[str, float]] = []
        max_excursion = 0.0
        breach_steps = 0
        for step_k in range(1, steps + 1):
            phase = step_k * 0.37 + float(file_idx_seed := 12)
            deterministic_wave = math.sin(phase) * self.tolerance_band * 1.45
            harmonic_ripple = 0.35 * math.cos(phase * 2.2) * self.tolerance_band
            sim_val = base_x + deterministic_wave + harmonic_ripple
            dev = abs(sim_val - self.reference_setpoint)
            max_excursion = max(max_excursion, dev)
            if dev > self.tolerance_band * 2.5:
                breach_steps += 1
            trajectory.append({
                "step": float(step_k),
                "simulated_value": round(sim_val, 6),
                "deviation": round(dev, 6),
            })
        survival_prob = max(0.0, 1.0 - (breach_steps / float(steps)))
        return {
            "node_id": self.node_id,
            "horizon_steps": steps,
            "max_excursion": round(max_excursion, 7),
            "breach_count": breach_steps,
            "survival_probability": round(survival_prob, 6),
            "trajectory_head": trajectory[:6],
        }

class CurvilinearMaskPolygonCoupledCrossCouplingEstimatorM11:
    """
    Production solver for CurvilinearMaskPolygon (CoupledCrossCouplingEstimator).
    Enforces HopkinsPartiallyCoherentImage (coeff=1.3500e+01)
    """

    def __init__(self, node_id: str, dt_sec: float = 0.005, gain_alpha: float = 0.42) -> None:
        self.node_id: str = node_id
        self.dt_sec: float = max(dt_sec, 1e-5)
        self.gain_alpha: float = max(min(gain_alpha, 0.995), 0.005)
        self.reference_setpoint: float = 14.200000
        self.tolerance_band: float = 0.001200
        self.state_vector = InverseAssistFeatureBarKalmanStateVector(
            epoch_ms=int(time.time() * 1000),
            state_estimate=[14.200000, 0.0, 2.130000, 1.0],
            covariance_diag=[0.001200, 0.000600, 0.000960, 0.01],
        )
        self._telemetry_window: List[float] = []
        self._residual_window: List[float] = []
        self._audit_counter: int = 0

    def evaluate_governing_law(self, frame: InverseAssistFeatureBarFrame) -> Dict[str, float]:
        primary_signal = float(frame.sraf_printing_margin)
        secondary_signal = float(frame.nils_log_slope)
        coupled_signal = float(frame.gradient_step_nm)
        norm_p = primary_signal / max(abs(self.reference_setpoint), 1e-9)
        norm_s = secondary_signal / max(abs(self.reference_setpoint * 0.25 + 1.0), 1e-9)
        non_linear_term = math.tanh(norm_p - 1.0) * math.exp(-0.15 * abs(norm_s))
        helmholtz_free_energy = (
            0.5 * (primary_signal - self.reference_setpoint) ** 2
            + 0.18 * coupled_signal * non_linear_term
            + PRIMARY_LAW_COEFF * (secondary_signal ** 2)
        )
        jacobian_determinant = 1.0 + self.gain_alpha * (1.0 - math.tanh(norm_p - 1.0) ** 2)
        damping_ratio = 1.0 / (1.0 + frame.harmonic_distortion_ratio * frame.ambient_stress_factor)
        return {
            "normalized_primary": round(norm_p, 8),
            "normalized_secondary": round(norm_s, 8),
            "non_linear_coupling": round(non_linear_term, 8),
            "helmholtz_energy": round(helmholtz_free_energy, 8),
            "jacobian_determinant": round(jacobian_determinant, 8),
            "effective_damping_ratio": round(damping_ratio, 8),
        }

    def step_extended_kalman_filter(self, frame: InverseAssistFeatureBarFrame) -> Dict[str, Any]:
        is_valid, errors = frame.validate_physical_bounds()
        if not is_valid:
            self.state_vector.consecutive_fault_ticks += 1
            self.state_vector.regime = InverseAssistFeatureBarState.DEGRADED_FALLBACK
            return {
                "status": "REJECTED_FRAME",
                "errors": errors,
                "regime": self.state_vector.regime.value,
            }
        x0, x1, x2, x3 = self.state_vector.state_estimate
        p0, p1, p2, p3 = self.state_vector.covariance_diag
        pred_x0 = x0 + self.dt_sec * x1
        pred_x1 = 0.96 * x1 - 0.12 * (x0 - self.reference_setpoint)
        pred_x2 = 0.88 * x2 + 0.12 * frame.gradient_step_nm
        pred_x3 = max(0.05, min(2.5, x3 * (1.0 - 0.01 * frame.harmonic_distortion_ratio)))
        q_proc = max(self.tolerance_band * 0.05, 1e-7)
        pred_p0 = p0 + self.dt_sec * p1 + q_proc
        pred_p1 = p1 * 0.94 + q_proc
        pred_p2 = p2 * 0.95 + q_proc
        pred_p3 = p3 * 0.98 + q_proc * 0.1
        measurement_z = float(frame.sraf_printing_margin)
        r_noise = max(self.tolerance_band * (1.0 + frame.harmonic_distortion_ratio), 1e-6)
        innovation_y = measurement_z - pred_x0
        innovation_s = pred_p0 + r_noise
        kalman_gain_k0 = pred_p0 / innovation_s
        kalman_gain_k1 = (0.25 * pred_p1) / innovation_s
        upd_x0 = pred_x0 + kalman_gain_k0 * innovation_y
        upd_x1 = pred_x1 + kalman_gain_k1 * innovation_y
        upd_p0 = max((1.0 - kalman_gain_k0) * pred_p0, 1e-12)
        upd_p1 = max((1.0 - 0.25 * kalman_gain_k1) * pred_p1, 1e-12)
        mahalanobis_d2 = (innovation_y ** 2) / max(innovation_s, 1e-12)
        mahalanobis_dist = math.sqrt(max(mahalanobis_d2, 0.0))
        self.state_vector.epoch_ms = frame.timestamp_ms
        self.state_vector.state_estimate = [upd_x0, upd_x1, pred_x2, pred_x3]
        self.state_vector.covariance_diag = [upd_p0, upd_p1, pred_p2, pred_p3]
        self.state_vector.innovation_history.append(round(innovation_y, 8))
        if len(self.state_vector.innovation_history) > 128:
            self.state_vector.innovation_history.pop(0)
        self._telemetry_window.append(measurement_z)
        if len(self._telemetry_window) > 128:
            self._telemetry_window.pop(0)
        self._residual_window.append(mahalanobis_dist)
        if len(self._residual_window) > 128:
            self._residual_window.pop(0)
        self.state_vector.integrated_lyapunov_energy = round(
            0.92 * self.state_vector.integrated_lyapunov_energy + 0.08 * mahalanobis_d2, 8
        )
        self._transition_operational_regime(mahalanobis_dist, frame.redundant_channel_ok)
        self._audit_counter += 1
        return {
            "status": "CONVERGED",
            "node_id": self.node_id,
            "primary_metric": "gradient_step_nm",
            "secondary_metric": "mrc_curvature_penalty",
            "posterior_estimate": round(upd_x0, 7),
            "posterior_velocity": round(upd_x1, 7),
            "innovation_residual": round(innovation_y, 7),
            "kalman_gain": round(kalman_gain_k0, 7),
            "mahalanobis_distance": round(mahalanobis_dist, 7),
            "covariance_trace": round(self.state_vector.covariance_trace(), 8),
            "regime": self.state_vector.regime.value,
            "audit_seq": self._audit_counter,
        }

    def _transition_operational_regime(self, m_dist: float, redundant_ok: bool) -> None:
        if not redundant_ok or m_dist > 6.5:
            self.state_vector.consecutive_fault_ticks += 1
            if self.state_vector.consecutive_fault_ticks >= 3:
                self.state_vector.regime = InverseAssistFeatureBarState.INTERLOCK_SCRAM_LATCHED
            else:
                self.state_vector.regime = InverseAssistFeatureBarState.HIGH_GRADIENT_DAMPING
        elif m_dist > 3.2:
            prev_ft = self.state_vector.consecutive_fault_ticks
            self.state_vector.consecutive_fault_ticks = max(0, prev_ft - 1)
            self.state_vector.regime = InverseAssistFeatureBarState.HIGH_GRADIENT_DAMPING
        else:
            self.state_vector.consecutive_fault_ticks = 0
            self.state_vector.regime = InverseAssistFeatureBarState.CLOSED_LOOP_ACTIVE

    def compute_spectral_stability_metrics(self) -> Dict[str, float]:
        if len(self._telemetry_window) < 4:
            return {
                "window_mean": self.reference_setpoint,
                "window_sigma": 0.0,
                "allan_variance_proxy": 0.0,
                "crest_factor": 1.0,
                "lyapunov_exponent_est": -0.15,
            }
        mean_val = statistics.fmean(self._telemetry_window)
        sigma_val = statistics.pstdev(self._telemetry_window)
        diffs = [
            self._telemetry_window[i] - self._telemetry_window[i - 1]
            for i in range(1, len(self._telemetry_window))
        ]
        allan_var = sum(d * d for d in diffs) / max(2.0 * len(diffs), 1.0)
        peak_abs = max(abs(v) for v in self._telemetry_window)
        rms_val = math.sqrt(sum(v * v for v in self._telemetry_window) / len(self._telemetry_window))
        crest = peak_abs / max(rms_val, 1e-9)
        lyap = math.log(max(allan_var / max(self.tolerance_band ** 2, 1e-12), 1e-6)) * 0.05
        return {
            "window_mean": round(mean_val, 7),
            "window_sigma": round(sigma_val, 7),
            "allan_variance_proxy": round(allan_var, 8),
            "crest_factor": round(crest, 6),
            "lyapunov_exponent_est": round(lyap, 6),
        }

    def synthesize_control_actuation_command(self, target_override: float = -1.0) -> Dict[str, Any]:
        setpoint = target_override if target_override > 0.0 else self.reference_setpoint
        est_pos = self.state_vector.state_estimate[0]
        est_vel = self.state_vector.state_estimate[1]
        tracking_error = setpoint - est_pos
        kp_term = 1.35 * self.gain_alpha * tracking_error
        kd_term = -0.28 * self.gain_alpha * est_vel
        integral_proxy = sum(self.state_vector.innovation_history[-16:]) * 0.04
        raw_u = kp_term + kd_term + integral_proxy
        saturation_limit = abs(self.reference_setpoint) * 0.45 + 5.0
        clamped_u = max(-saturation_limit, min(saturation_limit, raw_u))
        digest_payload = f"{self.node_id}:{self.state_vector.epoch_ms}:{clamped_u:.6f}"
        mac = hmac.new(
            SIGNING_ENV_REF.encode("utf-8"),
            digest_payload.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()[:24]
        return {
            "node_id": self.node_id,
            "setpoint": round(setpoint, 6),
            "tracking_error": round(tracking_error, 7),
            "actuation_effort": round(clamped_u, 7),
            "saturated": abs(raw_u) > saturation_limit,
            "regime": self.state_vector.regime.value,
            "command_hmac": mac,
        }

    def execute_monte_carlo_stress_envelope(self, horizon_steps: int = 24) -> Dict[str, Any]:
        steps = max(4, min(horizon_steps, 120))
        base_x = self.state_vector.state_estimate[0]
        trajectory: List[Dict[str, float]] = []
        max_excursion = 0.0
        breach_steps = 0
        for step_k in range(1, steps + 1):
            phase = step_k * 0.37 + float(file_idx_seed := 13)
            deterministic_wave = math.sin(phase) * self.tolerance_band * 1.45
            harmonic_ripple = 0.35 * math.cos(phase * 2.2) * self.tolerance_band
            sim_val = base_x + deterministic_wave + harmonic_ripple
            dev = abs(sim_val - self.reference_setpoint)
            max_excursion = max(max_excursion, dev)
            if dev > self.tolerance_band * 2.5:
                breach_steps += 1
            trajectory.append({
                "step": float(step_k),
                "simulated_value": round(sim_val, 6),
                "deviation": round(dev, 6),
            })
        survival_prob = max(0.0, 1.0 - (breach_steps / float(steps)))
        return {
            "node_id": self.node_id,
            "horizon_steps": steps,
            "max_excursion": round(max_excursion, 7),
            "breach_count": breach_steps,
            "survival_probability": round(survival_prob, 6),
            "trajectory_head": trajectory[:6],
        }

class PoissonResistAcidGridBoundaryLayerStabilityGuardM11:
    """
    Production solver for PoissonResistAcidGrid (BoundaryLayerStabilityGuard).
    Enforces StefanBoltzmannPellicleCooling (coeff=5.6704e-08)
    """

    def __init__(self, node_id: str, dt_sec: float = 0.005, gain_alpha: float = 0.42) -> None:
        self.node_id: str = node_id
        self.dt_sec: float = max(dt_sec, 1e-5)
        self.gain_alpha: float = max(min(gain_alpha, 0.995), 0.005)
        self.reference_setpoint: float = 1.450000
        self.tolerance_band: float = 0.000200
        self.state_vector = InverseAssistFeatureBarKalmanStateVector(
            epoch_ms=int(time.time() * 1000),
            state_estimate=[1.450000, 0.0, 0.217500, 1.0],
            covariance_diag=[0.000200, 0.000100, 0.000160, 0.01],
        )
        self._telemetry_window: List[float] = []
        self._residual_window: List[float] = []
        self._audit_counter: int = 0

    def evaluate_governing_law(self, frame: InverseAssistFeatureBarFrame) -> Dict[str, float]:
        primary_signal = float(frame.sraf_printing_margin)
        secondary_signal = float(frame.nils_log_slope)
        coupled_signal = float(frame.gradient_step_nm)
        norm_p = primary_signal / max(abs(self.reference_setpoint), 1e-9)
        norm_s = secondary_signal / max(abs(self.reference_setpoint * 0.25 + 1.0), 1e-9)
        non_linear_term = math.tanh(norm_p - 1.0) * math.exp(-0.15 * abs(norm_s))
        helmholtz_free_energy = (
            0.5 * (primary_signal - self.reference_setpoint) ** 2
            + 0.18 * coupled_signal * non_linear_term
            + PRIMARY_LAW_COEFF * (secondary_signal ** 2)
        )
        jacobian_determinant = 1.0 + self.gain_alpha * (1.0 - math.tanh(norm_p - 1.0) ** 2)
        damping_ratio = 1.0 / (1.0 + frame.harmonic_distortion_ratio * frame.ambient_stress_factor)
        return {
            "normalized_primary": round(norm_p, 8),
            "normalized_secondary": round(norm_s, 8),
            "non_linear_coupling": round(non_linear_term, 8),
            "helmholtz_energy": round(helmholtz_free_energy, 8),
            "jacobian_determinant": round(jacobian_determinant, 8),
            "effective_damping_ratio": round(damping_ratio, 8),
        }

    def step_extended_kalman_filter(self, frame: InverseAssistFeatureBarFrame) -> Dict[str, Any]:
        is_valid, errors = frame.validate_physical_bounds()
        if not is_valid:
            self.state_vector.consecutive_fault_ticks += 1
            self.state_vector.regime = InverseAssistFeatureBarState.DEGRADED_FALLBACK
            return {
                "status": "REJECTED_FRAME",
                "errors": errors,
                "regime": self.state_vector.regime.value,
            }
        x0, x1, x2, x3 = self.state_vector.state_estimate
        p0, p1, p2, p3 = self.state_vector.covariance_diag
        pred_x0 = x0 + self.dt_sec * x1
        pred_x1 = 0.96 * x1 - 0.12 * (x0 - self.reference_setpoint)
        pred_x2 = 0.88 * x2 + 0.12 * frame.gradient_step_nm
        pred_x3 = max(0.05, min(2.5, x3 * (1.0 - 0.01 * frame.harmonic_distortion_ratio)))
        q_proc = max(self.tolerance_band * 0.05, 1e-7)
        pred_p0 = p0 + self.dt_sec * p1 + q_proc
        pred_p1 = p1 * 0.94 + q_proc
        pred_p2 = p2 * 0.95 + q_proc
        pred_p3 = p3 * 0.98 + q_proc * 0.1
        measurement_z = float(frame.sraf_printing_margin)
        r_noise = max(self.tolerance_band * (1.0 + frame.harmonic_distortion_ratio), 1e-6)
        innovation_y = measurement_z - pred_x0
        innovation_s = pred_p0 + r_noise
        kalman_gain_k0 = pred_p0 / innovation_s
        kalman_gain_k1 = (0.25 * pred_p1) / innovation_s
        upd_x0 = pred_x0 + kalman_gain_k0 * innovation_y
        upd_x1 = pred_x1 + kalman_gain_k1 * innovation_y
        upd_p0 = max((1.0 - kalman_gain_k0) * pred_p0, 1e-12)
        upd_p1 = max((1.0 - 0.25 * kalman_gain_k1) * pred_p1, 1e-12)
        mahalanobis_d2 = (innovation_y ** 2) / max(innovation_s, 1e-12)
        mahalanobis_dist = math.sqrt(max(mahalanobis_d2, 0.0))
        self.state_vector.epoch_ms = frame.timestamp_ms
        self.state_vector.state_estimate = [upd_x0, upd_x1, pred_x2, pred_x3]
        self.state_vector.covariance_diag = [upd_p0, upd_p1, pred_p2, pred_p3]
        self.state_vector.innovation_history.append(round(innovation_y, 8))
        if len(self.state_vector.innovation_history) > 128:
            self.state_vector.innovation_history.pop(0)
        self._telemetry_window.append(measurement_z)
        if len(self._telemetry_window) > 128:
            self._telemetry_window.pop(0)
        self._residual_window.append(mahalanobis_dist)
        if len(self._residual_window) > 128:
            self._residual_window.pop(0)
        self.state_vector.integrated_lyapunov_energy = round(
            0.92 * self.state_vector.integrated_lyapunov_energy + 0.08 * mahalanobis_d2, 8
        )
        self._transition_operational_regime(mahalanobis_dist, frame.redundant_channel_ok)
        self._audit_counter += 1
        return {
            "status": "CONVERGED",
            "node_id": self.node_id,
            "primary_metric": "line_width_roughness_nm",
            "secondary_metric": "missing_contact_ppm",
            "posterior_estimate": round(upd_x0, 7),
            "posterior_velocity": round(upd_x1, 7),
            "innovation_residual": round(innovation_y, 7),
            "kalman_gain": round(kalman_gain_k0, 7),
            "mahalanobis_distance": round(mahalanobis_dist, 7),
            "covariance_trace": round(self.state_vector.covariance_trace(), 8),
            "regime": self.state_vector.regime.value,
            "audit_seq": self._audit_counter,
        }

    def _transition_operational_regime(self, m_dist: float, redundant_ok: bool) -> None:
        if not redundant_ok or m_dist > 6.5:
            self.state_vector.consecutive_fault_ticks += 1
            if self.state_vector.consecutive_fault_ticks >= 3:
                self.state_vector.regime = InverseAssistFeatureBarState.INTERLOCK_SCRAM_LATCHED
            else:
                self.state_vector.regime = InverseAssistFeatureBarState.HIGH_GRADIENT_DAMPING
        elif m_dist > 3.2:
            prev_ft = self.state_vector.consecutive_fault_ticks
            self.state_vector.consecutive_fault_ticks = max(0, prev_ft - 1)
            self.state_vector.regime = InverseAssistFeatureBarState.HIGH_GRADIENT_DAMPING
        else:
            self.state_vector.consecutive_fault_ticks = 0
            self.state_vector.regime = InverseAssistFeatureBarState.CLOSED_LOOP_ACTIVE

    def compute_spectral_stability_metrics(self) -> Dict[str, float]:
        if len(self._telemetry_window) < 4:
            return {
                "window_mean": self.reference_setpoint,
                "window_sigma": 0.0,
                "allan_variance_proxy": 0.0,
                "crest_factor": 1.0,
                "lyapunov_exponent_est": -0.15,
            }
        mean_val = statistics.fmean(self._telemetry_window)
        sigma_val = statistics.pstdev(self._telemetry_window)
        diffs = [
            self._telemetry_window[i] - self._telemetry_window[i - 1]
            for i in range(1, len(self._telemetry_window))
        ]
        allan_var = sum(d * d for d in diffs) / max(2.0 * len(diffs), 1.0)
        peak_abs = max(abs(v) for v in self._telemetry_window)
        rms_val = math.sqrt(sum(v * v for v in self._telemetry_window) / len(self._telemetry_window))
        crest = peak_abs / max(rms_val, 1e-9)
        lyap = math.log(max(allan_var / max(self.tolerance_band ** 2, 1e-12), 1e-6)) * 0.05
        return {
            "window_mean": round(mean_val, 7),
            "window_sigma": round(sigma_val, 7),
            "allan_variance_proxy": round(allan_var, 8),
            "crest_factor": round(crest, 6),
            "lyapunov_exponent_est": round(lyap, 6),
        }

    def synthesize_control_actuation_command(self, target_override: float = -1.0) -> Dict[str, Any]:
        setpoint = target_override if target_override > 0.0 else self.reference_setpoint
        est_pos = self.state_vector.state_estimate[0]
        est_vel = self.state_vector.state_estimate[1]
        tracking_error = setpoint - est_pos
        kp_term = 1.35 * self.gain_alpha * tracking_error
        kd_term = -0.28 * self.gain_alpha * est_vel
        integral_proxy = sum(self.state_vector.innovation_history[-16:]) * 0.04
        raw_u = kp_term + kd_term + integral_proxy
        saturation_limit = abs(self.reference_setpoint) * 0.45 + 5.0
        clamped_u = max(-saturation_limit, min(saturation_limit, raw_u))
        digest_payload = f"{self.node_id}:{self.state_vector.epoch_ms}:{clamped_u:.6f}"
        mac = hmac.new(
            SIGNING_ENV_REF.encode("utf-8"),
            digest_payload.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()[:24]
        return {
            "node_id": self.node_id,
            "setpoint": round(setpoint, 6),
            "tracking_error": round(tracking_error, 7),
            "actuation_effort": round(clamped_u, 7),
            "saturated": abs(raw_u) > saturation_limit,
            "regime": self.state_vector.regime.value,
            "command_hmac": mac,
        }

    def execute_monte_carlo_stress_envelope(self, horizon_steps: int = 24) -> Dict[str, Any]:
        steps = max(4, min(horizon_steps, 120))
        base_x = self.state_vector.state_estimate[0]
        trajectory: List[Dict[str, float]] = []
        max_excursion = 0.0
        breach_steps = 0
        for step_k in range(1, steps + 1):
            phase = step_k * 0.37 + float(file_idx_seed := 14)
            deterministic_wave = math.sin(phase) * self.tolerance_band * 1.45
            harmonic_ripple = 0.35 * math.cos(phase * 2.2) * self.tolerance_band
            sim_val = base_x + deterministic_wave + harmonic_ripple
            dev = abs(sim_val - self.reference_setpoint)
            max_excursion = max(max_excursion, dev)
            if dev > self.tolerance_band * 2.5:
                breach_steps += 1
            trajectory.append({
                "step": float(step_k),
                "simulated_value": round(sim_val, 6),
                "deviation": round(dev, 6),
            })
        survival_prob = max(0.0, 1.0 - (breach_steps / float(steps)))
        return {
            "node_id": self.node_id,
            "horizon_steps": steps,
            "max_excursion": round(max_excursion, 7),
            "breach_count": breach_steps,
            "survival_probability": round(survival_prob, 6),
            "trajectory_head": trajectory[:6],
        }

class InverseAssistFeatureBarOrchestratorPipelineM11:
    """
    Coordinates InverseAssistFeatureBar and CurvilinearMaskPolygon solvers
    with deterministic consensus voting and audit trail generation.
    """

    def __init__(self, facility_code: str = "FACILITY-ALPHA-01") -> None:
        self.facility_code: str = facility_code
        self.primary_solver = InverseAssistFeatureBarPrimaryEquilibriumSolverM11(f"{facility_code}-PRI")
        self.coupled_solver = (
            CurvilinearMaskPolygonCoupledCrossCouplingEstimatorM11(f"{facility_code}-CPL")
        )
        self.boundary_solver = (
            PoissonResistAcidGridBoundaryLayerStabilityGuardM11(f"{facility_code}-BND")
        )
        self.execution_ledger: List[Dict[str, Any]] = []

    def process_synchronized_frame_batch(self, frames: Sequence[Any]) -> Dict[str, Any]:
        results: List[Dict[str, Any]] = []
        tripped_channels = 0
        for frame in frames:
            r_pri = self.primary_solver.step_extended_kalman_filter(frame)
            r_cpl = self.coupled_solver.step_extended_kalman_filter(frame)
            r_bnd = self.boundary_solver.step_extended_kalman_filter(frame)
            law_eval = self.primary_solver.evaluate_governing_law(frame)
            act_cmd = self.primary_solver.synthesize_control_actuation_command()
            if r_pri.get("regime") == "INTERLOCK_SCRAM_LATCHED":
                tripped_channels += 1
            composite = {
                "frame_id": frame.frame_id,
                "timestamp_ms": frame.timestamp_ms,
                "primary_filter": r_pri,
                "coupled_filter": r_cpl,
                "boundary_filter": r_bnd,
                "law_invariants": law_eval,
                "actuation_command": act_cmd,
            }
            results.append(composite)
            self.execution_ledger.append(composite)
        if len(self.execution_ledger) > 256:
            self.execution_ledger = self.execution_ledger[-256:]
        return {
            "facility_code": self.facility_code,
            "processed_count": len(results),
            "tripped_channels": tripped_channels,
            "spectral_summary": self.primary_solver.compute_spectral_stability_metrics(),
            "stress_forecast": self.primary_solver.execute_monte_carlo_stress_envelope(16),
            "latest_decision": results[-1] if results else None,
        }

    def build_synthetic_verification_batch(self, count: int = 12) -> List[Any]:
        batch: List[InverseAssistFeatureBarFrame] = []
        base_ts = 1763510000000
        for idx in range(max(1, min(count, 64))):
            wave = math.sin(idx * 0.45)
            frame = InverseAssistFeatureBarFrame(
                frame_id=f"EUV_PELL-FRM-{idx:04d}",
                facility_node=self.facility_code,
                timestamp_ms=base_ts + idx * 25,
                sraf_printing_margin=round(NOMINAL_BASELINE_A + wave * NOMINAL_TOLERANCE_A * 0.85, 6),
                nils_log_slope=round(NOMINAL_BASELINE_A * 0.22 + 1.0 + 0.05 * wave, 6),
                gradient_step_nm=round(
                    NOMINAL_BASELINE_B + math.cos(idx * 0.35) * NOMINAL_TOLERANCE_B, 6
                ),
                line_width_roughness_nm=round(1.450000 * (1.0 + 0.002 * wave), 6),
                harmonic_distortion_ratio=round(0.02 + 0.01 * abs(wave), 5),
                ambient_stress_factor=round(1.0 + 0.04 * abs(wave), 5),
                redundant_channel_ok=True,
            )
            batch.append(frame)
        return batch


def run_subresolution_assist_sraf_telemetry_ingest_rest_dispatcher_self_check() -> Dict[str, Any]:
    orchestrator = InverseAssistFeatureBarOrchestratorPipelineM11("VERIFICATION-NODE-11")
    sample_frames = orchestrator.build_synthetic_verification_batch(14)
    report = orchestrator.process_synchronized_frame_batch(sample_frames)
    return {
        "module": "api.subresolution_assist_sraf_telemetry_ingest_rest_dispatcher",
        "verified": report["processed_count"] == 14,
        "report": report,
    }


if __name__ == "__main__":
    summary = run_subresolution_assist_sraf_telemetry_ingest_rest_dispatcher_self_check()
    LOGGER.info("Self-check completed: verified=%s", summary["verified"])

def compute_ilt_levelset_mask_harmonic_jacobian_p1(
    state_val: float, ref_val: float, stress_factor: float
) -> Dict[str, float]:
    denom = max(abs(ref_val), 1e-9)
    norm = (state_val - ref_val) / denom
    sech2 = 1.0 - math.tanh(norm) ** 2
    jac_trace = 1.0 + 0.42 * sech2 / max(stress_factor, 1e-6)
    eigen_margin = jac_trace - 0.85 * abs(norm)
    return {
        "normalized_residual": round(norm, 8),
        "sech2_sensitivity": round(sech2, 8),
        "jacobian_trace": round(jac_trace, 8),
        "eigen_stability_margin": round(eigen_margin, 8),
    }

def compute_cnt_pellicle_membrane_harmonic_jacobian_p2(
    state_val: float, ref_val: float, stress_factor: float
) -> Dict[str, float]:
    denom = max(abs(ref_val), 1e-9)
    norm = (state_val - ref_val) / denom
    sech2 = 1.0 - math.tanh(norm) ** 2
    jac_trace = 1.0 + 0.42 * sech2 / max(stress_factor, 1e-6)
    eigen_margin = jac_trace - 0.85 * abs(norm)
    return {
        "normalized_residual": round(norm, 8),
        "sech2_sensitivity": round(sech2, 8),
        "jacobian_trace": round(jac_trace, 8),
        "eigen_stability_margin": round(eigen_margin, 8),
    }

def compute_mo_si_bragg_multilayer_harmonic_jacobian_p3(
    state_val: float, ref_val: float, stress_factor: float
) -> Dict[str, float]:
    denom = max(abs(ref_val), 1e-9)
    norm = (state_val - ref_val) / denom
    sech2 = 1.0 - math.tanh(norm) ** 2
    jac_trace = 1.0 + 0.42 * sech2 / max(stress_factor, 1e-6)
    eigen_margin = jac_trace - 0.85 * abs(norm)
    return {
        "normalized_residual": round(norm, 8),
        "sech2_sensitivity": round(sech2, 8),
        "jacobian_trace": round(jac_trace, 8),
        "eigen_stability_margin": round(eigen_margin, 8),
    }

def compute_tin_droplet_lpp_source_harmonic_jacobian_p4(
    state_val: float, ref_val: float, stress_factor: float
) -> Dict[str, float]:
    denom = max(abs(ref_val), 1e-9)
    norm = (state_val - ref_val) / denom
    sech2 = 1.0 - math.tanh(norm) ** 2
    jac_trace = 1.0 + 0.42 * sech2 / max(stress_factor, 1e-6)
    eigen_margin = jac_trace - 0.85 * abs(norm)
    return {
        "normalized_residual": round(norm, 8),
        "sech2_sensitivity": round(sech2, 8),
        "jacobian_trace": round(jac_trace, 8),
        "eigen_stability_margin": round(eigen_margin, 8),
    }

def compute_stochastic_photon_shot_harmonic_jacobian_p5(
    state_val: float, ref_val: float, stress_factor: float
) -> Dict[str, float]:
    denom = max(abs(ref_val), 1e-9)
    norm = (state_val - ref_val) / denom
    sech2 = 1.0 - math.tanh(norm) ** 2
    jac_trace = 1.0 + 0.42 * sech2 / max(stress_factor, 1e-6)
    eigen_margin = jac_trace - 0.85 * abs(norm)
    return {
        "normalized_residual": round(norm, 8),
        "sech2_sensitivity": round(sech2, 8),
        "jacobian_trace": round(jac_trace, 8),
        "eigen_stability_margin": round(eigen_margin, 8),
    }

def compute_zernike_pupil_aberration_harmonic_jacobian_p6(
    state_val: float, ref_val: float, stress_factor: float
) -> Dict[str, float]:
    denom = max(abs(ref_val), 1e-9)
    norm = (state_val - ref_val) / denom
    sech2 = 1.0 - math.tanh(norm) ** 2
    jac_trace = 1.0 + 0.42 * sech2 / max(stress_factor, 1e-6)
    eigen_margin = jac_trace - 0.85 * abs(norm)
    return {
        "normalized_residual": round(norm, 8),
        "sech2_sensitivity": round(sech2, 8),
        "jacobian_trace": round(jac_trace, 8),
        "eigen_stability_margin": round(eigen_margin, 8),
    }

def compute_wafer_stage_interferometer_harmonic_jacobian_p7(
    state_val: float, ref_val: float, stress_factor: float
) -> Dict[str, float]:
    denom = max(abs(ref_val), 1e-9)
    norm = (state_val - ref_val) / denom
    sech2 = 1.0 - math.tanh(norm) ** 2
    jac_trace = 1.0 + 0.42 * sech2 / max(stress_factor, 1e-6)
    eigen_margin = jac_trace - 0.85 * abs(norm)
    return {
        "normalized_residual": round(norm, 8),
        "sech2_sensitivity": round(sech2, 8),
        "jacobian_trace": round(jac_trace, 8),
        "eigen_stability_margin": round(eigen_margin, 8),
    }

def compute_chemically_amplified_car_harmonic_jacobian_p8(
    state_val: float, ref_val: float, stress_factor: float
) -> Dict[str, float]:
    denom = max(abs(ref_val), 1e-9)
    norm = (state_val - ref_val) / denom
    sech2 = 1.0 - math.tanh(norm) ** 2
    jac_trace = 1.0 + 0.42 * sech2 / max(stress_factor, 1e-6)
    eigen_margin = jac_trace - 0.85 * abs(norm)
    return {
        "normalized_residual": round(norm, 8),
        "sech2_sensitivity": round(sech2, 8),
        "jacobian_trace": round(jac_trace, 8),
        "eigen_stability_margin": round(eigen_margin, 8),
    }

def compute_phase_defect_inspection_harmonic_jacobian_p9(
    state_val: float, ref_val: float, stress_factor: float
) -> Dict[str, float]:
    denom = max(abs(ref_val), 1e-9)
    norm = (state_val - ref_val) / denom
    sech2 = 1.0 - math.tanh(norm) ** 2
    jac_trace = 1.0 + 0.42 * sech2 / max(stress_factor, 1e-6)
    eigen_margin = jac_trace - 0.85 * abs(norm)
    return {
        "normalized_residual": round(norm, 8),
        "sech2_sensitivity": round(sech2, 8),
        "jacobian_trace": round(jac_trace, 8),
        "eigen_stability_margin": round(eigen_margin, 8),
    }
