"""Prepare and run an ordered two-deck set over the existing OSC bridge."""

import asyncio
import math
import os
from dataclasses import dataclass, field
from itertools import pairwise

from .audio_analysis import cached_analysis, request_analysis
from .phrase_mix import perform_blend, plan_blend


def same_track(reported: str, expected: str) -> bool:
    return (
        isinstance(reported, str)
        and bool(reported)
        and (os.path.normcase(os.path.normpath(reported)) == os.path.normcase(os.path.normpath(expected)))
    )


def prepare_set(paths: list[str], beats: int) -> dict:
    if not 2 <= len(paths) <= 50:
        raise ValueError("Supply between 2 and 50 local tracks in set order")
    if beats not in (8, 16, 32, 64):
        raise ValueError("Choose 8, 16, 32, or 64 beats per blend")
    cache = [cached_analysis(path) for path in paths]
    missing = [path for path, track in zip(paths, cache, strict=True) if track is None]
    if missing:
        return {"ready": False, "missing": missing, "blockers": [], "tracks": [], "transitions": []}

    tracks = [
        {field: track[field] for field in ("file", "duration_seconds", "bpm", "camelot", "rms_dbfs")} for track in cache
    ]
    transitions = []
    blockers = []
    entry = 0.0
    for index, (outgoing, incoming) in enumerate(pairwise(cache)):
        phrase = eligible_phrase(outgoing, incoming, entry, beats)
        transitions.append(phrase)
        if not phrase:
            blockers.append({"from_index": index, "to_index": index + 1, "reason": "No compatible late phrase blend"})
            entry = 0.0
        else:
            entry = phrase["incoming_seconds"] + phrase["duration_seconds"] * phrase["tempo_ratio"]
    return {"ready": not blockers, "missing": [], "blockers": blockers, "tracks": tracks, "transitions": transitions}


def eligible_phrase(outgoing: dict, incoming: dict, entry: float, beats: int) -> dict | None:
    # Keep a substantial solo section after the preceding handoff.
    earliest = max(entry + 12, outgoing["duration_seconds"] * 0.5)
    phrase = plan_blend(outgoing, incoming, position=earliest, beats=beats)
    if phrase and phrase["key_compatible"] and abs(phrase["loudness_delta_db"]) <= 6:
        return phrase
    return None


def arrange_tracks(paths: list[str], beats: int, start_bpm: float, end_bpm: float) -> dict:
    """Find a compatible run from a local crate, with a tempo and energy arc."""
    if not 2 <= len(paths) <= 50 or beats not in (8, 16, 32, 64):
        raise ValueError("Supply 2 to 50 tracks and choose 8, 16, 32, or 64 blend beats")
    if not all(math.isfinite(bpm) and bpm > 0 for bpm in (start_bpm, end_bpm)):
        raise ValueError("Target tempos must be positive")
    entries = [(path, cached_analysis(path)) for path in dict.fromkeys(paths)]
    missing = [path for path, track in entries if track is None]
    remaining = sorted((track for _, track in entries if track is not None), key=lambda track: track["file"])
    # Lower-level tracks are favored in the opening and closing thirds.
    if not remaining:
        return {"track_paths": [], "missing": missing, "unplaced": [], "ready": False}
    quiet = min(track["rms_dbfs"] for track in remaining)
    loud = max(track["rms_dbfs"] for track in remaining)
    total = len(remaining)

    def score(track: dict, index: int) -> float:
        progress = index / max(1, total - 1)
        target_bpm = start_bpm + (end_bpm - start_bpm) * progress
        target_level = quiet + (loud - quiet) * math.sin(math.pi * progress)
        return abs(track["bpm"] - target_bpm) / 6 + abs(track["rms_dbfs"] - target_level) / 6

    first = min(remaining, key=lambda track: score(track, 0))
    ordered = [remaining.pop(remaining.index(first))]
    entry = 0.0
    while remaining:
        candidates = sorted(remaining, key=lambda track: score(track, len(ordered)))
        for candidate in candidates:
            phrase = eligible_phrase(ordered[-1], candidate, entry, beats)
            if phrase:
                ordered.append(remaining.pop(remaining.index(candidate)))
                entry = phrase["incoming_seconds"] + phrase["duration_seconds"] * phrase["tempo_ratio"]
                break
        else:
            break
    return {
        "track_paths": [track["file"] for track in ordered],
        "missing": missing,
        "unplaced": [track["file"] for track in remaining],
        "ready": len(ordered) >= 2,
    }


async def queue_tracks(paths: list[str]) -> list[dict]:
    if not 1 <= len(paths) <= 50:
        raise ValueError("Supply between 1 and 50 local tracks")
    queued = []
    for path in paths:
        try:
            result = await request_analysis(path, wait=False)
            queued.append({"file": path, "status": result["status"]})
        except (OSError, ValueError) as exc:
            queued.append({"file": path, "status": "failed", "error": str(exc)})
    return queued


