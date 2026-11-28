"""One-off local latency measurements, separate from LIVE session metrics.

Values come from the AI repository's MODEL_CPU_MPS_BENCHMARK_2026-11-26.md.
Models use different inputs; these values are not accuracy or F1 scores.
"""

from app.schemas.contracts import ModelLatencyBenchmark

_SOURCE = "docs/model_latency_benchmark_2026-11-26.md"
_HARDWARE = "MacBook Pro M4 Pro, 24 GB RAM"
_DATE = "2026-11-26"


def _benchmark(
    cpu_ms: float, mps_ms: float, observations: int,
    input_description: str, mps_experimental: bool = False,
) -> ModelLatencyBenchmark:
    return ModelLatencyBenchmark(
        cpu_median_ms=cpu_ms,
        mps_median_ms=mps_ms,
        observations=observations,
        measured_at=_DATE,
        hardware=_HARDWARE,
        input_description=input_description,
        mps_experimental=mps_experimental,
        source=_SOURCE,
    )


MODEL_LATENCY_BENCHMARKS = {
    "full075": _benchmark(4082, 1800, 2, "4 frame, 2 cảnh demo; CPU FP32, MPS FP16"),
    "scratch110k": _benchmark(149.88, 386.20, 3, "16 frame, 3 đoạn video"),
    "pbl6:online_lvc_chapter_scratch": _benchmark(
        174.54, 104.46, 3, "8 frame, 3 đoạn video", True
    ),
    "pbl6:online_lvc_scratch": _benchmark(
        107.68, 62.47, 3, "8 frame, 3 đoạn video", True
    ),
    "pbl6:temporal_attn_scratch": _benchmark(
        109.10, 38.71, 3, "8 frame, 3 đoạn video", True
    ),
    "pbl6:s2vt_scratch": _benchmark(80.93, 28.58, 3, "8 frame, 3 đoạn video", True),
}
