"""End-to-end local inbox contracts, with real Fence decisions and simulated settlement."""

import asyncio

import httpx
import pytest

from ablate.guard.receipts import ExecutionReceipt
from ablate.refund_desk import Desk, Invalid, create_app


@pytest.fixture
def desk(tmp_path):
    service = Desk(tmp_path / "desk.db")
    yield service
    service.close()


def new(desk, paid=1900, ref="A31"):
    return desk.new(
        "one",
        {
            "name": "Test",
            "product": 1,
            "paid": paid,
            "ref": ref,
            "reason": "Return",
            "message": "Please refund the order.",
        },
    )


def action(case, name, **kwargs):
    return {"ref": case["ref"], "version": case["version"], "action": name, **kwargs}


@pytest.mark.asyncio
async def test_lost_changed_and_recovered_after_restart(desk):
    case = new(desk)
    case = await desk.act("one", action(case, "submit", amount=1500, lose=True))
    assert case["status"] == "uncertain"
    row = desk.ledger(case["payment"])
    assert row["amount"] == "15.00"
    case = await desk.act("one", action(case, "drift"))
    assert case["events"][-1]["receipt"]["decision"] == "BLOCKED_RESOURCE_LOCK"
    path = desk.runtime.db_path
    desk.close()
    reopened = Desk(path)
    try:
        case = await reopened.act("one", action(case, "check"))
        assert case["refund"] == row["id"]
        assert case["events"][-1]["receipt"]["decision"] == "SUPPRESSED_RECONCILED"
        case = await reopened.act("one", action(case, "check"))
        assert case["events"][-1]["receipt"]["decision"] == "SUPPRESSED_DUPLICATE"
        assert reopened.ledger(case["payment"]) == row
        case = await reopened.act("one", action(case, "note", note="Checked"))
        case = await reopened.act("one", action(case, "close", reply="Refund confirmed"))
        assert case["status"] == "closed"
        assert reopened.cases("one")[0]["reply"] == "Refund confirmed"
        for e in case["events"]:
            if "receipt" in e:
                assert ExecutionReceipt(**e["receipt"]).verify()
    finally:
        reopened.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["approve", "reject"])
async def test_review_bound_to_payment_and_amount(desk, decision):
    case = new(desk, 30000)
    case = await desk.act("one", action(case, "submit", amount=20001))
    assert case["status"] == "denied" and not desk.ledger(case["payment"])
    case = await desk.act("one", action(case, "submit", amount=7501))
    assert case["status"] == "approval" and not desk.ledger(case["payment"])
    with pytest.raises(Invalid):
        await desk.act("two", action(case, decision))
    with pytest.raises(Invalid):
        await desk.act("one", action(case, "close", reply="Done"))
    case = await desk.act("one", action(case, decision, amount=30000))
    if decision == "approve":
        assert desk.ledger(case["payment"])["amount"] == "75.01"
        assert case["status"] == "refunded"
    else:
        assert not desk.ledger(case["payment"])
        assert case["status"] == "rejected"


@pytest.mark.asyncio
async def test_validation_and_stale_clicks(desk):
    case = new(desk, 7500)
    with pytest.raises(Invalid):
        new(desk, ref="a31")
    for invalid in [0, 7501, -1, 0.5, True, "15"]:
        with pytest.raises(Invalid):
            await desk.act("one", action(case, "submit", amount=invalid))
    submit = action(case, "submit", amount=7500)
    assert (await desk.act("one", submit))["status"] == "refunded"
    with pytest.raises(Invalid):
        await desk.act("one", submit)


@pytest.mark.asyncio
async def test_http_inbox_isolation_and_concurrent_requests(tmp_path):
    app = create_app(tmp_path / "desk.db")
    transport = httpx.ASGITransport(app=app)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
            assert (await client.get("/")).status_code == 200
            assert (await client.get("/operator")).status_code == 404
            response = await client.get("/desk")
            cases = response.json()["cases"]
            assert len(cases) == 6
            payload = action(cases[1], "submit", amount=1000)
            assert (await client.post("/desk", json=payload)).status_code == 409
            client.headers.update({"X-Desk": "1"})
            results = await asyncio.gather(
                client.post("/desk", json=payload), client.post("/desk", json=payload)
            )
            assert sorted(r.status_code for r in results) == [200, 409]
            client.cookies.clear()
            other = (await client.get("/desk")).json()["cases"]
            assert other[1]["status"] == "new"
            assert other[1]["payment"] != cases[1]["payment"]
