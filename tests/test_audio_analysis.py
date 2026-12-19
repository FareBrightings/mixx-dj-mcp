import asyncio

import numpy as np
import pytest
import soundfile

from mixx_dj_mcp import audio_analysis
from mixx_dj_mcp.audio_analysis_worker import SAMPLE_RATE
from mixx_dj_mcp.phrase_mix import plan_blend
from mixx_dj_mcp.tools.analyzer import mixx_analyze


@pytest.fixture
def pulse_track(tmp_path):
    time = np.arange(48 * SAMPLE_RATE) / SAMPLE_RATE
    kick = 0.45 * np.sin(2 * np.pi * 75 * time) * np.exp(-(time % 0.5) * 34)
    chord = sum(np.sin(2 * np.pi * pitch * time) for pitch in (130.81, 164.81, 196))
    envelope = np.where((time >= 16) & (time < 32), 0.17, 0.035)
    path = tmp_path / "test track.wav"
    soundfile.write(path, kick + envelope * chord, SAMPLE_RATE)
    return path


@pytest.mark.parametrize("backend", ["essentia", "librosa"])
async def test_worker_cache_and_phrase(monkeypatch, tmp_path, pulse_track, backend):
    if backend == "essentia":
        pytest.importorskip("essentia.standard")
    monkeypatch.setenv("MIXX_ANALYSIS_BACKEND", backend)
    monkeypatch.setenv("MIXX_ANALYSIS_CACHE", str(tmp_path / "cache"))
    monkeypatch.setattr("mixx_dj_mcp.db._db_path", tmp_path / "tracks.db")

    queued = await mixx_analyze("track", str(pulse_track), wait=False)
    assert queued["data"]["status"] == "pending"
    assert (await mixx_analyze("status", str(pulse_track)))["data"]["status"] == "pending"
    async with asyncio.timeout(90):
        results = await asyncio.gather(
            *(mixx_analyze("track", str(pulse_track), include_timeline=True) for _ in range(2))
        )
    assert results[0] == results[1]
    assert results[0]["success"], results[0]
    track = results[0]["data"]
    assert track["backend"] == backend
    assert track["duration_seconds"] == pytest.approx(48)
    assert track["bpm"] == pytest.approx(120, abs=4)
    assert any(abs(segment["start_seconds"] - 16) < 1 for segment in track["segments"])
    assert all(len(interval["band_energy"]) == 3 for interval in track["timeline"])
    assert plan_blend(track, track, beats=16)["duration_seconds"] == pytest.approx(8, abs=0.5)
    assert plan_blend(track, {**track, "bpm": 95}, beats=16) is None
    assert plan_blend(track, track, position=46, beats=16) is None

    cached = await mixx_analyze("status", str(pulse_track))
    assert cached["data"]["status"] == "complete"
    assert "timeline" not in cached["data"]
    assert "timeline" in audio_analysis.cached_analysis(str(pulse_track))
    assert len(list((tmp_path / "cache").glob("*.json"))) == 1
    with pulse_track.open("ab") as file:
        file.write(b"changed")
    assert (await mixx_analyze("status", str(pulse_track)))["data"]["status"] == "missing"


async def test_auto_fallback(monkeypatch, tmp_path):
    source = tmp_path / "track.wav"
    source.touch()
    monkeypatch.setenv("MIXX_ANALYSIS_BACKEND", "auto")
    monkeypatch.setenv("MIXX_ANALYSIS_CACHE", str(tmp_path / "cache"))
    calls = []

    async def extract(path, backend):
        calls.append(backend)
        if backend == "essentia":
            raise RuntimeError("Essentia unavailable")
        return {"backend": backend}

    monkeypatch.setattr(audio_analysis, "_extract", extract)
    monkeypatch.setattr(audio_analysis, "_save", lambda *_: None)
    result = await audio_analysis.request_analysis(str(source))
    assert calls == ["essentia", "librosa"]
    assert result["backend"] == "librosa"
    assert result["fallback_reason"] == "Essentia unavailable"


async def test_phrase_performance_requires_feedback(monkeypatch):
    from mixx_dj_mcp import phrase_mix

    class Bridge:
        commands = []
        position_reads = 0
        fresh = False
        incoming_playing = 0

        def is_connected(self):
            return True

        def feedback_age(self, *_):
            return 0.01 if self.fresh else 1.0

        def get_global_state(self, *_):
            return -1

        def get_state(self, control, deck, default=None):
            if control == "track_path":
                return f"deck_{deck}.wav"
            if control == "play":
                return 1 if deck == 1 else self.incoming_playing
            if control == "playposition":
                self.position_reads += 1
                return 0.1 if self.position_reads < 2 else 0.2
            return default

        def send(self, address, value):
            self.commands.append((address, value))
            if address == "/deck/2/play":
                self.incoming_playing = 1

    async def planned(*_):
        return {
            "outgoing_seconds": 2.0,
            "incoming_seconds": 3.0,
            "duration_seconds": 0.05,
            "key_compatible": True,
            "loudness_delta_db": 0,
        }

    monkeypatch.setattr(phrase_mix, "cached_blend", planned)
    monkeypatch.setattr(phrase_mix, "cached_analysis", lambda _: {"duration_seconds": 10})
    bridge = Bridge()
    with pytest.raises(ValueError, match="Live OSC feedback"):
        await phrase_mix.perform_blend(bridge, 1, 2, 8)
    assert not bridge.commands
    bridge.fresh = True
    await phrase_mix.perform_blend(bridge, 1, 2, 8)
    assert bridge.commands[0] == ("/deck/2/playposition", 0.3)
    assert ("/deck/2/play", 1) in bridge.commands
    assert bridge.commands[-1] == ("/crossfader", 1)
