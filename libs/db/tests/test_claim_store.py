"""Claim tables (migration 0005): privileges, RLS, constraints, cascade and PgClaimStore."""

import asyncio
import logging
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime
from typing import Any, cast

import pytest
from guidance_db.claim_store import ClaimLimitExceeded, PgClaimStore
from guidance_db.document_store import PgDocumentStore
from guidance_db.migrate import run_migrations
from guidance_db.session import make_engine, session_scope
from guidance_db.urls import derive_auth_url, derive_public_url, derive_worker_url
from sqlalchemy import CursorResult, Engine, text
from sqlalchemy.exc import DBAPIError

pytestmark = pytest.mark.db

TABLES = ("claim_case", "claim_item")
QUOTE = "Claims must be intimated within 48 hours of admission."


def uid(prefix: str = "u") -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


@pytest.fixture(scope="module")
def engines(migrated_db: tuple[str, str]) -> Iterator[dict[str, Engine]]:
    owner, app = migrated_db
    out = {
        "owner": make_engine(owner),
        "app": make_engine(app),
        "worker": make_engine(derive_worker_url(owner)),
        "public": make_engine(derive_public_url(owner)),
        "auth": make_engine(derive_auth_url(owner)),
    }
    yield out
    for e in out.values():
        e.dispose()


@pytest.fixture
def store(engines: dict[str, Engine]) -> PgClaimStore:
    return PgClaimStore(engines["app"])


def new_doc(app: Engine, user: str, status: str = "ready") -> str:
    created = asyncio.run(
        PgDocumentStore(app).create(
            user,
            {
                "kind": "policy", "content_type": "application/pdf", "size_bytes": 1,
                "sha256": "ab" * 32, "blob_key": "k", "status": status,
            },
        )
    )  # fmt: skip
    return str(created["id"])


def case_dict(doc: str, **kw: Any) -> dict[str, Any]:
    return {
        "claim_type": "reimbursement", "policy_document_id": doc,
        "discharge_date": date(2027, 1, 1), "generator_version": "g1",
        "catalogue_version": "c1", **kw,
    }  # fmt: skip


def policy_item(doc: str, code: str = "submission_window", **kw: Any) -> dict[str, Any]:
    return {
        "item_code": code, "category": "deadline", "found": True, "label_code": f"{code}.label",
        "basis": "policy_says", "document_id": doc, "page": 3, "quote": QUOTE,
        "document_sha256": "ab" * 32,
        "rule": {"amount": 48, "unit": "hours", "relation": "after", "anchor": "admission"},
        **kw,
    }  # fmt: skip


def missing_item(code: str = "grievance_insurer", **kw: Any) -> dict[str, Any]:
    return {
        "item_code": code, "category": "escalation", "found": False,
        "label_code": f"{code}.missing", **kw,
    }  # fmt: skip


def general_item(code: str = "bill_copy", **kw: Any) -> dict[str, Any]:
    return {
        "item_code": code, "category": "general", "found": True, "label_code": f"{code}.label",
        "basis": "general_information", "knowledge_passage_id": "kp_1",
        "knowledge_version": "v1", **kw,
    }  # fmt: skip


def count(app: Engine, user: str | None, table: str, where: str = "true", **p: Any) -> int:
    with session_scope(user, engine=app) as s:
        return s.execute(text(f"SELECT count(*) FROM {table} WHERE {where}"), p).scalar_one()  # noqa: S608


def sqlstate(exc: DBAPIError) -> str | None:
    orig = exc.orig
    return getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)


def try_sql(engine: Engine, sql: str) -> str:
    """'ok' or 'denied' (SQLSTATE 42501 only); anything else re-raises."""
    try:
        with engine.begin() as c:
            c.execute(text(sql))
    except DBAPIError as exc:
        if sqlstate(exc) == "42501":
            return "denied"
        raise
    return "ok"


# ---- privileges ---------------------------------------------------------------------------


@pytest.mark.parametrize("table", TABLES)
def test_rls_is_enabled_and_forced(engines: dict[str, Engine], table: str) -> None:
    with engines["app"].connect() as c:
        flags = c.execute(
            text("SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = :t"),
            {"t": table},
        ).one()
        owner = c.execute(
            text("SELECT pg_get_userbyid(relowner) FROM pg_class WHERE relname = :t"), {"t": table}
        ).scalar_one()
    assert flags == (True, True)
    assert owner != "guidance_app"


