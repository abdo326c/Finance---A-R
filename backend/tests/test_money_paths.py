"""Money-path tests: manual posting, PowerCampus preview/commit/delete, sponsor
ledgers and reconciliation. Every test asserts exact amounts.

Each area uses its own student IDs (985xxx) and academic year so the tests stay
independent of each other and of the other test modules sharing the database.

Several tests guard bugs fixed in Dec 2026: zero/negative manual amounts,
blank PowerCampus numbers stored as "nan", double commits of one preview, and
sponsor payments for unknown students.
"""
import asyncio
import datetime as _dt
import gzip
import io
import json
import os
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from urllib.parse import unquote, urlencode

import pandas as pd

# Configure isolated temp SQLite databases BEFORE importing backend modules
# (unless another test module already did).
_OWN_TEMP_DB_PATH = None
_OWN_TEMP_FAWRY_DB_PATH = None
if "models" not in sys.modules:
    _TEMP_DB = tempfile.NamedTemporaryFile(prefix="fin_ar_money_test_", suffix=".db", delete=False)
    _OWN_TEMP_DB_PATH = _TEMP_DB.name
    _TEMP_DB.close()
    _TEMP_FAWRY_DB = tempfile.NamedTemporaryFile(prefix="fawry_money_test_", suffix=".db", delete=False)
    _OWN_TEMP_FAWRY_DB_PATH = _TEMP_FAWRY_DB.name
    _TEMP_FAWRY_DB.close()
    os.environ["TURSO_DATABASE_URL"] = ""
    os.environ["TURSO_AUTH_TOKEN"] = ""
    os.environ["AUTH_TURSO_DATABASE_URL"] = ""
    os.environ["AUTH_TURSO_AUTH_TOKEN"] = ""
    os.environ["AUTH_DB_URL"] = f"sqlite:///{_OWN_TEMP_FAWRY_DB_PATH}"
    os.environ["DB_URL"] = f"sqlite:///{_OWN_TEMP_DB_PATH}"
    os.environ["JWT_SECRET"] = "test-secret-key-for-money-path-tests-only"

BACKEND_DIR = str(Path(__file__).resolve().parents[1])
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from sqlalchemy import func  # noqa: E402

import main  # noqa: E402
import fawry_bridge  # noqa: E402
from api.auth import hash_pw  # noqa: E402
from auth_store import get_auth_store, reset_auth_store  # noqa: E402
from config import get_dynamic_configs  # noqa: E402
from models import (  # noqa: E402
    DeletedBatchLog,
    RefCounter,
    SessionLocal,
    Sponsor,
    SponsorTransaction,
    Student,
    StudentScholarship,
    Transaction,
    engine,
    get_static_lookups,
    init_db,
)

ADMIN = ("money_admin@nu.edu.eg", "MoneyAdmin123!")
EDITOR = ("money_editor@nu.edu.eg", "MoneyEditor123!")
UNKNOWN_SID = 985999999  # in neither A/R nor Fawry


# ── minimal in-process ASGI client (httpx/TestClient is not installed) ───────

class _Response:
    def __init__(self, status_code, headers, body):
        self.status_code = status_code
        self.headers = {k.decode("latin1").lower(): v.decode("latin1") for k, v in headers}
        self.content = gzip.decompress(body) if self.headers.get("content-encoding") == "gzip" else body

    def json(self):
        return json.loads(self.content.decode("utf-8"))


class _AsgiClient:
    def __init__(self, app):
        self.app = app

    def request(self, method, path, headers=None, json=None, data=None, files=None):
        import json as _json

        hdrs = {k.lower(): v for k, v in (headers or {}).items()}
        body = b""
        if json is not None:
            body = _json.dumps(json).encode("utf-8")
            hdrs.setdefault("content-type", "application/json")
        elif files is not None:
            boundary = f"----MoneyBoundary{uuid.uuid4().hex}"
            parts = [
                f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode("utf-8")
                for k, v in (data or {}).items()
            ]
            for k, (fname, fobj, ctype) in files.items():
                fbytes = fobj.read() if hasattr(fobj, "read") else bytes(fobj)
                parts.append(
                    f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"; filename="{fname}"\r\n'
                    f"Content-Type: {ctype}\r\n\r\n".encode("utf-8") + fbytes + b"\r\n"
                )
            parts.append(f"--{boundary}--\r\n".encode("utf-8"))
            body = b"".join(parts)
            hdrs["content-type"] = f"multipart/form-data; boundary={boundary}"
        elif data is not None:
            body = urlencode(data).encode("utf-8")
            hdrs.setdefault("content-type", "application/x-www-form-urlencoded")

        path_only, _, query = path.partition("?")
        scope = {
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
            "method": method.upper(), "scheme": "http",
            "path": unquote(path_only), "raw_path": path_only.encode("ascii"),
            "query_string": query.encode("ascii"),
            "headers": [(k.encode("latin1"), str(v).encode("latin1")) for k, v in hdrs.items()],
            "client": ("127.0.0.1", 50000), "server": ("testserver", 80),
        }

        async def _run():
            sent = False
            status, resp_headers, chunks = 500, [], []

            async def receive():
                nonlocal sent
                if not sent:
                    sent = True
                    return {"type": "http.request", "body": body, "more_body": False}
                return {"type": "http.disconnect"}

            async def send(message):
                nonlocal status, resp_headers
                if message["type"] == "http.response.start":
                    status, resp_headers = message["status"], message.get("headers", [])
                elif message["type"] == "http.response.body":
                    chunks.append(message.get("body", b""))

            await self.app(scope, receive, send)
            return _Response(status, resp_headers, b"".join(chunks))

        return asyncio.run(_run())

    def get(self, path, **kw):
        return self.request("GET", path, **kw)

    def post(self, path, **kw):
        return self.request("POST", path, **kw)

    def put(self, path, **kw):
        return self.request("PUT", path, **kw)

    def delete(self, path, **kw):
        return self.request("DELETE", path, **kw)


