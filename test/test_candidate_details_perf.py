"""Candidate-details payload: screenshots are paginated, never bulk-loaded or presigned."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch

import pytest
from bson import ObjectId

from app.common.exceptions import NotFoundException
from app.components.version_history import version_service

N_SHOTS = 100


@pytest.fixture
async def seeded(db):
    aid, cid, sid = ObjectId(), ObjectId(), ObjectId()
    await db.users.insert_one({"_id": cid, "first_name": "A", "last_name": "B", "email": "a@b.c"})
    await db.assessments.insert_one({"_id": aid, "workspace_id": ObjectId(), "pass_percentage": 50})
    await db.assessment_submissions.insert_one(
        {
            "_id": sid,
            "assessment_id": aid,
            "candidate_id": cid,
            "status": "completed",
            "rounds_data": [],
            "reaccess_count": 1,
            "screenshots": [
                {"s3_key": f"screenshots/{i}.jpg", "round": 1, "taken_at": datetime.now(UTC)}
                for i in range(N_SHOTS)
            ],
        }
    )
    await db.assessment_version_history.insert_one(
        {
            "submission_id": sid,
            "version": 1,
            "status": "completed",
            "rounds": [],
            "screenshots": [
                {"s3_key": f"old/{i}.jpg", "round": 1, "taken_at": datetime.now(UTC)}
                for i in range(7)
            ],
        }
    )
    return str(aid), str(cid)


@pytest.fixture(autouse=True)
def fake_presign():
    with patch.object(
        version_service.s3_service,
        "get_presigned_url",
        AsyncMock(side_effect=lambda k, *a, **kw: f"https://s3/{k}"),
    ) as m:
        yield m


async def test_main_payload_has_count_but_no_screenshots_or_presigning(db, seeded, fake_presign):
    aid, cid = seeded
    res = await version_service.get_candidate_submission(db, aid, cid)
    assert res["screenshots"] == []
    assert res["screenshot_count"] == N_SHOTS
    fake_presign.assert_not_called()


async def test_historical_version_reports_its_own_count(db, seeded):
    aid, cid = seeded
    res = await version_service.get_candidate_submission(db, aid, cid, "1")
    assert res["screenshots"] == [] and res["screenshot_count"] == 7


async def test_screenshots_are_paginated_and_only_the_page_is_presigned(db, seeded, fake_presign):
    aid, cid = seeded
    page = await version_service.get_candidate_screenshots(db, aid, cid, "current", 2, 30)
    assert [s["url"] for s in page["screenshots"]][0] == "https://s3/screenshots/30.jpg"
    assert len(page["screenshots"]) == 30
    assert page["total"] == N_SHOTS and page["has_more"] is True
    assert fake_presign.await_count == 30

    last = await version_service.get_candidate_screenshots(db, aid, cid, "current", 4, 30)
    assert len(last["screenshots"]) == 10 and last["has_more"] is False


async def test_historical_screenshots_page(db, seeded):
    aid, cid = seeded
    page = await version_service.get_candidate_screenshots(db, aid, cid, "1", 1, 24)
    assert page["total"] == 7 and len(page["screenshots"]) == 7 and not page["has_more"]


async def test_unknown_version_or_submission_is_404(db, seeded):
    aid, cid = seeded
    with pytest.raises(NotFoundException):
        await version_service.get_candidate_screenshots(db, aid, cid, "9", 1, 24)
    with pytest.raises(NotFoundException):
        await version_service.get_candidate_screenshots(db, aid, cid, "abc", 1, 24)
    with pytest.raises(NotFoundException):
        await version_service.get_candidate_screenshots(db, str(ObjectId()), cid, "current", 1, 24)
