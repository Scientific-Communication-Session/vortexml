"""
Hardening tests for VortexML: things one caller must not be able to do to
another, or to the server.

Each block is a defect that was once reproduced against a running instance —
a kept cookie signing in as the next account, a browser posing as a node
agent, two uploads sharing a file name — and now has to stay fixed. Runs
offline against a throwaway SQLite database.

Run from the backend dir:   python test_hardening.py
"""

import hashlib
import io
import json
import os
import sys
import tempfile
import time
from datetime import datetime

_TMPDB = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
_TMPDB.close()
os.environ["SQLALCHEMY_DATABASE_URI"] = "sqlite:///" + _TMPDB.name
os.environ.setdefault("VORTEX_USE_SQLITE", "1")

import app as app_module                                                             # noqa: E402
from app import app, socketio, limiter, _jobs, _device_busy, _states, UPLOAD_DIR   # noqa: E402
import claude_models                                                                 # noqa: E402
import rag                                                                           # noqa: E402
import upload_limits                                                                 # noqa: E402
from models import User, Project, SalesInquiry, Device, ChatMessage                  # noqa: E402
from training_engine import WEIGHTS_DIR                                              # noqa: E402

PASS, FAIL = "[ PASS ]", "[ FAIL ]"
_failures = 0
PASSWORD = "test1234"
_ip = 0


def expect(cond, label):
    global _failures
    ok = bool(cond)
    if not ok:
        _failures += 1
    print(f"  {PASS if ok else FAIL} {label}")
    return ok


def _visitor():
    """A browser with an address of its own, as Cloudflare would report it."""
    global _ip
    _ip += 1
    c = app.test_client()
    c.environ_base["HTTP_CF_CONNECTING_IP"] = f"203.0.113.{_ip}"
    return c


def _signup(email, client=None):
    c = client or _visitor()
    r = c.post("/api/auth/signup", json={
        "email": email, "username": email.split("@")[0], "password": PASSWORD})
    assert r.status_code == 201, f"signup failed: {r.status_code} {r.get_data(as_text=True)}"
    return c


def _signin(email):
    c = _visitor()
    r = c.post("/api/auth/signin", json={"email": email, "password": PASSWORD})
    assert r.status_code == 200, r.get_data(as_text=True)
    return c