@pytest.mark.parametrize("role", ["public", "worker", "auth"])
@pytest.mark.parametrize("table", TABLES)
def test_other_roles_are_denied_with_42501(
    engines: dict[str, Engine], role: str, table: str
) -> None:
    e = engines[role]
    assert try_sql(e, f"SELECT 1 FROM {table}") == "denied"  # noqa: S608
    assert try_sql(e, f"INSERT INTO {table} DEFAULT VALUES") == "denied"  # noqa: S608
    assert try_sql(e, f"UPDATE {table} SET owner_user_id = owner_user_id") == "denied"  # noqa: S608
    assert try_sql(e, f"DELETE FROM {table}") == "denied"  # noqa: S608
    with engines["owner"].connect() as c:
        for priv in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"):
            assert not c.execute(
                text("SELECT has_table_privilege(:r, :t, :p)"),
                {"r": f"guidance_{role}", "t": table, "p": priv},
            ).scalar_one()


@pytest.mark.parametrize("table", TABLES)
def test_app_role_has_exactly_the_four_verbs(engines: dict[str, Engine], table: str) -> None:
    with engines["owner"].connect() as c:
        got = {
            r[0]
            for r in c.execute(
                text(
                    "SELECT privilege_type FROM information_schema.role_table_grants "
                    "WHERE table_name = :t AND grantee = 'guidance_app'"
                ),
                {"t": table},
            )
        }
    assert got == {"SELECT", "INSERT", "UPDATE", "DELETE"}


def test_privilege_catalog_has_no_grant_to_anyone_else(engines: dict[str, Engine]) -> None:
    with engines["owner"].connect() as c:
        rows = c.execute(
            text(
                "SELECT grantee, table_name, privilege_type "
                "FROM information_schema.role_table_grants "
                "WHERE table_name = ANY(:t) AND grantee NOT IN ('guidance_app', current_user)"
            ),
            {"t": list(TABLES)},
        ).all()
    assert rows == []


# ---- RLS isolation ------------------------------------------------------------------------


def seed(app: Engine, user: str, n_items: int = 2) -> dict[str, Any]:
    doc = new_doc(app, user)
    items = [policy_item(doc, f"code_{i}") for i in range(n_items)]
    case = asyncio.run(PgClaimStore(app).create_case(user, case_dict(doc), items))
    return {"doc": doc, "case": case["id"], "items": [i["id"] for i in case["items"]]}


@pytest.mark.parametrize("table", TABLES)
def test_select_sees_only_own_rows(engines: dict[str, Engine], table: str) -> None:
    app = engines["app"]
    a, b = uid("a"), uid("b")
    seed(app, a)
    seed(app, b)
    with session_scope(a, engine=app) as s:
        owners = {r[0] for r in s.execute(text(f"SELECT owner_user_id FROM {table}"))}  # noqa: S608
    assert owners == {a}


@pytest.mark.parametrize(
    ("table", "set_clause"),
    [("claim_case", "event_date = '2027-01-02'"), ("claim_item", "page = 9")],
)
def test_update_and_delete_cannot_touch_other_users_rows(
    engines: dict[str, Engine], table: str, set_clause: str
) -> None:
    app = engines["app"]
    a, b = uid("a"), uid("b")
    seed(app, a)
    ids_b = seed(app, b)
    target = ids_b["case"] if table == "claim_case" else ids_b["items"][0]
    with session_scope(a, engine=app) as s:
        res = s.execute(text(f"UPDATE {table} SET {set_clause} WHERE id = :i"), {"i": target})  # noqa: S608
        assert cast("CursorResult[Any]", res).rowcount == 0
        res = s.execute(text(f"DELETE FROM {table} WHERE id = :i"), {"i": target})  # noqa: S608
        assert cast("CursorResult[Any]", res).rowcount == 0
    assert count(app, b, table, "id = :i", i=target) == 1
    assert count(app, b, table, set_clause) == 0


def test_insert_with_another_owner_id_is_blocked(engines: dict[str, Engine]) -> None:
    app = engines["app"]
    a, b = uid("a"), uid("b")
    ids_a = seed(app, a)
    ids_b = seed(app, b)
    # acting as A, writing a case owned by B (RLS WITH CHECK), against B's or A's document
    for doc in (ids_b["doc"], ids_a["doc"]):
        with pytest.raises(DBAPIError), session_scope(a, engine=app) as s:
            s.execute(
                text(
                    "INSERT INTO claim_case (id, owner_user_id, claim_type, policy_document_id, "
                    "generator_version, catalogue_version, generated_at) VALUES "
                    "(:i, :o, 'cashless', :d, 'g', 'c', now())"
                ),
                {"i": uid("c"), "o": b, "d": doc},
            )
    # acting as A, writing an item owned by B into B's case
    with pytest.raises(DBAPIError), session_scope(a, engine=app) as s:
        s.execute(
            text(
                "INSERT INTO claim_item (id, case_id, owner_user_id, position, item_code, "
                "category, found, label_code) VALUES (:i, :c, :o, 0, 'x', 'step', false, 'l')"
            ),
            {"i": uid("i"), "c": ids_b["case"], "o": b},
        )
    assert count(app, b, "claim_case") == 1
    assert count(app, b, "claim_item") == 2


