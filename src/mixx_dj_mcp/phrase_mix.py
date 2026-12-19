"""Suggest and optionally execute a blend using cached analysis and OSC feedback."""

import asyncio
import math

from .audio_analysis import cached_analysis


def _camelot_match(a: str, b: str) -> bool:
    if not a or not b:
        return False
    number_a, number_b = int(a[:-1]), int(b[:-1])
    return number_a == number_b or (a[-1] == b[-1] and (number_a - number_b) % 12 in (1, 11))


def plan_blend(outgoing: dict, incoming: dict, position: float = 0, beats: int = 16) -> dict | None:
    if beats not in (8, 16, 32, 64) or min(outgoing["bpm"], incoming["bpm"]) <= 0:
        return None
    tempo_ratio = outgoing["bpm"] / incoming["bpm"]
    if abs(tempo_ratio - 1) > 0.06:
        return None
    grids = [track["beats_seconds"] for track in (outgoing, incoming)]
    exits = [s["beat_index"] for s in outgoing["segments"] if s["start_seconds"] >= position + 0.5]
    entries = [0, *(s["beat_index"] for s in incoming["segments"])]
    options = []
    for exit_beat in exits:
        for entry_beat in entries:
            if exit_beat + beats >= len(grids[0]) or entry_beat + beats >= len(grids[1]):
                continue
            start_a, start_b = grids[0][exit_beat], grids[1][entry_beat]
            duration_a = grids[0][exit_beat + beats] - start_a
            duration_b = grids[1][entry_beat + beats] - start_b
            if not (0.94 <= duration_b / duration_a <= 1.06):
                continue
            windows = [
                [row for row in track["timeline"] if start <= row["start_seconds"] < start + duration]
                for track, start, duration in ((outgoing, start_a, duration_a), (incoming, start_b, duration_b))
            ]
            if not all(windows):
                continue
            loudness = [sum(row["rms_dbfs"] for row in window) / len(window) for window in windows]
            bass = [sum(row["band_energy"][0] for row in window) / len(window) for window in windows]
            harmony = _camelot_match(outgoing["camelot"], incoming["camelot"])
            score = abs(loudness[0] - loudness[1]) / 8 + bass[0] * bass[1] + (start_a - position + start_b) / 60
            options.append(
                (
                    score,
                    {
                        "outgoing_seconds": start_a,
                        "incoming_seconds": start_b,
                        "duration_seconds": duration_a,
                        "outgoing_beat": exit_beat,
                        "incoming_beat": entry_beat,
                        "duration_beats": beats,
                        "tempo_ratio": round(tempo_ratio, 4),
                        "key_compatible": harmony,
                        "loudness_delta_db": round(loudness[1] - loudness[0], 2),
                        "boundary_type": "estimated",
                    },
                )
            )
    return min(options, key=lambda candidate: candidate[0])[1] if options else None


async def cached_blend(bridge, deck_a: int, deck_b: int, path_a: str, path_b: str, beats: int):
    path_a = path_a or bridge.get_state("track_path", deck_a, "")
    path_b = path_b or bridge.get_state("track_path", deck_b, "")
    outgoing, incoming = await asyncio.gather(
        asyncio.to_thread(cached_analysis, path_a), asyncio.to_thread(cached_analysis, path_b)
    )
    if outgoing is None or incoming is None:
        return None
    position = bridge.get_state("playposition", deck_a)
    position = (
        position * outgoing["duration_seconds"] if isinstance(position, int | float) and 0 <= position <= 1 else 0
    )
    return await asyncio.to_thread(plan_blend, outgoing, incoming, position, beats)


_performance_lock = asyncio.Lock()