def tearDownModule():
    if not (_OWN_TEMP_DB_PATH or _OWN_TEMP_FAWRY_DB_PATH):
        return
    try:
        get_auth_store()._backend._engine.dispose()
    except Exception:
        pass
    engine.dispose()
    reset_auth_store()
    for p in (_OWN_TEMP_DB_PATH, _OWN_TEMP_FAWRY_DB_PATH):
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(p + suffix)
            except OSError:
                pass


# ── shared fixture ───────────────────────────────────────────────────────────

class _MoneyTestBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        reset_auth_store()
        fawry_bridge.invalidate_student_cache()
        init_db()
        fawry_bridge.init_local_fawry_tables_for_tests()
        get_dynamic_configs.cache_clear()
        get_static_lookups.cache_clear()
        store = get_auth_store()
        for (uname, pw), role in ((ADMIN, "admin"), (EDITOR, "operator")):
            if not store.get_login_by_email(uname):
                store.create_user(uname, hash_pw(pw), role, "test_seed")
        cls.client = _AsgiClient(main.app)
        cls._headers = {}

    @classmethod
    def tearDownClass(cls):
        # Other test modules may share this database and count students, so
        # remove everything these tests created.
        with SessionLocal() as db:
            mine = Student.id.between(985000, 985999)
            sids = [r[0] for r in db.query(Student.id).filter(mine).all()]
            db.query(Transaction).filter(Transaction.student_id.between(985000, 985999)).delete(synchronize_session=False)
            db.query(StudentScholarship).filter(StudentScholarship.student_id.in_(sids)).delete(synchronize_session=False)
            sp_ids = [r[0] for r in db.query(Sponsor.id).filter(Sponsor.name.like("Money Path %")).all()]
            db.query(SponsorTransaction).filter(SponsorTransaction.sponsor_id.in_(sp_ids)).delete(synchronize_session=False)
            db.query(Sponsor).filter(Sponsor.id.in_(sp_ids)).delete(synchronize_session=False)
            db.query(DeletedBatchLog).filter(DeletedBatchLog.deleted_by == ADMIN[0]).delete(synchronize_session=False)
            db.query(Student).filter(mine).delete(synchronize_session=False)
            db.commit()

    def setUp(self):
        try:
            main.app.state.limiter.reset()
        except Exception:
            pass

    def auth(self, who=EDITOR) -> dict:
        uname, pw = who
        if uname not in self._headers:
            r = self.client.post("/api/auth/token", data={"username": uname, "password": pw})
            self.assertEqual(r.status_code, 200, r.content)
            self._headers[uname] = {"Authorization": f"Bearer {r.json()['access_token']}"}
        return self._headers[uname]

    @staticmethod
    def add_student(sid: int, **kw):
        defaults = dict(name=f"Money Student {sid}", college="ENG", level="UG", nationality="Egyptian",
                        price_per_hr=1000.0, use_custom_rate=True)
        defaults.update(kw)
        with SessionLocal() as db:
            if db.get(Student, sid) is None:
                db.add(Student(id=sid, **defaults))
                db.commit()

    @staticmethod
    def balance(sid: int) -> float:
        """Student ledger balance (debit - credit) across all A/R rows."""
        with SessionLocal() as db:
            v = (db.query(func.coalesce(func.sum(Transaction.debit - Transaction.credit), 0.0))
                 .filter(Transaction.student_id == sid).scalar())
        return round(float(v or 0.0), 2)

    @staticmethod
    def tx_count(sid=None) -> int:
        with SessionLocal() as db:
            q = db.query(func.count(Transaction.id))
            if sid is not None:
                q = q.filter(Transaction.student_id == sid)
            return int(q.scalar() or 0)

    @staticmethod
    def ref_seq() -> int:
        with SessionLocal() as db:
            row = db.get(RefCounter, 1)
            return int(row.seq) if row else 0


# ── manual posting (api/operations.py) ───────────────────────────────────────

