"""A2 local acoustic comparison: register-aware pitch + chroma alignment coverage."""
from __future__ import annotations

from pathlib import Path
import subprocess

from score2audio.adapters.base import build_popen_args
from score2audio.errors import ExitCode, Score2AudioError
from score2audio.workspace import sha256_file

SR = 16000
HOP = 1600
STEP = HOP / SR
NFFT = 8192
SCHEMA = "score2audio-audio-compare-v2"

PITCH_MIN = 0.65
CHROMA_MIN = 0.75
REGISTER_GAP = 0.20


def _require_numpy_scipy():
    try:
        import numpy as np  # type: ignore[import-not-found]
        from scipy.ndimage import median_filter  # type: ignore[import-not-found]
        from scipy.signal import stft  # type: ignore[import-not-found]
    except ImportError as exc:
        raise Score2AudioError(
            ExitCode.MISSING_DEPENDENCY,
            "音訊比對需要 numpy 與 scipy。請安裝：`uv pip install 'score2audio[audio-review]'`",
        ) from exc
    return np, stft, median_filter


def decode_audio(path: Path, ffmpeg: str = "ffmpeg"):
    np, _, _ = _require_numpy_scipy()
    resolved = Path(path).resolve(strict=True)
    if not resolved.is_file():
        raise ValueError("需要本機音訊檔，不接受網址。")
    cmd = [
        str(ffmpeg),
        "-nostdin",
        "-v",
        "error",
        "-xerror",
        "-i",
        str(resolved),
        "-vn",
        "-ac",
        "1",
        "-ar",
        str(SR),
        "-f",
        "f32le",
        "-",
    ]
    proc = subprocess.run(
        build_popen_args(cmd),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=180,
    )
    if proc.returncode:
        raise ValueError("FFmpeg 無法完整解碼本機音檔。")
    y = np.frombuffer(proc.stdout, dtype="<f4")
    if len(y) < SR or len(y) > SR * 1800 or not np.isfinite(y).all():
        raise ValueError("每份音檔需介於 1 秒與 30 分鐘，且可正常解碼。")
    return y


def _unit(x, np):
    return x / np.maximum(np.linalg.norm(x, axis=-1, keepdims=True), 1e-12)


def extract_features(y) -> dict:
    np, stft, _ = _require_numpy_scipy()
    f, t, z = stft(y, fs=SR, nperseg=NFFT, noverlap=NFFT - HOP, boundary="zeros")
    amp = np.abs(z).T
    energy = np.sqrt(np.sum(amp**2, axis=1))
    high = np.max(energy)
    if high < 1e-7:
        raise ValueError("參考音訊或候選音訊近乎靜音。")
    active = np.flatnonzero(energy > high * 10 ** (-42 / 20))
    if len(active) < 10:
        raise ValueError("有效演奏區段不足。")
    lo, hi = active[0], active[-1] + 1
    mids = np.arange(24, 109)
    targets = 440 * 2.0 ** ((mids - 69) / 12)
    grid = np.array([np.interp(targets, f, a) for a in amp])
    grid = np.log1p(grid / max(high * 0.002, 1e-10))
    chroma = np.stack([grid[:, mids % 12 == k].sum(axis=1) for k in range(12)], axis=1)
    pitch = _unit(grid, np)
    chroma = _unit(chroma, np)
    flux = np.maximum(0, np.diff(pitch, axis=0, prepend=pitch[:1])).sum(axis=1)
    db = 20 * np.log10(np.maximum(energy, 1e-12) / high)
    return {
        "pitch": pitch[lo:hi],
        "chroma": chroma[lo:hi],
        "flux": flux[lo:hi],
        "db": db[lo:hi],
        "start": float(t[lo]),
        "end": float(t[hi - 1]),
        "duration": float(len(y) / SR),
        "n": len(y),
    }


