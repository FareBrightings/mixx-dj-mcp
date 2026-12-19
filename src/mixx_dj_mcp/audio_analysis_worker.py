"""Offline feature extraction. Run in a separate, low-priority process."""

import json
import os
import sys
from itertools import pairwise

import numpy as np

SAMPLE_RATE = 44100
FRAME_SIZE = 4096
HOP = 2048
NOTES = "C C# D D# E F F# G G# A A# B".split()
MAJOR = [6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88]
MINOR = [6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17]
CAMELOT = ([8, 3, 10, 5, 12, 7, 2, 9, 4, 11, 6, 1], [5, 12, 7, 2, 9, 4, 11, 6, 1, 8, 3, 10])


def key_from_chroma(chroma):
    if np.sum(chroma) <= 1e-8:
        return "", "", 0.0
    centered = chroma - np.mean(chroma)
    norm = np.linalg.norm(centered)
    if norm <= 1e-8:
        return "", "", 0.0
    scores = []
    for mode, profile in enumerate((MAJOR, MINOR)):
        template = np.asarray(profile) - np.mean(profile)
        for pitch in range(12):
            score = np.dot(centered, np.roll(template, pitch)) / (norm * np.linalg.norm(template))
            scores.append((float(score), mode, pitch))
    scores.sort(reverse=True)
    strength, mode, pitch = scores[0]
    return NOTES[pitch] + ("m" if mode else ""), f"{CAMELOT[mode][pitch]}{'A' if mode else 'B'}", strength