@dataclass
class DJSession:
    status: str = "idle"
    current: int = 0
    active_deck: int = 1
    plan: dict = field(default_factory=dict)
    events: list[dict] = field(default_factory=list)
    task: asyncio.Task | None = field(default=None, repr=False)

    def snapshot(self) -> dict:
        return {
            "status": self.status,
            "current_track_index": self.current,
            "active_deck": self.active_deck,
            "tracks": self.plan.get("tracks", []),
            "events": self.events.copy(),
        }

    async def start(self, bridge, paths: list[str], beats: int) -> dict:
        if self.task and not self.task.done():
            raise ValueError("A DJ session is already running")
        plan = await asyncio.to_thread(prepare_set, paths, beats)
        # Another request may have started a set while the cache was read.
        if self.task and not self.task.done():
            raise ValueError("A DJ session is already running")
        if not plan["ready"]:
            raise ValueError("Set is not ready. Run prepare_session for missing analyses and incompatible pairs")
        if not bridge.is_connected() or not all(bridge.has_received_co("play", deck) for deck in (1, 2)):
            raise ValueError("Connect the OSC adapter and confirm playback feedback from both decks")
        if any(bridge.get_state("play", deck) != 0 for deck in (1, 2)):
            raise ValueError("Automatic start requires both decks stopped")
        self.plan = plan
        self.current = 0
        self.active_deck = 1
        self.events = []
        self.status = "starting"
        self.task = asyncio.create_task(self._run(bridge))
        return self.snapshot()

    async def stop(self) -> dict:
        if self.task and not self.task.done():
            # A task cancelled before its first instruction cannot run its own cleanup.
            self.status = "stopped"
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        return self.snapshot()

    async def _wait(self, bridge, predicate, message: str, timeout: float) -> None:
        clock = asyncio.get_running_loop()
        deadline = clock.time() + timeout
        while bridge.is_connected():
            if predicate():
                return
            if clock.time() >= deadline:
                break
            await asyncio.sleep(0.025)
        raise ValueError(message)

    async def _load(self, bridge, deck: int, path: str) -> None:
        if not bridge.is_connected() or bridge.get_state("play", deck) != 0:
            raise ValueError(f"Deck {deck} must be confirmed stopped before loading")
        if same_track(bridge.get_state("track_path", deck), path):
            return
        bridge.send(f"/deck/{deck}/LoadTrack", path)
        await self._wait(
            bridge,
            lambda: same_track(bridge.get_state("track_path", deck), path) and bridge.get_state("play", deck) == 0,
            f"Deck {deck} did not confirm the requested track",
            8,
        )

    async def _run(self, bridge) -> None:
        tracks = self.plan["tracks"]
        try:
            await self._load(bridge, 1, tracks[0]["file"])
            if bridge.get_state("play", 2) != 0:
                raise ValueError("Deck 2 started before the set could begin")
            bridge.send("/crossfader", -1)
            await self._wait(
                bridge,
                lambda: abs(bridge.get_global_state("crossfader", 0) + 1) <= 0.05,
                "Mixer did not confirm the starting crossfader position",
                2,
            )
            bridge.send("/deck/1/playposition", 0)
            bridge.send("/deck/1/play", 1)
            await self._wait(bridge, lambda: bridge.get_state("play", 1) == 1, "Deck 1 did not start", 2)
            self.status = "playing"
            for index, phrase in enumerate(self.plan["transitions"]):
                await self._handoff(bridge, index, phrase)
            self.status = "final_track"
        except asyncio.CancelledError:
            self.status = "stopped"
            raise
        except Exception as exc:
            self.status = "failed"
            self.events.append({"event": "error", "message": str(exc)})

    async def _handoff(self, bridge, index: int, phrase: dict) -> None:
        outgoing, incoming = self.active_deck, 3 - self.active_deck
        await self._load(bridge, incoming, self.plan["tracks"][index + 1]["file"])
        outgoing_path = self.plan["tracks"][index]["file"]
        duration = self.plan["tracks"][index]["duration_seconds"]

        incoming_path = self.plan["tracks"][index + 1]["file"]
        feedback_deadline = asyncio.get_running_loop().time() + 2
        outgoing_side = -1 if outgoing == 1 else 1

        def near_transition():
            if not same_track(bridge.get_state("track_path", outgoing), outgoing_path) or not same_track(
                bridge.get_state("track_path", incoming), incoming_path
            ):
                raise ValueError("A deck track changed during the set")
            if abs(bridge.get_global_state("crossfader", 0) - outgoing_side) > 0.05:
                raise ValueError("Crossfader moved before the planned handoff")
            if bridge.get_state("play", outgoing) != 1 or bridge.get_state("play", incoming) != 0:
                raise ValueError("Deck playback changed during the set")
            position = bridge.get_state("playposition", outgoing)
            fresh = bridge.feedback_age("playposition", outgoing) <= 0.5
            if (
                not fresh
                or not isinstance(position, int | float)
                or not math.isfinite(position)
                or not 0 <= position <= 1
            ):
                if asyncio.get_running_loop().time() >= feedback_deadline:
                    raise ValueError("Lost position feedback from the outgoing deck")
                return False
            return phrase["outgoing_seconds"] - position * duration <= 6

        self.status = "waiting_for_phrase"
        await self._wait(bridge, near_transition, "Timed out waiting for the planned phrase", duration + 30)
        self.status = "blending"
        await perform_blend(bridge, outgoing, incoming, phrase["duration_beats"], planned=phrase)
        side = -1 if incoming == 1 else 1
        await self._wait(
            bridge,
            lambda: (
                bridge.get_state("play", incoming) == 1 and abs(bridge.get_global_state("crossfader", 0) - side) <= 0.05
            ),
            "Incoming deck or crossfader did not confirm the handoff",
            1,
        )
        if not same_track(bridge.get_state("track_path", outgoing), outgoing_path):
            raise ValueError("Outgoing track changed before deck release")
        bridge.send(f"/deck/{outgoing}/play", 0)
        await self._wait(
            bridge,
            lambda: bridge.get_state("play", outgoing) == 0,
            "Outgoing deck did not stop after the handoff",
            2,
        )
        self.current = index + 1
        self.active_deck = incoming
        self.events.append({"event": "handoff", "track_index": self.current, "deck": incoming, "phrase": phrase})


session = DJSession()
