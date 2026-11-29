"""New-assessment approval service: gate, decisions, cooldown, notification expiry, purge."""

import asyncio
from datetime import timedelta

import pytest
from bson import ObjectId

from app.common.constants.app_constants import UserRole
from app.common.exceptions import ForbiddenException, NotFoundException
from app.common.utils import utcnow
from app.components.access_requests import access_request_service as svc
from app.components.candidate import candidate_service
from app.core.config import settings


@pytest.fixture(autouse=True)
def _feature_on(monkeypatch):
    monkeypatch.setattr(settings, "ACCESS_APPROVAL_ENABLED", True)
    monkeypatch.setattr(settings, "ACCESS_REQUEST_TTL_DAYS", 15)
    monkeypatch.setattr(settings, "ACCESS_REQUEST_COOLDOWN_MINUTES", 30)


@pytest.fixture
async def world(db):
    ws_a, ws_b = ObjectId(), ObjectId()

    async def user(role, workspaces=(), email="x@x.io"):
        r = await db.users.insert_one(
            {
                "role": role,
                "email": email,
                "first_name": "N",
                "last_name": email.split("@")[0],
                "is_active": True,
                "workspace_ids": [str(w) for w in workspaces],
            }
        )
        return {
            "_id": str(r.inserted_id),
            "role": role,
            "workspace_ids": [str(w) for w in workspaces],
        }

    async def assessment(name, ws, **extra):
        doc = {"name": name, "workspace_id": ws, "is_active": True, "rounds": [], **extra}
        doc["_id"] = (await db.assessments.insert_one(doc)).inserted_id
        return doc

    w = {
        "ws_a": ws_a,
        "ws_b": ws_b,
        "sup": await user(UserRole.SUPER_ADMIN, [ws_a], email="sup@x.io"),
        "adm_a": await user(UserRole.ADMIN, [ws_a], "adma@x.io"),
        "adm_a2": await user(UserRole.ADMIN, [ws_a], "adma2@x.io"),
        "adm_b": await user(UserRole.ADMIN, [ws_b], "admb@x.io"),
        "cand": await user(UserRole.CANDIDATE, email="cand@x.io"),
        "asm1": await assessment("First", ws_a),
        "asm2": await assessment("Second", ws_a),
    }
    # The candidate already attended the first assessment.
    await db.assessment_submissions.insert_one(
        {
            "assessment_id": w["asm1"]["_id"],
            "candidate_id": ObjectId(w["cand"]["_id"]),
            "status": "completed",
            "is_active": True,
        }
    )
    return w


def _ws(user: dict) -> str:
    """The workspace the caller is acting in (the router passes it from the URL)."""
    return user["workspace_ids"][0]


async def _approve(db, user, request_id):
    return await svc.approve(db, user["_id"], _ws(user), request_id)


async def _reject(db, user, request_id):
    return await svc.reject(db, user["_id"], _ws(user), request_id)


async def _count(db, user):
    return await svc.count_pending(db, _ws(user))


async def _list(db, user, **kw):
    return await svc.list_requests(db, _ws(user), **kw)


async def _request(db, w, asm="asm2"):
    blocked = await svc.evaluate_gate(db, w[asm], w["cand"]["_id"])
    assert blocked and blocked["status"] == "pending"
    return await db.assessment_access_requests.find_one({"assessment_id": w[asm]["_id"]})


