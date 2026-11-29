"""Real PostgreSQL regressions for external delivery and immutable quote history.

The merchant is an authenticated in-process adapter with fixture data. No live
merchant, email service or production database participates in these tests.
"""
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier
from types import SimpleNamespace

import psycopg
import pytest
from psycopg.types.json import Jsonb

from sourcing_mcp.core import cases, db, merchant_qualification as mq, merchant_sourcing as ms, network, portal, security
from sourcing_mcp.core.events import AgentError
from sourcing_mcp.core.merchant_protocol import PROTOCOL
from .merchant_fixture import QUOTE, authorize_quote_fixture, create_fixture_rpc
from .conftest import add_supplier
from .test_merchant_qualification import enrolled


def tx(function, *args, **kwargs):
    with db.connect() as conn, conn.cursor() as cur:
        return function(cur, *args, **kwargs)


def rows(sql, params=()):
    with db.connect() as conn:
        return conn.execute(sql, params).fetchall()


@pytest.fixture
def sourcing(enrolled, monkeypatch, tmp_path):
    _, headers, case_id, supplier, mandate, grant, permission, registry, _ = enrolled
    authorize_quote_fixture(enrolled)
    # Exercise exact fractional material quantities all the way into quote_line.
    with db.connect() as conn:
        conn.execute("UPDATE rfq_item SET quantity=200.5 WHERE rfq_id=(SELECT id FROM rfq WHERE project_id=%s)", (case_id,))
        conn.execute("UPDATE project SET requirements=jsonb_set(requirements,'{quantity}','200.5') WHERE id=%s", (case_id,))
    rpc, calls = create_fixture_rpc(tmp_path / "merchant.sqlite")
    monkeypatch.setattr(mq, "https_rpc", rpc)
    monkeypatch.setattr(ms, "https_rpc", rpc)
    monkeypatch.setattr(ms, "load_agents", lambda: registry)
    session = rows("SELECT * FROM visitor_session WHERE id=%s", (headers["X-Visitor-Session"],))[0]
    qualification = tx(mq.prepare, session, case_id, supplier, mandate)
    claimed, agent = tx(mq.claim, session, case_id, qualification["qualification_id"], qualification["confirmation_hash"])
    result = mq.execute(agent, claimed)
    assert tx(mq.finish, session, case_id, qualification["qualification_id"], result)["status"] == "match"
    tx(ms.approve, case_id, "fixture-operator", [supplier])
    preview = tx(ms.preview, session, case_id, qualification["qualification_id"])
    return SimpleNamespace(session=session, case_id=case_id, supplier=supplier, mandate=mandate, grant=grant,
                           permission=permission, registry=registry, qualification=qualification,
                           preview=preview, rpc=rpc, calls=calls)


def claim(s):
    return tx(ms.claim, s.session, s.case_id, s.preview["dispatch_id"], s.preview["confirmation_hash"])


def send(s, rpc=None):
    dispatch, agent = claim(s)
    if agent is None:
        return dispatch
    result = ms.execute(agent, dispatch, rpc=rpc)
    return tx(ms.finish, s.session, s.case_id, dispatch["dispatch_id"], result)


def track(s, rpc=None):
    dispatch, agent = tx(ms.claim_track, s.session, s.case_id, s.preview["dispatch_id"])
    if agent is None:
        return dispatch
    result = ms.execute(agent, dispatch, operation="get_quote", rpc=rpc)
    return tx(ms.finish_track, s.session, s.case_id, dispatch["dispatch_id"], result)


def snapshot_rpc(revision, price="34.25", *, quotes=None, status="quoted"):
    def rpc(agent, operation, request_id, payload):
        assert operation == "get_quote" and payload == {}
        return {"protocol": PROTOCOL, "agent_id": agent["agent_id"], "request_id": request_id,
                "status": status, "revision": revision,
                "quotes": quotes if quotes is not None else [{**QUOTE, "unit_price": price}], "questions": []}
    return rpc