def _wait(predicate, timeout=120.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        socketio.sleep(0.05)
    return False


def _idle(client):
    return _wait(lambda: not client.get("/api/training/active").get_json()["jobs"])


def _start(client, name="Run", key="iris", **overrides):
    cfg = client.post("/api/demo/load", json={"key": key}).get_json()["config"]
    r = client.post("/api/model/configure", json={**cfg, "project_name": name, **overrides})
    assert r.status_code == 200, r.get_data(as_text=True)
    return client.post("/api/training/start", json={"device_id": None})


def _sha(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def _strict_json(text):
    """Parse as a browser would: NaN and Infinity are not JSON."""
    def refuse(token):
        raise ValueError(f"not JSON: {token}")
    return json.loads(text, parse_constant=refuse)


def main():
    print("\nA cookie from a deleted account is not a login for the next one")
    carol = _signup("carol@example.com")
    carol_other_browser = _signin("carol@example.com")
    with app.app_context():
        carol_id = User.query.filter_by(email="carol@example.com").first().id
    carol.delete("/api/auth/account", json={"password": PASSWORD})
    dave = _signup("dave@example.com")
    with app.app_context():
        dave_id = User.query.filter_by(email="dave@example.com").first().id
    expect(dave_id == carol_id, "the next sign-up got the deleted account's id")
    expect(carol_other_browser.get("/api/auth/me").get_json()["user"] is None,
           "the deleted account's other browser is signed out")
    expect(carol_other_browser.get("/api/auth/export").status_code == 401,
           "and cannot read the new account's data")
    expect(dave.get("/api/auth/me").get_json()["user"]["email"] == "dave@example.com",
           "the new account's own browser is signed in")

    _signout_checks()

    print("\nSigned out is an answer, not an error")
    anon = _visitor()
    me = anon.get("/api/auth/me")
    expect(me.status_code == 200 and me.get_json() == {"user": None}, "/api/auth/me -> 200, no user")
    st = anon.get("/api/auto-config/status")
    expect(st.status_code == 200 and st.get_json()["available"] is False,
           "/api/auto-config/status -> 200, not available")

    print("\nWrongly typed input is refused, not a server error")
    v = _visitor()
    expect(v.post("/api/auth/signup", json={"email": {"a": 1}, "username": "x", "password": PASSWORD}).status_code == 400,
           "sign-up with an object for an email -> 400")
    expect(v.post("/api/auth/signup", json={"email": "not-an-email", "username": "x", "password": PASSWORD}).status_code == 400,
           "sign-up with a malformed email -> 400")
    expect(v.post("/api/auth/signup", json={"email": "short@example.com", "username": "x", "password": "1"}).status_code == 400,
           "sign-up with a one-character password -> 400")
    expect(v.post("/api/auth/signin", json={"email": "dave@example.com", "password": 123}).status_code == 401,
           "sign-in with a number for a password -> 401")
    expect(v.post("/api/auth/signin", json=["a", "list"]).status_code == 401, "sign-in with a list for a body -> 401")
    expect(v.post("/api/training/stop", json={"job_id": ["a"]}).status_code == 200, "stop with a list for a job id -> no crash")
    expect(v.post("/api/sales/contact", json={"name": 5, "email": [], "message": {}}).status_code == 400,
           "enquiry with wrong types -> 400")
    expect(dave.delete("/api/auth/account", json={"password": 123}).status_code == 403,
           "account deletion with a number for a password -> 403")
    r = v.post("/api/model/configure", json={"arch_type": "mlp", "project_name": "x" * 300})
    expect(r.status_code == 400, "a 300-character project name -> 400")
    r = v.post("/api/model/configure", json={"arch_type": "mlp", "project_name": None})
    expect(r.status_code == 200 and r.get_json()["config"]["project_name"] == "VortexProject",
           "a null project name falls back to the default")
    r = v.post("/api/model/configure", json={"arch_type": "mlp", "layer_sizes": [8192] * 16})
    expect(r.status_code == 400, "sixteen layers of 8192 -> 400 (too large)")

    _typed_field_checks(dave)

    print("\nRate limits count the visitor, not the proxy")
    limiter.reset()
    flood = _visitor()
    codes = [flood.post("/api/auth/signin", json={"email": "dave@example.com", "password": "wrong-one"}).status_code
             for _ in range(11)]
    expect(codes[:10] == [401] * 10 and codes[10] == 429, "one address is limited after ten wrong passwords")
    r = _visitor().post("/api/auth/signin", json={"email": "dave@example.com", "password": PASSWORD})
    expect(r.status_code == 200, "someone else can still sign in")

    print("\nAn enquiry is not handed to whoever registers its address")
    _visitor().post("/api/sales/contact", json={
        "name": "Victor", "email": "victor@bigcorp.example", "company": "BigCorp",
        "message": "Confidential: we are evaluating vendors."})
    mallory = _signup("victor@bigcorp.example")
    expect(mallory.get("/api/auth/export").get_json()["enquiries"] == [],
           "an account with the same email does not see it in its export")
    mallory.delete("/api/auth/account", json={"password": PASSWORD})
    with app.app_context():
        expect(SalesInquiry.query.filter_by(email="victor@bigcorp.example").count() == 1,
               "and deleting that account does not delete it")

    print("\nUploads do not share file names")
    alice, bob = _signup("alice@example.com"), _signup("bob@example.com")
    alice.post("/api/upload", data={"file": (io.BytesIO(b"a,label\n1,0\n2,1\n3,0\n"), "data.csv")},
               content_type="multipart/form-data")
    alice_path = _states[f"user:{_uid('alice@example.com')}"]["dataset_path"]
    before = _sha(alice_path)
    up = bob.post("/api/upload", data={"file": (io.BytesIO(b"x,y\n9,9\n8,8\n7,7\n"), "data.csv")},
                  content_type="multipart/form-data")
    bob_path = _states[f"user:{_uid('bob@example.com')}"]["dataset_path"]
    expect(up.get_json()["filename"] == "data.csv", "the name shown is the one the person chose")
    expect(bob_path != alice_path and _sha(alice_path) == before, "the second data.csv did not replace the first")
    expect("label" in json.dumps(alice.get("/api/dataset/analyze").get_json()), "the first person still sees their columns")
    alice.post("/api/upload", data={"file": (io.BytesIO(b"p,q\n1,2\n3,4\n5,6\n"), "next.csv")},
               content_type="multipart/form-data")
    expect(not os.path.exists(alice_path), "replacing a dataset deletes the old file")
    bob.post("/api/state/reset", json={"scope": "dataset"})
    expect(not os.path.exists(bob_path), "resetting the dataset deletes the file")
    alice.post("/api/state/reset", json={})

    print("\nA finished model cannot be overwritten or mixed up")
    _start(alice, "Mine", epochs=3)
    _idle(alice)
    with app.app_context():
        alice_weights = Project.query.filter_by(user_id=_uid("alice@example.com")).first().weight_filename
    path = os.path.join(WEIGHTS_DIR, alice_weights)
    before = _sha(path)
    r = _visitor().post("/api/weights/upload", data={"file": (io.BytesIO(b"not a model"), alice_weights)},
                        content_type="multipart/form-data")
    stored = r.get_json().get("filename")
    expect(r.status_code == 200 and stored != alice_weights, "an upload under an existing name is stored under another")
    expect(_sha(path) == before, "the existing weights are untouched")
    r = _visitor().post("/api/weights/upload", data={"file": (io.BytesIO(b"x"), "bad.pt")},
                        content_type="multipart/form-data")
    expect(r.status_code == 400 and not os.path.exists(os.path.join(WEIGHTS_DIR, "bad.pt")),
           "a weights file with an unreadable name is refused and not kept")
    if stored and stored != alice_weights:
        os.remove(os.path.join(WEIGHTS_DIR, stored))
    _start(bob, "Same", epochs=2)
    _idle(bob)
    _start(alice, "Same", epochs=2)
    _idle(alice)
    with app.app_context():
        names = [p.weight_filename for p in Project.query.filter_by(name="Same").all()]
    expect(len(names) == 2 and len(set(names)) == 2, "two runs with the same name and settings get two files")

    print("\nA browser cannot speak for a node agent")
    job_id = _start(alice, "Long", epochs=5000).get_json()["job_id"]
    _wait(lambda: _jobs.get(job_id, {}).get("epoch", 0) > 0)
    shared = _jobs[job_id]["device_id"]
    intruder = socketio.test_client(app, flask_test_client=_visitor())
    intruder.emit("node_error", {"job_id": job_id, "error": "forged"})
    intruder.emit("node_stopped", {"job_id": job_id})
    intruder.emit("node_complete", {"job_id": job_id, "weights_b64": "QUJD",
                                    "meta": {"weight_filename": alice_weights}})
    socketio.sleep(0.3)
    expect(job_id in _jobs and _device_busy.get(shared) == job_id, "forged node events do not end someone's run")
    expect(_sha(path) == before, "or write over their weights")
    intruder.disconnect()

    _node_event_checks()

    print("\nOne caller cannot take the whole queue; a stranger does not learn a run's name")
    extra = [_start(alice, f"Q{i}", epochs=2).status_code for i in range(3)]
    expect(extra == [200, 200, 429], "a fourth run is refused while three are training or waiting")
    dev = _visitor().get("/api/devices").get_json()["devices"][0]
    expect(dev["status"] == "busy" and dev["job"]["project_name"] is None, "others see the device busy, not what the run is called")
    own = alice.get("/api/devices").get_json()["devices"][0]
    expect(own["job"]["project_name"] == "Long", "the owner sees the name")
    alice.post("/api/training/stop", json={"job_id": job_id})
    _idle(alice)

    print("\nA run that diverges ends with a reason, and never stores NaN")
    _start(bob, "Diverge", key="diabetes", lr=10, optimizer="sgd", epochs=30)
    _idle(bob)
    try:
        active = _strict_json(bob.get("/api/training/active").get_data(as_text=True))
        _strict_json(bob.get("/api/projects").get_data(as_text=True))
        ok = True
    except ValueError:
        active, ok = {}, False
    expect(ok, "the run's status and the project list are valid JSON")
    last = active.get("last_run") or {}
    expect(last.get("status") in ("error", "complete"), f"the run ended ({last.get('status')})")
    if last.get("status") == "error":
        expect("diverged" in json.dumps(last).lower(), "with a message that says it diverged")

    _training_limit_checks(bob)
    _upload_limit_checks(bob)

    for c in (alice, bob, dave):
        c.delete("/api/auth/account", json={"password": PASSWORD})

    _claude_model_checks()
    for name in os.listdir(UPLOAD_DIR):
        expect(False, f"left behind in uploads/: {name}") if name.endswith("data.csv") else None
    os.unlink(_TMPDB.name)
    print(f"\n{'All checks passed' if not _failures else f'{_failures} check(s) FAILED'}")
    sys.exit(1 if _failures else 0)


def _copy_of(client):
    """Another browser holding a copy of this one's session cookie."""
    thief = _visitor()
    thief.set_cookie("session", client.get_cookie("session").value)
    return thief


def _signout_checks():
    print("\nSigning out ends every copy of the session cookie")
    erin = _signup("erin@example.com")
    stolen = _copy_of(erin)
    laptop = _signin("erin@example.com")
    expect(stolen.get("/api/auth/me").get_json()["user"]["email"] == "erin@example.com",
           "a copied cookie is a login while the session lasts")
    erin.post("/api/auth/logout")
    expect(erin.get("/api/auth/me").get_json()["user"] is None, "the browser that signed out is signed out")
    expect(stolen.get("/api/auth/me").get_json()["user"] is None, "the copy of its cookie is signed out too")
    expect(stolen.get("/api/auth/export").status_code == 401, "and cannot read the account's data")
    expect(laptop.get("/api/auth/me").get_json()["user"] is None,
           "signing out signs out the account's other browsers")
    again = _signin("erin@example.com")
    expect(again.get("/api/auth/me").get_json()["user"]["email"] == "erin@example.com",
           "signing in again works")
    expect(stolen.get("/api/auth/me").get_json()["user"] is None, "and does not bring the old copy back")
    sock = socketio.test_client(app, flask_test_client=_copy_of(again))
    _jobs["erinsjob0001"] = {"job_id": "erinsjob0001", "state_key": f"user:{_uid('erin@example.com')}"}
    try:
        expect(sock.emit("subscribe_job", {"job_id": "erinsjob0001"}, callback=True) is True,
               "a socket of the signed-in account may watch its run")
        again.post("/api/auth/logout")
        expect(sock.emit("subscribe_job", {"job_id": "erinsjob0001"}, callback=True) is False,
               "after the sign-out, a socket opened before it may not")
    finally:
        _jobs.pop("erinsjob0001", None)
        sock.disconnect()

    print("\nDeleting an account ends every copy of its cookie first")
    frank = _signup("frank@example.com")
    copy = _copy_of(frank)
    with app.app_context():
        before = User.query.filter_by(email="frank@example.com").first().session_version
    expect(before == 0, "a new account starts at session version 0")
    expect(frank.delete("/api/auth/account", json={"password": PASSWORD}).get_json()["status"] == "deleted",
           "the account is deleted")
    expect(copy.get("/api/auth/me").get_json()["user"] is None, "the copied cookie is not a login")


def _training_limit_checks(client):
    print("\nA run on the shared device has an end")
    limit = app_module._SHARED_MAX_EPOCHS
    r = _start(client, "TooLong", epochs=limit + 1)
    expect(r.status_code == 400 and f"at most {limit:,} epochs" in r.get_json()["error"],
           f"more than {limit:,} epochs on the shared device -> 400 with the limit in the message")
    expect(not client.get("/api/training/active").get_json()["jobs"], "and nothing was started or queued")
    dev = client.post("/api/devices", json={"nickname": "My box"}).get_json()["device"]
    r = client.post("/api/training/start", json={"device_id": dev["id"]})
    expect(r.status_code == 409, "the same run on one's own device is not refused for its length (offline -> 409)")
    client.delete(f"/api/devices/{dev['id']}")

    saved = app_module._SHARED_MAX_RUN_SECONDS
    app_module._SHARED_MAX_RUN_SECONDS = 1
    try:
        r = _start(client, "Timed", epochs=limit)
        expect(r.status_code == 200, f"{limit:,} epochs are accepted")
        _idle(client)
    finally:
        app_module._SHARED_MAX_RUN_SECONDS = saved
    last = client.get("/api/training/active").get_json().get("last_run") or {}
    text = json.dumps(last)
    expect(last.get("status") == "complete", f"a run past the time limit completes ({last.get('status')})")
    expect("Stopped at epoch" in text and "at most" in text, "with a message that says it hit the time limit")
    with app.app_context():
        proj = Project.query.filter_by(name="Timed").first()
    expect(proj is not None and 0 < proj.stopped_epoch < limit and len(json.loads(proj.history)) == proj.stopped_epoch,
           "the epochs it trained are saved as a project")

    import torch
    from torch.utils.data import DataLoader, TensorDataset
    from training_engine import create_model, train_model
    X, y = torch.randn(4096, 4), torch.randint(0, 2, (4096,))
    loader = DataLoader(TensorDataset(X, y), batch_size=1)

    class _Quiet:
        def emit(self, *a, **k):
            pass

        def sleep(self, n):
            pass
    try:
        train_model(create_model("mlp", [8], 4, 2), loader, loader, "classification",
                    {"epochs": 3}, _Quiet(), max_seconds=0.01)
        message = ""
    except ValueError as e:
        message = str(e)
    expect("One epoch takes longer" in message, "an epoch still going at twice the limit ends the run with an error")


class _limits:
    """Lower some upload limits for a block, so the test need not send 50 MB."""

    def __init__(self, **values):
        self.values = values

    def __enter__(self):
        self.saved = {k: getattr(upload_limits, k) for k in self.values}
        for k, v in self.values.items():
            setattr(upload_limits, k, v)

    def __exit__(self, *exc):
        for k, v in self.saved.items():
            setattr(upload_limits, k, v)


def _zip_bomb(member, size):
    """An office file of a few hundred KB that unpacks to `size` bytes."""
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        with zf.open(member, "w") as f:
            block = b"\0" * (1024 * 1024)
            for _ in range(size // len(block)):
                f.write(block)
    return buf.getvalue()


def _upload(client, data, name, url="/api/upload"):
    return client.post(url, data={"file": (io.BytesIO(data), name)}, content_type="multipart/form-data")


def _upload_limit_checks(client):
    print("\nUploads have limits beyond the request size")
    before = set(os.listdir(UPLOAD_DIR))
    bomb = _zip_bomb("xl/worksheets/sheet1.xml", upload_limits.MAX_UNZIPPED_BYTES + 1024 * 1024)
    r = _upload(client, bomb, "sheet.xlsx")
    expect(r.status_code == 400 and "unpacks to" in r.get_json()["error"],
           f"a {len(bomb) // 1024} KB .xlsx that unpacks past the limit -> 400")
    with _limits(MAX_DATASET_FILE_BYTES=1024):
        r = _upload(client, b"a,b\n" + b"1,2\n" * 600, "big.csv")
    expect(r.status_code == 400 and "the limit is" in r.get_json()["error"], "a dataset over the file limit -> 400")
    with _limits(MAX_DATASET_ROWS=10):
        r = _upload(client, b"a,b\n" + b"1,2\n" * 20, "rows.csv")
        expect(r.status_code == 400 and "20 rows" in r.get_json()["error"], "a CSV over the row limit -> 400")
        r = _upload(client, json.dumps([{"a": i} for i in range(20)]).encode(), "rows.json")
        expect(r.status_code == 400, "so is a converted JSON table")
        import pandas as pd
        pq = io.BytesIO()
        pd.DataFrame({"a": range(20), "b": range(20)}).to_parquet(pq)
        r = _upload(client, pq.getvalue(), "rows.parquet")
        expect(r.status_code == 400 and "20 rows" in r.get_json()["error"], "and a Parquet file, from its metadata")
    with _limits(MAX_DATASET_COLUMNS=3):
        r = _upload(client, b"a,b,c,d\n1,2,3,4\n5,6,7,8\n", "wide.csv")
    expect(r.status_code == 400 and "columns" in r.get_json()["error"], "a table over the column limit -> 400")
    expect(set(os.listdir(UPLOAD_DIR)) == before, "no refused upload is left on disk")
    r = _upload(client, b"a,b\n1,2\n3,4\n5,6\n", "fine.csv")
    expect(r.status_code == 200, "a small table is still accepted")

    print("\nKnowledge-base documents have limits")
    kb = client.post("/api/rag/kb", json={"name": "Limits"}).get_json()["knowledge_base"]
    docs = f"/api/rag/kb/{kb['id']}/documents"
    r = _upload(client, _zip_bomb("word/document.xml", upload_limits.MAX_UNZIPPED_BYTES + 1024 * 1024),
                "bomb.docx", docs)
    expect(r.status_code == 400 and "unpacks to" in r.get_json()["error"], "a .docx that unpacks past the limit -> 400")
    with _limits(MAX_DOCUMENT_FILE_BYTES=1024):
        r = _upload(client, b"x" * 2048, "big.txt", docs)
    expect(r.status_code == 400 and "the limit is" in r.get_json()["error"], "a document over the file limit -> 400")
    with _limits(MAX_DOCUMENT_CHARS=100):
        r = _upload(client, b"word " * 50, "long.txt", docs)
    expect(r.status_code == 400 and "characters" in r.get_json()["error"], "a document with too much text -> 400")
    import pypdf
    pdf = io.BytesIO()
    writer = pypdf.PdfWriter()
    for _ in range(3):
        writer.add_blank_page(100, 100)
    writer.write(pdf)
    with _limits(MAX_PDF_PAGES=2):
        r = _upload(client, pdf.getvalue(), "pages.pdf", docs)
    expect(r.status_code == 400 and "3 pages" in r.get_json()["error"], "a PDF over the page limit -> 400")
    r = _upload(client, b"%PDF-1.4 this is not really a pdf", "broken.pdf", docs)
    expect(r.status_code == 400, f"a damaged PDF -> 400, not a server error ({r.status_code})")
    text = ("A paragraph about neural networks and how they learn. " * 30 + "\n\n") * 10
    with _limits(MAX_KB_CHUNKS=5):
        r = _upload(client, text.encode(), "many.txt", docs)
    expect(r.status_code == 400 and "at most 5 passages" in r.get_json()["error"],
           "a document that takes a knowledge base past its passage limit -> 400")
    r = _upload(client, b"Backpropagation computes gradients layer by layer.", "ok.txt", docs)
    expect(r.status_code == 200 and r.get_json()["knowledge_base"]["n_docs"] == 1,
           "a small document is still added, and only it was kept")

    print("\nPrediction files have limits")
    with app.app_context():
        pid = Project.query.filter_by(user_id=_uid(_email_of(client))).first().id
    url = f"/api/projects/{pid}/predict"
    with _limits(MAX_PREDICT_FILE_BYTES=1024):
        r = _upload(client, b"a,b\n" + b"1,2\n" * 600, "rows.csv", url)
    expect(r.status_code == 400 and "the limit is" in r.get_json()["error"], "a prediction file over the size limit -> 400")
    r = _upload(client, b"a,b\n" + b"1,2\n" * 5001, "rows.csv", url)
    expect(r.status_code == 400 and "Too many rows" in r.get_json()["error"], "more than 5000 rows -> 400")


def _node_for(client, nickname):
    """Register a personal node for this account and connect its agent."""
    dev = client.post("/api/devices", json={"nickname": nickname}).get_json()["device"]
    with app.app_context():
        token = Device.query.get(dev["id"]).token
    agent = socketio.test_client(app, flask_test_client=_visitor())
    agent.emit("node_register", {"token": token, "specs": {}})
    return dev["id"], agent


def _node_event_checks():
    print("\nA node's answers are taken only from the node the work was sent to")
    gina = _signup("gina@example.com")
    hugo = _signup("hugo@example.com")
    gina_dev, gina_node = _node_for(gina, "Gina's box")
    hugo_dev, hugo_node = _node_for(hugo, "Hugo's box")
    browser = socketio.test_client(app, flask_test_client=_visitor())
    conv = gina.post("/api/conversations", json={"title": "Mine", "device_id": gina_dev}).get_json()["conversation"]

    def messages():
        with app.app_context():
            return ChatMessage.query.filter_by(conversation_id=conv["id"], role="assistant").count()

    jobs = {
        "chat": (app_module._chat_jobs, "node_chat_complete",
                 {"conversation_id": conv["id"], "room": "rag:chat00000001", "citations": [], "model": "m"}),
        "rag": (app_module._rag_jobs, "node_rag_complete",
                {"citations": [], "chunks": [], "backend": "ollama", "model": "m", "room": "rag:rag000000001"}),
        "predict": (app_module._predict_jobs, "node_predict_complete", {"device": "Gina's box", "room": "predict:p1"}),
        "download": (app_module._rag_download_cancels, "node_rag_download_complete",
                     {"node_sid": "x", "user_id": _uid("gina@example.com")}),
    }
    for name, (registry, event, entry) in jobs.items():
        job_id = f"{name}-gina-job"
        registry[job_id] = {**entry, "device_id": gina_dev}
        payload = {"job_id": job_id, "text": "forged answer", "predictions": [1], "inventory": {"ollama": ["evil"]}}
        browser.emit(event, payload)
        hugo_node.emit(event, payload)
        expect(job_id in registry, f"{name}: a browser and another account's node cannot answer for it")
        gina_node.emit(event, {"job_id": job_id, "text": "the real answer", "predictions": []})
        expect(job_id not in registry, f"{name}: its own node can")
    expect(messages() == 1, "only the real answer was saved in the conversation")
    browser.emit("node_chat_complete", ["not", "an", "object"])
    browser.emit("node_rag_stats", {"job_id": ["a"]})
    expect(browser.is_connected(), "malformed node events are ignored")

    print("\nOnly the conversation's owner can stop its reply")
    app_module._chat_jobs["stopme000001"] = {"conversation_id": conv["id"], "room": "rag:stopme000001"}
    stranger = socketio.test_client(app, flask_test_client=hugo)
    stranger.emit("chat_stop", {"job_id": "stopme000001"})
    expect("stopme000001" not in app_module._chat_cancel, "another account cannot stop it")
    owner = socketio.test_client(app, flask_test_client=gina)
    owner.emit("chat_stop", {"job_id": "stopme000001"})
    expect("stopme000001" in app_module._chat_cancel, "the owner can")
    app_module._chat_jobs.pop("stopme000001", None)
    app_module._chat_cancel.discard("stopme000001")

    print("\nOnly the account that started a download can cancel it")
    app_module._rag_download_cancels["dl0000000001"] = {"node_sid": gina_node.eio_sid, "device_id": gina_dev,
                                                       "user_id": _uid("gina@example.com")}
    r = hugo.post(f"/api/rag/devices/{hugo_dev}/models/download/cancel", json={"job_id": "dl0000000001"})
    expect(r.get_json()["status"] == "not_found", "another account's cancel does not reach it")
    r = gina.post(f"/api/rag/devices/{gina_dev}/models/download/cancel", json={"job_id": "dl0000000001"})
    expect(r.get_json()["status"] == "cancelling", "the owner's does")
    app_module._rag_download_cancels.pop("dl0000000001", None)

    for c in (browser, gina_node, hugo_node, stranger, owner):
        c.disconnect()
    for c in (gina, hugo):
        c.delete("/api/auth/account", json={"password": PASSWORD})


def _typed_field_checks(client):
    print("\nThe less central routes refuse wrongly typed fields with a 400")
    client.post("/api/demo/load", json={"key": "iris"})
    conv = client.post("/api/conversations", json={"title": "Typed"}).get_json()["conversation"]
    kb = client.post("/api/rag/kb", json={"name": "Typed"}).get_json()["knowledge_base"]
    dev = client.post("/api/devices", json={"nickname": "Typed"}).get_json()["device"]
    huge = 10 ** 20
    cases = [
        ("POST", "/api/dataset/configure", {"feature_cols": [1, 2], "target_col": "species"}),
        ("POST", "/api/dataset/configure", {"feature_cols": "sepal_length", "target_col": "species"}),
        ("POST", "/api/dataset/configure", {"feature_cols": ["sepal_length"], "target_col": {"a": 1}}),
        ("POST", "/api/model/configure", {"arch_type": ["mlp"]}),
        ("POST", "/api/model/configure", {"arch_type": "mlp", "optimizer": {}}),
        ("POST", "/api/model/configure", {"arch_type": "mlp", "activation": []}),
        ("POST", "/api/training/start", {"device_id": [1]}),
        ("POST", "/api/training/start", {"device_id": huge}),
        ("POST", "/api/training/start", {"device_id": True}),
        ("POST", "/api/demo/load", {"key": ["iris"]}),
        ("POST", "/api/projects/compare", {"ids": 5}),
        ("POST", "/api/rag/kb", {"name": 5}),
        ("POST", "/api/rag/kb", {"embedder": ["tfidf"]}),
        ("POST", f"/api/rag/kb/{kb['id']}/query", {"query": ["what"]}),
        ("POST", f"/api/rag/kb/{kb['id']}/query", {"query": "what", "device_id": {"a": 1}}),
        ("POST", f"/api/rag/devices/{dev['id']}/models/download", {"backend": ["ollama"], "model": "m"}),
        ("POST", f"/api/rag/devices/{dev['id']}/models/download/cancel", {"job_id": {"a": 1}}),
        ("POST", "/api/conversations", {"title": 5}),
        ("POST", "/api/conversations", {"device_id": "2"}),
        ("POST", "/api/conversations", {"kb_id": huge}),
        ("POST", "/api/conversations", {"backend": ["cloud"]}),
        ("PATCH", f"/api/conversations/{conv['id']}", {"title": True}),
        ("PATCH", f"/api/conversations/{conv['id']}", {"kb_id": [1]}),
        ("PATCH", f"/api/conversations/{conv['id']}", {"model": {}}),
        ("POST", f"/api/conversations/{conv['id']}/message", {"content": ["hi"]}),
        ("POST", "/api/devices", {"nickname": 5}),
        ("PATCH", f"/api/devices/{dev['id']}", {"nickname": ["x"]}),
    ]
    for method, url, body in cases:
        r = client.open(url, method=method, json=body)
        if not expect(r.status_code in (400, 404), f"{method} {url} {json.dumps(body)} -> {r.status_code}"):
            print("      ", r.get_data(as_text=True)[:200])
    r = client.post("/api/dataset/health", json={"target_col": ["species"]})
    expect(r.status_code == 200, "dataset health with a list for a target falls back to the saved one -> 200")
    r = client.post("/api/projects/compare", json={"ids": [huge, "1", True]})
    expect(r.status_code == 200 and r.get_json() == {"projects": []}, "compare ignores ids that are not ids")
    r = client.post("/api/conversations", json={"title": "Fine", "device_id": None, "kb_id": None})
    expect(r.status_code == 201, "null ids are still accepted")
    for path in (f"/api/conversations/{conv['id']}", f"/api/conversations/{r.get_json()['conversation']['id']}",
                 f"/api/rag/kb/{kb['id']}", f"/api/devices/{dev['id']}"):
        client.delete(path)
    agent = socketio.test_client(app, flask_test_client=_visitor())
    agent.emit("node_register", {"token": ["x"], "specs": "y"})
    agent.emit("node_rag_inventory", ["x"])
    agent.emit("subscribe_job", "not an object")
    expect(agent.is_connected() and any(m["name"] == "node_register_failed" for m in agent.get_received()),
           "socket events with the wrong shapes are refused, not crashed on")
    agent.disconnect()


def _email_of(client):
    return client.get("/api/auth/me").get_json()["user"]["email"]


class _FakeClaude:
    """Stands in for the API client: a model list, and models that reject requests."""

    def __init__(self, listed, rejects=()):
        self.calls = []
        outer = self

        class _Messages:
            def __init__(self, with_fallback):
                self.with_fallback = with_fallback

            def create(self, model, **request):
                outer.calls.append((model, self.with_fallback))
                if not request.get("messages") or (model, self.with_fallback) in rejects or model in rejects:
                    raise LookupError(model)
                return type("Reply", (), {"model": model, "stop_reason": "end_turn", "content": []})()

        self.messages = _Messages(False)
        self.beta = type("Beta", (), {"messages": _Messages(True)})()
        self.models = type("Models", (), {"list": staticmethod(lambda: [
            type("Model", (), {"id": i, "display_name": i.title(), "created_at": datetime(2026, 1, n + 1)})()
            for n, i in enumerate(listed)])})()


def _claude_model_checks():
    print("\nThe AI features follow the newest Opus and Sonnet")
    saved = claude_models._client, claude_models.REJECTED, dict(claude_models._latest)
    claude_models.REJECTED = (LookupError,)
    ask = {"max_tokens": 8, "messages": [{"role": "user", "content": "hi"}]}
    try:
        # Listed oldest first: a snapshot of an old version is the most recent release here.
        claude_models._client = _FakeClaude([
            "claude-opus-5-5", "claude-sonnet-5-5", "claude-opus-6", "claude-sonnet-6-1",
            "claude-sonnet-6-2-preview", "claude-haiku-9", "claude-opus-4-5-20270101"])
        claude_models.refresh()
        expect(claude_models.resolve("opus") == "claude-opus-6" and claude_models.resolve("sonnet") == "claude-sonnet-6-1",
               "the newest version of each family is chosen (not previews, not a late snapshot of an old version)")
        expect(claude_models.resolve("claude-opus-4-8") == "claude-opus-6",
               "a conversation saved under an older Opus continues on the current one")
        expect(claude_models.resolve("claude-haiku-4-5") == "claude-haiku-4-5", "other models are left as they are")
        cloud = next(b for b in rag.list_backends()["backends"] if b["key"] == "cloud")
        expect(cloud["default_model"] == "claude-opus-6" and cloud["models"][:2] == ["claude-opus-6", "claude-sonnet-6-1"],
               "the model picker lists them")

        expect(claude_models.create("sonnet", **ask).model == "claude-sonnet-6-1", "requests go to the newest model")

        fake = _FakeClaude(["claude-opus-6", "claude-sonnet-6-1"], rejects={"claude-sonnet-6-1"})
        claude_models._client = fake
        claude_models.refresh()
        expect(claude_models.create("sonnet", **ask).model == "claude-sonnet-5-5",
               "if the newest model rejects the request, the pinned one answers")
        fake.calls.clear()
        claude_models.create("sonnet", **ask)
        expect(fake.calls == [("claude-sonnet-5-5", True)], "and the rejected model is not tried again")

        fake = _FakeClaude(["claude-opus-6"])
        claude_models._client = fake
        claude_models.refresh()
        try:
            claude_models.create("opus", max_tokens=8, messages=[])
            raised = False
        except LookupError:
            raised = True
        fake.calls.clear()
        claude_models.create("opus", **ask)
        expect(raised and fake.calls == [("claude-opus-6", True)],
               "a request that is wrong for every model is an error, and blames no model")
    finally:
        claude_models._client, claude_models.REJECTED = saved[0], saved[1]
        claude_models._latest.clear()
        claude_models._latest.update(saved[2])
        claude_models._unusable.clear()


def _uid(email):
    with app.app_context():
        return User.query.filter_by(email=email).first().id


if __name__ == "__main__":
    main()
