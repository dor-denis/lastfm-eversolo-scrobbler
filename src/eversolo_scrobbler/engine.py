from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Protocol

from .lastfm import LastfmError
from .models import Playback, Track
from .storage import ScrobbleQueue

LOG = logging.getLogger(__name__)


class Submitter(Protocol):
    async def now_playing(self, track: Track) -> None: ...
    async def scrobble(self, track: Track, started_at: int) -> None: ...


@dataclass(slots=True)
class ActiveTrack:
    track: Track
    started_at: int
    listened: float
    last_tick: float
    last_position: float | None
    detected_at: float
    was_playing: bool = True
    queued: bool = False
    now_playing_refresh_at: float | None = None


class ScrobbleEngine:
    """Track actual playing time; pauses and ordinary seeks do not inflate it."""

    NOW_PLAYING_CONFIRMATION_DELAY = 15.0
    REPLAY_DETECTION_GRACE = 10.0

    def __init__(self, lastfm: Submitter, queue: ScrobbleQueue) -> None:
        self.lastfm, self.queue = lastfm, queue
        self.active: ActiveTrack | None = None

    async def observe(
        self, playback: Playback, *, monotonic: float | None = None, wall_time: float | None = None
    ) -> None:
        now = time.monotonic() if monotonic is None else monotonic
        wall = time.time() if wall_time is None else wall_time
        track = playback.track
        position_rolled_back = bool(
            track
            and self.active
            and track.identity == self.active.track.identity
            and playback.playing
            and playback.position is not None
            and self.active.last_position is not None
            and playback.position + 5 < self.active.last_position
        )
        replayed = bool(
            position_rolled_back
            and self.active
            and now - self.active.detected_at >= self.REPLAY_DETECTION_GRACE
        )
        changed = (
            track is None or self.active is None or track.identity != self.active.track.identity
        )
        if track is None or (changed and not playback.playing):
            # Eversolo retains old metadata when stopped or switching sources.
            # Metadata alone must not start a play or publish a now-playing update.
            self.active = None
            await self.flush_one()
            return
        if changed or replayed:
            self.active = ActiveTrack(
                track,
                int(wall - (playback.position or 0)),
                0.0,
                now,
                playback.position,
                now,
                now_playing_refresh_at=now + self.NOW_PLAYING_CONFIRMATION_DELAY,
            )
            await self._send_now_playing(track, confirmation=False)
        elif self.active is not None:
            # Metadata fields sometimes arrive over several polls. Keep the richer latest value.
            self.active.track = track

        active = self.active
        if active is None:
            return
        if position_rolled_back and not replayed and playback.position is not None:
            # Eversolo can publish new metadata one poll before resetting the old track's
            # position. Correct the start timestamp without treating this as a replay.
            active.started_at = int(wall - playback.position)
        elapsed = max(0.0, min(now - active.last_tick, 30.0))
        position_advancing = (
            playback.position is None
            or active.last_position is None
            or playback.position > active.last_position
        )
        # Some firmware retains both metadata and a playing flag after playback ends.
        # A frozen position is not evidence of listening, even with that flag set.
        if playback.playing and active.was_playing and position_advancing:
            active.listened += elapsed
        active.was_playing = playback.playing
        active.last_tick = now
        active.last_position = playback.position
        if (
            playback.playing
            and active.now_playing_refresh_at is not None
            and now >= active.now_playing_refresh_at
        ):
            # One successful confirmation refresh handles Last.fm occasionally accepting an
            # update without making it visible. It is not an unbounded retry loop.
            await self._send_now_playing(active.track, confirmation=True)
            active.now_playing_refresh_at = None
        threshold = min((active.track.duration or 0) / 2, 240)
        if (
            playback.playing
            and active.track.duration
            and active.track.duration > 30
            and active.listened >= threshold
            and not active.queued
        ):
            active.queued = True
            # Deduplicate this play, not every future listen to the same song.
            self.queue.add(active.track, active.started_at)
            LOG.info("Queued scrobble: %s — %s", active.track.artist, active.track.title)
        await self.flush_one()

    async def _send_now_playing(self, track: Track, *, confirmation: bool) -> None:
        try:
            await self.lastfm.now_playing(track)
        except LastfmError as exc:
            # Last.fm explicitly says failed now-playing notifications should not be retried.
            LOG.warning("Now-playing update failed: %s", exc)
        else:
            label = "Now-playing confirmation accepted" if confirmation else "Now playing accepted"
            LOG.info("%s: %s — %s", label, track.artist, track.title)

    async def flush_one(self) -> None:
        item = self.queue.first()
        if item is None:
            return
        item_id, track, started_at = item
        try:
            await self.lastfm.scrobble(track, started_at)
        except LastfmError as exc:
            if not exc.retryable:
                LOG.error(
                    "Discarding rejected scrobble %s — %s: %s", track.artist, track.title, exc
                )
                self.queue.remove(item_id)
            else:
                LOG.warning("Scrobble deferred: %s", exc)
        else:
            self.queue.remove(item_id)
            LOG.info("Scrobbled: %s — %s", track.artist, track.title)
