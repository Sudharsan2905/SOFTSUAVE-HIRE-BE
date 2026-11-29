"""HTTP contract for new-assessment approval (real routers, auth and workspace scoping)."""

import pytest
from bson import ObjectId
from fastapi.testclient import TestClient
from mongomock_motor import AsyncMongoMockClient

from app.common.constants.app_constants import UserRole
from app.common.utils import utcnow
from app.components.auth.auth_service import create_access_token
from app.core.config import settings
from app.core.dependencies import get_db
from app.factory import create_application


def _tok(user: dict) -> dict:
    t = create_access_token({"sub": str(user["_id"]), "role": user["role"], "email": user["email"]})
    return {"Authorization": f"Bearer {t}"}


def _url(w: dict, tail: str = "", ws: str = "ws_a") -> str:
    return f"/api/workspaces/{w[ws]}/access-requests{tail}"


async def _user(db, email, role, workspaces=()):
    doc = {
        "first_name": "F",
        "last_name": "L",
        "email": email,
        "role": role,
        "is_active": True,
        "workspace_ids": [str(w) for w in workspaces],
        "created_at": utcnow(),
    }
    doc["_id"] = (await db.users.insert_one(doc)).inserted_id
    return doc


@pytest.fixture(autouse=True)
def _on(monkeypatch):
    monkeypatch.setattr(settings, "ACCESS_APPROVAL_ENABLED", True)


@pytest.fixture
def mdb():
    return AsyncMongoMockClient()["ar_db"]


@pytest.fixture
def client(mdb):
    app = create_application()
    app.dependency_overrides[get_db] = lambda: mdb
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture
async def w(mdb):
    ws_a, ws_b = ObjectId(), ObjectId()
    out = {
        "ws_a": ws_a,
        "ws_b": ws_b,
        "adm_a": await _user(mdb, "a@x.io", UserRole.ADMIN, [ws_a]),
        "adm_b": await _user(mdb, "b@x.io", UserRole.ADMIN, [ws_b]),
        "sup": await _user(mdb, "s@x.io", UserRole.SUPER_ADMIN),
        "cand": await _user(mdb, "c@x.io", UserRole.CANDIDATE),
    }
    for key in ("1", "2"):
        out[f"asm{key}"] = (
            await mdb.assessments.insert_one(
                {
                    "name": f"A{key}",
                    "workspace_id": ws_a,
                    "is_active": True,
                    "rounds": [],
                    "share_link": f"link-{key}",
                }
            )
        ).inserted_id
    await mdb.assessment_submissions.insert_one(
        {"assessment_id": out["asm1"], "candidate_id": out["cand"]["_id"], "status": "completed"}
    )
    return out


def _raise_request(client, w):
    return client.get("/api/candidate/assessment/link-2", headers=_tok(w["cand"]))


def test_candidate_gets_202_and_no_assessment_data(client, w):
    for method, url in (
        ("get", "/api/candidate/assessment/link-2"),
        ("post", "/api/candidate/assessment/link-2/start"),
    ):
        r = getattr(client, method)(url, headers=_tok(w["cand"]))
        assert r.status_code == 202, r.text
        body = r.json()
        assert body["success"] is True
        assert body["data"]["access_request"]["status"] == "pending"
        assert "rounds" not in body["data"] and "name" not in body["data"]


def test_status_endpoint_is_read_only(client, w):
    url = "/api/candidate/assessment/link-2/access-request"
    r = client.get(url, headers=_tok(w["cand"]))
    assert r.status_code == 200 and r.json()["data"]["status"] == "none"
    _raise_request(client, w)
    assert client.get(url, headers=_tok(w["cand"])).json()["data"]["status"] == "pending"


def test_admin_endpoints_require_an_admin(client, w):
    assert client.get(_url(w)).status_code == 401
    assert client.get(_url(w), headers=_tok(w["cand"])).status_code in (401, 403)


def test_workspace_guard_blocks_other_workspaces_but_not_super_admin(client, w):
    # adm_b is not a member of workspace A: the guard answers 404 for every endpoint.
    assert client.get(_url(w), headers=_tok(w["adm_b"])).status_code == 404
    assert client.get(_url(w, "/count"), headers=_tok(w["adm_b"])).status_code == 404
    assert (
        client.post(_url(w, f"/{ObjectId()}/approve"), headers=_tok(w["adm_b"])).status_code == 404
    )
    assert client.get(_url(w), headers=_tok(w["sup"])).status_code == 200
    assert client.get(_url(w, ws="ws_b"), headers=_tok(w["adm_b"])).status_code == 200
    assert (
        client.get("/api/workspaces/not-an-id/access-requests", headers=_tok(w["sup"])).status_code
        == 404
    )


def test_requests_are_listed_only_in_their_own_workspace(client, w):
    _raise_request(client, w)
    assert len(client.get(_url(w), headers=_tok(w["adm_a"])).json()["data"]["requests"]) == 1
    # a super admin looking at a different workspace sees nothing from workspace A
    assert client.get(_url(w, ws="ws_b"), headers=_tok(w["sup"])).json()["data"]["requests"] == []
    assert client.get(_url(w, "/count", "ws_b"), headers=_tok(w["sup"])).json()["data"] == {
        "count": 0
    }


def test_full_flow_list_approve_then_candidate_proceeds(client, w):
    _raise_request(client, w)

    listing = client.get(_url(w), headers=_tok(w["adm_a"])).json()["data"]
    assert len(listing["requests"]) == 1
    req_id = listing["requests"][0]["id"]
    assert client.get(_url(w, "/count"), headers=_tok(w["adm_a"])).json()["data"] == {"count": 1}

    # deciding through another workspace's URL cannot reach it (even for a super admin)
    assert (
        client.post(_url(w, f"/{req_id}/approve", "ws_b"), headers=_tok(w["sup"])).status_code
        == 404
    )

    assert client.post(_url(w, f"/{req_id}/approve"), headers=_tok(w["adm_a"])).status_code == 200
    # first decision wins: a second one is a 404
    assert client.post(_url(w, f"/{req_id}/reject"), headers=_tok(w["sup"])).status_code == 404

    r = client.get("/api/candidate/assessment/link-2", headers=_tok(w["cand"]))
    assert r.status_code == 200 and r.json()["data"]["name"] == "A2"


def test_reject_blocks_candidate_with_cooldown(client, w):
    _raise_request(client, w)
    req_id = client.get(_url(w), headers=_tok(w["sup"])).json()["data"]["requests"][0]["id"]
    assert client.post(_url(w, f"/{req_id}/reject"), headers=_tok(w["sup"])).status_code == 200

    r = client.post("/api/candidate/assessment/link-2/start", headers=_tok(w["cand"]))
    assert r.status_code == 202 and r.json()["data"]["access_request"]["status"] == "cooldown"
    r = client.get("/api/candidate/assessment/link-2/access-request", headers=_tok(w["cand"]))
    assert r.json()["data"]["status"] == "cooldown" and r.json()["data"]["retry_at"]
    assert client.get(_url(w), headers=_tok(w["sup"])).json()["data"]["requests"] == []


def test_filters_validated(client, w):
    assert client.get(_url(w) + "?status=bogus", headers=_tok(w["sup"])).status_code == 422
    r = client.get(_url(w) + "?assessment_id=zzz", headers=_tok(w["sup"]))
    assert r.status_code == 200 and r.json()["data"]["requests"] == []