@pytest.mark.parametrize("table", TABLES)
def test_cannot_reassign_owner(engines: dict[str, Engine], table: str) -> None:
    app = engines["app"]
    a, b = uid("a"), uid("b")
    seed(app, a)
    seed(app, b)
    with pytest.raises(DBAPIError), session_scope(a, engine=app) as s:
        s.execute(text(f"UPDATE {table} SET owner_user_id = :b"), {"b": b})  # noqa: S608
    with session_scope(a, engine=app) as s:
        res = s.execute(
            text(f"UPDATE {table} SET owner_user_id = :a WHERE owner_user_id = :b"),  # noqa: S608
            {"a": a, "b": b},
        )
        assert cast("CursorResult[Any]", res).rowcount == 0


@pytest.mark.parametrize("table", TABLES)
def test_no_user_sees_nothing(engines: dict[str, Engine], table: str) -> None:
    app = engines["app"]
    seed(app, uid("a"))
    assert count(app, None, table) == 0
    assert count(app, "", table) == 0
    with session_scope(None, engine=app) as s:
        assert cast("CursorResult[Any]", s.execute(text(f"DELETE FROM {table}"))).rowcount == 0  # noqa: S608


def test_composite_fk_blocks_cross_user_attachment(engines: dict[str, Engine]) -> None:
    app, store = engines["app"], PgClaimStore(engines["app"])
    a, b = uid("a"), uid("b")
    ids_a = seed(app, a)
    own_b = seed(app, b)
    # B's case on A's policy document
    with pytest.raises(DBAPIError):
        asyncio.run(store.create_case(b, case_dict(ids_a["doc"]), []))
    # B's item citing A's document (inside B's own case)
    with pytest.raises(DBAPIError):
        asyncio.run(store.replace_items(b, own_b["case"], [policy_item(ids_a["doc"])], False))
    # B (owner column = B) attaching an item to A's case: no such (case, owner) pair
    with pytest.raises(DBAPIError), session_scope(b, engine=app) as s:
        s.execute(
            text(
                "INSERT INTO claim_item (id, case_id, owner_user_id, position, item_code, "
                "category, found, label_code) VALUES (:i, :c, :o, 0, 'x', 'step', false, 'l')"
            ),
            {"i": uid("i"), "c": ids_a["case"], "o": b},
        )
    assert count(app, a, "claim_item") == 2
    assert count(app, b, "claim_item") == 2  # B's replace rolled back


# ---- constraints --------------------------------------------------------------------------

BAD_ITEMS: dict[str, Callable[[str], dict[str, Any]]] = {
    "claim_item_category_check": lambda d: policy_item(d, category="outcome"),
    "claim_item_basis_check": lambda d: policy_item(d, basis="based_on_documents"),
    "claim_item_state_check": lambda d: policy_item(d, state="approved"),
    "claim_item_basis_needs_found": lambda d: policy_item(d, found=False),
    "claim_item_found_iff_basis": lambda d: policy_item(d, basis=None),
    "claim_item_policy_needs_quote": lambda d: policy_item(d, quote=None),
    "claim_item_general_needs_knowledge": lambda d: general_item(knowledge_version=None),
    "claim_item_due_date_needs_policy": lambda d: general_item(due_date=date(2027, 2, 1)),
    "claim_item_general_category_basis": lambda d: policy_item(d, category="general"),
}


def constraint_of(exc: DBAPIError) -> str | None:
    diag = getattr(exc.orig, "diag", None)
    return getattr(diag, "constraint_name", None)


def expect_constraint(
    store: PgClaimStore, user: str, doc: str, name: str, item: dict[str, Any]
) -> None:
    with pytest.raises(DBAPIError) as info:
        asyncio.run(store.create_case(user, case_dict(doc), [item]))
    assert constraint_of(info.value) == name, str(info.value)[:200]
    assert asyncio.run(store.count_open(user)) == 0  # whole transaction rolled back


@pytest.mark.parametrize("name", sorted(BAD_ITEMS))
def test_each_item_check_rejects_its_bad_row(
    engines: dict[str, Engine], store: PgClaimStore, name: str
) -> None:
    user = uid("a")
    doc = new_doc(engines["app"], user)
    expect_constraint(store, user, doc, name, BAD_ITEMS[name](doc))


