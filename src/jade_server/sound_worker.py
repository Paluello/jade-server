"""Analyses audio files in a process of its own: `python -m jade_server.sound_worker`.

Reads a JSON list of paths on standard input and prints one JSON line per file:
{"path": ..., "features": [16 numbers]} or {"path": ..., "error": "..."}. It runs apart from the server so
a broken file can take down only this process, and the memory it uses is given back when it ends.

The 16 numbers, in order:
 0  tempo            beats per minute, from how regularly the sound "hits"
 1  noisiness        how often the wave crosses zero (drums, distortion and hiss raise it)
 2-3 brightness      where the weight of the spectrum sits, on average and how much it moves
 4-5 rolloff         the frequency under which 85% of the energy lies, average and spread
 6-7 flatness        noise-like (1) or tone-like (0), average and spread
 8-9 loudness        average level in decibels, and how much it changes (dynamics)
10-15 harmony        six numbers about which notes sound together, the same in every key

Decoding is FFmpeg's (through PyAV); the rest is plain arithmetic on the spectrum with numpy.
"""

from __future__ import annotations

import json
import os
import sys

import numpy as np

RATE = 22050
FRAME = 2048
HOP = 512
# Seven minutes are enough to know a song; longer files (live sets, audiobooks) are cut there.
MAX_SECONDS = 420
MIN_SECONDS = 1.0
FEATURES = 16


def decode(path: str) -> np.ndarray:
    """The file as one channel of numbers between -1 and 1, at 22,050 samples a second. A damaged
    stretch is skipped, as a player would: the file is given up only when most of it is damaged."""
    import av

    chunks: list[np.ndarray] = []
    total = packets = bad = 0
    with av.open(path) as container:
        stream = next(s for s in container.streams if s.type == "audio")
        resampler = av.AudioResampler(format="flt", layout="mono", rate=RATE)
        for packet in container.demux(stream):
            packets += 1
            try:
                frames = packet.decode()
            except av.error.FFmpegError:
                bad += 1
                continue
            for frame in frames:
                for out in resampler.resample(frame):
                    data = out.to_ndarray().reshape(-1)
                    chunks.append(data)
                    total += len(data)
            if total >= MAX_SECONDS * RATE:
                break
    if bad > packets / 2:
        raise ValueError(f"damaged file: {bad} of {packets} pieces could not be decoded")
    return np.concatenate(chunks)[: MAX_SECONDS * RATE] if chunks else np.zeros(0, dtype=np.float32)


def tempo_of(onset: np.ndarray) -> float:
    """Beats per minute: how often the sound gets suddenly louder, at the pace nearest to a walking one."""
    onset = onset - onset.mean()
    if len(onset) < 400 or not onset.any():
        return 0.0
    size = 1 << int(np.ceil(np.log2(2 * len(onset))))
    power = np.abs(np.fft.rfft(onset, size)) ** 2
    auto = np.fft.irfft(power)[: len(onset)]
    per_second = RATE / HOP
    lags = np.arange(int(per_second * 60 / 200), int(per_second * 60 / 50) + 1)
    bpm = 60 * per_second / lags
    # People hear the beat near 120 a minute: between a pace and its double, the nearer one wins.
    prior = np.exp(-0.5 * (np.log2(bpm / 120) / 0.9) ** 2)
    return float(bpm[int(np.argmax(auto[lags] * prior))])


def features_of(samples: np.ndarray) -> list[float]:
    if len(samples) < MIN_SECONDS * RATE:
        raise ValueError("too short")
    # Short overlapping windows, one every 23 milliseconds. They are views on the samples, and the
    # spectrum is worked out a few hundred windows at a time: memory stays low even on long songs.
    frames = np.lib.stride_tricks.sliding_window_view(samples, FRAME)[::HOP]
    window = np.hanning(FRAME).astype(np.float32)
    frequencies = np.fft.rfftfreq(FRAME, 1 / RATE).astype(np.float32)
    audible = (frequencies >= 65) & (frequencies <= 2100)
    notes = np.round(12 * np.log2(frequencies[audible] / 440.0)).astype(int) % 12
    profile = np.zeros(12)
    per_frame: dict[str, list[np.ndarray]] = {k: [] for k in ("total", "centroid", "rolloff", "flatness", "power")}
    onsets: list[np.ndarray] = []
    last: np.ndarray | None = None
    for start in range(0, len(frames), 512):
        m = np.abs(np.fft.rfft(frames[start : start + 512] * window, axis=1)).astype(np.float32)
        total = m.sum(axis=1) + 1e-9
        per_frame["total"].append(total)
        per_frame["centroid"].append((m * frequencies).sum(axis=1) / total)
        per_frame["rolloff"].append(frequencies[np.argmax(np.cumsum(m, axis=1) >= 0.85 * total[:, None], axis=1)])
        per_frame["flatness"].append(np.exp(np.log(m + 1e-9).mean(axis=1)) / (m.mean(axis=1) + 1e-9))
        per_frame["power"].append((m.astype(np.float64) ** 2).sum(axis=1))
        np.add.at(profile, notes, (m[:, audible].astype(np.float64) ** 2).sum(axis=0))
        logged = np.log1p(m)
        previous = logged[:1] if last is None else last[None, :]
        onsets.append(np.maximum(np.diff(np.concatenate([previous, logged]), axis=0), 0).sum(axis=1))
        last = logged[-1]
    total, centroid, rolloff, flatness, power = (np.concatenate(per_frame[k]) for k in per_frame)
    heard = total > total.max() * 1e-4
    if not heard.any() or total.max() < 1e-6:
        raise ValueError("silent")
    loudness = 10 * np.log10(power[heard] / power.max() + 1e-10)
    crossings = np.abs(np.diff(np.signbit(samples).astype(np.int8))).mean()
    rms = float(np.sqrt(np.mean(samples.astype(np.float64) ** 2)))
    # Harmony: the energy of each of the twelve notes, then the shape of that profile whatever the key.
    profile = profile / (profile.sum() or 1.0)
    harmony = np.abs(np.fft.rfft(profile))[1:7]

    values = [
        tempo_of(np.concatenate(onsets)),
        float(crossings),
        float(centroid[heard].mean()),
        float(centroid[heard].std()),
        float(rolloff[heard].mean()),
        float(rolloff[heard].std()),
        float(flatness[heard].mean()),
        float(flatness[heard].std()),
        20 * float(np.log10(rms + 1e-9)),
        float(loudness.std()),
        *(float(x) for x in harmony),
    ]
    if not all(np.isfinite(values)):
        raise ValueError("not a number")
    return [round(v, 5) for v in values]


def main() -> None:
    try:
        os.nice(19)
    except OSError:
        pass
    for path in json.load(sys.stdin):
        try:
            line = {"path": path, "features": features_of(decode(path))}
        except Exception as error:  # noqa: BLE001 - whatever is wrong with one file, the next one is tried
            line = {"path": path, "error": f"{type(error).__name__}: {error}"[:300]}
        print(json.dumps(line), flush=True)


if __name__ == "__main__":
    main()