def extract(path, backend):
    if backend == "essentia":
        import essentia.standard as es

        audio = es.MonoLoader(filename=path, sampleRate=SAMPLE_RATE)()
        if len(audio) < FRAME_SIZE or np.max(np.abs(audio)) < 1e-7:
            raise ValueError("Audio is silent or too short to analyze")
        bpm, beats, confidence, _, _ = es.RhythmExtractor2013(method="multifeature")(audio)
        note, scale, strength = es.KeyExtractor(sampleRate=SAMPLE_RATE)(audio)
        note = {"Db": "C#", "Eb": "D#", "Gb": "F#", "Ab": "G#", "Bb": "A#"}.get(note, note)
        minor = scale == "minor"
        key = note + ("m" if minor else "")
        camelot = f"{CAMELOT[minor][NOTES.index(note)]}{'A' if minor else 'B'}"
        window, spectrum = es.Windowing(type="hann"), es.Spectrum(size=FRAME_SIZE)
        peaks = es.SpectralPeaks(sampleRate=SAMPLE_RATE, maxPeaks=60)
        hpcp = es.HPCP(sampleRate=SAMPLE_RATE)
        frames = es.FrameGenerator(audio, frameSize=FRAME_SIZE, hopSize=HOP, startFromZero=True)

        def feature(frame):
            magnitude = spectrum(window(frame))
            freqs, amps = peaks(magnitude)
            return magnitude, np.roll(hpcp(freqs, amps), 9)

        cues = []
    else:
        import librosa

        audio, _ = librosa.load(path, sr=SAMPLE_RATE, mono=True)
        if len(audio) < FRAME_SIZE or np.max(np.abs(audio)) < 1e-7:
            raise ValueError("Audio is silent or too short to analyze")
        onset = librosa.onset.onset_strength(y=audio, sr=SAMPLE_RATE, hop_length=HOP)
        bpm_array, indices = librosa.beat.beat_track(onset_envelope=onset, sr=SAMPLE_RATE, hop_length=HOP)
        bpm = float(np.asarray(bpm_array).reshape(-1)[0])
        beats = librosa.frames_to_time(indices, sr=SAMPLE_RATE, hop_length=HOP)
        confidence = None
        picks = librosa.onset.onset_detect(onset_envelope=onset, sr=SAMPLE_RATE, hop_length=HOP)
        cues = librosa.frames_to_time(picks, sr=SAMPLE_RATE, hop_length=HOP).tolist()
        key, camelot, strength = key_from_chroma(librosa.feature.chroma_cqt(y=audio, sr=SAMPLE_RATE).mean(axis=1))
        frames = librosa.util.frame(audio, frame_length=FRAME_SIZE, hop_length=HOP).T
        window = np.hanning(FRAME_SIZE)
        freqs = np.fft.rfftfreq(FRAME_SIZE, 1 / SAMPLE_RATE)
        pitched = freqs >= 55
        pitch = np.rint(69 + 12 * np.log2(freqs[pitched] / 440)).astype(int) % 12

        def feature(frame):
            magnitude = np.abs(np.fft.rfft(frame * window))
            chroma = np.bincount(pitch, weights=magnitude[pitched], minlength=12)
            return magnitude, chroma / max(1e-12, chroma.sum())

    duration = len(audio) / SAMPLE_RATE
    beats = sorted({float(beat) for beat in beats if 0 <= beat < duration})
    freqs = np.fft.rfftfreq(FRAME_SIZE, 1 / SAMPLE_RATE)
    bands = [freqs < 250, (freqs >= 250) & (freqs < 4000), freqs >= 4000]
    rows = []
    for frame in frames:
        magnitude, chroma = feature(frame)
        power = magnitude**2
        total = float(power.sum())
        rms = float(np.sqrt(np.mean(frame**2)))
        rows.append(
            [
                rms,
                float(freqs @ power / max(total, 1e-12)),
                *(float(power[band].sum() / max(total, 1e-12)) for band in bands),
                *chroma,
            ]
        )
    matrix = np.asarray(rows)
    times = (np.arange(len(rows)) * HOP + FRAME_SIZE / 2) / SAMPLE_RATE
    starts = [0.0, *beats] if beats and beats[0] > 0 else beats or [0.0]
    if len(beats) < 2:
        starts = list(np.arange(0, duration, 1.0))
    boundaries = np.asarray([*starts, duration])
    timeline = []
    vectors = []
    for start, end in pairwise(boundaries):
        lo, hi = np.searchsorted(times, [start, end])
        avg = matrix[lo:hi].mean(axis=0) if hi > lo else matrix[min(lo, len(matrix) - 1)]
        local_key, _, local_strength = key_from_chroma(avg[5:])
        vectors.append(avg)
        timeline.append(
            {
                "start_seconds": round(float(start), 4),
                "end_seconds": round(float(end), 4),
                "rms_dbfs": round(float(20 * np.log10(max(avg[0], 1e-6))), 2),
                "centroid_hz": round(float(avg[1]), 1),
                "band_energy": avg[2:5].round(4).tolist(),
                "key": local_key,
                "key_strength": round(local_strength, 3),
                "local_bpm": round(float(60 / (end - start)), 2) if start in beats and end in beats else None,
            }
        )
    # Detect sustained timbral, harmonic, or dynamic changes on the beat grid.
    # These are candidate phrase boundaries. Beat trackers do not label downbeats.
    features = np.asarray(vectors)
    features[:, 0] = np.log10(np.maximum(features[:, 0], 1e-6))
    features[:, 1] /= 4000
    novelty = {}
    if len(beats) >= 17:
        offset = int(starts[0] != beats[0])
        for index in range(8, len(beats) - 8):
            i = index + offset
            novelty[index] = float(np.linalg.norm(features[i - 8 : i].mean(axis=0) - features[i : i + 8].mean(axis=0)))
    threshold = max(0.15, float(np.quantile(list(novelty.values()), 0.8))) if novelty else 0.15
    cuts = []
    for index in sorted(novelty, key=novelty.get, reverse=True):
        if novelty[index] >= threshold and all(abs(index - prev) >= 16 for prev in cuts):
            cuts.append(index)
    segments = [
        {"beat_index": i, "start_seconds": round(beats[i], 4), "novelty": round(novelty[i], 4)} for i in sorted(cuts)
    ]
    rms = float(np.sqrt(np.mean(audio**2)))
    return {
        "backend": backend,
        "bpm": round(float(bpm), 2),
        "beat_confidence": confidence,
        "key": key,
        "camelot": camelot,
        "key_strength": round(float(strength), 3),
        "key_alternative": "",
        "camelot_alternative": "",
        "energy": round(rms, 4),
        "rms_dbfs": round(20 * np.log10(max(rms, 1e-6)), 2),
        "frequency": {
            "centroid_hz": round(float(matrix[:, 1].mean()), 1),
            "band_energy": matrix[:, 2:5].mean(axis=0).round(4).tolist(),
        },
        "duration_seconds": round(duration, 4),
        "beats_seconds": [round(b, 4) for b in beats],
        "timeline": timeline,
        "segments": segments,
        "estimated_sections": len(segments) + 1,
        "onset_cues_seconds": cues,
    }


def main():
    if hasattr(os, "nice"):
        os.nice(15)
    try:
        result = extract(sys.argv[2], sys.argv[1])
        print(json.dumps(result, allow_nan=False))
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