@pytest.mark.parametrize(
    "evidence",
    [
        {"quote": "x"}, {"page": 1}, {"document_sha256": "h"}, {"knowledge_passage_id": "k"},
        {"knowledge_version": "v"}, {"rule": {"amount": 1}}, {"conflict": True},
        {"document_id": "SELF"},
    ],
)  # fmt: skip
def test_not_found_item_cannot_carry_any_evidence(
    engines: dict[str, Engine], store: PgClaimStore, evidence: dict[str, Any]
) -> None:
    user = uid("a")
    doc = new_doc(engines["app"], user)
    evidence = {k: (doc if v == "SELF" else v) for k, v in evidence.items()}
    expect_constraint(
        store, user, doc, "claim_item_not_found_has_no_evidence", missing_item(**evidence)
    )


def test_position_and_claim_type_checks(engines: dict[str, Engine], store: PgClaimStore) -> None:
    app, user = engines["app"], uid("a")
    ids = seed(app, user, n_items=1)
    with pytest.raises(DBAPIError) as info:
        asyncio.run(store.create_case(user, case_dict(ids["doc"], claim_type="approved"), []))
    assert constraint_of(info.value) == "claim_case_claim_type_check"
    with pytest.raises(DBAPIError) as info, session_scope(user, engine=app) as s:
        s.execute(text("UPDATE claim_item SET position = -1"))
    assert constraint_of(info.value) == "claim_item_position_check"


def test_item_code_is_unique_per_case(engines: dict[str, Engine], store: PgClaimStore) -> None:
    user = uid("a")
    doc = new_doc(engines["app"], user)
    with pytest.raises(DBAPIError) as info:
        asyncio.run(store.create_case(user, case_dict(doc), [missing_item("x"), missing_item("x")]))
    assert constraint_of(info.value) == "claim_item_case_code_key"
    # the same code in two different cases is fine
    asyncio.run(store.create_case(user, case_dict(doc), [missing_item("x")]))
    asyncio.run(store.create_case(user, case_dict(doc), [missing_item("x")]))


def test_valid_items_of_every_kind_are_accepted(
    engines: dict[str, Engine], store: PgClaimStore
) -> None:
    user = uid("a")
    doc = new_doc(engines["app"], user)
    items = [
        policy_item(doc, "a", due_date=date(2027, 1, 20), conflict=True),
        missing_item("b"),
        general_item("c"),
    ]
    got = asyncio.run(store.create_case(user, case_dict(doc), items))
    assert [i["item_code"] for i in got["items"]] == ["a", "b", "c"]
    assert [i["position"] for i in got["items"]] == [0, 1, 2]


# ---- cascade ------------------------------------------------------------------------------


def test_deleting_the_policy_document_deletes_case_and_items(engines: dict[str, Engine]) -> None:
    app = engines["app"]
    user = uid("a")
    ids = seed(app, user)
    assert count(app, user, "claim_item") == 2
    assert asyncio.run(PgDocumentStore(app).delete(user, ids["doc"]))
    assert count(app, user, "claim_case") == 0
    assert count(app, user, "claim_item") == 0


def test_deleting_a_supporting_document_deletes_only_items_citing_it(
    engines: dict[str, Engine], store: PgClaimStore
) -> None:
    app, user = engines["app"], uid("a")
    policy, extra = new_doc(app, user), new_doc(app, user)
    case = asyncio.run(
        store.create_case(
            user, case_dict(policy),
            [policy_item(policy, "p"), policy_item(extra, "s"), missing_item("m")],
        )
    )  # fmt: skip
    assert asyncio.run(PgDocumentStore(app).delete(user, extra))
    got = asyncio.run(store.get_case(user, case["id"]))
    assert got and [i["item_code"] for i in got["items"]] == ["p", "m"]


def test_deleting_all_documents_leaves_no_claim_rows(
    engines: dict[str, Engine], store: PgClaimStore
) -> None:
    app, user = engines["app"], uid("a")
    docs = PgDocumentStore(app)
    d1, d2 = new_doc(app, user), new_doc(app, user)
    asyncio.run(store.create_case(user, case_dict(d1), [policy_item(d2, "s"), missing_item("m")]))
    asyncio.run(store.create_case(user, case_dict(d2), [policy_item(d2, "s")]))
    for d in asyncio.run(docs.list(user)):  # what account erasure does
        assert asyncio.run(docs.delete(user, d["id"]))
    assert count(app, user, "claim_case") == 0
    assert count(app, user, "claim_item") == 0


# ---- store behaviour ----------------------------------------------------------------------