async def perform_blend(bridge, deck_a: int, deck_b: int, beats: int, *, planned: dict | None = None) -> dict:
    """Run a bounded blend only when the engine provides live deck feedback."""
    if {deck_a, deck_b} != {1, 2} or _performance_lock.locked():
        raise ValueError("A blend requires decks 1 and 2 and exclusive transition control")
    async with _performance_lock:
        path_a = bridge.get_state("track_path", deck_a)
        path_b = bridge.get_state("track_path", deck_b)
        position = bridge.get_state("playposition", deck_a)
        side = -1 if deck_a == 1 else 1

        def valid():
            return (
                bridge.is_connected()
                and bridge.feedback_age("playposition", deck_a) <= 0.5
                and path_a
                and path_b
                and bridge.get_state("track_path", deck_a) == path_a
                and bridge.get_state("track_path", deck_b) == path_b
                and bridge.get_state("play", deck_a) == 1
            )

        if not valid() or bridge.get_state("play", deck_b) != 0:
            raise ValueError("Live OSC feedback must identify both tracks, with only the outgoing deck playing")
        if not isinstance(position, int | float) or not math.isfinite(position) or not 0 <= position < 1:
            raise ValueError("Fresh normalized playposition feedback is required")
        if abs(bridge.get_global_state("crossfader", 0) - side) > 0.05:
            raise ValueError("Move the crossfader fully to the outgoing deck first")

        plan = planned if planned is not None else await cached_blend(bridge, deck_a, deck_b, path_a, path_b, beats)
        outgoing, incoming = await asyncio.gather(
            asyncio.to_thread(cached_analysis, path_a), asyncio.to_thread(cached_analysis, path_b)
        )
        if not plan or not outgoing or not plan["key_compatible"] or abs(plan["loudness_delta_db"]) > 6:
            raise ValueError("No compatible cached phrase blend. Analyze both tracks and check key, tempo, and levels")
        duration = outgoing["duration_seconds"]
        target = plan["outgoing_seconds"]
        if target - position * duration > 45:
            raise ValueError("Next candidate is more than 45 track seconds away")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 50
        while True:
            if (
                not valid()
                or bridge.get_state("play", deck_b) != 0
                or abs(bridge.get_global_state("crossfader", 0) - side) > 0.05
            ):
                raise ValueError("Deck or mixer state changed before the blend")
            position = bridge.get_state("playposition", deck_a)
            if not isinstance(position, int | float) or not 0 <= position < 1:
                raise ValueError("Lost playposition feedback")
            remaining = target - position * duration
            if remaining <= 0.04:
                if remaining < -0.18:
                    raise ValueError("Missed the scheduled blend boundary")
                break
            if loop.time() >= deadline:
                raise ValueError("Timed out waiting for the blend boundary")
            await asyncio.sleep(0.02)

        if incoming is None or not valid() or bridge.get_state("play", deck_b) != 0:
            raise ValueError("Incoming analysis or deck state changed before cueing")
        bridge.send(f"/deck/{deck_b}/playposition", plan["incoming_seconds"] / incoming["duration_seconds"])
        bridge.send(f"/deck/{deck_b}/keylock", 1)
        bridge.send(f"/deck/{deck_b}/sync_enabled", 1)
        bridge.send(f"/deck/{deck_b}/play", 1)
        try:
            confirmation_deadline = loop.time() + 0.5
            while bridge.get_state("play", deck_b) != 1:
                if not valid() or loop.time() >= confirmation_deadline:
                    raise ValueError("Incoming deck did not confirm playback")
                await asyncio.sleep(0.01)
            started = loop.time()
            while True:
                elapsed = loop.time() - started
                if not valid() or bridge.get_state("play", deck_b) != 1:
                    raise ValueError("Deck feedback changed during the blend")
                progress = min(1, elapsed / plan["duration_seconds"])
                bridge.send("/crossfader", side * (1 - 2 * progress))
                if progress >= 1:
                    break
                await asyncio.sleep(0.05)
        except (ValueError, asyncio.CancelledError):
            if valid():
                bridge.send("/crossfader", side)
            raise
        return plan