class TestGate:
    async def test_feature_flag_off_lets_everyone_through(self, db, world, monkeypatch):
        monkeypatch.setattr(settings, "ACCESS_APPROVAL_ENABLED", False)
        assert await svc.evaluate_gate(db, world["asm2"], world["cand"]["_id"]) is None

    async def test_first_ever_assessment_is_free(self, db, world):
        other = await db.users.insert_one({"role": "candidate", "email": "n@x.io"})
        assert await svc.evaluate_gate(db, world["asm1"], str(other.inserted_id)) is None
        assert await db.assessment_access_requests.count_documents({}) == 0

    async def test_same_assessment_resumes_without_approval(self, db, world):
        assert await svc.evaluate_gate(db, world["asm1"], world["cand"]["_id"]) is None

    async def test_deleted_submissions_do_not_count_as_history(self, db, world):
        await db.assessment_submissions.update_many({}, {"$set": {"is_active": False}})
        assert await svc.evaluate_gate(db, world["asm2"], world["cand"]["_id"]) is None

    async def test_new_assessment_is_captured_as_pending(self, db, world):
        req = await _request(db, world)
        assert req["status"] == "pending"
        assert req["workspace_id"] == world["ws_a"]
        assert req["prior_assessment_count"] == 1
        assert req["expires_at"] - req["created_at"] == timedelta(days=15)

    async def test_repeat_and_concurrent_requests_make_one_row_and_one_notification_set(
        self, db, world
    ):
        await asyncio.gather(*(_request(db, world) for _ in range(5)))
        assert await db.assessment_access_requests.count_documents({}) == 1
        # super admin + the two workspace admins, once each; never the other workspace's admin
        users = sorted([n["user_id"] async for n in db.notifications.find({})])
        assert users == sorted([world["sup"]["_id"], world["adm_a"]["_id"], world["adm_a2"]["_id"]])

    async def test_lapsed_pending_request_is_ignored_and_can_be_raised_again(self, db, world):
        old = await _request(db, world)
        await db.assessment_access_requests.update_one(
            {"_id": old["_id"]}, {"$set": {"expires_at": utcnow() - timedelta(seconds=1)}}
        )
        again = await _request(db, world)
        assert again["_id"] != old["_id"]


class TestNotifications:
    async def test_uses_the_existing_notification_type_and_lists_cleanly(self, db, world):
        from app.components.notifications import notification_service

        await _request(db, world)
        out = await notification_service.list_notifications(db, world["adm_a"]["_id"])
        assert out["unread_count"] == 1
        note = out["notifications"][0]
        # The UI only knows submission / assessment / interview / system.
        assert note.type == "assessment"
        assert note.link == f"/workspaces/{world['ws_a']}/access-requests"

    async def test_helpers_create_for_many_and_delete_by_ref(self, db):
        from app.components.notifications import notification_service as ns

        assert await ns.create_notifications(db, [], "system", "t", "m") == 0
        n = await ns.create_notifications(
            db, ["u1", "u2"], "system", "t", "m", ref_type="thing", ref_id="r1"
        )
        assert n == 2
        await ns.create_notifications(db, ["u1"], "system", "t", "m", ref_type="thing", ref_id="r2")
        await ns.create_notification(db, "u1", "system", "plain", "m")
        assert await ns.delete_by_ref(db, "thing", ["r1"]) == 2
        assert await db.notifications.count_documents({}) == 2
        assert await ns.delete_by_ref(db, "thing", []) == 0


