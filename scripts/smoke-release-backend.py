"""Verify the Windows executable can analyze audio in its frozen child process."""

import json
import math
import os
import struct
import subprocess
import sys
import tempfile
import wave
from pathlib import Path


def main():
    executable = Path(sys.argv[1]).resolve()
    with tempfile.TemporaryDirectory() as directory:
        track = Path(directory) / "test.wav"
        sample_rate = 44100
        with wave.open(str(track), "wb") as audio:
            audio.setparams((1, 2, sample_rate, 0, "NONE", "not compressed"))
            samples = bytearray()
            for index in range(sample_rate * 8):
                time = index / sample_rate
                amplitude = 4000 * math.exp(-(time % 0.5) * 30)
                samples.extend(struct.pack("<h", int(amplitude * math.sin(2 * math.pi * 110 * time))))
            audio.writeframes(samples)
        result = subprocess.run(
            [str(executable), "--analysis-worker", "librosa", str(track)],
            env={**os.environ, "NUMBA_CACHE_DIR": directory},
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
        if result.returncode:
            raise SystemExit(result.stderr or result.stdout)
        analysis = json.loads(result.stdout)
        if analysis["backend"] != "librosa" or abs(analysis["duration_seconds"] - 8) > 0.1:
            raise SystemExit("Frozen librosa worker returned unexpected analysis")


if __name__ == "__main__":
    main()