class ManualPostingTests(_MoneyTestBase):
    TERM, YEAR = "Fall", 2031

    def post_tx(self, sid, action, date="2031-10-01", **fields):
        body = {"action_type": action, "student_id": sid, "date": date, "term": self.TERM, "year": self.YEAR}
        body.update(fields)
        return self.client.post("/api/operations/transaction", headers=self.auth(), json=body)

    def test_payment_and_charges_move_the_balance_by_the_exact_amount(self):
        sid = 985001
        self.add_student(sid)
        self.assertEqual(self.balance(sid), 0.0)

        # Invoice: 3 CH x 1,000 custom rate = 3,000 debit
        r = self.post_tx(sid, "Invoice", reg_hours=3, description="Tuition")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(self.balance(sid), 3000.0)

        # Other Fees: +1,250.50
        r = self.post_tx(sid, "Other Fees", fee_amount=1250.5, description="Lab")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(self.balance(sid), 4250.5)

        # Payment Receipt: -2,000.25
        r = self.post_tx(sid, "Payment Receipt", amount_paid=2000.25, bank_name="CIB", bank_ref="MP-1")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(self.balance(sid), 2250.25)

        # General Adjustment: debit 100, credit 400 -> net -300
        r = self.post_tx(sid, "General Adjustment", debit=100, credit=400, description="Fix")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(self.balance(sid), 1950.25)

        with SessionLocal() as db:
            rows = {t.transaction_type: t for t in db.query(Transaction).filter_by(student_id=sid).all()}
        self.assertEqual((rows["Invoice"].debit, rows["Invoice"].credit, rows["Invoice"].hours_change), (3000.0, 0.0, 3.0))
        self.assertTrue(rows["Invoice"].reference_no.startswith("INV-"))
        self.assertEqual((rows["Other Fees"].debit, rows["Other Fees"].credit), (1250.5, 0.0))
        self.assertEqual((rows["Payment Receipt"].debit, rows["Payment Receipt"].credit), (0.0, 2000.25))
        self.assertTrue(rows["Payment Receipt"].reference_no.startswith("PAY-"))
        self.assertEqual(rows["Payment Receipt"].description, "Bank: CIB | Ref: MP-1")
        self.assertEqual(rows["Payment Receipt"].currency, "EGP")

        # The statement endpoint agrees with the ledger sum
        st = self.client.get(f"/api/statement/search?sid={sid}", headers=self.auth()).json()
        egp = {t["currency"]: t for t in st["currency_totals"]}["EGP"]
        self.assertEqual((egp["total_debit"], egp["total_credit"], egp["net_balance"]), (4350.5, 2400.25, 1950.25))

    def test_usd_payment_is_posted_in_usd(self):
        sid = 985002
        self.add_student(sid)
        r = self.post_tx(sid, "Payment Receipt", amount_paid=150, currency="usd", bank_name="HSBC", bank_ref="USD-1")
        self.assertEqual(r.status_code, 200, r.content)
        with SessionLocal() as db:
            t = db.query(Transaction).filter_by(student_id=sid).one()
        self.assertEqual((t.credit, t.currency), (150.0, "USD"))

    def test_duplicate_payment_same_day_is_rejected_unless_bypassed(self):
        sid = 985003
        self.add_student(sid)
        self.assertEqual(self.post_tx(sid, "Payment Receipt", amount_paid=500).status_code, 200)
        r = self.post_tx(sid, "Payment Receipt", amount_paid=500)
        self.assertEqual(r.status_code, 409, r.content)
        self.assertEqual(self.balance(sid), -500.0)
        r = self.post_tx(sid, "Payment Receipt", amount_paid=500, bypass_dup=True)
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(self.balance(sid), -1000.0)

    def _assert_rejected_without_writes(self, sid, status, action, **fields):
        before_all, before_seq = self.tx_count(), self.ref_seq()
        r = self.post_tx(sid, action, **fields)
        self.assertEqual(r.status_code, status, r.content)
        self.assertEqual(self.tx_count(), before_all)
        self.assertEqual(self.ref_seq(), before_seq)
        self.assertEqual(self.tx_count(sid), 0)

    def test_unknown_student_is_rejected_without_writing(self):
        self._assert_rejected_without_writes(UNKNOWN_SID, 404, "Payment Receipt", amount_paid=100)
        with SessionLocal() as db:
            self.assertIsNone(db.get(Student, UNKNOWN_SID))  # no stub created either

    def test_unknown_action_is_rejected_without_writing(self):
        sid = 985004
        self.add_student(sid)
        self._assert_rejected_without_writes(sid, 400, "Refund", amount_paid=100)

    def test_unsupported_currency_is_rejected_without_writing(self):
        sid = 985005
        self.add_student(sid)
        self._assert_rejected_without_writes(sid, 400, "Payment Receipt", amount_paid=100, currency="EUR")

    def test_invoice_without_any_rate_is_rejected_without_writing(self):
        sid = 985006
        self.add_student(sid, college="NORATE", price_per_hr=0.0, use_custom_rate=False)
        self._assert_rejected_without_writes(sid, 400, "Invoice", reg_hours=3)

    def test_dropping_more_hours_than_registered_is_rejected(self):
        sid = 985007
        self.add_student(sid)
        self.assertEqual(self.post_tx(sid, "Invoice", reg_hours=2).status_code, 200)
        before = self.tx_count(sid)
        r = self.post_tx(sid, "Credit Hours Adjustment", hours_delta=-3)
        self.assertEqual(r.status_code, 400, r.content)
        self.assertEqual(self.tx_count(sid), before)
        self.assertEqual(self.balance(sid), 2000.0)
        # A valid drop of 1 CH credits exactly 1 x rate
        self.assertEqual(self.post_tx(sid, "Credit Hours Adjustment", hours_delta=-1).status_code, 200)
        self.assertEqual(self.balance(sid), 1000.0)

    # Suspected bug: /api/operations/transaction has no amount validation. A zero
    # payment is posted as a 0.00 PAY- row (check_val == 0 also skips the duplicate
    # check), and negative amounts are written as-is, so a "payment" of -500
    # *raises* the balance and a negative fee lowers it. The UI's min="0" is the
    # only guard. Expected: 400 and nothing written.
    def test_zero_payment_is_rejected(self):
        sid = 985011
        self.add_student(sid)
        self._assert_rejected_without_writes(sid, 400, "Payment Receipt", amount_paid=0)

    def test_negative_payment_is_rejected(self):
        sid = 985012
        self.add_student(sid)
        self._assert_rejected_without_writes(sid, 400, "Payment Receipt", amount_paid=-500)

    def test_negative_fee_is_rejected(self):
        sid = 985013
        self.add_student(sid)
        self._assert_rejected_without_writes(sid, 400, "Other Fees", fee_amount=-750, description="Bus")


