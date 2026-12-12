"""Local Audiobox inference on one explicitly bounded excerpt."""

import hashlib
import json
import math
from pathlib import Path
import resource
import sys


def run(request):
    import numpy as np
    import soundfile as sf
    from scipy.signal import resample_poly
    import torch
    from audiobox_aesthetics.infer import initialize_predictor

    source = Path(request["path"])
    info = sf.info(source)
    if not 0 < info.duration <= 10 or info.channels > 8 or info.samplerate > 384000:
        raise ValueError("Expected a bounded audio excerpt")
    data, sr = sf.read(source, dtype="float32", always_2d=True)
    if not np.isfinite(data).all():
        raise ValueError("Nonfinite audio")
    g = math.gcd(sr, 16000)
    view = np.asarray(resample_poly(data.mean(axis=1), 16000 // g, sr // g), dtype="<f4")
    torch.set_num_threads(2)
    rows = []
    device = "cpu"
    if np.max(np.abs(view)) > 1e-6:
        predictor = initialize_predictor(ckpt=request["checkpoint"])
        device = predictor.device.type
        with torch.inference_mode():
            axes = predictor.forward(
                [{"path": torch.from_numpy(view)[None, :], "sample_rate": 16000}]
            )[0]
        rows.append({k: float(axes[k]) for k in ("PQ", "PC", "CE", "CU")})
    limits = ["Uncalibrated model estimates. Human selection remains independent."]
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return dict(
        result=dict(
            status="complete" if rows else "undetermined", hypotheses=rows, limitations=limits
        ),
        source_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
        view_sha256=hashlib.sha256(view.tobytes()).hexdigest(),
        duration_seconds=info.duration,
        sample_rate_hz=16000,
        transformations=["channel mean", "polyphase to 16 kHz"],
        runtime_backend=device,
        limitations=limits,
        peak_memory_mib=rss / (1024**2 if sys.platform == "darwin" else 1024),
    )


if __name__ == "__main__":
    Path(sys.argv[2]).write_text(
        json.dumps(run(json.loads(Path(sys.argv[1]).read_text())), allow_nan=False)
    )