def align_features(a: dict, b: dict):
    np, _, _ = _require_numpy_scipy()
    n, m = len(a["pitch"]), len(b["pitch"])
    band = max(15, int(m * 0.10), abs(m - n) // 10)
    if n * m > 24_000_000:
        raise ValueError("對齊矩陣過大，請依樂章分段。")
    cost = np.clip(
        1 - (0.70 * (a["chroma"] @ b["chroma"].T) + 0.30 * (a["pitch"] @ b["pitch"].T)),
        0,
        1,
    )
    acc = np.full((n + 1, m + 1), np.inf, dtype=np.float32)
    back = np.zeros((n + 1, m + 1), dtype=np.uint8)
    acc[0, 0] = 0
    for i in range(1, n + 1):
        center = round(i * m / n)
        for j in range(max(1, center - band), min(m, center + band) + 1):
            vals = (acc[i - 1, j - 1], acc[i - 1, j] + 0.045, acc[i, j - 1] + 0.045)
            p = 0 if vals[0] <= vals[1] and vals[0] <= vals[2] else (1 if vals[1] <= vals[2] else 2)
            acc[i, j] = cost[i - 1, j - 1] + vals[p]
            back[i, j] = p
    if not np.isfinite(acc[n, m]):
        raise ValueError("無法在限定時間範圍內對齊。")
    i, j = n, m
    xy = []
    while i and j:
        xy.append((i - 1, j - 1))
        p = back[i, j]
        if p == 0:
            i -= 1
            j -= 1
        elif p == 1:
            i -= 1
        else:
            j -= 1
    return np.asarray(xy[::-1])


def _corr(x, y, np):
    if np.std(x) < 1e-8 or np.std(y) < 1e-8:
        return None
    return round(float(np.corrcoef(x, y)[0, 1]), 4)


def compute_coverage(a: dict, b: dict, xy) -> dict:
    np, _, _ = _require_numpy_scipy()
    i, j = xy.T
    p = np.sum(a["pitch"][i] * b["pitch"][j], axis=1)
    c = np.sum(a["chroma"][i] * b["chroma"][j], axis=1)
    active_a = a["db"] > -40
    active_b = b["db"] > -40
    live = active_a[i] & active_b[j]
    supported = live & (p >= PITCH_MIN) & (c >= CHROMA_MIN)
    gap = live & (c >= CHROMA_MIN) & ((c - p) >= REGISTER_GAP)

    def axis(f: dict, indexes, active) -> dict:
        ok = np.zeros(len(active), dtype=bool)
        np.logical_or.at(ok, indexes, supported)
        suspect = np.zeros(len(active), dtype=bool)
        np.logical_or.at(suspect, indexes, gap)
        suspect &= ~ok
        missing = active & ~ok

        def intervals(mask) -> list[dict]:
            edges = np.flatnonzero(np.diff(np.r_[False, mask, False]))
            return [
                {
                    "start_sec": round(f["start"] + lo * STEP, 3),
                    "end_sec": round(f["start"] + hi * STEP, 3),
                    "duration_sec": round((hi - lo) * STEP, 3),
                }
                for lo, hi in zip(edges[::2], edges[1::2])
                if hi - lo >= 5
            ]

        return {
            "supported_active_fraction": round(float(ok.sum() / max(active.sum(), 1)), 4),
            "unsupported_active_sec": round(float(missing.sum() * STEP), 3),
            "unsupported_intervals": intervals(missing),
            "possible_register_intervals": intervals(suspect),
        }

    ra, cb = axis(a, i, active_a), axis(b, j, active_b)
    unique = np.unique(i[supported])
    med_j = np.array([int(np.median(j[supported & (i == k)])) for k in unique], dtype=int)
    for z, k in enumerate(unique):
        candidates = j[supported & (i == k)]
        med_j[z] = candidates[np.argmin(abs(candidates - med_j[z]))]
    metrics = {
        "reference_frames": int(len(unique)),
        "chroma_similarity": (
            round(float(np.mean(np.sum(a["chroma"][unique] * b["chroma"][med_j], axis=1))), 4)
            if len(unique)
            else None
        ),
        "pitch_energy_similarity": (
            round(float(np.mean(np.sum(a["pitch"][unique] * b["pitch"][med_j], axis=1))), 4)
            if len(unique)
            else None
        ),
    }
    limited = min(ra["supported_active_fraction"], cb["supported_active_fraction"]) < 0.95 or any(
        x["duration_sec"] >= 2 for z in (ra, cb) for x in z["unsupported_intervals"]
    )
    return {
        "reference": ra,
        "candidate": cb,
        "matched_only_metrics": metrics,
        "limited_comparison": bool(limited),
        "thresholds": {"pitch": PITCH_MIN, "chroma": CHROMA_MIN, "register_gap": REGISTER_GAP},
    }


def summarize_alignment(a: dict, b: dict, xy) -> dict:
    np, _, median_filter = _require_numpy_scipy()
    cov = compute_coverage(a, b, xy)
    i, j = xy.T
    uniq = np.unique(i)
    jj = np.array([int(np.median(j[i == k])) for k in uniq])
    i, j = uniq, jj
    pc = np.sum(a["pitch"][i] * b["pitch"][j], axis=1)
    cc = np.sum(a["chroma"][i] * b["chroma"][j], axis=1)
    live = (a["db"][i] > -40) & (b["db"][j] > -40)
    residual = (j - i) * STEP
    rel_t = (j / max(len(b["pitch"]) - 1, 1) - i / max(len(a["pitch"]) - 1, 1)) * 100
    da, db = a["db"][i], b["db"][j]
    env_a = median_filter(da, size=9)
    env_b = median_filter(db, size=9)
    env_err = np.abs((env_a - np.median(env_a)) - (env_b - np.median(env_b)))
    windows = []
    for k in range(0, len(i), 50):
        sl = slice(k, k + 50)
        if len(i[sl]) < 10:
            continue
        windows.append(
            {
                "reference_sec": round(a["start"] + i[k] * STEP, 2),
                "candidate_sec": round(b["start"] + j[k] * STEP, 2),
                "harmonic_similarity": round(float(np.mean(pc[sl])), 4),
                "relative_dynamics_mae_db": round(float(np.mean(env_err[sl])), 2),
                "timing_offset_sec": round(float(np.median(residual[sl])), 3),
            }
        )
    mean_c = float(np.mean(cc[live])) if live.any() else 0.0
    mean_p = float(np.mean(pc[live])) if live.any() else 0.0
    review = bool(
        cov["limited_comparison"]
        or mean_c < 0.75
        or live.mean() < 0.8
        or abs(len(b["pitch"]) / len(a["pitch"]) - 1) > 0.10
        or np.percentile(np.abs(rel_t), 95) > 5
    )
    whole_track = (
        None
        if review
        else {"chroma_similarity": round(mean_c, 4), "pitch_energy_similarity": round(mean_p, 4)}
    )
    return {
        "reference_duration_sec": round(a["duration"], 3),
        "candidate_duration_sec": round(b["duration"], 3),
        "reference_active_span_sec": round(a["end"] - a["start"], 3),
        "candidate_active_span_sec": round(b["end"] - b["start"], 3),
        "reference_trim_start": round(a["start"], 3),
        "candidate_trim_start": round(b["start"], 3),
        "active_overlap_fraction": round(float(live.mean()), 4),
        "aligned_chroma_similarity": round(mean_c, 4),
        "aligned_pitch_energy_similarity": round(mean_p, 4),
        "alignment_coverage": cov,
        "whole_track_similarity": whole_track,
        "similarity_scope": "matched_sections_only" if review else "whole_track_diagnostic",
        "aligned_onset_flux_correlation": _corr(a["flux"][i], b["flux"][j], np),
        "relative_dynamics_correlation": _corr(env_a, env_b, np),
        "relative_dynamics_mae_db": round(float(np.mean(env_err)), 3),
        "timing_offset_abs_median_sec": round(float(np.median(np.abs(residual))), 3),
        "timing_offset_abs_p95_sec": round(float(np.percentile(np.abs(residual), 95)), 3),
        "normalized_time_deviation_p95_pct": round(float(np.percentile(np.abs(rel_t), 95)), 3),
        "dtw_nondiagonal_fraction": round(float(np.mean(np.any(np.diff(xy, axis=0) != 1, axis=1))), 4),
        "alignment_review_required": review,
        "worst_harmonic_windows": sorted(windows, key=lambda w: w["harmonic_similarity"])[:10],
        "warnings": [
            "指標僅為特徵相似度，不是逐音正確率；低信心時 whole_track_similarity 為 null，原有 aligned 指標僅供除錯。",
            "低信心區段不是已證實的缺音；音域警告也可能由音色差異造成。",
            "DTW 會補償時間差，請同看時間誤差；混音、音色和錄音環境會影響分數。",
            "不同編曲、額外前奏或重複段落須先人工確認，不可用錄音猜補未知的音符。",
        ],
    }


def compare_audio_files(reference: Path, candidate: Path, ffmpeg: str = "ffmpeg") -> dict:
    before = [sha256_file(reference), sha256_file(candidate)]
    a, b = [extract_features(decode_audio(p, ffmpeg)) for p in (reference, candidate)]
    result = summarize_alignment(a, b, align_features(a, b))
    after = [sha256_file(reference), sha256_file(candidate)]
    if before != after:
        raise ValueError("比對期間音訊曾更改。")
    return {
        "schema": SCHEMA,
        "status": "compared_not_certified",
        "reference_sha256": before[0],
        "candidate_sha256": before[1],
        **result,
    }


def extract_suspect_candidate_ranges(comparison: dict) -> list[tuple[float, float]]:
    """Extract candidate-axis [start_sec, end_sec] intervals for register/coverage anomaly re-inspection."""
    cov = comparison.get("alignment_coverage", {}).get("candidate", {})
    ranges: list[tuple[float, float]] = []
    for key in ("possible_register_intervals", "unsupported_intervals"):
        for iv in cov.get(key, []):
            ranges.append((float(iv["start_sec"]), float(iv["end_sec"])))
    return ranges
