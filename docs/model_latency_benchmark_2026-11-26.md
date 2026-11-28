# Model inference latency measured on MacBook Pro M4 Pro

These values were transcribed from the AI repository's
`MODEL_CPU_MPS_BENCHMARK_2026-11-26.md`. Measurements used a MacBook Pro M4 Pro
with 24 GB RAM, macOS 15.4, Python 3.11.9, and PyTorch 2.5.1. Each model ran in
its own process, after one warm-up, with MPS synchronized around each timing.

| Model ID | CPU median (ms) | MPS median (ms) | Observations |
| --- | ---: | ---: | ---: |
| `full075` | 4082 | 1800 | 2 |
| `scratch110k` | 149.88 | 386.20 | 3 |
| `pbl6:online_lvc_chapter_scratch` | 174.54 | 104.46 | 3 |
| `pbl6:online_lvc_scratch` | 107.68 | 62.47 | 3 |
| `pbl6:temporal_attn_scratch` | 109.10 | 38.71 | 3 |
| `pbl6:s2vt_scratch` | 80.93 | 28.58 | 3 |

Full075 used four frames from two scenes in `demo.mp4`; CPU ran FP32 and MPS
ran FP16. Scratch110k used 16 frames per clip, and PBL6 models used eight
frames per clip from three clips in `sample_trinhcaphe_22s.mp4`. The four PBL6
MPS measurements were experimental, with unsupported operations falling back
to CPU; their current service runtime uses CPU.

Times include model inference only. They exclude frame collection, network
transfer, person detection, multi-region handling, and chapter summarization.
Because the inputs and outputs differ, these rows do not compare model quality
or constitute accuracy/F1 measurements. Current LIVE session latency metrics
are computed separately from persisted events.
