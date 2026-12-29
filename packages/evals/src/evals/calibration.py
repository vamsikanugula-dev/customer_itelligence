"""Judge calibration with Rogan-Gladen correction (U3)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

MIN_CALIBRATION_LABELS = 100


@dataclass(frozen=True)
class JudgeCalibration:
    n: int
    sensitivity: float
    specificity: float
    observed_pass_rate: float
    corrected_pass_rate: float | None
    status: str
    diagnostic_only: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "n": self.n,
            "sensitivity": self.sensitivity,
            "specificity": self.specificity,
            "observed_pass_rate": self.observed_pass_rate,
            "corrected_pass_rate": self.corrected_pass_rate,
            "status": self.status,
            "diagnostic_only": self.diagnostic_only,
        }


def rogan_gladen(
    observed: float,
    sensitivity: float,
    specificity: float,
) -> float:
    denominator = sensitivity + specificity - 1
    if denominator <= 0:
        raise ValueError("Rogan-Gladen denominator must be positive")
    return (observed + specificity - 1) / denominator


def calibrate_judge(
    human_labels: Sequence[bool],
    judge_labels: Sequence[bool],
) -> JudgeCalibration:
    if len(human_labels) != len(judge_labels):
        raise ValueError("Human and judge labels must have the same length")
    n = len(human_labels)
    if n < MIN_CALIBRATION_LABELS:
        return JudgeCalibration(
            n=n,
            sensitivity=0.0,
            specificity=0.0,
            observed_pass_rate=0.0,
            corrected_pass_rate=None,
            status="insufficient labels: n < 100",
        )
    positives = [i for i, label in enumerate(human_labels) if label]
    negatives = [i for i, label in enumerate(human_labels) if not label]
    sensitivity = (
        sum(1 for i in positives if judge_labels[i]) / len(positives)
        if positives
        else 0.0
    )
    specificity = (
        sum(1 for i in negatives if not judge_labels[i]) / len(negatives)
        if negatives
        else 0.0
    )
    observed = sum(1 for label in judge_labels if label) / n
    corrected: float | None
    if sensitivity + specificity <= 1:
        corrected = None
        status = "unidentifiable judge (sens + spec <= 1)"
    else:
        corrected = max(0.0, min(1.0, rogan_gladen(observed, sensitivity, specificity)))
        status = "calibrated"
    return JudgeCalibration(
        n=n,
        sensitivity=sensitivity,
        specificity=specificity,
        observed_pass_rate=observed,
        corrected_pass_rate=corrected,
        status=status,
    )