def offers(s):
    return rows("SELECT q.*,l.unit_price,l.quantity,l.quantity_unit FROM quote q JOIN quote_line l ON l.quote_id=q.id "
                "WHERE q.dispatch_id=%s ORDER BY q.version", (s.preview["dispatch_id"],))


def test_preview_is_durable_and_does_not_send_or_duplicate(sourcing):
    s = sourcing
    assert [call[0] for call in s.calls] == ["qualify"]
    repeated = tx(ms.preview, s.session, s.case_id, s.qualification["qualification_id"])
    assert repeated == s.preview and repeated["status"] == "prepared"
    assert repeated["payload"]["quantity"] == "200.5"
    assert repeated["payload"]["requirements"]["quantity"] == "200.5"
    assert len(rows("SELECT id FROM rfq_dispatch")) == 1
    assert offers(s) == []
    assert track(s)["status"] == "prepared"
    assert [call[0] for call in s.calls] == ["qualify"]


def test_double_confirmation_claims_one_durable_attempt_without_network_locks(sourcing):
    s = sourcing
    barrier = Barrier(2)

    def concurrent_claim():
        barrier.wait(timeout=5)
        return claim(s)

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _: concurrent_claim(), range(2)))
    claimed = [(dispatch, agent) for dispatch, agent in results if agent is not None]
    assert len(claimed) == 1
    assert {dispatch["status"] for dispatch, _ in results} == {"sending"}
    dispatch, agent = claimed[0]
    assert len(rows("SELECT seq FROM event WHERE type='merchant.quote_confirmed'")) == 1

    def unlocked_rpc(agent, operation, request_id, payload):
        with db.connect() as conn:
            conn.execute("SET LOCAL lock_timeout='250ms'")
            row = conn.execute("SELECT merchant_state,merchant_attempts FROM rfq_dispatch WHERE id=%s FOR UPDATE", (request_id,)).fetchone()
            assert row["merchant_state"] == "sending" and row["merchant_attempts"] == 1
            conn.execute("SELECT id FROM project WHERE id=%s FOR UPDATE", (s.case_id,))
        return s.rpc(agent, operation, request_id, payload)

    result = ms.execute(agent, dispatch, rpc=unlocked_rpc)
    assert tx(ms.finish, s.session, s.case_id, dispatch["dispatch_id"], result)["status"] == "pending"
    assert send(s)["status"] == "pending"
    assert [call[0] for call in s.calls] == ["qualify", "request_quote"]


def test_lost_response_reconciles_same_request_without_second_handoff(sourcing):
    s = sourcing

    def lose_response(*args):
        s.rpc(*args)  # merchant commits intake and its worker publishes a quote
        raise TimeoutError("fixture response lost after merchant acceptance")

    unknown = send(s, rpc=lose_response)
    assert unknown["status"] == "delivery_unknown" and unknown["attempts"] == 1
    assert send(s) == unknown
    recovered = track(s)
    assert recovered["status"] == "quoted" and recovered["revision"] == 1
    assert recovered["attempts"] == 1 and recovered["quote_count"] == 1
    assert "quotes" not in recovered
    assert [call[0] for call in s.calls] == ["qualify", "request_quote", "get_quote"]
    assert s.calls[-1][1] == s.calls[-2][1] == s.preview["dispatch_id"]
    offer = offers(s)[0]
    assert offer["unit_price"] == Decimal("34.25") and offer["quantity"] == Decimal("200.5")
    assert offer["quantity_unit"] == "m" and offer["released_at"] is None
    assert offer["tax_included"] is None and offer["quoted_by_name"] is None


def test_interrupted_send_is_read_only_until_reconciled_and_not_found_does_not_resend(sourcing):
    s = sourcing
    dispatch, agent = claim(s)
    assert agent is not None and dispatch["status"] == "sending"
    assert claim(s)[1] is None
    assert tx(ms.claim_track, s.session, s.case_id, dispatch["dispatch_id"])[1] is None
    # Simulate the process dying after claim commit, before transport invocation.
    with db.connect() as conn:
        conn.execute("UPDATE rfq_dispatch SET merchant_updated_at=clock_timestamp()-interval '31 seconds' WHERE id=%s", (dispatch["dispatch_id"],))
    result = track(s)
    assert result["status"] == "not_found" and result["attempts"] == 1
    assert track(s)["status"] == "not_found"
    assert [call[0] for call in s.calls] == ["qualify", "get_quote", "get_quote"]
    assert offers(s) == []