class TestDecisions:
    async def test_approve_unlocks_the_assessment_and_expires_notifications(self, db, world):
        req = await _request(db, world)
        out = await _approve(db, world["adm_a"], str(req["_id"]))
        assert out["status"] == "approved"
        # Grant lives another 15 days from approval.
        grant = await db.assessment_access_requests.find_one({"_id": req["_id"]})
        assert grant["expires_at"] - grant["decided_at"] == timedelta(days=15)
        assert str(grant["decided_by"]) == world["adm_a"]["_id"]
        assert await svc.evaluate_gate(db, world["asm2"], world["cand"]["_id"]) is None
        # "Expired for others": nobody keeps the notification.
        assert await db.notifications.count_documents({"ref_id": str(req["_id"])}) == 0

    async def test_only_the_first_decision_wins(self, db, world):
        req = await _request(db, world)
        results = await asyncio.gather(
            _approve(db, world["adm_a"], str(req["_id"])),
            _reject(db, world["adm_a2"], str(req["_id"])),
            _approve(db, world["sup"], str(req["_id"])),
            return_exceptions=True,
        )
        wins = [r for r in results if not isinstance(r, Exception)]
        losses = [r for r in results if isinstance(r, NotFoundException)]
        assert len(wins) == 1 and len(losses) == 2

    async def test_reject_deletes_and_starts_a_30_minute_cooldown(self, db, world):
        req = await _request(db, world)
        await _reject(db, world["adm_a"], str(req["_id"]))
        assert await db.assessment_access_requests.count_documents({}) == 0
        assert await db.notifications.count_documents({"ref_id": str(req["_id"])}) == 0

        blocked = await svc.evaluate_gate(db, world["asm2"], world["cand"]["_id"])
        assert blocked["status"] == "cooldown"
        cd = await db.assessment_access_cooldowns.find_one({})
        assert cd["expires_at"] - cd["created_at"] == timedelta(minutes=30)
        assert await db.assessment_access_requests.count_documents({}) == 0  # no new request

        # After the wait the candidate may ask again.
        await db.assessment_access_cooldowns.update_one(
            {}, {"$set": {"expires_at": utcnow() - timedelta(seconds=1)}}
        )
        assert (await svc.evaluate_gate(db, world["asm2"], world["cand"]["_id"]))["status"] == (
            "pending"
        )

    async def test_admin_of_another_workspace_cannot_decide(self, db, world):
        req = await _request(db, world)
        with pytest.raises(NotFoundException):
            await _approve(db, world["adm_b"], str(req["_id"]))
        with pytest.raises(NotFoundException):
            await _reject(db, world["adm_b"], str(req["_id"]))
        assert (await _count(db, world["adm_b"]))["count"] == 0
        assert (await _count(db, world["sup"]))["count"] == 1  # super admin acting in workspace A

    async def test_expired_or_malformed_ids_are_404(self, db, world):
        req = await _request(db, world)
        await db.assessment_access_requests.update_one(
            {"_id": req["_id"]}, {"$set": {"expires_at": utcnow() - timedelta(seconds=1)}}
        )
        with pytest.raises(NotFoundException):
            await _approve(db, world["sup"], str(req["_id"]))
        with pytest.raises(NotFoundException):
            await _reject(db, world["sup"], "not-an-id")

    async def test_approving_for_a_deleted_assessment_is_refused(self, db, world):
        req = await _request(db, world)
        await db.assessments.update_one(
            {"_id": world["asm2"]["_id"]}, {"$set": {"is_active": False}}
        )
        with pytest.raises(NotFoundException):
            await _approve(db, world["sup"], str(req["_id"]))
        assert await db.assessment_access_requests.count_documents({}) == 0

    async def test_list_is_scoped_and_filterable(self, db, world):
        await _request(db, world)
        a = await _list(db, world["adm_a"])
        b = await _list(db, world["adm_b"])
        assert len(a["requests"]) == 1 and b["requests"] == []
        row = a["requests"][0]
        assert row["candidate_email"] == "cand@x.io" and row["assessment_name"] == "Second"
        assert len((await _list(db, world["adm_a"], search="second"))["requests"]) == 1
        assert (await _list(db, world["adm_a"], search="nope"))["requests"] == []


class TestCandidateEntryPoints:
    """The gate runs BEFORE the expiry window and BEFORE the allowed-links check."""

    async def test_details_endpoint_returns_no_assessment_data_while_pending(self, db, world):
        await db.assessments.update_one(
            {"_id": world["asm2"]["_id"]}, {"$set": {"share_link": "link-2"}}
        )
        res = await candidate_service.get_candidate_assessment(db, "link-2", world["cand"]["_id"])
        assert set(res) == {"access_request"}

    async def test_start_stops_at_the_gate_before_expiry_and_restriction_checks(self, db, world):
        await db.assessment_shares.insert_one(
            {
                "share_link": "s2",
                "assessment_id": world["asm2"]["_id"],
                "is_active": True,
                "end_time": utcnow() - timedelta(days=1),  # expired link
                "restrict_candidate_access": True,
                "restriction_mode": "INCLUDE",
                "restricted_emails": ["someone-else@x.io"],  # candidate not allowed
            }
        )
        res = await candidate_service.start_assessment(db, "s2", world["cand"]["_id"])
        assert res["access_request"]["status"] == "pending"  # neither check was reached

    async def test_after_approval_the_restriction_check_is_still_mandatory(self, db, world):
        await db.assessment_shares.insert_one(
            {
                "share_link": "s2",
                "assessment_id": world["asm2"]["_id"],
                "is_active": True,
                "restrict_candidate_access": True,
                "restriction_mode": "INCLUDE",
                "restricted_emails": ["someone-else@x.io"],
            }
        )
        req = await _request(db, world)
        await _approve(db, world["adm_a"], str(req["_id"]))
        with pytest.raises(ForbiddenException):
            await candidate_service.start_assessment(db, "s2", world["cand"]["_id"])

    async def test_after_approval_expiry_check_still_applies(self, db, world):
        await db.assessment_shares.insert_one(
            {
                "share_link": "s2",
                "assessment_id": world["asm2"]["_id"],
                "is_active": True,
                "end_time": utcnow() - timedelta(days=1),
            }
        )
        req = await _request(db, world)
        await _approve(db, world["adm_a"], str(req["_id"]))
        with pytest.raises(ForbiddenException):
            await candidate_service.start_assessment(db, "s2", world["cand"]["_id"])

    async def test_status_endpoint_reports_without_creating_a_request(self, db, world):
        s = await svc.get_candidate_status(db, world["asm2"], world["cand"]["_id"])
        assert s == {"status": "none"}
        assert await db.assessment_access_requests.count_documents({}) == 0
        await _request(db, world)
        assert (await svc.get_candidate_status(db, world["asm2"], world["cand"]["_id"]))[
            "status"
        ] == "pending"