def test_create_get_list_and_isolation(engines: dict[str, Engine], store: PgClaimStore) -> None:
    app = engines["app"]
    a, b = uid("a"), uid("b")
    doc = new_doc(app, a)
    created = asyncio.run(
        store.create_case(
            a,
            case_dict(doc, owner_user_id=b, id="clm_fixed"),
            [policy_item(doc, "one"), missing_item("two")],
        )
    )
    assert created["id"] == "clm_fixed" and created["owner_user_id"] == a  # owner arg is ignored
    assert created["claim_type"] == "reimbursement"
    assert created["discharge_date"] == date(2027, 1, 1) and created["admission_date"] is None
    assert created["generated_at"] is not None
    one, two = created["items"]
    assert one["rule"] == {
        "amount": 48,
        "unit": "hours",
        "relation": "after",
        "anchor": "admission",
    }
    assert one["state"] == "todo" and one["done_at"] is None and one["conflict"] is False
    assert two["found"] is False and two["rule"] is None and two["quote"] is None
    assert asyncio.run(store.get_case(a, "clm_fixed")) == created
    # another user and a missing id look the same
    assert asyncio.run(store.get_case(b, "clm_fixed")) is None
    assert asyncio.run(store.get_case(a, "clm_missing")) is None
    assert asyncio.run(store.list_cases(b)) == []
    listed = asyncio.run(store.list_cases(a))
    assert [c["id"] for c in listed] == ["clm_fixed"]
    assert listed[0]["counts"] == {"todo": 2, "done": 0, "not_applicable": 0, "total": 2}
    assert "items" not in listed[0]
    assert asyncio.run(store.count_open(a)) == 1 and asyncio.run(store.count_open(b)) == 0


def test_create_case_is_atomic(engines: dict[str, Engine], store: PgClaimStore) -> None:
    app, user = engines["app"], uid("a")
    doc = new_doc(app, user)
    with pytest.raises(DBAPIError):
        asyncio.run(
            store.create_case(
                user, case_dict(doc), [policy_item(doc), policy_item(doc, "other", quote=None)]
            )
        )
    assert count(app, user, "claim_case") == 0 and count(app, user, "claim_item") == 0
    with pytest.raises(ValueError):
        asyncio.run(store.create_case(user, {"claim_type": "cashless"}, []))
    with pytest.raises(ValueError):
        asyncio.run(store.create_case(user, case_dict(doc), [{"item_code": "x"}]))
    assert count(app, user, "claim_case") == 0


def test_set_item_state_and_done_at(engines: dict[str, Engine], store: PgClaimStore) -> None:
    app = engines["app"]
    a, b = uid("a"), uid("b")
    ids = seed(app, a)
    item = ids["items"][0]
    now = datetime(2027, 1, 5, 10, 0, tzinfo=UTC)
    done = asyncio.run(store.set_item_state(a, ids["case"], item, "done", now))
    assert done and done["state"] == "done" and done["done_at"] == now
    again = asyncio.run(store.set_item_state(a, ids["case"], item, "done", now))  # idempotent
    assert again == done
    na = asyncio.run(store.set_item_state(a, ids["case"], item, "not_applicable", now))
    assert na and na["state"] == "not_applicable" and na["done_at"] is None
    back = asyncio.run(store.set_item_state(a, ids["case"], item, "todo", now))
    assert back and back["state"] == "todo" and back["done_at"] is None
    # not yours, wrong case, missing: all None, nothing changed
    assert asyncio.run(store.set_item_state(b, ids["case"], item, "done", now)) is None
    assert asyncio.run(store.set_item_state(a, "clm_other", item, "done", now)) is None
    assert asyncio.run(store.set_item_state(a, ids["case"], "itm_none", "done", now)) is None
    with pytest.raises(DBAPIError):
        asyncio.run(store.set_item_state(a, ids["case"], item, "approved", now))
    got = asyncio.run(store.get_case(a, ids["case"]))
    assert got and got["items"][0]["state"] == "todo"


def test_update_dates_recomputes_due_dates_only(
    engines: dict[str, Engine], store: PgClaimStore
) -> None:
    app = engines["app"]
    a, b = uid("a"), uid("b")
    doc = new_doc(app, a)
    created = asyncio.run(
        store.create_case(
            a,
            case_dict(doc),
            [policy_item(doc, "w", due_date=date(2027, 1, 31)), missing_item("m")],
        )
    )
    cid = created["id"]
    got = asyncio.run(
        store.update_dates(
            a, cid, {"discharge_date": date(2027, 3, 1), "event_date": date(2027, 2, 1)},
            {"w": date(2027, 3, 31)},
        )
    )  # fmt: skip
    assert got
    assert got["discharge_date"] == date(2027, 3, 1) and got["event_date"] == date(2027, 2, 1)
    assert got["admission_date"] is None  # a missing key clears the date
    by = {i["item_code"]: i for i in got["items"]}
    assert by["w"]["due_date"] == date(2027, 3, 31) and by["m"]["due_date"] is None
    cleared = asyncio.run(store.update_dates(a, cid, {}, {"w": None}))
    assert cleared and cleared["discharge_date"] is None
    assert cleared["items"][0]["due_date"] is None
    # a due date on a not-found item violates the CHECK and changes nothing
    with pytest.raises(DBAPIError):
        asyncio.run(
            store.update_dates(
                a, cid, {"discharge_date": date(2027, 4, 1)}, {"m": date(2027, 5, 1)}
            )
        )
    after = asyncio.run(store.get_case(a, cid))
    assert after and after["discharge_date"] is None
    assert asyncio.run(store.update_dates(b, cid, {}, {})) is None


