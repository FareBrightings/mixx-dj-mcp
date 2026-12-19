import asyncio

import pytest

from mixx_dj_mcp import dj_session, phrase_mix


def track(path):
    return {
        "file": path,
        "duration_seconds": 40.0,
        "bpm": 120,
        "camelot": "8A",
        "rms_dbfs": -15,
        "beats_seconds": [i / 2 for i in range(80)],
        "segments": [{"start_seconds": 24.0, "beat_index": 48}],
        "timeline": [{"start_seconds": i / 2, "rms_dbfs": -15, "band_energy": [0.2, 0.7, 0.1]} for i in range(80)],
    }


def test_rehearsal_uses_cache_only(monkeypatch):
    tracks = {name: track(name) for name in ("a.wav", "b.wav", "c.wav")}
    monkeypatch.setattr(dj_session, "cached_analysis", tracks.get)
    prepared = dj_session.prepare_set(list(tracks), 8)
    assert prepared["ready"]
    assert [phrase["outgoing_seconds"] for phrase in prepared["transitions"]] == [24, 24]
    assert dj_session.prepare_set(["a.wav", "missing.wav"], 8)["missing"] == ["missing.wav"]
    tracks["b.wav"]["camelot"] = "2B"
    rehearsal = dj_session.prepare_set(list(tracks), 8)
    assert not rehearsal["ready"]
    assert rehearsal["blockers"][0]["from_index"] == 0
    arrangement = dj_session.arrange_tracks(["a.wav", "b.wav", "c.wav", "missing.wav"], 8, 120, 125)
    assert arrangement["track_paths"] == ["a.wav", "c.wav"]
    assert arrangement["unplaced"] == ["b.wav"]
    assert arrangement["missing"] == ["missing.wav"]


class Engine:
    def __init__(self, *, progress=True):
        self.progress = progress
        self.decks = {1: {"play": 0}, 2: {"play": 0}}
        self.commands = []
        self.crossfader = 0

    def is_connected(self):
        return True

    def has_received_co(self, control, deck):
        return control in self.decks[deck]

    def get_state(self, control, deck):
        if control == "playposition":
            return 0.6 if self.progress else 0.1
        return self.decks[deck].get(control)

    def feedback_age(self, *_):
        return 0

    def get_global_state(self, _control, _default):
        return self.crossfader

    def send(self, address, value):
        self.commands.append((address, value))
        if address == "/crossfader":
            self.crossfader = value
        else:
            _, _, deck, command = address.split("/")
            if command == "LoadTrack":
                self.decks[int(deck)]["track_path"] = value
            elif command == "play":
                self.decks[int(deck)]["play"] = value


@pytest.fixture
def fast_plan(monkeypatch):
    tracks = {name: track(name) for name in ("a.wav", "b.wav", "c.wav")}
    monkeypatch.setattr(dj_session, "cached_analysis", tracks.get)
    monkeypatch.setattr(phrase_mix, "cached_analysis", tracks.get)
    original = dj_session.prepare_set

    def prepare(paths, beats):
        plan = original(paths, beats)
        for phrase in plan["transitions"]:
            phrase["duration_seconds"] = 0.075
        return plan

    monkeypatch.setattr(dj_session, "prepare_set", prepare)
    return list(tracks)


async def test_session_switches_decks_and_leaves_final_track_playing(fast_plan):
    engine = Engine()
    session = dj_session.DJSession()
    assert (await session.start(engine, fast_plan, 8))["status"] == "starting"
    await asyncio.wait_for(session.task, 2)
    assert session.status == "final_track", session.events
    assert [event["deck"] for event in session.events] == [2, 1]
    assert engine.decks[1] == {"play": 1, "track_path": "c.wav"}
    assert engine.decks[2] == {"play": 0, "track_path": "b.wav"}
    for old, new, side in [(1, 2, 1), (2, 1, -1)]:
        stop = engine.commands.index((f"/deck/{old}/play", 0))
        assert engine.commands[stop - 1] == ("/crossfader", side)
        assert (f"/deck/{new}/play", 1) in engine.commands[:stop]


async def test_stop_cancels_wait_without_stopping_audio(fast_plan):
    engine = Engine(progress=False)
    session = dj_session.DJSession()
    await session.start(engine, fast_plan, 8)
    with pytest.raises(ValueError, match="already running"):
        await session.start(engine, fast_plan, 8)
    async with asyncio.timeout(1):
        while session.status != "waiting_for_phrase":
            await asyncio.sleep(0.01)
    assert (await session.stop())["status"] == "stopped"
    assert engine.decks[1]["play"] == 1
    assert engine.decks[2]["play"] == 0


async def test_start_refuses_to_take_over_playing_deck(fast_plan):
    engine = Engine()
    engine.decks[2]["play"] = 1
    session = dj_session.DJSession()
    with pytest.raises(ValueError, match="both decks stopped"):
        await session.start(engine, fast_plan, 8)
    assert engine.commands == []