# ── PowerCampus preview vs commit, batch delete (api/bulk.py, api/batches.py) ─

class PowerCampusPreviewCommitTests(_MoneyTestBase):
    SID = 985101

    @staticmethod
    def _csv(rows):
        return pd.DataFrame(rows).to_csv(index=False).encode()

    def _rows(self, tag):
        base = {"VOID_FLAG": "N", "ENTRY_DATE": "2032-02-10", "ACADEMIC_TERM": "SPRING", "ACADEMIC_YEAR": 2032}
        # Every row carries a receipt number: blank ones are stored as "nan" (see
        # test_blank_receipt_numbers_are_not_stored_as_nan) and would then block
        # later imports in the shared test database.
        rows = [
            {**base, "PEOPLE_ORG_ID": self.SID, "AMOUNT": 5000, "SUMMARY_TYPE": "TUIT", "CHARGE_CREDIT_TYPE": "C",
             "CRG_CRD_DESC": "Tuition", "CHARGE_CREDIT_CODE": "TUIT", "CHARGECREDITNUMBER": f"{tag}-1"},
            {**base, "PEOPLE_ORG_ID": self.SID, "AMOUNT": 300.5, "SUMMARY_TYPE": "FEES", "CHARGE_CREDIT_TYPE": "C",
             "CRG_CRD_DESC": "Lab fee", "CHARGE_CREDIT_CODE": "LAB", "CHARGECREDITNUMBER": f"{tag}-2"},
            {**base, "PEOPLE_ORG_ID": self.SID, "AMOUNT": 2000, "SUMMARY_TYPE": "BANK", "CHARGE_CREDIT_TYPE": "R",
             "CRG_CRD_DESC": "CIB-123", "CHARGE_CREDIT_CODE": "CIB", "CHARGECREDITNUMBER": f"{tag}-3"},
            {**base, "PEOPLE_ORG_ID": self.SID, "AMOUNT": 100, "SUMMARY_TYPE": "ADJ", "CHARGE_CREDIT_TYPE": "D",
             "CRG_CRD_DESC": "Goodwill", "CHARGE_CREDIT_CODE": "GW", "CHARGECREDITNUMBER": f"{tag}-4"},
            # voided: dropped before anything else
            {**base, "PEOPLE_ORG_ID": self.SID, "AMOUNT": 9999, "SUMMARY_TYPE": "FEES", "CHARGE_CREDIT_TYPE": "C",
             "CRG_CRD_DESC": "Voided", "CHARGE_CREDIT_CODE": "LAB", "CHARGECREDITNUMBER": f"{tag}-5", "VOID_FLAG": "Y"},
            # unknown student: skipped
            {**base, "PEOPLE_ORG_ID": UNKNOWN_SID, "AMOUNT": 777, "SUMMARY_TYPE": "FEES", "CHARGE_CREDIT_TYPE": "C",
             "CRG_CRD_DESC": "Lab fee", "CHARGE_CREDIT_CODE": "LAB", "CHARGECREDITNUMBER": f"{tag}-6"},
        ]
        for n, r in enumerate(rows, 1):
            r.setdefault("RECEIPT_NUMBER", f"{tag}-R{n}")
        return rows

    def preview(self, rows):
        r = self.client.post("/api/bulk/power-campus/preview", headers=self.auth(), data={"filters": "{}"},
                             files={"file": ("pc.csv", self._csv(rows), "text/csv")})
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()

    def commit(self, valid_rows):
        r = self.client.post("/api/bulk/power-campus/commit", headers=self.auth(), json={"rows": valid_rows})
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()

    @staticmethod
    def _snapshot():
        with SessionLocal() as db:
            return (
                db.query(func.count(Transaction.id)).scalar(),
                db.query(func.count(StudentScholarship.id)).scalar(),
                db.query(func.count(Student.id)).scalar(),
                (db.get(RefCounter, 1).seq if db.get(RefCounter, 1) else 0),
            )

    def test_preview_writes_nothing_commit_writes_exactly_the_preview_and_delete_restores(self):
        self.add_student(self.SID)
        self.assertEqual(self.balance(self.SID), 0.0)

        before = self._snapshot()
        pv = self.preview(self._rows("PCMP"))
        self.assertEqual(self._snapshot(), before, "preview must not write anything")
        self.assertEqual(self.balance(self.SID), 0.0)

        valid = pv["valid_rows"]
        by_type = {v["summary_type"]: v for v in valid}
        self.assertEqual(sorted(by_type), ["ADJ", "BANK", "FEES", "TUIT"])
        self.assertEqual(by_type["TUIT"]["transaction_type"], "Invoice")
        self.assertEqual(by_type["TUIT"]["hours_change"], 5.0)  # 5,000 / 1,000 per CH
        self.assertEqual(by_type["FEES"]["transaction_type"], "Invoice")
        self.assertEqual(by_type["BANK"]["transaction_type"], "Payment Receipt")
        self.assertEqual(by_type["ADJ"]["transaction_type"], "General Adjustment")
        self.assertEqual([s["PEOPLE_ORG_ID"] for s in pv["skipped_rows"]], [str(UNKNOWN_SID)])
        self.assertIn("not found", pv["skipped_rows"][0]["Error Reason"])

        prev_debit = sum(v["amount"] for v in valid if v["charge_credit_type"] == "C")
        prev_credit = sum(v["amount"] for v in valid if v["charge_credit_type"] in ("R", "D"))
        self.assertEqual((prev_debit, prev_credit), (5300.5, 2100.0))
        # summary_counts covers every evaluated (non-void) row, including skipped ones.
        self.assertEqual(pv["summary_counts"], {
            "TUIT": {"count": 1, "amount": 5000.0}, "FEES": {"count": 2, "amount": 1077.5},
            "BANK": {"count": 1, "amount": 2000.0}, "ADJ": {"count": 1, "amount": 100.0},
        })

        res = self.commit(valid)
        self.assertEqual(res["imported_count"], 4)
        batch_id = res["batch_id"]
        with SessionLocal() as db:
            posted = db.query(Transaction).filter(Transaction.batch_id == batch_id).all()
        self.assertEqual(len(posted), 4)
        self.assertEqual({t.student_id for t in posted}, {self.SID})
        self.assertEqual(round(sum(t.debit for t in posted), 2), 5300.5)
        self.assertEqual(round(sum(t.credit for t in posted), 2), 2100.0)
        self.assertEqual(sorted(t.pc_charge_credit_number for t in posted), ["PCMP-1", "PCMP-2", "PCMP-3", "PCMP-4"])
        self.assertEqual({(t.term, t.academic_year, t.entry_date) for t in posted},
                         {("Spring", 2032, _dt.date(2032, 2, 10))})
        self.assertEqual(self.balance(self.SID), 3200.5)

        # Re-previewing the same file now flags every row as a duplicate
        again = self.preview(self._rows("PCMP"))
        self.assertEqual(again["valid_rows"], [])
        self.assertEqual(sum(1 for s in again["skipped_rows"] if s["Error Reason"].startswith("Duplicate")), 4)
        self.assertEqual(len(again["skipped_rows"]), 5)

        # Operators can't delete batches; admins can, and the balance returns to zero
        self.assertEqual(self.client.delete(f"/api/batches/{batch_id}", headers=self.auth()).status_code, 403)
        r = self.client.delete(f"/api/batches/{batch_id}", headers=self.auth(ADMIN))
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["deleted_records"], 4)
        self.assertEqual(self.balance(self.SID), 0.0)
        self.assertEqual(self.tx_count(self.SID), 0)
        with SessionLocal() as db:
            log = db.query(DeletedBatchLog).filter_by(batch_id=batch_id).one()
        self.assertEqual((log.record_count, log.total_debit, log.total_credit), (4, 5300.5, 2100.0))
        self.assertEqual(self.client.delete(f"/api/batches/{batch_id}", headers=self.auth(ADMIN)).status_code, 404)

    def test_empty_commit_is_rejected(self):
        r = self.client.post("/api/bulk/power-campus/commit", headers=self.auth(), json={"rows": []})
        self.assertEqual(r.status_code, 400, r.content)

    # Suspected bug: blank RECEIPT_NUMBER / CHARGECREDITNUMBER cells come back from
    # preview as the string "nan" (df.where(notnull, None) leaves NaN in float and
    # pandas-3 string columns, and str(NaN) is "nan"). Commit stores "nan", and from
    # then on every PowerCampus row with a blank receipt number is skipped as
    # "Duplicate: RECEIPT_NUMBER already exists in DB". Expected: None.
    # (Preview only here, so no "nan" rows land in the shared test database.)
    def test_blank_receipt_numbers_are_not_stored_as_nan(self):
        self.add_student(self.SID)
        rows = self._rows("PCNAN")[:2]
        rows[0]["RECEIPT_NUMBER"] = None
        valid = self.preview(rows)["valid_rows"]
        self.assertEqual(len(valid), 2)
        self.assertEqual([v["pc_receipt_number"] for v in valid], [None, "PCNAN-R2"])

    # Suspected bug: commit trusts the client's rows and never re-checks
    # CHARGECREDITNUMBER / RECEIPT_NUMBER, so posting the same preview twice (a
    # retry after a timeout, two tabs, a double submit) books every row twice.
    # Expected: the second commit is refused or skips the already-posted rows.
    def test_committing_the_same_preview_twice_does_not_double_post(self):
        sid = 985102
        self.add_student(sid)
        rows = [{**r, "PEOPLE_ORG_ID": sid} for r in self._rows("PCDBL")[:3]]
        valid = self.preview(rows)["valid_rows"]
        self.assertEqual(len(valid), 3)
        self.commit(valid)
        self.assertEqual(self.balance(sid), 3300.5)
        r = self.client.post("/api/bulk/power-campus/commit", headers=self.auth(), json={"rows": valid})
        self.assertEqual(self.balance(sid), 3300.5, f"second commit returned {r.status_code}")