def test_old_not_found_poll_cannot_overwrite_an_explicit_retry_in_flight(sourcing):
    s = sourcing

    def connection_lost(*args):
        raise TimeoutError("fixture transport failed before response")

    assert send(s, rpc=connection_lost)["status"] == "delivery_unknown"
    assert track(s)["status"] == "not_found"
    old, old_agent = tx(ms.claim_track, s.session, s.case_id, s.preview["dispatch_id"])
    old_result = ms.execute(old_agent, old, operation="get_quote")
    assert old_result["status"] == "not_found"
    # A separately confirmed retry uses the identical endpoint, payload and ID.
    retry, agent = claim(s)
    assert agent is not None and retry["status"] == "sending" and retry["attempts"] == 2
    fresh_result = ms.execute(agent, retry)
    stale_poll = tx(ms.finish_track, s.session, s.case_id, old["dispatch_id"], old_result)
    assert stale_poll["status"] == "sending" and stale_poll["attempts"] == 2
    finished = tx(ms.finish, s.session, s.case_id, retry["dispatch_id"], fresh_result)
    assert finished["status"] == "pending" and finished["revision"] == 0
    assert track(s)["status"] == "quoted"
    assert [call[0] for call in s.calls].count("request_quote") == 1


def test_database_failure_after_delivery_rolls_back_quotes_and_recovers_by_read(sourcing):
    s = sourcing
    dispatch, agent = claim(s)

    def immediate_offer(*args):
        pending = s.rpc(*args)
        return {**pending, "status": "quoted", "revision": 1, "quotes": [QUOTE]}

    result = ms.execute(agent, dispatch, rpc=immediate_offer)
    assert result["status"] == "quoted"
    with pytest.raises(RuntimeError, match="simulated worker failure"):
        with db.connect() as conn, conn.cursor() as cur:
            observed = ms.finish(cur, s.session, s.case_id, dispatch["dispatch_id"], result)
            assert observed["status"] == "quoted"
            raise RuntimeError("simulated worker failure before database commit")
    assert offers(s) == []
    assert rows("SELECT merchant_state FROM rfq_dispatch")[0]["merchant_state"] == "sending"
    assert rows("SELECT seq FROM event WHERE type='merchant.quote_observed'") == []
    assert claim(s)[1] is None
    with db.connect() as conn:
        conn.execute("UPDATE rfq_dispatch SET merchant_updated_at=clock_timestamp()-interval '31 seconds' WHERE id=%s", (dispatch["dispatch_id"],))
    recovered = track(s)
    assert recovered["status"] == "quoted" and recovered["attempts"] == 1
    assert len(offers(s)) == 1
    assert [call[0] for call in s.calls] == ["qualify", "request_quote", "get_quote"]


def test_revisions_keep_original_terms_ignore_old_and_reject_conflict(sourcing):
    s = sourcing
    send(s)
    assert track(s)["revision"] == 1
    original = offers(s)[0]
    assert track(s, rpc=snapshot_rpc(0, "99.99"))["revision"] == 1
    assert offers(s)[0]["merchant_payload"] == original["merchant_payload"]
    assert len(offers(s)) == 1
    conflict = track(s, rpc=snapshot_rpc(1, "99.99"))
    assert conflict["status"] == "conflict" and conflict["last_error"] == "revision_conflict"
    assert offers(s)[0]["unit_price"] == Decimal("34.25")
    repeated = track(s, rpc=snapshot_rpc(1))
    assert repeated["status"] == "conflict" and repeated["last_error"] == "revision_conflict"
    recovered = track(s, rpc=snapshot_rpc(2, "35.25"))
    assert recovered["status"] == "quoted" and recovered["last_error"] is None
    first, second = offers(s)
    assert first["status"] == "superseded" and first["unit_price"] == Decimal("34.25")
    assert second["status"] == "submitted" and second["unit_price"] == Decimal("35.25")
    assert second["supersedes_id"] == first["id"]
    assert track(s, rpc=snapshot_rpc(2, "35.25"))["revision"] == 2
    assert len(offers(s)) == 2