class TestCronPurge:
    async def test_deletes_expired_pending_and_expired_grants_only(self, db, world):
        now = utcnow()
        base = {"candidate_id": ObjectId(), "workspace_id": world["ws_a"], "assessment_name": "x"}

        async def row(status, expires, **kw):
            r = await db.assessment_access_requests.insert_one(
                {**base, "assessment_id": ObjectId(), "status": status, "expires_at": expires, **kw}
            )
            await db.notifications.insert_one(
                {"user_id": "u", "ref_type": "access_request", "ref_id": str(r.inserted_id)}
            )
            return r.inserted_id

        old_pending = await row("pending", now - timedelta(minutes=1))
        old_grant = await row("approved", now - timedelta(minutes=1))
        live_pending = await row("pending", now + timedelta(days=1))
        live_grant = await row("approved", now + timedelta(days=14))

        assert await svc.purge_expired(db) == 2
        left = {d["_id"] async for d in db.assessment_access_requests.find({})}
        assert left == {live_pending, live_grant}
        assert old_pending not in left and old_grant not in left
        # their notifications went too; the live ones stay
        assert await db.notifications.count_documents({}) == 2

    async def test_exactly_fifteen_days_boundary(self, db, world):
        req = await _request(db, world)
        created = req["created_at"]
        # Just before day 15: kept. Pretend the clock is at day 15 + 1s: purged.
        assert req["expires_at"] == created + timedelta(days=15)
        await db.assessment_access_requests.update_one(
            {"_id": req["_id"]}, {"$set": {"expires_at": utcnow() + timedelta(seconds=30)}}
        )
        assert await svc.purge_expired(db) == 0
        await db.assessment_access_requests.update_one(
            {"_id": req["_id"]}, {"$set": {"expires_at": utcnow() - timedelta(seconds=1)}}
        )
        assert await svc.purge_expired(db) == 1

    async def test_purges_in_batches_and_clears_lapsed_cooldowns(self, db, world, monkeypatch):
        monkeypatch.setattr(settings, "REAPER_BATCH_SIZE", 3)
        past = utcnow() - timedelta(minutes=5)
        await db.assessment_access_requests.insert_many(
            [
                {
                    "candidate_id": ObjectId(),
                    "assessment_id": ObjectId(),
                    "status": "pending",
                    "expires_at": past,
                }
                for _ in range(8)
            ]
        )
        await db.assessment_access_cooldowns.insert_one(
            {"candidate_id": ObjectId(), "assessment_id": ObjectId(), "expires_at": past}
        )
        assert await svc.purge_expired(db) == 8
        assert await db.assessment_access_requests.count_documents({}) == 0
        assert await db.assessment_access_cooldowns.count_documents({}) == 0

    async def test_runs_as_a_reaper_step(self, db, world):
        from app.components.scheduler import submission_reaper

        req = await _request(db, world)
        await db.assessment_access_requests.update_one(
            {"_id": req["_id"]}, {"$set": {"expires_at": utcnow() - timedelta(seconds=1)}}
        )
        summary = await submission_reaper.run_cycle(db)
        assert summary["counts"]["access_requests_purged"] == 1 and not summary["errors"]