def test_replace_items_keeps_state_by_code(engines: dict[str, Engine], store: PgClaimStore) -> None:
    app = engines["app"]
    a, b = uid("a"), uid("b")
    doc = new_doc(app, a)
    created = asyncio.run(
        store.create_case(
            a,
            case_dict(doc),
            [policy_item(doc, "keep"), policy_item(doc, "gone"), missing_item("m")],
        )
    )
    cid = created["id"]
    tick = datetime(2027, 1, 5, tzinfo=UTC)
    by = {i["item_code"]: i["id"] for i in created["items"]}
    asyncio.run(store.set_item_state(a, cid, by["keep"], "done", tick))
    asyncio.run(store.set_item_state(a, cid, by["m"], "not_applicable", tick))
    old_generated = created["generated_at"]

    new_items = [missing_item("new"), policy_item(doc, "keep", page=7), missing_item("m")]
    got = asyncio.run(
        store.replace_items(a, cid, new_items, True, case_updates={"generator_version": "g2"})
    )
    assert got
    assert [i["item_code"] for i in got["items"]] == ["new", "keep", "m"]
    by2 = {i["item_code"]: i for i in got["items"]}
    assert by2["keep"]["state"] == "done" and by2["keep"]["done_at"] == tick
    assert by2["keep"]["page"] == 7  # evidence is the new one
    assert by2["m"]["state"] == "not_applicable"
    assert by2["new"]["state"] == "todo"
    assert by2["keep"]["id"] != by["keep"]  # items are regenerated
    assert got["generated_at"] > old_generated and got["generator_version"] == "g2"

    reset = asyncio.run(store.replace_items(a, cid, [policy_item(doc, "keep")], False))
    assert reset and reset["items"][0]["state"] == "todo" and reset["items"][0]["done_at"] is None
    assert asyncio.run(store.replace_items(b, cid, [], True)) is None
    # a bad item rolls the whole replacement back
    with pytest.raises(DBAPIError):
        asyncio.run(store.replace_items(a, cid, [policy_item(doc, "x", quote=None)], True))
    again = asyncio.run(store.get_case(a, cid))
    assert again and [i["item_code"] for i in again["items"]] == ["keep"]


def test_delete_case(engines: dict[str, Engine], store: PgClaimStore) -> None:
    app = engines["app"]
    a, b = uid("a"), uid("b")
    ids = seed(app, a)
    assert not asyncio.run(store.delete_case(b, ids["case"]))
    assert asyncio.run(store.get_case(a, ids["case"])) is not None
    assert asyncio.run(store.delete_case(a, ids["case"]))
    assert not asyncio.run(store.delete_case(a, ids["case"]))
    assert count(app, a, "claim_item") == 0
    assert asyncio.run(PgDocumentStore(app).get(a, ids["doc"])) is not None  # document stays


def test_newer_documents_counts_ready_uploads_after_generation(
    engines: dict[str, Engine], store: PgClaimStore
) -> None:
    app = engines["app"]
    a, b = uid("a"), uid("b")
    doc = new_doc(app, a)
    created = asyncio.run(store.create_case(a, case_dict(doc), []))
    cid = created["id"]
    assert asyncio.run(store.newer_documents(a, cid)) == 0
    new_doc(app, a)
    new_doc(app, a, status="queued")  # not ready: not counted
    new_doc(app, b)  # another user's: never counted
    assert asyncio.run(store.newer_documents(a, cid)) == 1
    assert asyncio.run(store.newer_documents(b, cid)) == 0
    assert asyncio.run(store.newer_documents(a, "clm_missing")) == 0
    asyncio.run(store.replace_items(a, cid, [], True))  # refresh moves generated_at forward
    assert asyncio.run(store.newer_documents(a, cid)) == 0


