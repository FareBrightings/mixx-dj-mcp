"""Track analysis tools backed by the offline worker and local feature cache."""

import asyncio
from typing import Literal

from fastmcp import FastMCP

from ..audio_analysis import analysis_status, request_analysis


async def mixx_analyze(
    operation: Literal["track", "batch_status", "suggest_cues", "status"],
    path: str = "",
    limit: int = 10,
    wait: bool = True,
    include_timeline: bool = False,
) -> dict:
    """Analyze local audio, poll a queued job, or suggest structural cues.

    Use wait=false to queue a track and operation=status to poll by path.
    Set include_timeline=true to return the full beat-aligned feature series.
    """
    try:
        if operation == "batch_status":
            data = await asyncio.to_thread(analysis_status)
        else:
            data = await request_analysis(path, status=operation == "status", wait=wait)
            if data["status"] == "failed":
                return {"success": False, "message": data["error"], "data": data}
            if operation == "suggest_cues" and data["status"] == "complete":
                seconds = [segment["start_seconds"] for segment in data["segments"]]
                seconds = seconds or data["onset_cues_seconds"] or data["beats_seconds"]
                data = {
                    "status": "complete",
                    "total_candidates": len(seconds),
                    "cues": [
                        {"position_seconds": value, "label": f"{int(value) // 60:02d}:{int(value) % 60:02d}"}
                        for value in seconds[: max(0, limit)]
                    ],
                }
        if not include_timeline:
            data.pop("timeline", None)
        data.pop("onset_cues_seconds", None)
        return {"success": True, "message": f"Analysis {data.get('status', 'queue status')}", "data": data}
    except (OSError, ValueError, RuntimeError, TimeoutError) as exc:
        return {"success": False, "message": f"Analysis failed: {exc}", "data": {}}


def register_analyzer_tools(mcp: FastMCP):
    mcp.tool()(mixx_analyze)