def test_late_poll_cannot_overwrite_a_new_lease_result(sourcing):
    s = sourcing
    send(s)
    old, agent = tx(ms.claim_track, s.session, s.case_id, s.preview["dispatch_id"])
    assert agent is not None
    with db.connect() as conn:
        conn.execute("UPDATE rfq_dispatch SET merchant_track_started_at=clock_timestamp()-interval '31 seconds' WHERE id=%s", (s.preview["dispatch_id"],))
    new, new_agent = tx(ms.claim_track, s.session, s.case_id, s.preview["dispatch_id"])
    assert new_agent is not None and old["_track_token"] != new["_track_token"]
    newer = ms.execute(new_agent, new, operation="get_quote", rpc=snapshot_rpc(3, "38.25"))
    tx(ms.finish_track, s.session, s.case_id, new["dispatch_id"], newer)
    delayed = ms.execute(agent, old, operation="get_quote", rpc=snapshot_rpc(4, "20.25"))
    final = tx(ms.finish_track, s.session, s.case_id, old["dispatch_id"], delayed)
    assert final["revision"] == 3 and offers(s)[0]["unit_price"] == Decimal("38.25")
    assert len(offers(s)) == 1


@pytest.mark.parametrize("change", ["mandate", "agreement", "permission", "endpoint", "approval"])
def test_revoked_or_changed_authority_cannot_dispatch(sourcing, change):
    s = sourcing
    with db.connect() as conn:
        if change == "mandate":
            conn.execute("UPDATE agent_mandate SET status='revoked',revoked_at=clock_timestamp() WHERE id=%s", (s.mandate,))
        elif change == "agreement":
            conn.execute("UPDATE authorization_agreement SET status='revoked',revoked_at=clock_timestamp() WHERE id=%s", (s.grant,))
        elif change == "permission":
            conn.execute("UPDATE party_contact_permission SET status='revoked' WHERE purpose='rfq'")
        elif change == "approval":
            conn.execute("UPDATE rfq_approval SET decision='rejected' WHERE rfq_id=(SELECT id FROM rfq WHERE project_id=%s)", (s.case_id,))
        else:
            s.registry["agent-fixture"]["endpoint"] = "https://changed.example.test/procurement"
    with pytest.raises(AgentError) as error:
        claim(s)
    assert error.value.status in {403, 409}
    assert [call[0] for call in s.calls] == ["qualify"]
    assert rows("SELECT merchant_attempts FROM rfq_dispatch")[0]["merchant_attempts"] == 0


def test_revocation_during_rpc_quarantines_received_quote(sourcing):
    s = sourcing
    send(s)

    def revoke_before_result(*args):
        result = s.rpc(*args)
        with db.connect() as conn:
            conn.execute("UPDATE agent_mandate SET status='revoked',revoked_at=clock_timestamp() WHERE id=%s", (s.mandate,))
        return result

    result = track(s, rpc=revoke_before_result)
    assert result["status"] == "stale" and result["last_error"] == "authority_changed"
    assert offers(s) == []
    with pytest.raises(AgentError):
        track(s)
    assert [call[0] for call in s.calls] == ["qualify", "request_quote", "get_quote"]