def test_max_open_is_enforced_atomically_under_concurrency(
    engines: dict[str, Engine], store: PgClaimStore
) -> None:
    app, user = engines["app"], uid("a")
    doc = new_doc(app, user)

    def attempt(_: int) -> str:
        try:
            asyncio.run(store.create_case(user, case_dict(doc), [missing_item("m")], max_open=3))
        except ClaimLimitExceeded:
            return "limit"
        return "ok"

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(attempt, range(8)))
    assert results.count("ok") == 3 and results.count("limit") == 5
    assert asyncio.run(store.count_open(user)) == 3
    # another user is unaffected by this user's limit
    other = uid("b")
    other_doc = new_doc(app, other)
    asyncio.run(store.create_case(other, case_dict(other_doc), [], max_open=3))


def test_no_content_in_logs(
    engines: dict[str, Engine], store: PgClaimStore, caplog: pytest.LogCaptureFixture
) -> None:
    app, user = engines["app"], uid("a")
    doc = new_doc(app, user)
    caplog.set_level(logging.DEBUG)
    created = asyncio.run(store.create_case(user, case_dict(doc), [policy_item(doc)]))
    asyncio.run(
        store.set_item_state(
            user, created["id"], created["items"][0]["id"], "done", datetime.now(UTC)
        )
    )
    asyncio.run(store.update_dates(user, created["id"], {"admission_date": date(2027, 2, 2)}, {}))
    asyncio.run(store.replace_items(user, created["id"], [policy_item(doc)], True))
    asyncio.run(store.list_cases(user))
    asyncio.run(store.delete_case(user, created["id"]))
    logged = caplog.text
    for secret in (QUOTE, "2027-02-02", "2027-01-01", user, doc):
        assert secret not in logged


# ---- migration ----------------------------------------------------------------------------


def test_migration_0005_round_trip(fresh_db: tuple[str, str]) -> None:
    owner, app = fresh_db
    run_migrations(owner, "upgrade", "head")
    run_migrations(owner, "downgrade", "0004")
    app_e = make_engine(app)
    try:
        with app_e.connect() as c:
            assert all(
                c.execute(text("SELECT to_regclass(:t)"), {"t": t}).scalar_one() is None
                for t in TABLES
            )
            # earlier slices remain intact
            assert c.execute(text("SELECT count(*) FROM knowledge_passage")).scalar_one() == 0
            assert c.execute(text("SELECT to_regclass('document')")).scalar_one() == "document"
        run_migrations(owner, "upgrade", "head")
        run_migrations(owner, "upgrade", "head")
        user = uid("a")
        ids = seed(app_e, user)
        assert count(app_e, user, "claim_case") == 1
        assert count(app_e, user, "claim_item") == 2
        assert ids["case"]
        run_migrations(owner, "downgrade", "0003")  # 0004 and 0005 both go; documents stay
        run_migrations(owner, "upgrade", "head")
    finally:
        app_e.dispose()


# ---- generation status and progress (migration 0007) ---------------------------------------


def age(app: Engine, user: str, case_id: str, minutes: int) -> None:
    with session_scope(user, engine=app) as s:
        s.execute(
            text(
                "UPDATE claim_case SET updated_at = now() - make_interval(mins => :m) WHERE id = :i"
            ),
            {"m": minutes, "i": case_id},
        )


def test_existing_style_case_defaults_to_ready_without_progress(
    engines: dict[str, Engine], store: PgClaimStore
) -> None:
    user = uid("a")
    doc = new_doc(engines["app"], user)
    got = asyncio.run(store.create_case(user, case_dict(doc), []))
    assert got["status"] == "ready" and got["progress"] is None


def test_generating_case_progress_and_status_lifecycle(
    engines: dict[str, Engine], store: PgClaimStore
) -> None:
    app, user, other = engines["app"], uid("a"), uid("b")
    doc = new_doc(app, user)
    case = asyncio.run(store.create_case(user, case_dict(doc), [], status="generating"))
    cid = case["id"]
    assert case["status"] == "generating" and case["progress"] is None
    got = asyncio.run(store.set_progress(user, cid, 2, 5))
    assert got and got["progress"] == {"done": 2, "total": 5} and got["status"] == "generating"
    assert asyncio.run(store.set_progress(user, cid, 5, 5))
    # another user cannot change it and sees nothing
    assert asyncio.run(store.set_progress(other, cid, 1, 2)) is None
    assert asyncio.run(store.set_status(other, cid, "failed")) is None
    again = asyncio.run(store.get_case(user, cid))
    assert again and again["progress"] == {"done": 5, "total": 5}
    ready = asyncio.run(store.set_status(user, cid, "ready"))
    assert ready and ready["status"] == "ready"
    listed = asyncio.run(store.list_cases(user))
    assert listed[0]["status"] == "ready" and listed[0]["progress"] == {"done": 5, "total": 5}
    assert asyncio.run(store.set_status(user, "clm_missing", "ready")) is None


