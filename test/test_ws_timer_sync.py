"""WebSocket heartbeat: the countdown must follow the real server deadline."""

from datetime import timedelta
from unittest.mock import AsyncMock, patch

from app.common.constants.app_constants import SubmissionStatus
from app.common.utils import utcnow
from app.components.websocket import ws_router


class FakeWS:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send_json(self, msg: dict) -> None:
        self.sent.append(msg)


def _doc(**over):
    base = {
        "status": SubmissionStatus.IN_PROGRESS,
        "current_round": 1,
        "current_question_idx": 0,
        "current_round_seconds": 60,
        "round_timer_started": False,
        "rounds_data": [{"round_number": 1, "max_duration_minutes": 1}],
    }
    base.update(over)
    return base


async def test_stale_cache_never_resets_countdown_to_full_duration(db):
    res = await db.assessment_submissions.insert_one(_doc())
    sid = str(res.inserted_id)
    state = ws_router._PingState(await db.assessment_submissions.find_one({"_id": res.inserted_id}))

    # The candidate's browser now starts the round timer over HTTP; the cache knows nothing.
    await db.assessment_submissions.update_one(
        {"_id": res.inserted_id},
        {
            "$set": {
                "round_timer_started": True,
                "current_deadline_at": utcnow() + timedelta(seconds=40),
            }
        },
    )

    ws = FakeWS()
    assert await ws_router._handle_ping(ws, db, sid, {"current_question_idx": 0}, state)
    pong = ws.sent[-1]
    assert pong["type"] == "pong"
    assert pong["remaining_seconds"] <= 40  # not the stale 60


async def test_overdue_session_is_locked_on_the_next_heartbeat(db):
    res = await db.assessment_submissions.insert_one(
        _doc(round_timer_started=True, current_deadline_at=utcnow() - timedelta(minutes=5))
    )
    sid = str(res.inserted_id)
    state = ws_router._PingState(await db.assessment_submissions.find_one({"_id": res.inserted_id}))

    ws = FakeWS()
    # The atomic submit uses array filters, which the in-memory test database lacks.
    with (
        patch(
            "app.components.scheduler.submission_reaper._auto_submit",
            new=AsyncMock(return_value=1),
        ) as submit,
        patch(
            "app.components.scoring.scoring_tasks.calculate_and_store_score", new=AsyncMock()
        ) as score,
    ):
        keep_open = await ws_router._handle_ping(ws, db, sid, {"current_question_idx": 0}, state)
        for task in list(ws_router._background_tasks):
            await task

    assert keep_open is False
    submit.assert_awaited_once()
    score.assert_awaited_once()
    assert not any(m["type"] == "pong" for m in ws.sent)  # no more "time left" after the end