def test_quote_and_dispatch_terms_are_database_immutable(sourcing):
    s = sourcing
    send(s)
    track(s)
    original = offers(s)[0]
    statements = [
        ("UPDATE quote SET currency='EUR' WHERE id=%s", original["id"]),
        ("UPDATE quote_line SET unit_price=1 WHERE quote_id=%s", original["id"]),
        ("UPDATE rfq_dispatch SET merchant_payload='{}' WHERE id=%s", s.preview["dispatch_id"]),
        ("UPDATE rfq_dispatch SET merchant_endpoint_hash=repeat('0',64) WHERE id=%s", s.preview["dispatch_id"]),
    ]
    for statement, key in statements:
        with pytest.raises(psycopg.Error):
            with db.connect() as conn:
                conn.execute(statement, (key,))
    after = offers(s)[0]
    assert after["currency"] == "USD" and after["unit_price"] == Decimal("34.25")
    assert after["merchant_payload"] == original["merchant_payload"]


def test_all_released_alternative_offers_are_returned(sourcing):
    s = sourcing
    send(s)
    alternatives = [QUOTE, {**QUOTE, "quote_id": "alternative-2", "unit_price": "30.25", "moq": 500}]
    track(s, rpc=snapshot_rpc(1, quotes=alternatives))
    assert tx(cases.case_view, s.case_id)["quotes"] == []
    for offer in offers(s):
        tx(portal.release, str(offer["id"]), "fixture-operator")
    visible = tx(cases.case_view, s.case_id)["quotes"]
    assert len(visible) == 2
    assert {quote["unit_price"] for quote in visible} == {"34.25", "30.25"}


def test_conflicted_offer_is_not_presented_as_an_active_released_quote(sourcing):
    s = sourcing
    send(s)
    track(s)
    quote = offers(s)[0]
    tx(portal.release, str(quote["id"]), "fixture-operator")
    assert len(tx(cases.case_view, s.case_id)["quotes"]) == 1
    track(s, rpc=snapshot_rpc(1, "99.99"))
    assert tx(cases.case_view, s.case_id)["quotes"] == []
    assert offers(s)[0]["unit_price"] == Decimal("34.25")


def test_unreleased_conflicted_offer_cannot_be_released(sourcing):
    s = sourcing
    send(s)
    track(s)
    quote = offers(s)[0]
    track(s, rpc=snapshot_rpc(1, "99.99"))
    with pytest.raises(AgentError):
        tx(portal.release, str(quote["id"]), "fixture-operator")
    assert offers(s)[0]["released_at"] is None


def test_recipient_quota_serializes_concurrent_distinct_merchant_previews(enrolled):
    _, headers, case_id, first, mandate, grant, _, registry, calls = enrolled
    second = add_supplier("other-fixture", "Second fixture merchant", email=False)
    endpoint = "https://second.example.test/procurement"
    with db.connect() as conn, conn.cursor() as cur:
        session = cur.execute("SELECT * FROM visitor_session WHERE id=%s", (headers["X-Visitor-Session"],)).fetchone()
        authority = cur.execute("SELECT * FROM authorization_agreement WHERE id=%s", (grant,)).fetchone()
        partner = network.link_supplier_party(cur, second)
        relationship = network.add_network_relationship(cur, str(authority["grantee_party_id"]), partner,
                                                        "authorized", agreement_reference="second-fixture-grant")
        network.create_authorization(cur, relationship, partner, str(authority["grantee_party_id"]),
                                     list(authority["scopes"]), data_sharing=authority["data_sharing"],
                                     valid_until=authority["valid_until"], activate=True)
        cur.execute("""INSERT INTO party_contact_permission
                       (party_id,channel,destination_hash,purpose,verified_at,valid_until)
                       VALUES (%s,'api',%s,'business_inquiry',now(),%s)""",
                    (partner, security.token_hash(endpoint), authority["valid_until"]))
        cur.execute("UPDATE agent_mandate SET policy=%s WHERE id=%s",
                    (Jsonb({"allowed_supplier_ids": [first, second], "allowed_fields": sorted(mq.SHARE_FIELDS)}), mandate))
    registry["other-agent"] = {"agent_id": "other-agent", "merchant_name": "Second fixture merchant",
                                "supplier_id": second, "endpoint": endpoint, "token": "z" * 32}
    barrier = Barrier(2)

    def prepare(supplier):
        barrier.wait(timeout=5)
        try:
            result = tx(mq.prepare, session, case_id, supplier, mandate)
            return result["status"]
        except AgentError as error:
            assert error.status == 403
            return error.code

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(prepare, [first, second]))
    assert sorted(results) == ["SUPPLIER_LIMIT", "prepared"]
    assert len(rows("SELECT id FROM merchant_qualification")) == 1
    assert calls == []