# ── sponsors (api/sponsors.py) ───────────────────────────────────────────────

class SponsorLedgerTests(_MoneyTestBase):
    SID = 985301

    def _sponsor(self, name, **kw):
        r = self.client.post("/api/sponsors", headers=self.auth(ADMIN), json={"name": name, **kw})
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()["id"]

    def balances(self, sp_id):
        r = self.client.get(f"/api/sponsors/{sp_id}", headers=self.auth())
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()["sponsor"]["balances"]

    def _count(self, sp_id):
        with SessionLocal() as db:
            return db.query(func.count(SponsorTransaction.id)).filter_by(sponsor_id=sp_id).scalar()

    def test_charges_payments_adjustments_and_balance(self):
        sp_id = self._sponsor("Money Path Sponsor Co")
        self.add_student(self.SID, sponsor_name="Money Path Sponsor Co", is_sponsored=True)
        adm = self.auth(ADMIN)

        def post(kind, **body):
            r = self.client.post(f"/api/sponsors/{sp_id}/{kind}", headers=adm, json=body)
            self.assertEqual(r.status_code, 200, r.content)
            return r.json()["reference_no"]

        charge = dict(student_id=self.SID, term="Fall", academic_year=2034, entry_date="2034-10-01")
        c1 = post("charges", amount=4000, **charge)
        post("charges", amount=1500.555, **charge)  # stored rounded half-up
        self.assertTrue(c1.startswith("SPC-"))
        self.assertEqual(self.balances(sp_id)["EGP"],
                         {"total_debit": 5500.56, "total_credit": 0.0, "balance": 5500.56})

        p1 = post("payments", amount=2500, entry_date="2034-10-05", external_ref="CHQ-1")
        self.assertTrue(p1.startswith("SPP-"))
        self.assertEqual(self.balances(sp_id)["EGP"]["balance"], 3000.56)

        post("adjustments", amount=200, entry_date="2034-10-06", description="Late fee")
        a2 = post("adjustments", amount=-100.56, entry_date="2034-10-07", description="Discount")
        self.assertEqual(self.balances(sp_id)["EGP"],
                         {"total_debit": 5700.56, "total_credit": 2600.56, "balance": 3100.0})

        # A USD charge is kept in its own balance
        post("charges", amount=75, currency="usd", **charge)
        bals = self.balances(sp_id)
        self.assertEqual(bals["USD"]["balance"], 75.0)
        self.assertEqual(bals["EGP"]["balance"], 3100.0)

        # Per-student roll-up
        det = self.client.get(f"/api/sponsors/{sp_id}", headers=self.auth()).json()
        rows = {(s["student_id"], s["currency"]): s for s in det["students"]}
        self.assertEqual(rows[(self.SID, "EGP")]["charged"], 5500.56)
        self.assertEqual(rows[(self.SID, "USD")]["charged"], 75.0)

        # The list endpoint reports the same balances
        lst = self.client.get("/api/sponsors", headers=self.auth()).json()
        self.assertEqual(next(s for s in lst if s["id"] == sp_id)["balances"]["EGP"]["balance"], 3100.0)

        # Sponsor postings never touch the student's own ledger
        self.assertEqual(self.balance(self.SID), 0.0)

        # Deleting an entry reverses exactly that entry
        self.assertEqual(self.client.delete(f"/api/sponsors/transactions/{a2}", headers=adm).status_code, 200)
        self.assertEqual(self.balances(sp_id)["EGP"]["balance"], 3200.56)
        self.assertEqual(self.client.delete(f"/api/sponsors/transactions/{p1}", headers=adm).status_code, 200)
        self.assertEqual(self.balances(sp_id)["EGP"]["balance"], 5700.56)

    def test_invalid_sponsor_postings_write_nothing(self):
        sp_id = self._sponsor("Money Path Invalid Sponsor")
        self.add_student(985302, sponsor_name="Money Path Invalid Sponsor")
        adm = self.auth(ADMIN)
        charge = dict(student_id=985302, term="Fall", academic_year=2034, entry_date="2034-10-01")
        cases = [
            ("charges", dict(charge, amount=0), 422),
            ("charges", dict(charge, amount=-10), 422),
            ("charges", dict(charge, amount=10, student_id=UNKNOWN_SID), 404),
            ("charges", dict(charge, amount=10, currency="EUR"), 400),
            ("payments", dict(amount=0, entry_date="2034-10-01"), 422),
            ("payments", dict(amount=-5, entry_date="2034-10-01"), 422),
            ("adjustments", dict(amount=0, entry_date="2034-10-01", description="x"), 400),
        ]
        for kind, body, status in cases:
            with self.subTest(kind=kind, body=body):
                r = self.client.post(f"/api/sponsors/{sp_id}/{kind}", headers=adm, json=body)
                self.assertEqual(r.status_code, status, r.content)
        # Operators can't post
        r = self.client.post(f"/api/sponsors/{sp_id}/payments", headers=self.auth(),
                             json=dict(amount=5, entry_date="2034-10-01"))
        self.assertEqual(r.status_code, 403)
        self.assertEqual(self._count(sp_id), 0)
        self.assertEqual(self.balances(sp_id), {})

        # Inactive sponsors can't be posted to
        r = self.client.put(f"/api/sponsors/{sp_id}", headers=adm,
                            json={"name": "Money Path Invalid Sponsor", "sponsor_type": "Corporate", "is_active": False})
        self.assertEqual(r.status_code, 200, r.content)
        r = self.client.post(f"/api/sponsors/{sp_id}/charges", headers=adm, json=dict(charge, amount=10))
        self.assertEqual(r.status_code, 400, r.content)
        self.assertEqual(self._count(sp_id), 0)
        self.assertEqual(self.client.post("/api/sponsors/999999/payments", headers=adm,
                                          json=dict(amount=5, entry_date="2034-10-01")).status_code, 404)

    # Suspected bug: payments and adjustments accept any student_id without
    # checking it exists (charges do check), so money can be attributed to a
    # student who is in neither A/R nor Fawry. Expected: 404 like charges.
    def test_payment_for_unknown_student_is_rejected(self):
        sp_id = self._sponsor("Money Path Unknown Student Sponsor")
        r = self.client.post(f"/api/sponsors/{sp_id}/payments", headers=self.auth(ADMIN),
                             json=dict(amount=50, entry_date="2034-10-01", student_id=UNKNOWN_SID))
        self.assertEqual(r.status_code, 404, r.content)

    def test_sponsor_resolves_fawry_master_names_and_sanitizes_export(self):
        sp_name = "Money Path Master Sync Sponsor"
        sp_id = self._sponsor(sp_name)
        sid = 985310
        fb = get_auth_store()._backend
        fb.execute_write(
            "INSERT OR REPLACE INTO student_master (student_id, full_name, college) VALUES (?, ?, ?)",
            [str(sid), "Fawry Master Name", "ENG"],
        )
        with SessionLocal() as db:
            db.add(Student(id=sid, name=None, college=None, level="UG", is_sponsored=True, sponsor_name=sp_name))
            db.add(Transaction(
                reference_no="DSC-SPN-M1", student_id=sid, transaction_type="Discount",
                description="Sponsor Share 50%", debit=0.0, credit=1200.0, currency="EGP",
                entry_date=_dt.date(2034, 10, 2), term="Fall", academic_year=2034,
            ))
            db.commit()

        unbilled = self.client.get(f"/api/sponsors/{sp_id}/unbilled-shares", headers=self.auth()).json()
        self.assertEqual(unbilled["rows"][0]["student_name"], "Fawry Master Name")

        r = self.client.post(
            f"/api/sponsors/{sp_id}/charges", headers=self.auth(ADMIN),
            json=dict(student_id=sid, amount=100, term="Fall", academic_year=2034,
                      entry_date="2034-10-03", description="=CMD('calc')"),
        )
        self.assertEqual(r.status_code, 200, r.content)

        det = self.client.get(f"/api/sponsors/{sp_id}", headers=self.auth()).json()
        self.assertEqual(det["students"][0]["student_name"], "Fawry Master Name")
        self.assertEqual(det["students"][0]["college"], "ENG")

        exp = self.client.get(f"/api/sponsors/{sp_id}/statement.xlsx", headers=self.auth())
        self.assertEqual(exp.status_code, 200, exp.content)
        ledger_df = pd.read_excel(io.BytesIO(exp.content), sheet_name="Ledger")
        self.assertEqual(str(ledger_df.iloc[0]["Description"]), "'=CMD('calc')")