def test_progress_and_status_checks(engines: dict[str, Engine], store: PgClaimStore) -> None:
    app, user = engines["app"], uid("a")
    doc = new_doc(app, user)
    cid = asyncio.run(store.create_case(user, case_dict(doc), []))["id"]
    for done, total in ((3, 2), (-1, 2)):
        with pytest.raises(ValueError):
            asyncio.run(store.set_progress(user, cid, done, total))
    with pytest.raises(ValueError):
        asyncio.run(store.set_status(user, cid, "done"))
    with pytest.raises(ValueError):
        asyncio.run(store.create_case(user, case_dict(doc), [], status="done"))
    # the database enforces the same rules
    for sql, name in (
        ("UPDATE claim_case SET status = 'done'", "claim_case_status_check"),
        (
            "UPDATE claim_case SET progress_done = 3, progress_total = 2",
            "claim_case_progress_check",
        ),
        (
            "UPDATE claim_case SET progress_done = -1, progress_total = 2",
            "claim_case_progress_check",
        ),
        (
            "UPDATE claim_case SET progress_done = 1, progress_total = NULL",
            "claim_case_progress_check",
        ),
    ):
        with pytest.raises(DBAPIError) as info, session_scope(user, engine=app) as s:
            s.execute(text(sql))
        assert constraint_of(info.value) == name, sql


def test_stale_generating_case_reads_as_failed(
    engines: dict[str, Engine], store: PgClaimStore
) -> None:
    app, user, other = engines["app"], uid("a"), uid("b")
    doc = new_doc(app, user)
    fresh = asyncio.run(store.create_case(user, case_dict(doc), [], status="generating"))["id"]
    stale = asyncio.run(store.create_case(user, case_dict(doc), [], status="generating"))["id"]
    done = asyncio.run(store.create_case(user, case_dict(doc), []))["id"]
    age(app, user, fresh, 14)
    age(app, user, stale, 16)
    age(app, user, done, 600)
    status = {c["id"]: c["status"] for c in asyncio.run(store.list_cases(user))}
    assert status == {fresh: "generating", stale: "failed", done: "ready"}
    got = asyncio.run(store.get_case(user, stale))
    assert got and got["status"] == "failed"
    # progress moves updated_at, so a live generation never goes stale
    asyncio.run(store.set_progress(user, stale, 1, 4))
    live = asyncio.run(store.get_case(user, stale))
    assert live and live["status"] == "generating"
    assert other not in status


def test_status_columns_keep_cross_user_isolation(
    engines: dict[str, Engine], store: PgClaimStore
) -> None:
    app = engines["app"]
    a, b = uid("a"), uid("b")
    ids = seed(app, a)
    with session_scope(b, engine=app) as s:
        res = s.execute(
            text("UPDATE claim_case SET status = 'failed', progress_done = 0, progress_total = 1")
        )
        assert cast("CursorResult[Any]", res).rowcount == 0
    got = asyncio.run(store.get_case(a, ids["case"]))
    assert got and got["status"] == "ready"


def test_migration_0007_round_trip(fresh_db: tuple[str, str]) -> None:
    owner, app = fresh_db
    run_migrations(owner, "upgrade", "head")
    app_e = make_engine(app)
    try:
        user = uid("a")
        seed(app_e, user)
        run_migrations(owner, "downgrade", "0006")
        with app_e.connect() as c:
            cols = {
                r[0]
                for r in c.execute(
                    text(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_name = 'claim_case'"
                    )
                )
            }
        assert not cols & {"status", "progress_done", "progress_total"}
        assert count(app_e, user, "claim_case") == 1  # the case survives the round trip
        run_migrations(owner, "upgrade", "head")
        got = asyncio.run(PgClaimStore(app_e).list_cases(user))
        assert got[0]["status"] == "ready" and got[0]["progress"] is None
    finally:
        app_e.dispose()


def test_replace_items_can_change_the_dates_in_the_same_transaction(
    engines: dict[str, Engine], store: PgClaimStore
) -> None:
    user = uid("a")
    case = seed(engines["app"], user)
    items = [policy_item(case["doc"], "code_0")]
    dates = {"admission_date": None, "discharge_date": None, "event_date": date(2027, 2, 2)}
    updated = asyncio.run(store.replace_items(user, case["case"], items, True, case_updates=dates))
    assert updated is not None and len(updated["items"]) == 1
    assert {k: updated[k] for k in dates} == dates
    # without date keys the dates stay as they are
    again = asyncio.run(store.replace_items(user, case["case"], items, True))
    assert again is not None and again["event_date"] == date(2027, 2, 2)