def test_expired_prepared_preview_renews_consent_without_accepting_an_old_hash(sourcing, monkeypatch):
    s = sourcing
    original = dict(s.preview)
    with db.connect() as conn:
        conn.execute("UPDATE rfq_dispatch SET preview_expires_at=clock_timestamp()-interval '1 second' WHERE id=%s",
                     (original["dispatch_id"],))
    with pytest.raises(AgentError) as error:
        claim(s)
    assert error.value.code == "PREVIEW_EXPIRED"
    recheck = ms._recheck
    renewed = {}

    def renew_during_claim(*args, **kwargs):
        # This is the exact interleaving of another preview transaction winning
        # the parent lock after claim read the old row, before its locked reread.
        renewed.update(tx(ms.preview, s.session, s.case_id, s.qualification["qualification_id"]))
        return recheck(*args, **kwargs)

    monkeypatch.setattr(ms, "_recheck", renew_during_claim)
    with pytest.raises(AgentError) as error:
        claim(s)
    assert error.value.code == "CONFIRMATION_CHANGED"
    monkeypatch.setattr(ms, "_recheck", recheck)
    assert renewed["dispatch_id"] == original["dispatch_id"]
    assert renewed["payload"] == original["payload"]
    assert renewed["confirmation_hash"] != original["confirmation_hash"]
    assert renewed["attempts"] == 0 and renewed["status"] == "prepared"
    assert [call[0] for call in s.calls] == ["qualify"]
    with pytest.raises(AgentError) as error:
        claim(s)
    assert error.value.code == "CONFIRMATION_CHANGED"
    s.preview = renewed
    result = send(s)
    assert result["status"] == "pending" and result["attempts"] == 1
    assert [call[0] for call in s.calls] == ["qualify", "request_quote"]


def test_expired_not_found_can_renew_same_id_and_requires_new_explicit_confirmation(sourcing):
    s = sourcing

    def lost(*args):
        raise TimeoutError("fixture initial dispatch outcome unknown")

    assert send(s, rpc=lost)["status"] == "delivery_unknown"
    assert track(s)["status"] == "not_found"
    original = rows("SELECT * FROM rfq_dispatch WHERE id=%s", (s.preview["dispatch_id"],))[0]
    with db.connect() as conn:
        conn.execute("UPDATE rfq_dispatch SET preview_expires_at=clock_timestamp()-interval '1 second' WHERE id=%s",
                     (s.preview["dispatch_id"],))
    calls_before = list(s.calls)
    renewed = tx(ms.preview, s.session, s.case_id, s.qualification["qualification_id"])
    assert s.calls == calls_before
    assert renewed["dispatch_id"] == s.preview["dispatch_id"]
    assert renewed["confirmation_hash"] != s.preview["confirmation_hash"]
    assert renewed["status"] == "not_found" and renewed["attempts"] == 1
    current = rows("SELECT * FROM rfq_dispatch WHERE id=%s", (renewed["dispatch_id"],))[0]
    for field in ("merchant_payload", "merchant_binding", "merchant_endpoint_hash", "merchant_agent_id"):
        assert current[field] == original[field]
    with pytest.raises(AgentError) as error:
        claim(s)
    assert error.value.code == "CONFIRMATION_CHANGED"
    assert track(s)["status"] == "not_found"
    assert [call[0] for call in s.calls] == ["qualify", "get_quote", "get_quote"]
    s.preview = renewed
    result = send(s)
    assert result["status"] == "pending" and result["attempts"] == 2
    assert [call[0] for call in s.calls].count("request_quote") == 1
    assert s.calls[-1][1] == renewed["dispatch_id"]