# ── reconciliation (api/reconciliation.py) ───────────────────────────────────

class ReconciliationTests(_MoneyTestBase):
    TERM, YEAR = "Spring", 2033

    def test_known_mismatch_is_reported_with_the_right_difference(self):
        mism, match, local_only = 985401, 985402, 985403
        for sid in (mism, match, local_only):
            self.add_student(sid)
        d = _dt.date(2033, 2, 1)
        with SessionLocal() as db:
            for n, (sid, tx_type, dr, cr) in enumerate([
                (mism, "Invoice", 5000.0, 0.0),
                (mism, "Discount", 0.0, 1000.0),
                (mism, "Payment Receipt", 0.0, 2000.0),
                (mism, "Other Fees", 250.0, 0.0),
                (match, "Invoice", 3000.0, 0.0),
                (match, "Bulk Payments", 0.0, 3000.0),
                (local_only, "Invoice", 1200.0, 0.0),
            ]):
                db.add(Transaction(reference_no=f"MPRC-{n:04d}", student_id=sid, transaction_type=tx_type,
                                   description="recon", debit=dr, credit=cr, currency="EGP", entry_date=d,
                                   term=self.TERM, academic_year=self.YEAR))
            db.commit()

        def ext(sid, ctype, amount, term="SPRING", year=2033):
            return {"ID": sid, "FN": "F", "LN": "L", "TYPE": ctype, "AMT": amount, "DT": "2033-02-01",
                    "DESC": "x", "CODE": "x", "TERM": term, "YR": year}

        export = pd.DataFrame([
            ext(mism, "C", 5250), ext(mism, "D", 1000), ext(mism, "R", 1500),
            ext(match, "C", 3000), ext(match, "R", 3000),
            ext(match, "C", 999, term="FALL"),  # other term: ignored
        ]).to_csv(index=False).encode()
        form = {
            "target_term": self.TERM, "target_year": str(self.YEAR), "recon_mode": "PowerCampus",
            "cohort_scope": "All Students", "id_col": "ID", "fname_col": "FN", "lname_col": "LN", "type_col": "TYPE",
            "amount_col": "AMT", "date_col": "DT", "desc_col": "DESC", "code_col": "CODE", "term_col": "TERM",
            "year_col": "YR",
        }
        before = self.tx_count()
        r = self.client.post("/api/reconciliation/analyze", headers=self.auth(), data=form,
                             files={"file": ("pc.csv", export, "text/csv")})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(self.tx_count(), before, "analyze must not write")
        j = r.json()

        self.assertEqual([m["student_id"] for m in j["matched"]], [str(match)])
        self.assertEqual(len(j["mismatched"]), 1)
        m = j["mismatched"][0]
        self.assertEqual(m["student_id"], str(mism))
        self.assertEqual((m["pc_charges"], m["pc_discounts"], m["pc_payments"], m["pc_balance"]),
                         (5250.0, 1000.0, 1500.0, 2750.0))
        self.assertEqual((m["loc_charges"], m["loc_discounts"], m["loc_payments"], m["loc_balance"]),
                         (5250.0, 1000.0, 2000.0, 2250.0))
        self.assertEqual(m["discrepancy"], 500.0)  # external - local
        missing_ext = {x["student_id"]: x for x in j["missing_ext"]}
        self.assertIn(str(local_only), missing_ext)
        self.assertEqual(missing_ext[str(local_only)]["loc_balance"], 1200.0)
        self.assertEqual(j["missing_local"], [])

        # Resolving with a 500 charge closes the gap exactly
        r = self.client.post("/api/reconciliation/resolve/payment", headers=self.auth(),
                             json={"student_id": mism, "term": self.TERM, "year": self.YEAR, "amount": -500})
        self.assertEqual(r.status_code, 200, r.content)
        r = self.client.post("/api/reconciliation/analyze", headers=self.auth(), data=form,
                             files={"file": ("pc.csv", export, "text/csv")})
        j = r.json()
        self.assertEqual(sorted(m["student_id"] for m in j["matched"]), sorted([str(mism), str(match)]))
        self.assertEqual(j["mismatched"], [])

    def test_currency_isolation_in_analyze_and_resolve(self):
        sid = 985410
        self.add_student(sid)
        d = _dt.date(2034, 2, 1)
        with SessionLocal() as db:
            db.add(Transaction(reference_no="MPRC-EGP-1", student_id=sid, transaction_type="Invoice",
                               description="egp fee", debit=1000.0, credit=0.0, currency="EGP",
                               entry_date=d, term="Fall", academic_year=2034))
            db.add(Transaction(reference_no="MPRC-USD-1", student_id=sid, transaction_type="Invoice",
                               description="usd tuition", debit=500.0, credit=0.0, currency="USD",
                               entry_date=d, term="Fall", academic_year=2034))
            db.commit()

        def ext(amount):
            return {"ID": sid, "FN": "F", "LN": "L", "TYPE": "C", "AMT": amount, "DT": "2034-02-01",
                    "DESC": "x", "CODE": "x", "TERM": "FALL", "YR": 2034}

        base_form = {
            "target_term": "Fall", "target_year": "2034", "recon_mode": "PowerCampus",
            "cohort_scope": "All Students", "id_col": "ID", "fname_col": "FN", "lname_col": "LN", "type_col": "TYPE",
            "amount_col": "AMT", "date_col": "DT", "desc_col": "DESC", "code_col": "CODE", "term_col": "TERM",
            "year_col": "YR",
        }
        # EGP analysis ignores the USD 500 invoice
        egp_csv = pd.DataFrame([ext(1000)]).to_csv(index=False).encode()
        r_egp = self.client.post("/api/reconciliation/analyze", headers=self.auth(),
                                 data={**base_form, "currency": "EGP"},
                                 files={"file": ("pc.csv", egp_csv, "text/csv")})
        self.assertEqual(r_egp.status_code, 200, r_egp.content)
        self.assertEqual([m["student_id"] for m in r_egp.json()["matched"]], [str(sid)])

        # USD analysis isolates the USD 500 invoice against a USD 600 external export
        usd_csv = pd.DataFrame([ext(600)]).to_csv(index=False).encode()
        r_usd = self.client.post("/api/reconciliation/analyze", headers=self.auth(),
                                 data={**base_form, "currency": "USD"},
                                 files={"file": ("pc.csv", usd_csv, "text/csv")})
        self.assertEqual(r_usd.status_code, 200, r_usd.content)
        self.assertEqual(r_usd.json()["currency"], "USD")
        self.assertEqual(r_usd.json()["mismatched"][0]["discrepancy"], 100.0)

        # Resolving in USD posts a USD transaction and closes the USD gap without touching EGP
        res = self.client.post("/api/reconciliation/resolve/charge", headers=self.auth(),
                               json={"student_id": sid, "term": "Fall", "year": 2034, "amount": 100, "currency": "USD"})
        self.assertEqual(res.status_code, 200, res.content)
        r_usd2 = self.client.post("/api/reconciliation/analyze", headers=self.auth(),
                                  data={**base_form, "currency": "USD"},
                                  files={"file": ("pc.csv", usd_csv, "text/csv")}).json()
        self.assertEqual([m["student_id"] for m in r_usd2["matched"]], [str(sid)])


if __name__ == "__main__":
    unittest.main()
