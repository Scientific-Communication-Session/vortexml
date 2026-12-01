"""
Vortex ML — Main Flask Application
Routes, API endpoints, and SocketIO event handlers.
"""

import os
# Let Metal (MPS) defer any unsupported op to the CPU instead of erroring.
# Must be set before torch is imported (via training_engine, below).
os.environ.setdefault("PYTORCH_ENABLE_MPS_FALLBACK", "1")
import io
import re
import json
import time
import uuid
import base64
import zipfile
import secrets
import shutil
import threading
from collections import defaultdict, deque
from datetime import datetime, timezone

from flask import Flask, request, jsonify, session, send_file, make_response, has_request_context
from werkzeug.utils import secure_filename
from flask_cors import CORS
from flask_socketio import SocketIO, emit, join_room

import hashlib
import json as _json

import anthropic

from data_processor import (
    save_uploaded_file, analyze_dataset, prepare_dataset, dataset_health,
    save_preprocess, load_preprocess, apply_preprocess,
)
from training_engine import (
    create_model, train_model, stop_training, get_torch_device,
    MODEL_REGISTRY, parse_weight_filename, WEIGHTS_DIR,
    load_weights_for_inference, predict, export_model,
)
from device_specs import detect_specs
from auto_config_rules import (
    recommend_config, guard_config, VALID_OPTIMIZERS, VALID_ACTIVATIONS,
)
import rag
import claude_models
import demo_data
import upload_limits
from system_stats import SystemMonitor, sample as sample_stats

# Run blocking hardware sampling (ioreg/nvidia-smi subprocesses, IOKit ctypes)
# in a real OS thread so it never stalls the single eventlet hub that also
# streams training updates and chat tokens.
from eventlet import tpool
_run_blocking = tpool.execute


def _iter_blocking(iterator):
    """Iterate something whose every step may wait on the network (a streamed
    model reply), taking each step in a worker thread.

    This server is one event loop. A handler that waits on a socket itself
    holds the loop for as long as it waits: while one person's answer was
    being generated, nobody else's request or training update moved.
    """
    done = object()
    iterator = iter(iterator)
    while True:
        item = _run_blocking(next, iterator, done)
        if item is done:
            return
        yield item

from models import (db, User, Project, Device, KnowledgeBase, Document,
                    Conversation, ChatMessage, SalesInquiry)

import logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("vortex")


_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _json_body():
    """The request's JSON object, or {} when the body is anything else (absent,
    not JSON, or a JSON list/string/number — `.get` on those would be a 500)."""
    body = request.get_json(silent=True)
    return body if isinstance(body, dict) else {}


class _BadField(ValueError):
    """A JSON field of the wrong type; answered as a 400 (see the handler)."""


_KIND_NAMES = {str: "text", int: "a whole number", list: "a list", bool: "true or false"}
_MAX_DB_ID = 2 ** 63 - 1


def _field(data, name, kind, default=None):
    """`data[name]` when it is a `kind`; `default` when it is absent or null.

    Any other value raises _BadField, which becomes a 400 that names the field.
    Without this a list where text was expected reached `.strip()`, a dict
    reached a `dict` lookup, and the caller got a 500.
    """
    value = data.get(name)
    if value is None:
        return default
    if not isinstance(value, kind) or (kind is int and isinstance(value, bool)):
        raise _BadField(f"{name} must be {_KIND_NAMES[kind]}.")
    return value


def _id_field(data, name):
    """An optional database id: None, or a positive whole number that fits one."""
    value = _field(data, name, int)
    if value is not None and not (1 <= value <= _MAX_DB_ID):
        raise _BadField(f"{name} is not a valid id.")
    return value


def _str_list_field(data, name, default=None):
    value = _field(data, name, list, default)
    if value is not None and not all(isinstance(v, str) for v in value):
        raise _BadField(f"{name} must be a list of column names.")
    return value


def _internal_error(context, exc, status=500, public_msg=None):
    """Log the full exception server-side and return a generic client error.

    Avoids leaking internal exception text (stack details, paths, library
    internals) to the browser while keeping the real cause in the logs.
    """
    logger.exception("%s: %s", context, exc)
    return jsonify({"error": public_msg or "Something went wrong on the server. "
                    "Please try again."}), status


app = Flask(__name__)

# ── Allowed web origins (CORS + SocketIO) ─────────────────
# The frontends that may talk to this API. Extra origins can be added via the
# comma-separated VORTEX_ALLOWED_ORIGINS env var (e.g. the production tunnel).
_DEFAULT_ORIGINS = ["http://localhost:5173", "http://127.0.0.1:5173"]
_extra_origins = [o.strip() for o in
                  os.environ.get("VORTEX_ALLOWED_ORIGINS", "").split(",") if o.strip()]
# The public tunnel URL is a legitimate browser origin too.
_public_origin = os.environ.get("VORTEX_PUBLIC_URL", "https://vortexml.ro")
ALLOWED_ORIGINS = list(dict.fromkeys(_DEFAULT_ORIGINS + _extra_origins + [_public_origin]))

# Enable CORS with credentials support for session cookies pointing to the frontend
CORS(app, supports_credentials=True, origins=ALLOWED_ORIGINS)

# Session signing key. MUST come from the environment in any real deployment —
# a hardcoded key lets anyone forge a session cookie for any account. In dev we
# fall back to a random per-process key (sessions won't survive a restart).
app.secret_key = os.environ.get("VORTEX_SECRET_KEY")
if not app.secret_key:
    if os.environ.get("FLASK_ENV") == "production":
        raise RuntimeError(
            "VORTEX_SECRET_KEY must be set in production (see .env.example).")
    app.secret_key = secrets.token_hex(32)
    print("[security] VORTEX_SECRET_KEY not set — using an ephemeral dev key; "
          "sessions will reset on restart.")

# Harden the session cookie. SECURE is opt-in (off for local HTTP dev) and must
# be enabled in production behind HTTPS via VORTEX_COOKIE_SECURE=1.
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("VORTEX_COOKIE_SECURE", "0") == "1",
)
app.config["MAX_CONTENT_LENGTH"] = 100 * 1024 * 1024  # 100 MB max upload

# Database configuration. Order of precedence:
#   1. SQLALCHEMY_DATABASE_URI / VORTEX_DATABASE_URL from the environment
#   2. SQLite fallback under backend/ — no credentials are ever hardcoded here.
# Point VORTEX_DATABASE_URL at PostgreSQL in deployment; start.sh sets
# VORTEX_USE_SQLITE when Postgres is unreachable so this falls through to SQLite.
_db_uri = (os.environ.get("SQLALCHEMY_DATABASE_URI")
           or os.environ.get("VORTEX_DATABASE_URL"))
if not _db_uri:
    _db_uri = "sqlite:///" + os.path.join(os.path.dirname(__file__), "vortex.db")
app.config['SQLALCHEMY_DATABASE_URI'] = _db_uri
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

db.init_app(app)

# ── Rate limiting ─────────────────────────────────────────
# Guards auth endpoints against brute force and the paid-LLM endpoints against
# cost abuse. Identity is the logged-in user when available, else the client IP.
# In-memory storage is fine for this single-process eventlet server; point
# RATELIMIT_STORAGE_URI at Redis if this is ever horizontally scaled.
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address


def _client_ip():
    """The visitor's address.

    Every request reaches this process from the frontend server on loopback, so
    `remote_addr` is always 127.0.0.1 and would put the whole internet in one
    rate-limit bucket. Cloudflare names the real client in CF-Connecting-IP (it
    overwrites anything the visitor sends under that name).
    """
    return request.headers.get("CF-Connecting-IP") or get_remote_address()


def _rate_key():
    uid = session.get("user_id")
    return f"user:{uid}" if uid else _client_ip()


limiter = Limiter(
    key_func=_rate_key,
    app=app,
    default_limits=[],  # opt-in per route; no blanket limit
    storage_uri=os.environ.get("RATELIMIT_STORAGE_URI", "memory://"),
    headers_enabled=True,
)


# Return JSON (not the default HTML body) for the framework errors the frontend
# may hit, so its `{error}` toast renders instead of choking on res.json().
@app.errorhandler(429)
def _handle_rate_limited(e):
    return jsonify({"error": "Too many requests — please slow down and try again shortly."}), 429


@app.errorhandler(413)
def _handle_too_large(e):
    return jsonify({"error": "That upload is too large (100 MB maximum)."}), 413


@app.errorhandler(_BadField)
def _handle_bad_field(e):
    return jsonify({"error": str(e)}), 400


@app.errorhandler(500)
def _handle_server_error(e):
    # Flask has already logged the traceback; the client gets no detail.
    return jsonify({"error": "Something went wrong on the server. Please try again."}), 500


def _ensure_columns():
    """Lightweight, idempotent column migration.

    `create_all()` only creates missing *tables*, never alters existing ones, so
    columns added to a model after its table already exists (e.g. the `reasoning`
    fields) need an explicit ALTER. Both SQLite and PostgreSQL support
    `ALTER TABLE ... ADD COLUMN`.
    """
    from sqlalchemy import inspect as _inspect, text as _text
    insp = _inspect(db.engine)
    false_lit = "FALSE" if db.engine.dialect.name == "postgresql" else "0"
    wanted = {
        "conversations": [("reasoning", f"BOOLEAN NOT NULL DEFAULT {false_lit}")],
        "chat_messages": [("reasoning", "TEXT")],
        "users": [("session_version", "INTEGER NOT NULL DEFAULT 0")],
    }
    for table, cols in wanted.items():
        if not insp.has_table(table):
            continue
        existing = {c["name"] for c in insp.get_columns(table)}
        for name, ddl in cols:
            if name not in existing:
                db.session.execute(_text(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"))
    db.session.commit()


with app.app_context():
    db.create_all()
    _ensure_columns()

# Cache-busting: append version to static URLs so browser loads fresh JS/CSS
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 0

@app.context_processor
def inject_cache_buster():
    return {"cache_version": int(time.time())}

# `max_http_buffer_size` is bumped so node agents can ship datasets and
# trained weights to/from the server as base64 payloads over the socket.
socketio = SocketIO(app, cors_allowed_origins=ALLOWED_ORIGINS, async_mode="eventlet",
                    max_http_buffer_size=100 * 1024 * 1024)

UPLOAD_DIR = os.path.join(os.path.dirname(__file__), "uploads")
os.makedirs(UPLOAD_DIR, exist_ok=True)

# Public URL the node agents dial back into. The Cloudflare tunnel for this is
# vortexml.ro → :5173 (Vite), which proxies /api and /socket.io.
PUBLIC_URL = os.environ.get("VORTEX_PUBLIC_URL", "https://vortexml.ro")
NODE_BUNDLE_DIR = os.path.join(os.path.dirname(__file__), "node_bundle")

# ── Per-user / per-session working state ──────────────────
# This is one process serving many users. The working state (uploaded dataset,
# column selection, model config) is keyed per user — or per anonymous session
# for not-logged-in visitors — so one person's upload can't clobber another's
# in-flight setup, and a finishing job can't wipe an unrelated user's state.
def _default_state():
    return {
        "dataset_file": None,
        "dataset_path": None,
        "dataset_info": None,
        "feature_cols": [],
        "target_col": None,
        "model_config": None,
        "training_thread": None,
        "project_name": "VortexProject",
        "last_weights_file": None,
        # Key of the bundled demo dataset currently loaded (see demo_data.py),
        # or None for a dataset the user uploaded themselves.
        "demo_key": None,
    }


_states = defaultdict(_default_state)
# state_key -> last access epoch, so abandoned anonymous state can be evicted.
_state_last_seen = {}


def _session_mark(user):
    """A value that ties a session to one particular account.

    The cookie used to carry only `user_id`. SQLite hands a deleted account's
    id to the next person who registers, so a cookie kept from a deleted
    account signed its holder in as that newcomer. The mark changes with the
    account, with its password and with its session version, and a session
    without the right one is not a login.
    """
    raw = f"{user.id}:{user.password_hash}"
    if user.session_version:
        # Version 0 keeps the old mark, so the cookies issued before versions
        # existed stay signed in when this is deployed.
        raw += f":{user.session_version}"
    return hashlib.sha256(raw.encode()).hexdigest()[:24]


def _sign_in(user):
    session["user_id"] = user.id
    session["user_mark"] = _session_mark(user)


def _revoke_sessions(user):
    """Sign out every session of this account, everywhere.

    Sessions are signed cookies: clearing the one in this browser does nothing
    to a copy of it (a stolen cookie, another browser). Raising the version
    changes the mark every request is checked against, so all of them stop
    being logins at once. Call it on sign-out, on a password change and when
    the account is deleted.
    """
    user.session_version = (user.session_version or 0) + 1
    db.session.commit()


@app.before_request
def _drop_stale_login():
    """Forget a login whose account is gone or is no longer the same account."""
    uid = session.get("user_id")
    if uid is None:
        return
    user = db.session.get(User, uid)
    if user is None or session.get("user_mark") != _session_mark(user):
        session.pop("user_id", None)
        session.pop("user_mark", None)


def _state_key():
    """Stable key for the caller's working state. Must run in a request context.

    Logged-in users key by user id; anonymous visitors get a per-session uuid
    persisted in the (signed) session cookie.
    """
    uid = session.get("user_id")
    if uid is not None:
        return f"user:{uid}"
    anon = session.get("anon_id")
    if not anon:
        anon = uuid.uuid4().hex
        session["anon_id"] = anon
    return f"anon:{anon}"


def _peek_state_key():
    """Like `_state_key`, but never mints an anonymous id.

    Read-only endpoints that every page polls (e.g. /api/training/active) use
    this so a first-time visitor isn't handed a session cookie — and a state
    entry — just for looking at the landing page. Returns None when the caller
    has no identity yet (and therefore can't own any jobs).
    """
    uid = session.get("user_id")
    if uid is not None:
        return f"user:{uid}"
    anon = session.get("anon_id")
    return f"anon:{anon}" if anon else None


def _get_state():
    """The caller's working-state dict. Must run in a request context."""
    key = _state_key()
    _state_last_seen[key] = time.time()
    return _states[key]

# ── Device / remote-training runtime registries (this is a single process) ──
_nodes = {}        # device_id -> {"sid": <node socket id>}
_node_sids = {}    # node socket id -> device_id   (reverse lookup on disconnect)
_jobs = {}         # job_id -> live job dict (epoch/eta/room/owner/config)
_device_busy = {}  # device_id -> job_id   (which job currently occupies it)
_queues = defaultdict(list)  # device_id -> [pending job dicts] (FIFO)
# state_key -> the owner's most recent finished run (history + outcome), kept so
# a browser that comes back after the run ended can still show how it went.
_recent_runs = {}
_RECENT_RUN_TTL = 24 * 3600  # seconds a finished run stays replayable
_MAX_RESUME_ATTEMPTS = 1     # auto-restart an interrupted remote job this many times
# Limits that keep one caller from taking the shared machine away from the rest.
_MAX_ACTIVE_JOBS = 3         # one caller's runs, training + waiting, at a time
_MAX_QUEUE_LENGTH = 25       # runs waiting for one device
_MAX_LAYER_PRODUCT = 10_000_000   # sum of (width × next width) over a network's layers
_MAX_MODEL_PARAMS = 50_000_000    # checked on the built model, for the shared device
_MAX_PREDICT_ROWS = 5000          # rows in one prediction request
# The shared device is one machine everybody waits for. A personal node trains
# whatever its owner asks; here a run has an end. The epoch cap refuses the
# request up front; the time cap ends a run that is slow per epoch (it completes
# with the weights it has, like an early stop).
_SHARED_MAX_EPOCHS = int(os.environ.get("VORTEX_SHARED_MAX_EPOCHS", 5000))
_SHARED_MAX_RUN_SECONDS = int(os.environ.get("VORTEX_SHARED_MAX_RUN_SECONDS", 15 * 60))
# Work handed to a node agent records `device_id`, the node it was sent to: the
# node's replies are only taken from that node (see `_from_its_node`).
_rag_jobs = {}     # job_id -> {citations, chunks, backend, model, room, device_id} for remote RAG queries
# job_id -> {"user_id", "event": threading.Event} (download on the shared device)
#        or {"user_id", "node_sid", "device_id"} (download on a node)
_rag_download_cancels = {}
_chat_jobs = {}    # job_id -> {conversation_id, room, ...; device_id for a turn on a node}
_predict_jobs = {} # job_id -> {device, room, device_id} for remote neural-net inference


# Anonymous working-state lives only in memory; without eviction every
# not-logged-in visitor leaks a dict (and possibly an uploaded file) forever.
_ANON_STATE_TTL = 6 * 3600  # seconds of inactivity before an anon entry is dropped


def _active_state_keys():
    """state_keys referenced by a running or queued job — never evict these."""
    keys = {j.get("state_key") for j in _jobs.values()}
    for q in _queues.values():
        keys.update(j.get("state_key") for j in q)
    keys.discard(None)
    return keys


def _purge_state(key):
    """Forget one caller's working state, and delete the files only it points at."""
    st = _states.pop(key, None)
    _state_last_seen.pop(key, None)
    _recent_runs.pop(key, None)
    if not st:
        return
    # Reclaim a non-shared upload file the state still referenced.
    p = st.get("dataset_path")
    if p and "queued_" not in os.path.basename(p) and os.path.exists(p):
        try:
            os.remove(p)
        except OSError:
            pass
    # Weights no saved project points at are only reachable through this
    # state, so once it is gone they are orphaned — reclaim them too.
    _remove_orphan_weights(st.get("last_weights_file"))


def _discard_dataset(st):
    """Delete the upload a working state points at, when the caller replaces or
    resets it. A run that is still reading the file keeps it (the run deletes
    it when it ends); queued runs have their own copy."""
    path = st.get("dataset_path")
    if not path or os.path.dirname(os.path.abspath(path)) != os.path.abspath(UPLOAD_DIR):
        return
    in_use = any(j.get("dataset_path") == path for j in _jobs.values())
    in_use = in_use or any(j.get("dataset_path") == path for q in _queues.values() for j in q)
    if not in_use and os.path.exists(path):
        try:
            os.remove(path)
        except OSError:
            pass


def _purge_state_after_jobs(key, timeout=900):
    """Purge `key` again once its last job has wound down.

    A job that was still running when its owner's account was deleted writes
    to the working state as it stops, which would bring the entry back.
    """
    deadline = time.time() + timeout
    while time.time() < deadline and any(j.get("state_key") == key for j in _jobs.values()):
        socketio.sleep(0.5)
    socketio.sleep(1.0)  # let the job's last bookkeeping land
    _purge_state(key)


def _evict_stale_state():
    """Drop abandoned anonymous state (and any orphaned upload it points at).

    Logged-in (`user:`) state is kept; so is any state tied to a live/queued job.
    """
    now = time.time()
    active = _active_state_keys()
    for key in list(_states.keys()):
        if not key.startswith("anon:") or key in active:
            continue
        if now - _state_last_seen.get(key, 0) <= _ANON_STATE_TTL:
            continue
        _purge_state(key)
    # Finished runs are only kept for replay for a day.
    for key in [k for k, r in _recent_runs.items()
                if now - r.get("finished_ts", 0) > _RECENT_RUN_TTL]:
        _recent_runs.pop(key, None)


def _state_evictor_loop():
    """Background sweeper: prune stale anonymous state every 30 minutes."""
    while True:
        socketio.sleep(1800)
        try:
            _evict_stale_state()
        except Exception as e:
            logger.warning("state evictor failed: %s", e)


def _utcnow():
    """Naive UTC datetime, matching the db.DateTime columns in models.py."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


# ─────────────────────────────────────────────────────────
# Health Check Route
# ─────────────────────────────────────────────────────────
@app.route("/")
def index():
    return jsonify({"status": "ok", "service": "Vortex ML API"})


# ─────────────────────────────────────────────────────────
# Authentication API
# ─────────────────────────────────────────────────────────

@app.route("/api/auth/signup", methods=["POST"])
@limiter.limit("10 per hour", key_func=_client_ip)
def signup():
    data = _json_body()
    email = data.get("email")
    username = data.get("username")
    password = data.get("password")

    if not email or not username or not password:
        return jsonify({"error": "Missing required fields"}), 400
    if not all(isinstance(v, str) for v in (email, username, password)):
        return jsonify({"error": "Email, username and password must be text."}), 400
    email, username = email.strip(), username.strip()
    if len(email) > 120 or not _EMAIL_RE.match(email):
        return jsonify({"error": "Please enter a valid email address."}), 400
    if not (1 <= len(username) <= 80):
        return jsonify({"error": "The username must be between 1 and 80 characters."}), 400
    if not (6 <= len(password) <= 1024):
        return jsonify({"error": "The password must be at least 6 characters."}), 400

    if User.query.filter_by(email=email).first():
        return jsonify({"error": "Email already in use"}), 409
        
    if User.query.filter_by(username=username).first():
        return jsonify({"error": "Username already taken"}), 409

    new_user = User(email=email, username=username)
    new_user.set_password(password)
    
    db.session.add(new_user)
    db.session.commit()

    # A database may hand a deleted account's id to the next one. Make sure
    # nothing that account left in memory is waiting under it.
    _purge_state(f"user:{new_user.id}")

    # Log them in automatically
    _sign_in(new_user)
    
    return jsonify({"message": "User registered successfully", "user": new_user.to_dict()}), 201


@app.route("/api/auth/signin", methods=["POST"])
@limiter.limit("10 per minute; 50 per hour", key_func=_client_ip)
def signin():
    data = _json_body()
    email = data.get("email")
    password = data.get("password")
    if not isinstance(email, str) or not isinstance(password, str):
        return jsonify({"error": "Invalid email or password"}), 401

    user = User.query.filter_by(email=email.strip()).first()
    if user and user.check_password(password):
        _sign_in(user)
        return jsonify({"message": "Signed in successfully", "user": user.to_dict()})
        
    return jsonify({"error": "Invalid email or password"}), 401


@app.route("/api/auth/me", methods=["GET"])
def get_me():
    """Who is signed in. `{"user": null}` for a visitor without an account —
    that is an answer, not an error, so it is a 200 like any other."""
    user_id = session.get("user_id")
    user = db.session.get(User, user_id) if user_id else None
    return jsonify({"user": user.to_dict() if user else None})


@app.route("/api/auth/logout", methods=["POST"])
def logout():
    uid = session.get("user_id")
    user = db.session.get(User, uid) if uid is not None else None
    if user is not None:
        _revoke_sessions(user)
    session.pop("user_id", None)
    session.pop("user_mark", None)
    return jsonify({"message": "Logged out successfully"})


@app.route("/api/auth/survey", methods=["POST"])
def submit_survey():
    user_id = session.get("user_id")
    if not user_id:
        return jsonify({"error": "Not authenticated"}), 401

    data = _json_body()
    is_beginner = data.get("is_beginner")

    if is_beginner is None:
        return jsonify({"error": "Missing survey result"}), 400

    user = User.query.get(user_id)
    if not user:
        return jsonify({"error": "User not found"}), 404

    user.is_beginner = bool(is_beginner)
    db.session.commit()

    return jsonify({"message": "Survey completed successfully", "user": user.to_dict()})


@app.route("/api/auth/beginner", methods=["PATCH"])
def update_beginner_status():
    """Let a signed-in user flip their beginner flag at any time (not only via survey)."""
    user_id = session.get("user_id")
    if not user_id:
        return jsonify({"error": "Not authenticated"}), 401

    data = _json_body()
    is_beginner = data.get("is_beginner")
    if not isinstance(is_beginner, bool):
        return jsonify({"error": "is_beginner must be a boolean"}), 400

    user = User.query.get(user_id)
    if not user:
        return jsonify({"error": "User not found"}), 404

    user.is_beginner = is_beginner
    db.session.commit()
    return jsonify({"user": user.to_dict()})


# ── Your data: a copy of it, and deleting it ──────────────
@app.route("/api/auth/export", methods=["GET"])
@limiter.limit("10 per hour")
def export_account():
    """Everything stored about the signed-in user, as one JSON download."""
    user, err = _require_user()
    if err:
        return err
    # By account, never by address: an address typed into the sign-up form is
    # not proof of owning it, and matching on it handed a stranger's enquiry to
    # whoever registered with their email.
    enquiries = SalesInquiry.query.filter(SalesInquiry.user_id == user.id).all()
    data = {
        "service": "VortexML",
        "exported_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "account": {
            "email": user.email,
            "username": user.username,
            "mode": None if user.is_beginner is None else ("novice" if user.is_beginner else "expert"),
        },
        "projects": [p.to_dict(include_history=True) for p in user.projects],
        "devices": [d.to_dict() for d in user.devices],
        "knowledge_bases": [kb.to_dict(include_docs=True) for kb in user.knowledge_bases],
        "conversations": [c.to_dict(include_messages=True) for c in user.conversations],
        "enquiries": [e.to_dict() for e in enquiries],
        "not_included": (
            "Trained model weights are binary files: download each one with the "
            "Weights button of its project on the Profile page. The documents in a "
            "knowledge base are listed by name; the files themselves are the ones "
            "you uploaded."
        ),
    }
    resp = jsonify(data)
    safe = "".join(ch for ch in user.username if ch.isalnum() or ch in "-_") or "account"
    resp.headers["Content-Disposition"] = f'attachment; filename="vortexml-data-{safe}.json"'
    return resp


@app.route("/api/auth/account", methods=["DELETE"])
@limiter.limit("10 per hour")
def delete_account():
    """Delete the signed-in user's account and everything that belongs to it.

    Asks for the password again: the session cookie alone should not be enough
    to destroy an account.
    """
    user, err = _require_user()
    if err:
        return err
    body = _json_body()
    password = body.get("password")
    if not isinstance(password, str) or not user.check_password(password):
        return jsonify({"error": "That password is not correct."}), 403

    key = f"user:{user.id}"
    # Before anything else: no other copy of a cookie for this account may act
    # while (or after) it is being taken apart.
    _revoke_sessions(user)

    # 1. Work in flight: leave every queue, stop every running job.
    for device_id, q in list(_queues.items()):
        mine = [j for j in q if j.get("state_key") == key]
        for j in mine:
            q.remove(j)
            _delete_job_snapshot(j)
            _emit_job(j, "training_stopped", {"cancelled": True})
        if mine:
            _notify_queue(device_id)
    running = [j for j in _jobs.values() if j.get("state_key") == key]
    for job in running:
        job["stop_requested"] = True
        if job["is_local"]:
            stop_training()
        else:
            node = _nodes.get(job["device_id"])
            if node:
                socketio.emit("node_stop", {"job_id": job["job_id"]}, room=node["sid"])

    # 2. What lives outside the database: remember it now, remove it once the
    #    rows are gone (a weights file is only deleted when no project uses it).
    weight_files = [p.weight_filename for p in user.projects]
    kb_ids = [kb.id for kb in user.knowledge_bases]
    for dev in user.devices:
        node = _nodes.pop(dev.id, None)
        if node:
            _node_sids.pop(node["sid"], None)

    # 3. The rows. Projects, devices, knowledge bases and conversations go with
    #    the user (ORM cascade); enquiries are only linked, so remove them here.
    SalesInquiry.query.filter(SalesInquiry.user_id == user.id).delete(synchronize_session=False)
    db.session.delete(user)
    db.session.commit()

    # 4. The working state (uploaded dataset, last run) and the files on disk.
    _purge_state(key)
    if running:
        socketio.start_background_task(_purge_state_after_jobs, key)
    for filename in weight_files:
        _remove_orphan_weights(filename)
    for kb_id in kb_ids:
        try:
            rag.KBStore(kb_id).destroy()
        except Exception as e:
            print(f"[account] could not remove knowledge base {kb_id} from disk: {e}")

    session.clear()
    return jsonify({"status": "deleted"})


# ─────────────────────────────────────────────────────────
# Dataset API
# ─────────────────────────────────────────────────────────
@app.route("/api/upload", methods=["POST"])
def upload_file():
    if "file" not in request.files:
        return jsonify({"error": "No file provided"}), 400

    file = request.files["file"]
    if file.filename == "":
        return jsonify({"error": "No file selected"}), 400

    allowed = file.filename.lower().endswith((
        ".csv", ".tsv", ".xlsx", ".xls", ".json", ".parquet",
        ".docx", ".html", ".htm",
    ))
    if not allowed:
        return jsonify({"error": "Unsupported file type. Upload a table as CSV, "
                                 "TSV, Excel (.xlsx/.xls), JSON, Parquet, or a "
                                 "Word/HTML file containing a table."}), 400

    try:
        filename, filepath = save_uploaded_file(file)
        try:
            info = analyze_dataset(filepath)
        except Exception:
            # Not a usable table: do not keep it.
            if os.path.exists(filepath):
                os.remove(filepath)
            raise
        st = _get_state()
        _discard_dataset(st)  # the upload this one replaces
        st["dataset_file"] = filename
        st["dataset_path"] = filepath
        st["dataset_info"] = info
        st["demo_key"] = None
        return jsonify({"filename": filename, "info": info})
    except ValueError as e:
        # Unparseable/empty/garbled file — a client error, not a server fault.
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({"error": f"Could not process this file: {e}"}), 400


@app.route("/api/dataset/analyze", methods=["GET"])
def get_dataset_info():
    st = _get_state()
    if st["dataset_info"] is None:
        return jsonify({"error": "No dataset uploaded yet"}), 404
    return jsonify({
        "filename": st["dataset_file"],
        "info": st["dataset_info"],
    })


@app.route("/api/dataset/configure", methods=["POST"])
def configure_dataset():
    data = _json_body()
    if not data:
        return jsonify({"error": "No JSON body"}), 400

    feature_cols = _str_list_field(data, "feature_cols", [])
    target_col = _field(data, "target_col", str)

    if not feature_cols:
        return jsonify({"error": "Select at least one feature column"}), 400
    if not target_col:
        return jsonify({"error": "Select a target column"}), 400

    st = _get_state()
    # Validate the chosen columns exist in the uploaded dataset. Otherwise a bad
    # selection is accepted here and only blows up later inside the training
    # thread when prepare_dataset does df[col] (KeyError), with no clean error
    # surfaced to the user.
    info = st.get("dataset_info")
    if not info:
        return jsonify({"error": "Upload a dataset first"}), 400
    known = {c["name"] for c in info.get("columns", [])}
    missing = [c for c in list(feature_cols) + [target_col] if c not in known]
    if missing:
        return jsonify({"error": f"Unknown column(s) for this dataset: {', '.join(missing)}"}), 400
    if target_col in feature_cols:
        return jsonify({"error": "The target column can't also be a feature column"}), 400

    st["feature_cols"] = feature_cols
    st["target_col"] = target_col

    return jsonify({"status": "ok", "features": feature_cols, "target": target_col})


@app.route("/api/dataset/health", methods=["POST"])
def dataset_health_route():
    """Data-quality warnings for the current dataset.

    Optional body {feature_cols, target_col} reflects the user's live (unsaved)
    column selection so target-aware checks (imbalance, leakage) run before they
    commit. Falls back to the saved selection in state.
    """
    st = _get_state()
    if not st.get("dataset_path"):
        return jsonify({"error": "No dataset uploaded yet"}), 404
    body = _json_body()
    feature_cols = body.get("feature_cols")
    if not isinstance(feature_cols, list):
        feature_cols = st.get("feature_cols") or []
    if not all(isinstance(c, str) for c in feature_cols):
        feature_cols = st.get("feature_cols") or []
    target_col = body.get("target_col")
    if not isinstance(target_col, str):
        target_col = st.get("target_col")
    try:
        result = dataset_health(st["dataset_path"], feature_cols, target_col)
    except Exception as e:
        return _internal_error("dataset_health failed", e,
                               public_msg="Could not analyze this dataset.")
    return jsonify(result)


# ─────────────────────────────────────────────────────────
# Model API
# ─────────────────────────────────────────────────────────
@app.route("/api/architectures", methods=["GET"])
def list_architectures():
    archs = [
        {"key": "mlp", "name": "Multi-Layer Perceptron", "short": "MLP",
         "desc": "Classic feedforward network. Great for general tabular classification and regression.",
         "icon": "🔵", "beginner_friendly": True},
        {"key": "dnn", "name": "Deep Neural Network", "short": "DNN",
         "desc": "Deep feedforward with BatchNorm and Dropout for complex patterns.",
         "icon": "🟣", "beginner_friendly": True},
        {"key": "cnn1d", "name": "1D Convolutional Network", "short": "CNN-1D",
         "desc": "Detects local patterns and sequences in feature columns.",
         "icon": "🟢", "beginner_friendly": False},
        {"key": "rnn", "name": "Recurrent Neural Network", "short": "RNN",
         "desc": "Processes sequential/time-series data with memory.",
         "icon": "🔴", "beginner_friendly": False},
        {"key": "lstm", "name": "Long Short-Term Memory", "short": "LSTM",
         "desc": "Captures long-term dependencies in sequential data.",
         "icon": "🟡", "beginner_friendly": False},
        {"key": "gru", "name": "Gated Recurrent Unit", "short": "GRU",
         "desc": "Efficient alternative to LSTM with fewer parameters.",
         "icon": "🟠", "beginner_friendly": False},
        {"key": "autoencoder", "name": "Autoencoder", "short": "AE",
         "desc": "Learns compressed feature representations. Good for anomaly detection.",
         "icon": "🔷", "beginner_friendly": False},
        {"key": "resnet", "name": "Residual Network", "short": "ResNet",
         "desc": "Skip connections allow very deep networks without vanishing gradients.",
         "icon": "⬛", "beginner_friendly": False},
        {"key": "transformer", "name": "Transformer", "short": "TF",
         "desc": "Attention-based architecture for learning feature relationships.",
         "icon": "💎", "beginner_friendly": False},
        {"key": "wide_deep", "name": "Wide & Deep Network", "short": "W&D",
         "desc": "Combines memorization (wide) with generalization (deep).",
         "icon": "🌐", "beginner_friendly": True},
    ]
    return jsonify(archs)


@app.route("/api/model/configure", methods=["POST"])
def configure_model():
    data = _json_body()
    if not data:
        return jsonify({"error": "No JSON body"}), 400

    arch_type = data.get("arch_type")
    layer_sizes = data.get("layer_sizes", [64])
    epochs = data.get("epochs", 50)
    lr = data.get("lr", 0.001)
    batch_size = data.get("batch_size", 32)
    optimizer = data.get("optimizer", "adam")
    activation = data.get("activation", "relu")
    # Becomes part of the weights file name, so it must be text of a sane length
    # (a null or a 300-character name used to fail the run after its last epoch).
    project_name = data.get("project_name", "VortexProject")
    if project_name is None or project_name == "":
        project_name = "VortexProject"
    if not isinstance(project_name, str) or len(project_name.strip()) > 80:
        return jsonify({"error": "The project name must be text of at most 80 characters."}), 400
    project_name = project_name.strip() or "VortexProject"

    # Early stopping
    early_stopping = data.get("early_stopping", {})
    if not isinstance(early_stopping, dict):
        early_stopping = {}

    for name, value in (("arch_type", arch_type), ("optimizer", optimizer), ("activation", activation)):
        if not isinstance(value, str):
            return jsonify({"error": f"{name} must be text."}), 400
    if arch_type not in MODEL_REGISTRY:
        return jsonify({"error": f"Unknown architecture: {arch_type}"}), 400

    # Validate the hyperparameters before they reach the training loop. Without
    # this, invalid values (e.g. epochs<=0, negative lr, non-positive layer
    # widths, batch_size<=0) crash the background training thread with a cryptic
    # error instead of returning a clean 400. The epochs/lr inputs in the UI are
    # free number fields, so a negative value is reachable from the browser.
    if not isinstance(layer_sizes, list) or not (1 <= len(layer_sizes) <= 16):
        return jsonify({"error": "layer_sizes must be a list of 1–16 layer widths"}), 400
    try:
        layer_sizes = [int(n) for n in layer_sizes]
    except (TypeError, ValueError):
        return jsonify({"error": "layer_sizes must contain whole numbers"}), 400
    if any(n < 1 or n > 8192 for n in layer_sizes):
        return jsonify({"error": "each layer width must be between 1 and 8192"}), 400
    # Weights grow with the product of neighbouring widths. Sixteen layers of
    # 8192 would ask this machine for tens of gigabytes; stop well short of that.
    if sum(a * b for a, b in zip(layer_sizes, layer_sizes[1:])) > _MAX_LAYER_PRODUCT:
        return jsonify({"error": "That network is too large for this server. "
                                 "Use fewer or narrower layers."}), 400
    try:
        epochs = int(epochs)
    except (TypeError, ValueError):
        return jsonify({"error": "epochs must be a whole number"}), 400
    if not (1 <= epochs <= 100000):
        return jsonify({"error": "epochs must be between 1 and 100000"}), 400
    try:
        lr = float(lr)
    except (TypeError, ValueError):
        return jsonify({"error": "lr must be a number"}), 400
    if not (0 < lr <= 10):
        return jsonify({"error": "lr must be greater than 0 and at most 10"}), 400
    try:
        batch_size = int(batch_size)
    except (TypeError, ValueError):
        return jsonify({"error": "batch_size must be a whole number"}), 400
    if not (1 <= batch_size <= 100000):
        return jsonify({"error": "batch_size must be between 1 and 100000"}), 400
    if optimizer not in VALID_OPTIMIZERS:
        return jsonify({"error": f"Unknown optimizer: {optimizer}"}), 400
    if activation not in VALID_ACTIVATIONS:
        return jsonify({"error": f"Unknown activation: {activation}"}), 400

    st = _get_state()
    st["project_name"] = project_name
    st["model_config"] = {
        "arch_type": arch_type,
        "layer_sizes": layer_sizes,
        "epochs": epochs,
        "lr": lr,
        "batch_size": batch_size,
        "optimizer": optimizer,
        "activation": activation,
        "project_name": project_name,
        "early_stopping": early_stopping,
    }

    return jsonify({"status": "ok", "config": st["model_config"]})


# ─────────────────────────────────────────────────────────
# Training API
# ─────────────────────────────────────────────────────────
@app.route("/api/training/start", methods=["POST"])
def start_training():
    """Kick off a training run on the chosen device.

    Body: {"device_id": <int|null>, "socket_id": <str>}.
    A null/absent device_id defaults to the shared M4. When the device is the
    shared M4 the run happens here; when it's a personal node the job is
    dispatched to that node's agent and its updates are relayed back.
    """
    st = _get_state()
    if not st["dataset_path"]:
        return jsonify({"error": "No dataset uploaded"}), 400
    if not st["feature_cols"] or not st["target_col"]:
        return jsonify({"error": "Dataset not configured (features/target)"}), 400
    if not st["model_config"]:
        return jsonify({"error": "Model not configured"}), 400

    body = _json_body()
    device_id = _id_field(body, "device_id")
    socket_id = _field(body, "socket_id", str)

    # Resolve the target device (a null device_id means the shared M4).
    if device_id is None:
        device = Device.query.filter_by(is_shared=True).first()
    else:
        device = db.session.get(Device, device_id)
    if device is None:
        return jsonify({"error": "Device not found"}), 404

    # A personal node is only usable by the account it's linked to.
    owner_user_id = session.get("user_id")
    if not device.is_shared and device.user_id != owner_user_id:
        return jsonify({"error": "That device is not linked to your account"}), 403
    if device.is_shared and st["model_config"].get("epochs", 0) > _SHARED_MAX_EPOCHS:
        return jsonify({"error": f"A run on the shared device can have at most "
                                 f"{_SHARED_MAX_EPOCHS:,} epochs, and stops after "
                                 f"{_SHARED_MAX_RUN_SECONDS // 60} minutes. Lower the "
                                 f"epochs (early stopping helps), or train on your "
                                 f"own device."}), 400

    # Snapshot everything this run needs out of the per-user state, so the
    # background task, the queue, and socket relays don't depend on state
    # another request might mutate (or clean up) while it runs/waits.
    state_key = _state_key()

    # Fair use: a caller holds a few runs at a time, and a queue has an end.
    # (Each queued run also keeps a private copy of its dataset on disk.)
    mine = [j for j in _jobs.values() if j.get("state_key") == state_key]
    mine += [j for q in _queues.values() for j in q if j.get("state_key") == state_key]
    if len(mine) >= _MAX_ACTIVE_JOBS:
        return jsonify({"error": f"You already have {len(mine)} runs training or waiting. "
                                 "Let one finish, or cancel it, before starting another."}), 429
    if len(_queues.get(device.id) or []) >= _MAX_QUEUE_LENGTH:
        return jsonify({"error": "The queue for this device is full right now. "
                                 "Please try again in a little while."}), 429
    config = st["model_config"]
    ds_path = st["dataset_path"]
    job_id = uuid.uuid4().hex[:12]
    room = f"job:{job_id}"

    # Put the requesting browser into the job room *before* training starts so
    # it cannot miss the first epochs (or queued→running transition).
    _join_job_room(socket_id, room)

    job = {
        "job_id": job_id,
        "device_id": device.id,
        "is_local": device.is_shared,
        "owner_user_id": owner_user_id,
        "state_key": state_key,
        "dataset_path": ds_path,
        "feature_cols": st["feature_cols"],
        "target_col": st["target_col"],
        "dataset_file": st["dataset_file"],
        "project_name": config.get("project_name", "VortexProject"),
        "config": config,
        "room": room,
        "epoch": 0,
        "total_epochs": config.get("epochs", 50),
        "eta_seconds": None,
        "queued_at": _utcnow().isoformat() + "Z",
        "started_at": None,
        "attempts": 0,
        "device_name": device.nickname,
        "demo_key": st.get("demo_key"),
        # Replay buffer: everything a browser needs to redraw this run when it
        # (re)attaches later — see `_emit_job` / `_job_snapshot`.
        "info": None,
        "history": [],
        "stats": deque(maxlen=60),
    }

    # The device is occupied (running or has a queue) → enqueue behind it.
    # Remote jobs and queued jobs get a private dataset copy so neither a
    # finishing run's cleanup nor a new upload can pull the data out from under
    # them; immediate local runs read the live file (cleaned when they finish).
    busy = bool(_device_busy.get(device.id)) or bool(_queues.get(device.id))
    if busy or not device.is_shared:
        job["dataset_path"] = _snapshot_dataset(job_id, ds_path)

    if busy:
        _queues[device.id].append(job)
        view = _job_view(job)
        return jsonify({"status": "queued", "job_id": job_id,
                        "position": view["position"], "ahead": view["ahead"],
                        "job": view, "device": device.to_dict()})

    if device.is_shared:
        # Returns immediately; dataset prep + training run in the background and
        # stream `training_info` / `training_update` over the job's socket room.
        try:
            _start_local_job(job)
        except Exception as e:
            return _internal_error("failed to start local training", e,
                                   public_msg="Could not start training.")
        st["training_thread"] = True
        return jsonify({"status": "started", "job_id": job_id, "mode": "local",
                        "job": _job_view(job), "device": device.to_dict()})

    # ── Remote training on the user's own node ──
    node = _nodes.get(device.id)
    if not node:
        _delete_job_snapshot(job)
        return jsonify({"error": f"'{device.nickname}' is offline. Start its node agent and try again."}), 409
    try:
        _start_remote_job(job, node["sid"])
    except Exception as e:
        _delete_job_snapshot(job)
        return jsonify({"error": f"Could not read dataset: {e}"}), 500
    return jsonify({"status": "started", "job_id": job_id, "mode": "remote",
                    "job": _job_view(job), "device": device.to_dict()})


@app.route("/api/training/stop", methods=["POST"])
def stop_training_route():
    body = _json_body()
    job_id = body.get("job_id")
    if not isinstance(job_id, str):
        job_id = None
    key = _peek_state_key()
    job = _jobs.get(job_id) if job_id else None
    # A run can only be stopped by whoever started it — otherwise anyone could
    # kill the job currently occupying the shared device.
    if job is not None and job.get("state_key") != key:
        return jsonify({"error": "Not your job"}), 403
    # If the caller didn't say which job, and they have exactly one running,
    # stop that.
    if job is None and not job_id:
        mine = [j for j in _jobs.values() if key and j.get("state_key") == key]
        if len(mine) == 1:
            job = mine[0]

    if job is None:
        return jsonify({"status": "stopped"})

    # Remembered on the job as well as signalled to the engine: the engine
    # clears its stop flag when its loop starts, so a stop that lands while the
    # dataset is still being prepared would otherwise be lost.
    job["stop_requested"] = True
    if job["is_local"]:
        stop_training()
    else:
        node = _nodes.get(job["device_id"])
        if node:
            socketio.emit("node_stop", {"job_id": job["job_id"]}, room=node["sid"])
    return jsonify({"status": "stopping"})


@app.route("/api/training/queue", methods=["GET"])
def list_queue():
    """The caller's running + queued jobs (across all their devices)."""
    return jsonify({"jobs": _caller_jobs(_peek_state_key())})


@app.route("/api/training/active", methods=["GET"])
def training_active():
    """Everything a browser needs to know about the caller's training activity.

    Runs live on the server, not in the tab that started them, so any browser
    signed in to the same account (or the same anonymous session) can ask what
    is going on: `jobs` are the running + queued runs, `last_run` is the most
    recent one that finished (so "it completed while you were away" can be
    shown). Cheap enough to poll.
    """
    key = _peek_state_key()
    run = _recent_runs.get(key) if key else None
    return jsonify({
        "jobs": _caller_jobs(key),
        "last_run": _run_view(run) if run else None,
    })


@app.route("/api/training/jobs/<job_id>/attach", methods=["POST"])
def attach_job(job_id):
    """(Re)attach a browser to one of the caller's runs.

    Body: {"socket_id": <str>} (optional). Joins that socket to the run's room
    so live events flow to it, and returns a snapshot — the model info, every
    epoch so far and the recent hardware samples — so the page can redraw the
    run exactly as if it had been watching from the start. Also serves the
    caller's last finished run (snapshot only; there is nothing left to stream).
    """
    key = _peek_state_key()
    body = _json_body()
    job = _find_job(job_id)
    if job is not None and key and job.get("state_key") == key:
        # Join first, snapshot second: nothing yields in between, so the
        # snapshot and the live stream can't have a gap (the client drops any
        # epoch it already has).
        _join_job_room(body.get("socket_id"), job["room"])
        return jsonify(_job_snapshot(job))
    run = _recent_runs.get(key) if key else None
    if run and run["job_id"] == job_id:
        return jsonify(_run_snapshot(run))
    # Same answer for "doesn't exist" and "not yours" — don't confirm job ids.
    return jsonify({"error": "Run not found"}), 404


@app.route("/api/training/queue/<job_id>", methods=["DELETE"])
def cancel_queued(job_id):
    """Remove a job that is still waiting in a device queue (not yet running)."""
    key = _peek_state_key()
    for device_id, q in _queues.items():
        for i, j in enumerate(q):
            if j["job_id"] == job_id:
                if j.get("state_key") != key:
                    return jsonify({"error": "Not your job"}), 403
                q.pop(i)
                _delete_job_snapshot(j)
                _emit_job(j, "training_stopped", {"cancelled": True})
                _notify_queue(device_id)
                return jsonify({"status": "cancelled"})
    return jsonify({"error": "Queued job not found (it may have already started)"}), 404


@app.route("/api/state/reset", methods=["POST"])
def reset_state():
    """
    Clear in-memory app state. Accepts JSON body {"scope": "dataset"|"model"|"all"}.
    Default scope is "all". Resetting the dataset also deletes the uploaded file
    (unless a run is still training on it; that run deletes it when it ends).
    """
    data = _json_body()
    scope = data.get("scope", "all")
    if scope not in ("dataset", "model", "all"):
        return jsonify({"error": "scope must be one of: dataset, model, all"}), 400

    st = _get_state()
    if scope in ("dataset", "all"):
        _discard_dataset(st)
        st["dataset_file"] = None
        st["dataset_path"] = None
        st["dataset_info"] = None
        st["feature_cols"] = []
        st["target_col"] = None
        st["demo_key"] = None

    if scope in ("model", "all"):
        st["model_config"] = None
        st["project_name"] = "VortexProject"
        st["last_weights_file"] = None

    return jsonify({"status": "ok", "scope": scope})


@app.route("/api/state", methods=["GET"])
def get_state():
    """Return current app state for page resumption."""
    st = _get_state()
    return jsonify({
        "has_dataset": st["dataset_path"] is not None,
        "dataset_file": st["dataset_file"],
        "has_features": len(st["feature_cols"]) > 0,
        "feature_cols": st["feature_cols"],
        "target_col": st["target_col"],
        "has_model": st["model_config"] is not None,
        "model_config": st["model_config"],
        "last_weights_file": st["last_weights_file"],
    })


# ─────────────────────────────────────────────────────────
# Weights API
# ─────────────────────────────────────────────────────────
@app.route("/api/weights/download", methods=["GET"])
def download_weights_redirect():
    """Redirect to the named download URL."""
    filename = _get_state().get("last_weights_file")
    if not filename:
        return jsonify({"error": "No weights file available"}), 404
    return jsonify({"redirect": f"/api/weights/file/{filename}", "filename": filename})


@app.route("/api/weights/file/<filename>", methods=["GET"])
def download_weights_file(filename):
    """Download a weights file — only the caller's own (their current run, or a
    project they own). Prevents downloading arbitrary files by guessed name."""
    filename = os.path.basename(filename)  # never trust the path component
    if not filename.endswith(".pt"):
        return jsonify({"error": "Invalid filename"}), 400

    # Authorize: the caller's current weights, or a project they own.
    owned = _get_state().get("last_weights_file") == filename
    if not owned:
        uid = session.get("user_id")
        if uid is not None:
            owned = Project.query.filter_by(user_id=uid, weight_filename=filename).first() is not None
    if not owned:
        return jsonify({"error": "Weights file not found"}), 404

    filepath = os.path.join(WEIGHTS_DIR, filename)
    if not os.path.exists(filepath):
        return jsonify({"error": "Weights file not found on disk"}), 404

    # Stream from disk rather than buffering the whole file in memory — a large
    # weights file would otherwise double peak memory and stall the event loop.
    return send_file(filepath, mimetype="application/octet-stream",
                     as_attachment=True, download_name=filename)


@app.route("/api/weights/upload", methods=["POST"])
def upload_weights():
    """Upload a .pt weights file and parse its filename to extract architecture config."""
    if "file" not in request.files:
        return jsonify({"error": "No file provided"}), 400

    file = request.files["file"]
    if file.filename == "" or not file.filename.endswith(".pt"):
        return jsonify({"error": "Only .pt weight files are supported"}), 400

    # Strip any path component so the upload can't be written outside WEIGHTS_DIR.
    safe = secure_filename(file.filename)
    if not safe.endswith(".pt"):
        return jsonify({"error": "Invalid weights filename"}), 400

    try:
        # The name describes the network: read it before anything is written,
        # so a file we cannot use is never stored.
        config = parse_weight_filename(safe)
        if config["arch_type"] not in MODEL_REGISTRY:
            return jsonify({"error": f"Unknown architecture in weights: {config['arch_type']}"}), 400

        # Stored under a name of its own. The weights folder is shared by every
        # account, and the uploaded name is the caller's choice: saving under it
        # let anyone overwrite another person's trained model.
        safe = _unique_weight_name(safe)
        file.save(os.path.join(WEIGHTS_DIR, safe))

        # Store in state
        st = _get_state()
        st["last_weights_file"] = safe
        st["project_name"] = config.get("project_name", "VortexProject")
        st["model_config"] = config

        return jsonify({
            "status": "ok",
            "filename": safe,
            "config": config,
        })
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({"error": f"Failed to parse weights: {str(e)}"}), 500


# ─────────────────────────────────────────────────────────
# Demo datasets + "try the model you just trained"
# ─────────────────────────────────────────────────────────
@app.route("/api/demo/datasets", methods=["GET"])
def demo_datasets():
    """The bundled sample datasets, each with a real preview and a preset
    model configuration (see demo_data.py)."""
    return jsonify({"datasets": demo_data.list_demos()})


@app.route("/api/demo/datasets/<key>/download", methods=["GET"])
def demo_dataset_download(key):
    """Download a sample dataset as CSV (the tutorial hands this to learners)."""
    entry = demo_data.get_demo(key)
    path = demo_data.demo_path(key)
    if not entry or not path:
        return jsonify({"error": "Unknown sample dataset"}), 404
    return send_file(path, mimetype="text/csv", as_attachment=True,
                     download_name=entry["file"])


@app.route("/api/demo/load", methods=["POST"])
@limiter.limit("30 per minute")
def demo_load():
    """Load a sample dataset into the caller's working state.

    Body: {"key": <dataset key>, "configure": <bool, default true>}.
    With `configure` the feature/target columns and a preset model are filled
    in too, so the very next call can be /api/training/start. Without it only
    the dataset is loaded — exactly as if the visitor had uploaded the file —
    and they pick the columns and build the model themselves.
    """
    body = _json_body()
    key = _field(body, "key", str)
    entry = demo_data.get_demo(key)
    src = demo_data.demo_path(key)
    if not entry or not src:
        return jsonify({"error": "Unknown sample dataset"}), 404

    st = _get_state()
    # Each visitor trains on a private copy: a finished run deletes its dataset,
    # and that must never be the bundled original.
    dst = os.path.join(UPLOAD_DIR, f"demo_{key}_{uuid.uuid4().hex[:10]}.csv")
    try:
        shutil.copy(src, dst)
        info = analyze_dataset(dst)
    except Exception as e:
        return _internal_error("demo dataset load failed", e,
                               public_msg="Could not load that sample dataset.")

    # Drop the dataset this one replaces, unless a run is still reading it.
    _discard_dataset(st)

    st["dataset_file"] = entry["file"]
    st["dataset_path"] = dst
    st["dataset_info"] = info
    st["demo_key"] = key
    configure = body.get("configure", True) is not False
    if configure:
        st["feature_cols"] = [c["name"] for c in info["columns"]
                              if c["name"] != entry["target"]]
        st["target_col"] = entry["target"]
        st["model_config"] = dict(entry["config"])
        st["project_name"] = entry["config"]["project_name"]
    else:
        st["feature_cols"] = []
        st["target_col"] = None

    return jsonify({
        "status": "ok",
        "filename": entry["file"],
        "info": info,
        "configured": configure,
        "feature_cols": st["feature_cols"],
        "target_col": st["target_col"],
        "config": st["model_config"] if configure else None,
    })


def _last_run_model(key):
    """(run, preprocess, weights_path) for the caller's last completed run, or
    (None, None, None) when there is nothing usable to predict with."""
    run = _recent_runs.get(key) if key else None
    if not run or run["status"] != "complete":
        return None, None, None
    filename = os.path.basename((run.get("final") or {}).get("weight_filename") or "")
    if not filename:
        return None, None, None
    weights_path = os.path.join(WEIGHTS_DIR, filename)
    pp = load_preprocess(weights_path)
    if pp is None or not os.path.exists(weights_path):
        return None, None, None
    return run, pp, weights_path


@app.route("/api/training/last-run/inference", methods=["GET"])
def last_run_inference():
    """Describe the inputs of the model the caller just trained.

    Works without an account (the run is found through the session), which is
    what lets a visitor try their freshly trained demo model. When that run
    used a sample dataset, real rows from it are included as ready-made
    examples — each with the true answer, so a prediction can be checked.
    """
    run, pp, _ = _last_run_model(_peek_state_key())
    if run is None:
        return jsonify({"ready": False})
    return jsonify({
        "ready": True,
        "job_id": run["job_id"],
        "project_name": run.get("project_name"),
        "task_type": pp["task_type"],
        "target_col": pp.get("target_col"),
        "target_classes": pp.get("target_classes"),
        "fields": _inference_fields(pp),
        "examples": demo_data.examples(run["demo_key"], n=12) if run.get("demo_key") else [],
    })


@app.route("/api/training/last-run/predict", methods=["POST"])
@limiter.limit("120 per minute")
def last_run_predict():
    """Run the caller's last trained model on {"rows": [{col: value}, ...]}."""
    run, pp, weights_path = _last_run_model(_peek_state_key())
    if run is None:
        return jsonify({"error": "No trained model to predict with yet — "
                                 "finish a training run first."}), 409
    body = _json_body()
    rows = body.get("rows") or []
    if isinstance(rows, dict):
        rows = [rows]
    if not rows or not all(isinstance(r, dict) for r in rows):
        return jsonify({"error": "No input rows provided"}), 400
    if len(rows) > 200:
        return jsonify({"error": "Too many rows (max 200 per request)"}), 400

    cfg = run["config"]
    try:
        X = apply_preprocess(pp, rows)
        model = load_weights_for_inference(
            weights_path, cfg["arch_type"], cfg["layer_sizes"],
            pp["input_dim"], pp["output_dim"],
            activation=cfg.get("activation", "relu"),
        )
        t0 = time.time()
        out = predict(model, X, pp["task_type"])
        elapsed = time.time() - t0
    except Exception as e:
        return _internal_error("last-run inference failed", e,
                               public_msg="Prediction failed — check the input values and try again.")

    from training_engine import format_predictions, evaluate_predictions
    predictions = format_predictions(pp, out)
    return jsonify({
        "task_type": pp["task_type"],
        "target_col": pp.get("target_col"),
        "count": len(predictions),
        "predictions": predictions,
        "evaluation": evaluate_predictions(pp, rows, predictions),
        "inference_ms": round(elapsed * 1000, 2),
    })


# ─────────────────────────────────────────────────────────
# Sales / enterprise enquiries
# ─────────────────────────────────────────────────────────
@app.route("/api/sales/contact", methods=["POST"])
@limiter.limit("5 per hour")
def sales_contact():
    """Store an enterprise enquiry so the team can follow up.

    Open to signed-out visitors too (the form asks for an email). Nothing is
    sent anywhere from here — enquiries land in the `sales_inquiries` table.
    """
    body = _json_body()
    def text(key, limit):
        value = body.get(key)
        return value.strip()[:limit] if isinstance(value, str) else ""

    name = text("name", 120)
    email = text("email", 200)
    company = text("company", 160)
    message = text("message", 4000)
    interest = text("interest", 60)

    if not name:
        return jsonify({"error": "Please tell us your name."}), 400
    if not _EMAIL_RE.match(email):
        return jsonify({"error": "Please enter a valid email address."}), 400
    if len(message) < 10:
        return jsonify({"error": "Tell us a little about what you need "
                                 "(at least a sentence)."}), 400

    inquiry = SalesInquiry(
        user_id=session.get("user_id"),
        name=name, email=email, company=company or None,
        interest=interest or None, message=message,
    )
    db.session.add(inquiry)
    db.session.commit()
    logger.info("[sales] new enquiry #%s from %s", inquiry.id, email)
    return jsonify({"status": "received", "id": inquiry.id}), 201


# ─────────────────────────────────────────────────────────
# Projects API (logged-in user only)
# ─────────────────────────────────────────────────────────
def _require_user():
    """Return the current logged-in User or (None, error response)."""
    user_id = session.get("user_id")
    if not user_id:
        return None, (jsonify({"error": "Not authenticated"}), 401)
    user = db.session.get(User, user_id)
    if not user:
        session.pop("user_id", None)
        session.pop("user_mark", None)
        return None, (jsonify({"error": "User not found"}), 404)
    return user, None


@app.route("/api/projects", methods=["GET"])
def list_projects():
    user, err = _require_user()
    if err:
        return err
    projs = (Project.query
             .filter_by(user_id=user.id)
             .order_by(Project.created_at.desc())
             .all())
    return jsonify({"projects": [p.to_dict() for p in projs]})


@app.route("/api/projects/compare", methods=["POST"])
def compare_projects():
    """Return full configs + per-epoch histories for several of the user's
    projects in one request, for the leaderboard's overlaid curves."""
    user, err = _require_user()
    if err:
        return err
    body = _json_body()
    raw_ids = _field(body, "ids", list, [])
    ids = [i for i in raw_ids
           if isinstance(i, int) and not isinstance(i, bool) and 1 <= i <= _MAX_DB_ID]
    ids = ids[:8]  # cap overlay
    if not ids:
        return jsonify({"projects": []})
    projs = (Project.query
             .filter(Project.user_id == user.id, Project.id.in_(ids))
             .all())
    return jsonify({"projects": [p.to_dict(include_history=True) for p in projs]})


@app.route("/api/projects/<int:project_id>", methods=["GET"])
def get_project(project_id):
    user, err = _require_user()
    if err:
        return err
    proj = Project.query.filter_by(id=project_id, user_id=user.id).first()
    if not proj:
        return jsonify({"error": "Project not found"}), 404
    return jsonify({"project": proj.to_dict(include_history=True)})


@app.route("/api/projects/<int:project_id>", methods=["DELETE"])
def delete_project(project_id):
    user, err = _require_user()
    if err:
        return err
    proj = Project.query.filter_by(id=project_id, user_id=user.id).first()
    if not proj:
        return jsonify({"error": "Project not found"}), 404

    # Remove the weight file if no other project references it.
    filename = proj.weight_filename
    db.session.delete(proj)
    db.session.commit()

    still_referenced = Project.query.filter_by(weight_filename=filename).first()
    if not still_referenced:
        filepath = os.path.join(WEIGHTS_DIR, filename)
        for p in (filepath, filepath[:-3] + ".preprocess.json" if filepath.endswith(".pt") else None):
            if p and os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass  # ignore disk errors — record is gone, file can be cleaned later

    return jsonify({"status": "deleted"})


@app.route("/api/projects/<int:project_id>/load", methods=["POST"])
def load_project(project_id):
    """Restore a project's config + weights as the current in-memory state."""
    user, err = _require_user()
    if err:
        return err
    proj = Project.query.filter_by(id=project_id, user_id=user.id).first()
    if not proj:
        return jsonify({"error": "Project not found"}), 404

    cfg = {
        "arch_type": proj.arch_type,
        "layer_sizes": _json.loads(proj.layer_sizes),
        "epochs": proj.epochs,
        "lr": proj.lr,
        "batch_size": proj.batch_size,
        "optimizer": proj.optimizer,
        "activation": proj.activation,
        "project_name": proj.name,
        "early_stopping": _json.loads(proj.early_stopping) if proj.early_stopping else {},
    }
    st = _get_state()
    st["model_config"] = cfg
    st["project_name"] = proj.name
    st["last_weights_file"] = proj.weight_filename

    return jsonify({"status": "ok", "config": cfg, "weight_filename": proj.weight_filename})


# ─────────────────────────────────────────────────────────
# Inference — run a saved model on new rows
# ─────────────────────────────────────────────────────────
def _project_preprocess(proj):
    """Load a project's preprocessing sidecar, or None if it predates this feature."""
    return load_preprocess(os.path.join(WEIGHTS_DIR, proj.weight_filename))


def _inference_fields(pp):
    """The input form a saved model expects, derived from its preprocessing."""
    fields = []
    for col in pp["feature_cols"]:
        meta = pp["features"].get(col, {"kind": "numeric"})
        field = {"name": col, "kind": meta.get("kind", "numeric")}
        if meta.get("kind") == "categorical":
            field["options"] = [c for c in meta.get("classes", []) if c != "__MISSING__"]
        fields.append(field)
    return fields


def _inference_resource(elapsed, n_rows):
    """Resource-consumption summary for a forward pass: timing, throughput, and a
    one-shot hardware snapshot (sampled off the event loop so it doesn't stall)."""
    try:
        snap = _run_blocking(sample_stats) or {}
    except Exception:
        snap = {}
    return {
        "inference_ms": round(elapsed * 1000, 1),
        "rows_per_sec": round(n_rows / elapsed, 1) if elapsed > 0 else None,
        "stats": snap,
    }


@app.route("/api/projects/<int:project_id>/inference", methods=["GET"])
def inference_schema(project_id):
    """Describe the inputs a saved model expects, so the UI can build a form."""
    user, err = _require_user()
    if err:
        return err
    proj = Project.query.filter_by(id=project_id, user_id=user.id).first()
    if not proj:
        return jsonify({"error": "Project not found"}), 404

    pp = _project_preprocess(proj)
    weights_exist = os.path.exists(os.path.join(WEIGHTS_DIR, proj.weight_filename))
    if pp is None or not weights_exist:
        return jsonify({
            "ready": False,
            "reason": ("This model was trained before prediction support was added — "
                       "retrain it to enable predictions."
                       if weights_exist else "Weights file is missing on the server."),
            "task_type": proj.task_type,
        })

    return jsonify({
        "ready": True,
        "task_type": pp["task_type"],
        "target_col": pp.get("target_col"),
        "target_classes": pp.get("target_classes"),
        "fields": _inference_fields(pp),
    })


@app.route("/api/projects/<int:project_id>/predict", methods=["POST"])
def predict_project(project_id):
    """Run the saved model on submitted rows.

    Accepts either JSON {"rows": [{col: value, ...}, ...]} or a multipart CSV
    upload (field name 'file'). Returns one prediction per row.
    """
    user, err = _require_user()
    if err:
        return err
    proj = Project.query.filter_by(id=project_id, user_id=user.id).first()
    if not proj:
        return jsonify({"error": "Project not found"}), 404

    pp = _project_preprocess(proj)
    weights_path = os.path.join(WEIGHTS_DIR, proj.weight_filename)
    if pp is None or not os.path.exists(weights_path):
        return jsonify({"error": "This model can't be used for prediction "
                                 "(missing weights or preprocessing). Retrain it."}), 409

    # device_id / socket_id may arrive as JSON (rows body) or multipart form fields.
    device_id = request.form.get("device_id", type=int) if request.form else None
    socket_id = request.form.get("socket_id") if request.form else None

    # Collect input rows from a CSV upload or a JSON body.
    rows = []
    if "file" in request.files and request.files["file"].filename:
        f = request.files["file"]
        if not f.filename.lower().endswith((".csv", ".xlsx", ".xls")):
            return jsonify({"error": "Only CSV/Excel files are supported"}), 400
        try:
            upload_limits.check_file_size(upload_limits.stream_size(f),
                                          upload_limits.MAX_PREDICT_FILE_BYTES)
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        try:
            import pandas as pd
            if f.filename.lower().endswith(".csv"):
                # Match the dataset pipeline's robust read: many real-world CSVs
                # (Excel exports) are Windows-1252/Latin-1, not UTF-8, so a strict
                # read would 400 on a file that trained fine. Latin-1 maps all 256
                # byte values and never fails to decode.
                # One row past the limit is enough to know it is too many.
                data = f.read()
                try:
                    df = pd.read_csv(io.BytesIO(data), nrows=_MAX_PREDICT_ROWS + 1)
                except UnicodeDecodeError:
                    df = pd.read_csv(io.BytesIO(data), encoding="latin-1", nrows=_MAX_PREDICT_ROWS + 1)
            else:
                data = f.read()
                upload_limits.check_zip_container(data, f.filename)
                df = pd.read_excel(io.BytesIO(data), engine="openpyxl", nrows=_MAX_PREDICT_ROWS + 1)
            rows = df.to_dict(orient="records")
        except Exception as e:
            return jsonify({"error": f"Could not read file: {e}"}), 400
    else:
        body = _json_body()
        rows = body.get("rows") or []
        if isinstance(rows, dict):
            rows = [rows]
        device_id = body.get("device_id")
        socket_id = body.get("socket_id")

    if not rows:
        return jsonify({"error": "No input rows provided"}), 400
    if len(rows) > _MAX_PREDICT_ROWS:
        return jsonify({"error": f"Too many rows (max {_MAX_PREDICT_ROWS} per request)"}), 400

    # Which device runs the forward pass? None / shared → here; a personal node
    # → ship the model + rows to that node and relay the result back.
    device, derr = _resolve_rag_device(device_id, user.id)
    if derr:
        return derr

    if device is not None and not device.is_shared:
        node = _nodes.get(device.id)
        if not node:
            return jsonify({"error": f"'{device.nickname}' is offline. Start its node agent and try again."}), 409
        try:
            with open(weights_path, "rb") as wf:
                weights_b64 = base64.b64encode(wf.read()).decode()
        except Exception as e:
            return jsonify({"error": f"Could not read weights: {e}"}), 500
        job_id = uuid.uuid4().hex[:12]
        room = f"predict:{job_id}"
        _join_job_room(socket_id, room)
        _predict_jobs[job_id] = {"device": device.nickname, "room": room, "device_id": device.id}
        # Rows from a CSV upload can carry numpy scalars (np.int64, np.bool_) that
        # the socket's JSON encoder can't serialize — coerce to plain Python first.
        rows_payload = _json.loads(_json.dumps(
            rows, default=lambda o: o.item() if hasattr(o, "item") else None))
        socketio.emit("node_predict", {
            "job_id": job_id,
            "weights_b64": weights_b64,
            "arch_type": proj.arch_type,
            "layer_sizes": _json.loads(proj.layer_sizes),
            "activation": proj.activation,
            "preprocess": pp,
            "rows": rows_payload,
        }, room=node["sid"])
        return jsonify({"status": "predicting", "mode": "remote",
                        "job_id": job_id, "room": room, "device": device.nickname,
                        "count": len(rows)})

    # ── Local: run the forward pass here on the shared device ──
    try:
        X = apply_preprocess(pp, rows)
        model = load_weights_for_inference(
            weights_path, proj.arch_type, _json.loads(proj.layer_sizes),
            pp["input_dim"], pp["output_dim"], activation=proj.activation,
        )
        t0 = time.time()
        out = predict(model, X, pp["task_type"])
        elapsed = time.time() - t0
    except Exception as e:
        return _internal_error("inference failed", e,
                               public_msg="Prediction failed — check the input rows and try again.")

    from training_engine import format_predictions, evaluate_predictions
    predictions = format_predictions(pp, out)
    # If the caller supplied the true target alongside the features (e.g. a
    # labelled CSV), evaluate the model against it on the spot.
    evaluation = evaluate_predictions(pp, rows, predictions)

    return jsonify({
        "task_type": pp["task_type"],
        "target_col": pp.get("target_col"),
        "count": len(predictions),
        "predictions": predictions,
        "evaluation": evaluation,
        "device": device.nickname if device else "Shared device",
        "resource": _inference_resource(elapsed, len(rows)),
    })


@app.route("/api/projects/<int:project_id>/export", methods=["GET"])
def export_project(project_id):
    """Download a trained model as ONNX or TorchScript for use outside VortexML."""
    user, err = _require_user()
    if err:
        return err
    proj = Project.query.filter_by(id=project_id, user_id=user.id).first()
    if not proj:
        return jsonify({"error": "Project not found"}), 404

    fmt = (request.args.get("format") or "onnx").lower()
    if fmt not in ("onnx", "torchscript"):
        return jsonify({"error": "format must be 'onnx' or 'torchscript'"}), 400

    weights_path = os.path.join(WEIGHTS_DIR, proj.weight_filename)
    if not os.path.exists(weights_path):
        return jsonify({"error": "Weights file is missing on the server"}), 404

    input_dim = proj.input_dim
    if not input_dim:
        pp = _project_preprocess(proj)
        input_dim = pp.get("input_dim") if pp else None
    if not input_dim or not proj.output_dim:
        return jsonify({"error": "Model has no recorded input/output shape; retrain to export."}), 409

    try:
        data = export_model(weights_path, proj.arch_type, _json.loads(proj.layer_sizes),
                            input_dim, proj.output_dim, proj.activation, fmt)
    except Exception as e:
        return jsonify({"error": f"Export failed for this architecture: {e}"}), 500

    base = proj.weight_filename[:-3] if proj.weight_filename.endswith(".pt") else proj.weight_filename
    ext = "onnx" if fmt == "onnx" else "torchscript.pt"
    resp = make_response(data)
    resp.headers["Content-Type"] = "application/octet-stream"
    resp.headers["Content-Disposition"] = f'attachment; filename="{base}.{ext}"'
    resp.headers["Content-Length"] = len(data)
    return resp


# ─────────────────────────────────────────────────────────
# RAG — knowledge bases + retrieval-augmented chat
# ─────────────────────────────────────────────────────────
@app.route("/api/rag/backends", methods=["GET"])
def rag_backends():
    """Generation backends + embedders with availability + the copy the UI
    shows to explain what each one does."""
    user, err = _require_user()
    if err:
        return err
    data = rag.list_backends()
    data["embedders"] = [
        {"key": k, "label": v["label"], "description": v["description"],
         "available": rag.embedder_available(k)}
        for k, v in rag.EMBEDDERS.items()
    ]
    return jsonify(data)


@app.route("/api/rag/kb", methods=["GET"])
def list_kbs():
    user, err = _require_user()
    if err:
        return err
    kbs = (KnowledgeBase.query.filter_by(user_id=user.id)
           .order_by(KnowledgeBase.created_at.desc()).all())
    return jsonify({"knowledge_bases": [k.to_dict() for k in kbs]})


@app.route("/api/rag/kb", methods=["POST"])
def create_kb():
    user, err = _require_user()
    if err:
        return err
    data = _json_body()
    name = (_field(data, "name", str, "").strip() or "Knowledge Base")[:120]
    embedder = _field(data, "embedder", str, "tfidf")
    if embedder not in rag.EMBEDDERS:
        return jsonify({"error": f"Unknown embedder: {embedder}"}), 400
    if not rag.embedder_available(embedder):
        return jsonify({"error": f"Embedder '{embedder}' isn't installed on the server."}), 400
    try:
        chunk_size = max(200, min(4000, int(data.get("chunk_size", 900))))
        overlap = max(0, min(chunk_size // 2, int(data.get("overlap", 150))))
    except (TypeError, ValueError):
        return jsonify({"error": "chunk_size/overlap must be integers"}), 400
    kb = KnowledgeBase(user_id=user.id, name=name, embedder=embedder,
                       chunk_size=chunk_size, overlap=overlap)
    db.session.add(kb)
    db.session.commit()
    return jsonify({"knowledge_base": kb.to_dict()}), 201


@app.route("/api/rag/kb/<int:kb_id>", methods=["GET"])
def get_kb(kb_id):
    user, err = _require_user()
    if err:
        return err
    kb = KnowledgeBase.query.filter_by(id=kb_id, user_id=user.id).first()
    if not kb:
        return jsonify({"error": "Knowledge base not found"}), 404
    return jsonify({"knowledge_base": kb.to_dict(include_docs=True)})


@app.route("/api/rag/kb/<int:kb_id>", methods=["DELETE"])
def delete_kb(kb_id):
    user, err = _require_user()
    if err:
        return err
    kb = KnowledgeBase.query.filter_by(id=kb_id, user_id=user.id).first()
    if not kb:
        return jsonify({"error": "Knowledge base not found"}), 404
    rag.KBStore(kb_id).destroy()
    db.session.delete(kb)
    db.session.commit()
    return jsonify({"status": "deleted"})


@app.route("/api/rag/kb/<int:kb_id>/documents", methods=["POST"])
def add_kb_documents(kb_id):
    """Ingest one or more uploaded files: extract text, chunk, embed, persist.
    Files come under the 'file' field (repeatable)."""
    user, err = _require_user()
    if err:
        return err
    kb = KnowledgeBase.query.filter_by(id=kb_id, user_id=user.id).first()
    if not kb:
        return jsonify({"error": "Knowledge base not found"}), 404

    files = [f for f in request.files.getlist("file") if f and f.filename]
    if not files:
        return jsonify({"error": "No files provided"}), 400

    for f in files:
        try:
            upload_limits.check_file_size(upload_limits.stream_size(f),
                                          upload_limits.MAX_DOCUMENT_FILE_BYTES, f"'{f.filename}'")
        except ValueError as e:
            return jsonify({"error": str(e)}), 400

    store = rag.KBStore(kb_id)
    chunks = store.load_chunks()
    next_id = max((c["id"] for c in chunks), default=-1) + 1
    added = []
    for f in files:
        try:
            text = rag.extract_text(f.filename, f.read())
            upload_limits.check_document_text(text, f.filename)
        except ValueError as e:
            db.session.rollback()
            return jsonify({"error": str(e)}), 400
        except Exception as e:
            # A damaged file makes the parsers raise all sorts of things; it is
            # still the file's fault, not the server's.
            db.session.rollback()
            logger.info("could not extract text from %r: %s", f.filename, e)
            return jsonify({"error": f"Could not read '{f.filename}'. Is the file damaged?"}), 400
        doc_chunks = rag.chunk_text(text, kb.chunk_size, kb.overlap)
        if len(chunks) + len(doc_chunks) > upload_limits.MAX_KB_CHUNKS:
            db.session.rollback()
            return jsonify({"error": f"A knowledge base holds at most "
                                     f"{upload_limits.MAX_KB_CHUNKS:,} passages, and "
                                     f"'{f.filename}' would take it past that. Put it in "
                                     f"a new knowledge base, or use larger chunks."}), 400
        if not doc_chunks:
            continue
        doc = Document(kb_id=kb.id, filename=f.filename[:255],
                       char_count=len(text), chunk_count=len(doc_chunks))
        db.session.add(doc)
        db.session.flush()  # assign doc.id
        for ch in doc_chunks:
            chunks.append({"id": next_id, "doc_id": doc.id,
                           "doc_name": f.filename, "text": ch})
            next_id += 1
        added.append(doc)

    if not added:
        db.session.rollback()
        return jsonify({"error": "No usable text found in the upload(s)."}), 400

    try:
        store.rebuild(chunks, embedder=kb.embedder,
                      chunk_size=kb.chunk_size, overlap=kb.overlap)
    except Exception as e:
        db.session.rollback()
        return jsonify({"error": f"Embedding failed: {e}"}), 500

    kb.n_docs = (kb.n_docs or 0) + len(added)
    kb.n_chunks = len(chunks)
    db.session.commit()
    return jsonify({"knowledge_base": kb.to_dict(include_docs=True),
                    "added": [d.to_dict() for d in added]})


def _resolve_rag_device(device_id, user_id):
    """Pick the target device for a RAG op: the shared M4 when device_id is
    None, else a device the user owns. Returns (device, error_response)."""
    if device_id is None:
        return Device.query.filter_by(is_shared=True).first(), None
    if not isinstance(device_id, int) or isinstance(device_id, bool) or not (1 <= device_id <= _MAX_DB_ID):
        return None, (jsonify({"error": "device_id is not a valid id."}), 400)
    device = db.session.get(Device, device_id)
    if device is None:
        return None, (jsonify({"error": "Device not found"}), 404)
    if not device.is_shared and device.user_id != user_id:
        return None, (jsonify({"error": "That device is not linked to your account"}), 403)
    return device, None


@app.route("/api/rag/devices", methods=["GET"])
def rag_devices():
    """Devices a RAG query can run on — the shared M4 plus the user's nodes."""
    user, err = _require_user()
    if err:
        return err
    devices = [d.to_dict(runtime=_device_runtime(d))
               for d in Device.query.filter_by(is_shared=True).all()]
    owned = Device.query.filter_by(user_id=user.id).order_by(Device.created_at).all()
    devices += [d.to_dict(runtime=_device_runtime(d)) for d in owned]
    return jsonify({"devices": devices})


@app.route("/api/rag/devices/<int:device_id>/models", methods=["GET"])
def rag_device_models(device_id):
    """Models stored on a device + the curated RAG 'variations' (downloaded?)."""
    user, err = _require_user()
    if err:
        return err
    device, derr = _resolve_rag_device(device_id, user.id)
    if derr:
        return derr

    if device.is_shared:
        inventory = rag.local_model_inventory()
        return jsonify({"online": True, "device": device.to_dict(),
                        "catalog": rag.device_model_catalog(inventory),
                        "installed": rag.installed_models(inventory)})

    node = _nodes.get(device.id)
    inventory = node.get("rag_inventory") if node else None
    if inventory is None:
        return jsonify({"online": device.id in _nodes, "device": device.to_dict(),
                        "catalog": [], "installed": {"hf": [], "ollama": []},
                        "reason": "Device is offline or hasn't reported its models yet. "
                                  "Start its node agent."})
    return jsonify({"online": True, "device": device.to_dict(),
                    "catalog": rag.device_model_catalog(inventory),
                    "installed": rag.installed_models(inventory)})


@app.route("/api/rag/devices/<int:device_id>/models/download", methods=["POST"])
def rag_download_model(device_id):
    """Download a model onto a device. Progress streams over a socket room."""
    user, err = _require_user()
    if err:
        return err
    device, derr = _resolve_rag_device(device_id, user.id)
    if derr:
        return derr
    data = _json_body()
    backend = _field(data, "backend", str)
    model = _field(data, "model", str)
    socket_id = _field(data, "socket_id", str)
    if backend not in rag.BACKENDS or not model:
        return jsonify({"error": "backend and model are required"}), 400
    if not rag.BACKENDS[backend].get("local"):
        return jsonify({"error": f"'{backend}' has no downloadable local model."}), 400

    job_id = uuid.uuid4().hex[:12]
    room = f"rag:{job_id}"
    _join_job_room(socket_id, room)

    if device.is_shared:
        cancel_event = threading.Event()
        _rag_download_cancels[job_id] = {"event": cancel_event, "user_id": user.id}

        def run():
            socketio.emit("rag_download",
                          {"status": "starting", "phase": f"Starting download of {model}…",
                           "downloaded_bytes": 0, "total_bytes": None,
                           "percent": None, "speed_bps": None}, room=room)
            try:
                rag.download_model(
                    backend, model, cancel_event=cancel_event,
                    progress=lambda p: socketio.emit("rag_download", p, room=room))
                inv = rag.local_model_inventory()
                socketio.emit("rag_download_complete",
                              {"model": model, "catalog": rag.device_model_catalog(inv),
                               "installed": rag.installed_models(inv)}, room=room)
            except rag.DownloadCancelled:
                # Best-effort remove partial files so a re-download starts clean.
                try:
                    rag.delete_model(backend, model)
                except Exception:
                    pass
                socketio.emit("rag_download_cancelled",
                              {"model": model, "error": "Download cancelled",
                               "cancelled": True}, room=room)
            except Exception as e:
                socketio.emit("rag_download_error", {"error": str(e)}, room=room)
            finally:
                _rag_download_cancels.pop(job_id, None)
        socketio.start_background_task(run)
        return jsonify({"status": "downloading", "mode": "local", "job_id": job_id, "room": room})

    node = _nodes.get(device.id)
    if not node:
        return jsonify({"error": f"'{device.nickname}' is offline. Start its node agent."}), 409
    # Track the device sid so the cancel endpoint can target the right node.
    _rag_download_cancels[job_id] = {"node_sid": node["sid"], "device_id": device.id,
                                     "user_id": user.id}
    socketio.emit("node_rag_download", {"job_id": job_id, "backend": backend, "model": model},
                  room=node["sid"])
    return jsonify({"status": "downloading", "mode": "remote", "job_id": job_id, "room": room})


@app.route("/api/rag/devices/<int:device_id>/models/download/cancel", methods=["POST"])
def rag_cancel_download(device_id):
    """Cancel an in-flight model download (shared/local or a remote node)."""
    user, err = _require_user()
    if err:
        return err
    device, derr = _resolve_rag_device(device_id, user.id)
    if derr:
        return derr
    data = _json_body()
    job_id = _field(data, "job_id", str)
    if not job_id:
        return jsonify({"error": "job_id is required"}), 400

    entry = _rag_download_cancels.get(job_id)
    if entry is None or entry.get("user_id") != user.id:
        # Already finished/cancelled (or someone else's) — answer as for a
        # download that is over, so the UI can reset.
        return jsonify({"status": "not_found", "job_id": job_id})

    if entry.get("event") is not None:
        entry["event"].set()  # local download: the background task observes this and aborts
    elif entry.get("node_sid"):
        socketio.emit("node_rag_download_cancel", {"job_id": job_id}, room=entry["node_sid"])
    return jsonify({"status": "cancelling", "job_id": job_id})


@app.route("/api/rag/devices/<int:device_id>/models", methods=["DELETE"])
def rag_delete_model(device_id):
    """Delete a downloaded model from a device to reclaim disk."""
    user, err = _require_user()
    if err:
        return err
    device, derr = _resolve_rag_device(device_id, user.id)
    if derr:
        return derr
    data = _json_body()
    backend = data.get("backend")  # 'ollama' or any HF-backed backend
    model = data.get("model")
    if not backend or not model:
        return jsonify({"error": "backend and model are required"}), 400

    if device.is_shared:
        try:
            rag.delete_model(backend, model)
        except ValueError as e:
            return jsonify({"error": str(e)}), 404
        except Exception as e:
            return jsonify({"error": f"Delete failed: {e}"}), 500
        inv = rag.local_model_inventory()
        return jsonify({"status": "deleted",
                        "catalog": rag.device_model_catalog(inv),
                        "installed": rag.installed_models(inv)})

    node = _nodes.get(device.id)
    if not node:
        return jsonify({"error": f"'{device.nickname}' is offline. Start its node agent."}), 409
    socketio.emit("node_rag_delete", {"backend": backend, "model": model}, room=node["sid"])
    return jsonify({"status": "deleting", "mode": "remote"})


@app.route("/api/rag/kb/<int:kb_id>/query", methods=["POST"])
@limiter.limit("30 per minute")
def query_kb(kb_id):
    """Retrieve-then-generate against a knowledge base, on the chosen device.

    Retrieval always happens here (the vector store is central). For the shared
    M4 we generate in-process and stream hardware stats over a socket room; for
    a personal node we ship only the grounded prompt and the node generates on
    its own hardware, relaying stats + the answer back."""
    user, err = _require_user()
    if err:
        return err
    kb = KnowledgeBase.query.filter_by(id=kb_id, user_id=user.id).first()
    if not kb:
        return jsonify({"error": "Knowledge base not found"}), 404

    data = _json_body()
    query = _field(data, "query", str, "").strip()
    if not query:
        return jsonify({"error": "query is required"}), 400
    backend = _field(data, "backend", str) or rag.default_backend()
    model = _field(data, "model", str) or None
    socket_id = _field(data, "socket_id", str)
    try:
        top_k = max(1, min(12, int(data.get("top_k", 4))))
        temperature = max(0.0, min(1.5, float(data.get("temperature", 0.2))))
    except (TypeError, ValueError):
        return jsonify({"error": "top_k/temperature must be numbers"}), 400

    device, derr = _resolve_rag_device(data.get("device_id"), user.id)
    if derr:
        return derr

    job_id = uuid.uuid4().hex[:12]
    room = f"rag:{job_id}"
    _join_job_room(socket_id, room)

    # ── Remote: dispatch the grounded prompt to the user's node ──
    if device is not None and not device.is_shared:
        node = _nodes.get(device.id)
        if not node:
            return jsonify({"error": f"'{device.nickname}' is offline. Start its node agent."}), 409
        ctx = rag.build_context(kb_id, query, top_k=top_k)
        if ctx is None:
            return jsonify({"answer": "Nothing relevant in this knowledge base yet.",
                            "citations": [], "chunks": [], "backend": backend, "model": model})
        _rag_jobs[job_id] = {"citations": ctx["citations"], "chunks": ctx["hits"],
                             "backend": backend, "model": model, "room": room,
                             "device_id": device.id}
        socketio.emit("node_rag_query", {
            "job_id": job_id, "backend": backend, "model": model,
            "system": ctx["system"], "user": ctx["user"],
            "temperature": temperature, "max_tokens": 700,
        }, room=node["sid"])
        return jsonify({"status": "generating", "mode": "remote",
                        "job_id": job_id, "room": room,
                        "citations": ctx["citations"]})

    # ── Local: generate on the shared M4, streaming hardware stats ──
    monitor = SystemMonitor(
        emit_fn=lambda s: socketio.emit("rag_stats", s, room=room),
        sleep_fn=socketio.sleep, run_blocking=_run_blocking,
    )
    socketio.start_background_task(monitor.loop)
    try:
        result = _run_blocking(rag.rag_answer, kb_id, query, backend=backend, model=model,
                               top_k=top_k, temperature=temperature)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except RuntimeError as e:
        return jsonify({"error": str(e)}), 409  # backend not available
    except Exception as e:
        return _internal_error("RAG generation failed", e,
                               public_msg="Generation failed — please try again.")
    finally:
        monitor.stop()
    result["mode"] = "local"
    result["room"] = room
    return jsonify(result)


# ─────────────────────────────────────────────────────────
# Chat — ChatGPT-style multi-turn conversations with your models
# ─────────────────────────────────────────────────────────
CHAT_ASSISTANT_PROMPT = (
    "You are a helpful, knowledgeable assistant running inside VortexML. Answer "
    "clearly and concisely, use Markdown when it helps, and keep a friendly tone."
)
_CHAT_HISTORY_LIMIT = 20  # prior turns sent to the model


@app.route("/api/conversations", methods=["GET"])
def list_conversations():
    user, err = _require_user()
    if err:
        return err
    convs = (Conversation.query.filter_by(user_id=user.id)
             .order_by(Conversation.updated_at.desc()).all())
    return jsonify({"conversations": [c.to_dict() for c in convs]})


@app.route("/api/conversations", methods=["POST"])
def create_conversation():
    user, err = _require_user()
    if err:
        return err
    data = _json_body()
    backend = _field(data, "backend", str) or rag.default_backend()
    conv = Conversation(
        user_id=user.id,
        title=(_field(data, "title", str, "").strip() or "New chat")[:200],
        backend=backend[:40],
        model=(_field(data, "model", str) or "")[:200] or None,
        device_id=_id_field(data, "device_id"),
        kb_id=_id_field(data, "kb_id"),
        reasoning=bool(data.get("reasoning", False)),
    )
    db.session.add(conv)
    db.session.commit()
    return jsonify({"conversation": conv.to_dict()}), 201


@app.route("/api/conversations/<int:conv_id>", methods=["GET"])
def get_conversation(conv_id):
    user, err = _require_user()
    if err:
        return err
    conv = Conversation.query.filter_by(id=conv_id, user_id=user.id).first()
    if not conv:
        return jsonify({"error": "Conversation not found"}), 404
    return jsonify({"conversation": conv.to_dict(include_messages=True)})


@app.route("/api/conversations/<int:conv_id>", methods=["PATCH"])
def update_conversation(conv_id):
    user, err = _require_user()
    if err:
        return err
    conv = Conversation.query.filter_by(id=conv_id, user_id=user.id).first()
    if not conv:
        return jsonify({"error": "Conversation not found"}), 404
    data = _json_body()
    if "title" in data:
        conv.title = (_field(data, "title", str, "").strip() or conv.title)[:200]
    if "backend" in data:
        conv.backend = (_field(data, "backend", str) or rag.default_backend())[:40]
    if "model" in data:
        conv.model = (_field(data, "model", str) or "")[:200] or None
    if "device_id" in data:
        conv.device_id = _id_field(data, "device_id")
    if "kb_id" in data:
        conv.kb_id = _id_field(data, "kb_id")
    if "reasoning" in data:
        conv.reasoning = bool(data.get("reasoning"))
    db.session.commit()
    return jsonify({"conversation": conv.to_dict()})


@app.route("/api/conversations/<int:conv_id>", methods=["DELETE"])
def delete_conversation(conv_id):
    user, err = _require_user()
    if err:
        return err
    conv = Conversation.query.filter_by(id=conv_id, user_id=user.id).first()
    if not conv:
        return jsonify({"error": "Conversation not found"}), 404
    db.session.delete(conv)
    db.session.commit()
    return jsonify({"status": "deleted"})


_chat_cancel = set()  # job_ids the user asked to stop mid-stream


def _assemble_chat(conv, user, rag_query):
    """Build the message list for a turn: system (+ RAG context if a KB is
    attached, retrieved for `rag_query`) + recent history. The history already
    ends with the latest user turn (the caller persists it first)."""
    system_parts = [CHAT_ASSISTANT_PROMPT]
    citations = None
    if conv.kb_id:
        kb = KnowledgeBase.query.filter_by(id=conv.kb_id, user_id=user.id).first()
        if kb:
            ctx = rag.build_context(conv.kb_id, rag_query, top_k=4)
            if ctx:
                system_parts.append(
                    "Use the following retrieved passages to ground your answer when "
                    "relevant, citing them as [1], [2], etc.\n\n" +
                    "\n\n".join(f"[{h['n']}] (from {h['doc_name']})\n{h['text']}"
                               for h in ctx["hits"]))
                citations = ctx["citations"]
    messages = [{"role": "system", "content": "\n\n".join(system_parts)}]
    history = (conv.messages.order_by(ChatMessage.id.desc())
               .limit(_CHAT_HISTORY_LIMIT).all())[::-1]
    for m in history:
        messages.append({"role": m.role, "content": m.content})
    return messages, citations


def _launch_chat_stream(cid, backend, model, resolved_model, messages, cit_json, citations, temperature, room, job_id, reasoning=False):
    """Background task: stream the reply token-by-token (separating any
    reasoning/thinking from the answer, honouring a stop request), then persist
    it and emit the final chat_answer."""
    def run():
        monitor = SystemMonitor(emit_fn=lambda s: socketio.emit("rag_stats", s, room=room),
                                sleep_fn=socketio.sleep, run_blocking=_run_blocking)
        socketio.start_background_task(monitor.loop)
        t0 = time.time()
        answer_parts, reasoning_parts, stopped = [], [], False
        try:
            for kind, delta in _iter_blocking(rag.stream_chat(
                    backend, model, messages, temperature=temperature, reasoning=reasoning)):
                if job_id in _chat_cancel:
                    stopped = True
                    break
                if not delta:
                    continue
                (reasoning_parts if kind == "reasoning" else answer_parts).append(delta)
                socketio.emit("chat_token", {"job_id": job_id, "delta": delta, "kind": kind}, room=room)
                socketio.sleep(0)  # flush the token + let other clients run
        except Exception as e:
            socketio.emit("chat_error", {"error": str(e)}, room=room)
            monitor.stop(); _chat_jobs.pop(job_id, None); _chat_cancel.discard(job_id)
            return
        monitor.stop()
        _chat_cancel.discard(job_id)
        text = "".join(answer_parts).strip()
        reasoning_text = "".join(reasoning_parts).strip() or None
        if not text and not reasoning_text:  # stopped before any output
            socketio.emit("chat_stopped", {}, room=room)
            _chat_jobs.pop(job_id, None)
            return
        elapsed = time.time() - t0
        ntok = max(1, round((len(text) + len(reasoning_text or "")) / 4))
        tps = round(ntok / elapsed, 1) if elapsed > 0 else None
        with app.app_context():
            msg = ChatMessage(conversation_id=cid, role="assistant", content=text,
                              tokens=ntok, tokens_per_second=tps, model=resolved_model,
                              citations=cit_json, reasoning=reasoning_text)
            db.session.add(msg)
            conv2 = Conversation.query.get(cid)
            if conv2:
                conv2.updated_at = _utcnow()
            db.session.commit()
            payload = msg.to_dict()
        socketio.emit("chat_answer", {"message": payload, "stopped": stopped,
                                      "stats": {"tokens": ntok, "tokens_per_second": tps,
                                                "gen_time": round(elapsed, 3)}}, room=room)
        _chat_jobs.pop(job_id, None)

    _chat_jobs[job_id] = {"conversation_id": cid, "room": room}
    socketio.start_background_task(run)


def _dispatch_chat(conv, user, messages, citations, socket_id, temperature):
    """Send a turn to the conversation's device (node → node_chat; shared M4 →
    local streaming) and return the HTTP response."""
    device, derr = _resolve_rag_device(conv.device_id, user.id)
    if derr:
        return derr
    job_id = uuid.uuid4().hex[:12]
    room = f"rag:{job_id}"
    _join_job_room(socket_id, room)

    if device is not None and not device.is_shared:
        node = _nodes.get(device.id)
        if not node:
            return jsonify({"error": f"'{device.nickname}' is offline. Start its node agent."}), 409
        _chat_jobs[job_id] = {"conversation_id": conv.id, "owner_user_id": user.id,
                              "citations": citations, "model": conv.model, "room": room,
                              "device_id": device.id}
        socketio.emit("node_chat", {
            "job_id": job_id, "backend": conv.backend, "model": conv.model,
            "messages": messages, "temperature": temperature, "max_tokens": 700,
            "reasoning": conv.reasoning,
        }, room=node["sid"])
        return jsonify({"status": "generating", "mode": "remote",
                        "job_id": job_id, "room": room, "citations": citations})

    resolved_model = rag.resolved_model(conv.backend, conv.model)
    cit_json = _json.dumps(citations) if citations else None
    _launch_chat_stream(conv.id, conv.backend, conv.model, resolved_model, messages,
                        cit_json, citations, temperature, room, job_id, reasoning=conv.reasoning)
    return jsonify({"status": "streaming", "mode": "streaming", "job_id": job_id,
                    "room": room, "citations": citations})


@app.route("/api/conversations/<int:conv_id>/message", methods=["POST"])
@limiter.limit("30 per minute")
def send_message(conv_id):
    """Add a user message and stream the assistant reply."""
    user, err = _require_user()
    if err:
        return err
    conv = Conversation.query.filter_by(id=conv_id, user_id=user.id).first()
    if not conv:
        return jsonify({"error": "Conversation not found"}), 404
    data = _json_body()
    content = _field(data, "content", str, "").strip()
    if not content:
        return jsonify({"error": "content is required"}), 400
    try:
        temperature = max(0.0, min(1.5, float(data.get("temperature", 0.7))))
    except (TypeError, ValueError):
        temperature = 0.7

    # Persist the user turn first, then assemble from history (which now ends
    # with it). Name the chat from the first message.
    if conv.messages.count() == 0 and conv.title == "New chat":
        conv.title = content[:60]
    db.session.add(ChatMessage(conversation_id=conv.id, role="user", content=content))
    conv.updated_at = _utcnow()
    db.session.commit()

    messages, citations = _assemble_chat(conv, user, rag_query=content)
    return _dispatch_chat(conv, user, messages, citations, data.get("socket_id"), temperature)


@app.route("/api/conversations/<int:conv_id>/regenerate", methods=["POST"])
@limiter.limit("30 per minute")
def regenerate_message(conv_id):
    """Drop the last assistant reply and generate a fresh one for the same
    last user turn."""
    user, err = _require_user()
    if err:
        return err
    conv = Conversation.query.filter_by(id=conv_id, user_id=user.id).first()
    if not conv:
        return jsonify({"error": "Conversation not found"}), 404
    data = _json_body()
    try:
        temperature = max(0.0, min(1.5, float(data.get("temperature", 0.7))))
    except (TypeError, ValueError):
        temperature = 0.7

    msgs = conv.messages.order_by(ChatMessage.id).all()
    if not msgs or msgs[-1].role != "assistant":
        return jsonify({"error": "Nothing to regenerate yet."}), 400
    last_user = next((m for m in reversed(msgs) if m.role == "user"), None)
    if last_user is None:
        return jsonify({"error": "No user message to respond to."}), 400
    db.session.delete(msgs[-1])
    conv.updated_at = _utcnow()
    db.session.commit()

    messages, citations = _assemble_chat(conv, user, rag_query=last_user.content)
    return _dispatch_chat(conv, user, messages, citations, data.get("socket_id"), temperature)


@socketio.on("chat_stop")
def on_chat_stop(data):
    """Browser asked to stop an in-flight streaming reply — its own only."""
    jid = data.get("job_id") if isinstance(data, dict) else None
    job = _chat_jobs.get(jid) if isinstance(jid, str) else None
    if job is None:
        return
    _drop_stale_login()
    conv = db.session.get(Conversation, job["conversation_id"])
    if conv is not None and conv.user_id == session.get("user_id"):
        _chat_cancel.add(jid)


# NN prediction formatting + evaluation now live in training_engine
# (format_predictions / evaluate_predictions) so the server and a remote node
# produce byte-identical results.


# ─────────────────────────────────────────────────────────
# Devices & Remote Training
# ─────────────────────────────────────────────────────────
def _join_job_room(socket_id, room):
    """Add a browser's socket to a job room so it receives that run's events."""
    if not socket_id:
        return False
    try:
        socketio.server.enter_room(socket_id, room, namespace="/")
        return True
    except Exception as e:
        print(f"[devices] enter_room failed for {socket_id}: {e}")
        return False


def _cleanup_dataset(state_key, used_path=None):
    """Delete the finishing job's dataset and clear that owner's dataset state.

    Datasets are never persisted — only the trained weights and the run's
    stats are kept. Scoped to `state_key` so a job finishing for one user never
    wipes another user's in-flight setup.

    `used_path` is the dataset file the job actually trained on. When given, the
    owner's working state is only cleared if it still points at that same file —
    so a user who has already uploaded their *next* dataset (while the previous
    run wraps up) doesn't get it wiped out from under them.
    """
    st = _states.get(state_key)
    path = used_path or (st.get("dataset_path") if st else None)
    if path and os.path.exists(path):
        try:
            os.remove(path)
        except OSError:
            pass
    if st is None:
        return
    if used_path is not None and st.get("dataset_path") != used_path:
        return  # user moved on to a different dataset — leave it alone
    st["dataset_file"] = None
    st["dataset_path"] = None
    st["dataset_info"] = None
    st["feature_cols"] = []
    st["target_col"] = None
    st["demo_key"] = None


def _finish_job(job_id):
    """Drop a finished job, free its device, and start the next queued run."""
    job = _jobs.pop(job_id, None)
    if job:
        _device_busy.pop(job["device_id"], None)
        _drain_queue(job["device_id"])


# ── Background sessions: replayable job events ────────────
# A run belongs to the server, not to the browser tab that started it. Every
# event a run produces goes through `_emit_job`, which mirrors it into the job
# record before broadcasting, so a browser that attaches later (a reopened tab,
# another device signed in to the same account) can be handed the whole story
# so far and then follow along live.
_TERMINAL_EVENTS = {
    "training_complete": "complete",
    "training_stopped": "stopped",
    "training_error": "error",
}
_HISTORY_REPLAY_MAX = 1500  # most epochs sent in one snapshot (longer runs are thinned)


def _emit_job(job, event, payload=None):
    """Record a run's event on its job, then send it to everyone watching."""
    payload = dict(payload or {})
    payload["job_id"] = job["job_id"]
    if event == "training_update":
        job["epoch"] = payload.get("epoch", job["epoch"])
        job["total_epochs"] = payload.get("total_epochs", job["total_epochs"])
        job["eta_seconds"] = payload.get("eta_seconds")
        job["history"].append(payload)
    elif event == "training_info":
        job["info"] = payload
    elif event == "system_stats":
        job["stats"].append(payload)
    elif event in _TERMINAL_EVENTS:
        _archive_run(job, _TERMINAL_EVENTS[event], payload)
    socketio.emit(event, payload, room=job["room"])


def _conclude_job(job, event, payload=None):
    """End a running job: record the outcome, free the device, then announce it.

    In that order, so there is never a moment where the run is gone from the
    live registry but not yet the owner's "last run" (a status poll landing in
    that gap would make the run look like it vanished), and so a browser that
    reacts to the announcement finds the device already released.
    """
    payload = dict(payload or {})
    payload["job_id"] = job["job_id"]
    _archive_run(job, _TERMINAL_EVENTS[event], payload)
    _finish_job(job["job_id"])
    socketio.emit(event, payload, room=job["room"])


class _JobEmitter:
    """The `socketio` stand-in handed to `train_model` for a local run.

    Routes the engine's events through `_emit_job`, but holds back the terminal
    ones: the caller sends those itself (via `_conclude_job`) once the weights'
    sidecar is written and the project row is saved — so a browser that reacts
    to "complete" never races the bookkeeping behind it.
    """

    def __init__(self, job):
        self.job = job
        self.held = {}

    def emit(self, event, data=None, room=None):
        if event in _TERMINAL_EVENTS:
            self.held[event] = data or {}
            return
        _emit_job(self.job, event, data)

    def sleep(self, seconds=0):
        socketio.sleep(seconds)


def _mark_started(job):
    """Flip a job to running: reserve its device and tell its watchers."""
    job["started_at"] = _utcnow().isoformat() + "Z"
    # A re-queued run starts over from epoch 1 — drop anything from the
    # interrupted attempt so the replay buffer matches what is on screen.
    job["epoch"] = 0
    job["eta_seconds"] = None
    job["info"] = None
    job["history"] = []
    job["stats"].clear()
    _jobs[job["job_id"]] = job
    _device_busy[job["device_id"]] = job["job_id"]
    _emit_job(job, "training_started", {"job": _job_view(job)})


def _archive_run(job, status, payload):
    """Keep a finished run around as its owner's "last run"."""
    if not job.get("started_at"):
        return  # cancelled while still queued — there is nothing to show
    final = {k: v for k, v in payload.items()
             if k not in ("history", "model_path", "job_id")}
    _recent_runs[job["state_key"]] = {
        "job_id": job["job_id"],
        "status": status,
        "project_name": job.get("project_name"),
        "device_id": job["device_id"],
        "device_name": job.get("device_name"),
        "is_local": job["is_local"],
        "demo_key": job.get("demo_key"),
        "config": job["config"],
        "info": job.get("info"),
        "history": job["history"],
        "stats": list(job["stats"]),
        "final": final,
        "epoch": job.get("epoch", 0),
        "total_epochs": job.get("total_epochs", 0),
        "queued_at": job.get("queued_at"),
        "started_at": job.get("started_at"),
        "finished_at": _utcnow().isoformat() + "Z",
        "finished_ts": time.time(),
    }


def _find_job(job_id):
    """A running or queued job by id, or None."""
    job = _jobs.get(job_id)
    if job is not None:
        return job
    for q in _queues.values():
        for j in q:
            if j["job_id"] == job_id:
                return j
    return None


def _job_view(job):
    """Light, JSON-safe description of a running or queued job."""
    running = _jobs.get(job["job_id"]) is job
    position, ahead, wait_seconds = 0, 0, None
    if not running:
        q = _queues.get(job["device_id"]) or []
        idx = next((i for i, j in enumerate(q) if j is job), 0)
        position = idx + 1
        busy_id = _device_busy.get(job["device_id"])
        ahead = idx + (1 if busy_id else 0)
        # Only the run at the front of the line has an honest estimate: the
        # time left on the one currently training. Further back we don't know
        # how long the runs in between will take, so we don't pretend to.
        if idx == 0 and busy_id and busy_id in _jobs:
            wait_seconds = _jobs[busy_id].get("eta_seconds")
        elif idx == 0 and not busy_id:
            wait_seconds = 0
    return {
        "job_id": job["job_id"],
        "device_id": job["device_id"],
        "device_name": job.get("device_name"),
        "is_local": job["is_local"],
        "project_name": job.get("project_name"),
        "status": "running" if running else "queued",
        "position": position,
        "ahead": ahead,
        "wait_seconds": wait_seconds,
        "epoch": job.get("epoch", 0),
        "total_epochs": job.get("total_epochs", 0),
        "eta_seconds": job.get("eta_seconds"),
        "queued_at": job.get("queued_at"),
        "started_at": job.get("started_at"),
        "demo_key": job.get("demo_key"),
    }


def _run_view(run):
    """Light description of an archived (finished) run."""
    return {
        "job_id": run["job_id"],
        "device_id": run["device_id"],
        "device_name": run.get("device_name"),
        "is_local": run["is_local"],
        "project_name": run.get("project_name"),
        "status": run["status"],
        "position": 0,
        "ahead": 0,
        "wait_seconds": None,
        "epoch": run.get("epoch", 0),
        "total_epochs": run.get("total_epochs", 0),
        "eta_seconds": None,
        "queued_at": run.get("queued_at"),
        "started_at": run.get("started_at"),
        "finished_at": run.get("finished_at"),
        "demo_key": run.get("demo_key"),
        "final": run.get("final"),
    }


def _thin_history(history):
    """Cap a replayed history at `_HISTORY_REPLAY_MAX` points, keeping the last."""
    n = len(history)
    if n <= _HISTORY_REPLAY_MAX:
        return list(history)
    step = -(-n // _HISTORY_REPLAY_MAX)  # ceil
    thinned = history[::step]
    if thinned[-1] is not history[-1]:
        thinned.append(history[-1])
    return thinned


def _job_snapshot(job):
    return {
        "job": _job_view(job),
        "config": job["config"],
        "info": job.get("info"),
        "history": _thin_history(job["history"]),
        "stats": list(job["stats"]),
        "final": None,
    }


def _run_snapshot(run):
    return {
        "job": _run_view(run),
        "config": run["config"],
        "info": run.get("info"),
        "history": _thin_history(run["history"]),
        "stats": run.get("stats") or [],
        "final": run.get("final"),
    }


def _caller_jobs(key):
    """Views of every running + queued job owned by `key` (running first)."""
    if not key:
        return []
    jobs = [_job_view(j) for j in _jobs.values() if j.get("state_key") == key]
    for q in _queues.values():
        jobs += [_job_view(j) for j in q if j.get("state_key") == key]
    return jobs


def _notify_queue(device_id):
    """Tell everyone waiting on a device where they now stand in line."""
    for j in list(_queues.get(device_id) or []):
        socketio.emit("queue_update", {"job_id": j["job_id"], "job": _job_view(j)},
                      room=j["room"])


def _unique_weight_name(filename):
    """`filename` with a random tag, still readable by `parse_weight_filename`
    (which drops one trailing `_suffix`). For weights whose name came from
    outside the server: an upload, or a node agent's report."""
    stem = filename[:-3] if filename.endswith(".pt") else filename
    tag = uuid.uuid4().hex[:8]
    expected = parse_weight_filename(filename)
    for candidate in (f"{stem}-{tag}.pt", f"{stem}_{tag}.pt"):
        try:
            if parse_weight_filename(candidate) == expected:
                return candidate
        except ValueError:
            continue
    raise ValueError(f"Invalid weight filename format: {filename}")


def _remove_orphan_weights(filename):
    """Delete a weights file (and its sidecar) that no saved project points at.

    Anonymous runs aren't persisted as projects, so their weights are only
    reachable through the visitor's working state; once that moves on, the file
    is dead weight on disk.
    """
    if not filename:
        return
    filename = os.path.basename(filename)
    with app.app_context():
        if Project.query.filter_by(weight_filename=filename).first() is not None:
            return
    path = os.path.join(WEIGHTS_DIR, filename)
    for p in (path, path[:-3] + ".preprocess.json" if path.endswith(".pt") else None):
        if p and os.path.exists(p):
            try:
                os.remove(p)
            except OSError:
                pass


# ── Job launch + queue plumbing ───────────────────────────
def _snapshot_dataset(job_id, src_path):
    """Copy a dataset to a job-private file so it survives other runs' cleanup
    and the user uploading a new dataset while this job waits in the queue."""
    dst = os.path.join(UPLOAD_DIR, f"queued_{job_id}.csv")
    shutil.copy(src_path, dst)
    return dst


def _delete_job_snapshot(job):
    """Remove a job's private dataset copy, if it has one."""
    p = job.get("dataset_path")
    if p and "queued_" in os.path.basename(p) and os.path.exists(p):
        try:
            os.remove(p)
        except OSError:
            pass


def _start_local_job(job):
    """Begin a local (shared-M4) run.

    The device is reserved synchronously so concurrent starts / the queue drainer
    see it as busy, but the heavy dataset prep (CSV read, split, scaling) and the
    training loop run in a background task — and prep is offloaded to a real OS
    thread via `_run_blocking` so a large dataset never stalls the single eventlet
    hub that also streams everyone else's training/chat updates. Setup errors are
    reported to the job room rather than raised, and `training_info` is emitted
    once prep completes (the frontend builds its visualisation from that event).
    """
    config = job["config"]
    state_key = job["state_key"]
    owner_user_id = job["owner_user_id"]
    ds_path = job["dataset_path"]
    job_id = job["job_id"]

    # Reserve the device up front, before any blocking work, so the queueing
    # logic and any concurrent request observe it as occupied immediately.
    _mark_started(job)

    def run():
        # ── Dataset prep + model build off the event loop (real thread) ──
        try:
            data = _run_blocking(prepare_dataset, ds_path, job["feature_cols"],
                                 job["target_col"], batch_size=config["batch_size"])
            model = _run_blocking(create_model, config["arch_type"],
                                  config["layer_sizes"], data["input_dim"],
                                  data["output_dim"],
                                  activation=config.get("activation", "relu"))
            n_params = sum(p.numel() for p in model.parameters())
            if n_params > _MAX_MODEL_PARAMS:
                raise ValueError(f"this network has {n_params:,} weights, more than the shared "
                                 f"server trains ({_MAX_MODEL_PARAMS:,}). Use fewer or narrower layers")
            torch_device = get_torch_device()
        except Exception as e:
            # Prep failure: free the device and (for a queued run) drop its
            # private snapshot, but leave the user's live dataset intact so they
            # can fix the selection and retry.
            _delete_job_snapshot(job)
            reason = ("the uploaded file is no longer on the server — please upload it again"
                      if isinstance(e, FileNotFoundError) else str(e))
            _conclude_job(job, "training_error",
                          {"message": f"Could not prepare the dataset: {reason}"})
            return

        # Stopped while the dataset was being prepared — don't start at all.
        if job.get("stop_requested"):
            _conclude_job(job, "training_stopped", {"epoch": 0})
            _cleanup_dataset(state_key, ds_path)
            return

        _emit_job(job, "training_info", {
            "arch_type": config["arch_type"],
            "layer_sizes": config["layer_sizes"],
            "input_dim": data["input_dim"],
            "output_dim": data["output_dim"],
            "task_type": data["task_type"],
            "train_size": data["train_size"],
            "val_size": data["val_size"],
            "test_size": data["test_size"],
            "epochs": config["epochs"],
            "early_stopping": config.get("early_stopping", {}),
            "device": str(torch_device),
        })

        monitor = SystemMonitor(
            emit_fn=lambda s: _emit_job(job, "system_stats", s),
            sleep_fn=socketio.sleep, run_blocking=_run_blocking,
        )
        socketio.start_background_task(monitor.loop)
        emitter = _JobEmitter(job)
        error = None
        try:
            result = train_model(
                model, data["train_loader"], data["val_loader"],
                data["task_type"], config, emitter,
                input_dim=data["input_dim"], output_dim=data["output_dim"],
                device=torch_device, room=job["room"],
                max_seconds=_SHARED_MAX_RUN_SECONDS,
            )
        except Exception as e:
            error = str(e)
            result = None
        finally:
            monitor.stop()
        if result:
            st = _states[state_key]
            previous = st.get("last_weights_file")
            st["last_weights_file"] = result["weight_filename"]
            try:
                save_preprocess(os.path.join(WEIGHTS_DIR, result["weight_filename"]),
                                data["preprocess"])
            except Exception as e:
                print(f"[train] failed to save preprocess sidecar: {e}")
            # Whatever happens while saving, the job must still be concluded
            # below: an exception here used to leave the device "busy" for good.
            try:
                _persist_project(owner_user_id, config, result)
                if owner_user_id is None and previous != result["weight_filename"]:
                    _remove_orphan_weights(previous)
            except Exception as e:
                logger.exception("could not save the finished run %s: %s", job_id, e)
                db.session.rollback()
                error, result = "The run finished, but saving it failed. Please train again.", None
        if result:
            _conclude_job(job, "training_complete",
                          emitter.held.get("training_complete") or result)
        elif error is not None:
            _conclude_job(job, "training_error", {"message": error})
        else:
            _conclude_job(job, "training_stopped", emitter.held.get("training_stopped"))
        _cleanup_dataset(state_key, ds_path)

    socketio.start_background_task(run)


def _start_remote_job(job, node_sid):
    """Dispatch a job to a node agent NOW. Raises if the dataset can't be read."""
    with open(job["dataset_path"], "rb") as f:
        csv_b64 = base64.b64encode(f.read()).decode()
    _mark_started(job)
    socketio.emit("node_run_job", {
        "job_id": job["job_id"],
        "config": job["config"],
        "feature_cols": job["feature_cols"],
        "target_col": job["target_col"],
        "dataset_name": job["dataset_file"],
        "csv_b64": csv_b64,
    }, room=node_sid)


def _drain_queue(device_id):
    """If the device is free and has a queued job, start the next one (FIFO)."""
    if _device_busy.get(device_id):
        return
    q = _queues.get(device_id)
    if not q:
        return
    job = q.pop(0)
    if job["is_local"]:
        try:
            _start_local_job(job)
        except Exception as e:
            _emit_job(job, "training_error", {"message": str(e)})
            _delete_job_snapshot(job)
            _drain_queue(device_id)  # skip the broken one, try the next
            return
    else:
        node = _nodes.get(device_id)
        if not node:
            q.insert(0, job)  # node offline — wait for it to reconnect
            return
        try:
            _start_remote_job(job, node["sid"])
        except Exception as e:
            _emit_job(job, "training_error", {"message": str(e)})
            _delete_job_snapshot(job)
            _drain_queue(device_id)
            return
    # Everyone still waiting just moved up one place.
    _notify_queue(device_id)


def _persist_project(owner_user_id, config, result):
    """Save a completed run as a Project row (weights + stats, no dataset)."""
    if owner_user_id is None:
        return
    with app.app_context():
        user = User.query.get(owner_user_id)
        if user is None:
            return  # user deleted mid-train; drop the record
        proj = Project(
            user_id=owner_user_id,
            name=config.get("project_name", "VortexProject"),
            arch_type=config["arch_type"],
            layer_sizes=_json.dumps(config["layer_sizes"]),
            epochs=config["epochs"],
            lr=float(config["lr"]),
            batch_size=config["batch_size"],
            optimizer=config.get("optimizer", "adam"),
            activation=config.get("activation", "relu"),
            early_stopping=_json.dumps(config.get("early_stopping") or {}),
            task_type=result["task_type"],
            input_dim=result["input_dim"],
            output_dim=result["output_dim"],
            final_train_loss=result["final_train_loss"],
            final_val_loss=result["final_val_loss"],
            final_val_acc=result.get("final_val_acc"),
            early_stopped=result["early_stopped"],
            stopped_epoch=result.get("stopped_epoch"),
            history=_json.dumps(result["history"]),
            weight_filename=result["weight_filename"],
        )
        db.session.add(proj)
        db.session.commit()


def _device_runtime(device):
    """Live, non-persisted status for a device: online / available / busy."""
    busy_job_id = _device_busy.get(device.id)
    job = _jobs.get(busy_job_id) if busy_job_id else None

    online = True if device.is_shared else (device.id in _nodes)
    status = "busy" if job else ("available" if online else "offline")

    rt = {"online": online, "status": status, "job": None,
          "queue_length": len(_queues.get(device.id) or [])}
    if job:
        # Anyone may see that the device is busy and for how long; what the
        # run is called is only shown to the person it belongs to.
        mine = has_request_context() and job.get("state_key") == _peek_state_key()
        rt["job"] = {
            "project_name": job.get("project_name") if mine else None,
            "epoch": job.get("epoch", 0),
            "total_epochs": job.get("total_epochs", 0),
            "eta_seconds": job.get("eta_seconds"),
            "started_at": job.get("started_at"),
        }
    return rt


@app.route("/api/devices", methods=["GET"])
def list_devices():
    """The shared M4 (always) plus any nodes linked to the signed-in account."""
    user_id = session.get("user_id")
    devices = [d.to_dict(runtime=_device_runtime(d))
               for d in Device.query.filter_by(is_shared=True).all()]
    if user_id:
        owned = (Device.query.filter_by(user_id=user_id)
                 .order_by(Device.created_at).all())
        devices += [d.to_dict(runtime=_device_runtime(d)) for d in owned]
    return jsonify({"devices": devices})


@app.route("/api/devices", methods=["POST"])
def create_device():
    """Register a new personal node and mint its pairing token."""
    user, err = _require_user()
    if err:
        return err
    data = _json_body()
    nickname = (_field(data, "nickname", str, "").strip() or "My Device")[:80]
    dev = Device(
        user_id=user.id,
        nickname=nickname,
        token="vtx-" + secrets.token_urlsafe(32),
        is_shared=False,
    )
    db.session.add(dev)
    db.session.commit()
    return jsonify({"device": dev.to_dict(runtime=_device_runtime(dev))}), 201


@app.route("/api/devices/<int:device_id>", methods=["PATCH"])
def update_device(device_id):
    """Rename a personal node."""
    user, err = _require_user()
    if err:
        return err
    dev = Device.query.filter_by(id=device_id, user_id=user.id).first()
    if not dev:
        return jsonify({"error": "Device not found"}), 404
    data = _json_body()
    nickname = _field(data, "nickname", str, "").strip()
    if nickname:
        dev.nickname = nickname[:80]
        db.session.commit()
    return jsonify({"device": dev.to_dict(runtime=_device_runtime(dev))})


@app.route("/api/devices/<int:device_id>", methods=["DELETE"])
def delete_device(device_id):
    """Unlink a personal node from the account."""
    user, err = _require_user()
    if err:
        return err
    dev = Device.query.filter_by(id=device_id, user_id=user.id).first()
    if not dev:
        return jsonify({"error": "Device not found"}), 404
    if _device_busy.get(dev.id):
        return jsonify({"error": "Device is busy training — stop the run first."}), 409
    node = _nodes.pop(dev.id, None)
    if node:
        _node_sids.pop(node["sid"], None)
    # Runs still waiting for this device have nowhere to go. Left in the queue,
    # they (and their dataset) would be sent to whichever device is next given
    # this id.
    for job in _queues.pop(dev.id, []):
        _delete_job_snapshot(job)
        _emit_job(job, "training_error", {"message": "The device was unlinked before this run started."})
    db.session.delete(dev)
    db.session.commit()
    return jsonify({"status": "deleted"})


@app.route("/api/devices/<int:device_id>/agent.zip", methods=["GET"])
def download_agent(device_id):
    """Download the node agent bundle for a personal device.

    The zip carries the device's pairing token in node_config.json, so it
    links that machine to this account and no other.
    """
    user, err = _require_user()
    if err:
        return err
    dev = Device.query.filter_by(id=device_id, user_id=user.id).first()
    if not dev:
        return jsonify({"error": "Device not found"}), 404
    if dev.is_shared:
        return jsonify({"error": "The shared device has no downloadable agent"}), 400

    backend_dir = os.path.dirname(__file__)
    node_config = {
        "central_url": PUBLIC_URL,
        "device_token": dev.token,
        "device_id": dev.id,
        "nickname": dev.nickname,
    }

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        # Static bundle files (agent script, launcher, deps, readme).
        for fn in ("node_agent.py", "run.sh", "requirements.txt", "README.txt"):
            p = os.path.join(NODE_BUNDLE_DIR, fn)
            if os.path.exists(p):
                z.write(p, arcname=fn)
        # Backend modules the agent reuses verbatim.
        for fn in ("training_engine.py", "data_processor.py", "device_specs.py",
                   "system_stats.py", "rag.py", "upload_limits.py"):
            z.write(os.path.join(backend_dir, fn), arcname=fn)
        # Per-device config — the API key that pairs this machine to the account.
        z.writestr("node_config.json", _json.dumps(node_config, indent=2))

    buf.seek(0)
    safe_nick = re.sub(r"[^A-Za-z0-9_-]+", "-", dev.nickname).strip("-") or "device"
    resp = make_response(buf.read())
    resp.headers["Content-Type"] = "application/zip"
    resp.headers["Content-Disposition"] = (
        f'attachment; filename="vortexml-node-{safe_nick}.zip"')
    return resp


# ── Node-agent SocketIO protocol ──────────────────────────
@socketio.on("subscribe_job")
def on_subscribe_job(data):
    """A browser asks to receive a specific job's live events.

    Only the job's owner may join its room — otherwise any connected client
    could subscribe to another user's training stream by guessing a job id.
    """
    # The socket's copy of the session was taken when it connected; a sign-out
    # since then must count here too.
    _drop_stale_login()
    job_id = data.get("job_id") if isinstance(data, dict) else None
    if not isinstance(job_id, str) or not job_id:
        return
    job = _find_job(job_id)
    # Allow the join only if the caller's working-state key matches the job's
    # owner. Unknown jobs (already finished) are refused. Queued jobs are fine:
    # the room is where the queued → running hand-off is announced.
    if job is not None and job.get("state_key") == _peek_state_key():
        join_room(f"job:{job_id}")
        return True
    return False


@socketio.on("node_register")
def on_node_register(data):
    """A node agent identifies itself with its pairing token + specs."""
    data = data if isinstance(data, dict) else {}
    token = data.get("token")
    specs = data.get("specs")
    specs = specs if isinstance(specs, dict) else {}
    dev = (Device.query.filter_by(token=token, is_shared=False).first()
           if isinstance(token, str) and token else None)
    if dev is None:
        emit("node_register_failed", {"error": "Unknown or revoked device token"})
        return
    _nodes[dev.id] = {"sid": request.sid}
    _node_sids[request.sid] = dev.id
    dev.specs = _json.dumps(specs)
    dev.last_seen = _utcnow()
    db.session.commit()
    print(f"[node] registered: device #{dev.id} '{dev.nickname}' (sid={request.sid})")
    emit("node_registered", {
        "device_id": dev.id,
        "nickname": dev.nickname,
        "accelerator_label": specs.get("accelerator_label", ""),
    })
    # Resume any jobs that were queued (or interrupted by a disconnect) while
    # this node was offline.
    _drain_queue(dev.id)


# ── Node RAG protocol (model inventory, download, remote generation) ──
@socketio.on("node_rag_inventory")
def on_node_rag_inventory(data):
    """A node reports which models it has stored, so the catalog can show them."""
    dev_id = _node_sids.get(request.sid)
    inventory = data.get("inventory") if isinstance(data, dict) else None
    if dev_id is not None and dev_id in _nodes:
        _nodes[dev_id]["rag_inventory"] = inventory if isinstance(inventory, dict) else {}


def _from_its_node(registry, data, pop=False):
    """The entry in `registry` a node event is about — but only when the sender
    is the node agent that work was sent to; otherwise None.

    A RAG answer, a chat turn, a prediction or a model download on a node is
    keyed by a random job id, and these events arrive on the socket endpoint
    every browser connects to. Without this check anyone who learned or guessed
    a job id could put words in someone's conversation or results on their page.
    """
    job_id = data.get("job_id") if isinstance(data, dict) else None
    entry = registry.get(job_id) if isinstance(job_id, str) else None
    if not isinstance(entry, dict) or entry.get("device_id") is None:
        return None
    if _node_sids.get(request.sid) != entry["device_id"]:
        return None
    if pop:
        registry.pop(job_id, None)
    return entry


def _text(value, default=""):
    return value if isinstance(value, str) else default


def _obj(value):
    return value if isinstance(value, dict) else {}


@socketio.on("node_rag_download_progress")
def on_node_rag_download_progress(data):
    if not _from_its_node(_rag_download_cancels, data):
        return
    progress = data.get("progress")
    if isinstance(progress, dict):
        payload = progress  # new structured shape — relay as-is
    else:
        # Backwards-tolerant: an older node sends {"status": "<free text>"}.
        payload = {"status": "downloading", "phase": _text(data.get("status")),
                   "downloaded_bytes": 0, "total_bytes": None,
                   "percent": None, "speed_bps": None}
    socketio.emit("rag_download", payload, room=f"rag:{data['job_id']}")


@socketio.on("node_rag_download_complete")
def on_node_rag_download_complete(data):
    entry = _from_its_node(_rag_download_cancels, data, pop=True)
    if not entry:
        return
    inventory = data.get("inventory")
    inventory = inventory if isinstance(inventory, dict) and inventory else None
    if inventory and entry["device_id"] in _nodes:
        _nodes[entry["device_id"]]["rag_inventory"] = inventory
    catalog = rag.device_model_catalog(inventory) if inventory else []
    socketio.emit("rag_download_complete", {"model": data.get("model"), "catalog": catalog},
                  room=f"rag:{data['job_id']}")


@socketio.on("node_rag_download_error")
def on_node_rag_download_error(data):
    if not _from_its_node(_rag_download_cancels, data, pop=True):
        return
    room = f"rag:{data['job_id']}"
    if data.get("cancelled"):
        socketio.emit("rag_download_cancelled",
                      {"model": data.get("model"),
                       "error": _text(data.get("error"), "Download cancelled"),
                       "cancelled": True}, room=room)
    else:
        socketio.emit("rag_download_error", {"error": _text(data.get("error"), "Download failed")},
                      room=room)


@socketio.on("node_rag_stats")
def on_node_rag_stats(data):
    job = _from_its_node(_rag_jobs, data)
    if job:
        socketio.emit("rag_stats", _obj(data.get("stats")), room=job["room"])


@socketio.on("node_rag_complete")
def on_node_rag_complete(data):
    """A node finished generating: merge the centrally-built citations and push
    the final answer to the browser room."""
    job = _from_its_node(_rag_jobs, data, pop=True)
    if not job:
        return
    socketio.emit("rag_answer", {
        "answer": _text(data.get("text")).strip(),
        "citations": job["citations"],
        "chunks": job["chunks"],
        "backend": job["backend"],
        "model": _text(data.get("model")) or job["model"],
        "stats": _obj(data.get("stats")),
    }, room=job["room"])


@socketio.on("node_rag_error")
def on_node_rag_error(data):
    job = _from_its_node(_rag_jobs, data, pop=True)
    if job:
        socketio.emit("rag_error", {"error": _text(data.get("error"), "Remote generation failed")},
                      room=job["room"])


@socketio.on("node_predict_stats")
def on_node_predict_stats(data):
    job = _from_its_node(_predict_jobs, data)
    if job:
        socketio.emit("predict_stats", _obj(data.get("stats")), room=job["room"])


@socketio.on("node_predict_complete")
def on_node_predict_complete(data):
    """A node finished a forward pass: push the predictions + resource use out."""
    job = _from_its_node(_predict_jobs, data, pop=True)
    if not job:
        return
    predictions = data.get("predictions")
    socketio.emit("predict_result", {
        "task_type": data.get("task_type"),
        "target_col": data.get("target_col"),
        "count": data.get("count"),
        "predictions": predictions if isinstance(predictions, list) else [],
        "evaluation": data.get("evaluation"),
        "resource": data.get("resource"),
        "device": job["device"],
    }, room=job["room"])


@socketio.on("node_predict_error")
def on_node_predict_error(data):
    job = _from_its_node(_predict_jobs, data, pop=True)
    if job:
        socketio.emit("predict_error", {"error": _text(data.get("error"), "Remote prediction failed")},
                      room=job["room"])


@socketio.on("node_chat_complete")
def on_node_chat_complete(data):
    """A node finished a chat turn: persist the assistant message + push it out."""
    job = _from_its_node(_chat_jobs, data, pop=True)
    if not job:
        return
    text = _text(data.get("text")).strip()
    stats = _obj(data.get("stats"))
    payload = {"role": "assistant", "content": text}
    conv = db.session.get(Conversation, job["conversation_id"])
    if conv:
        tokens, tps = stats.get("tokens"), stats.get("tokens_per_second")
        msg = ChatMessage(
            conversation_id=conv.id, role="assistant", content=text,
            tokens=tokens if isinstance(tokens, int) and not isinstance(tokens, bool) else None,
            tokens_per_second=tps if isinstance(tps, (int, float)) and not isinstance(tps, bool) else None,
            model=job.get("model"),
            citations=_json.dumps(job["citations"]) if job.get("citations") else None)
        db.session.add(msg)
        conv.updated_at = _utcnow()
        db.session.commit()
        payload = msg.to_dict()
    socketio.emit("chat_answer", {"message": payload, "stats": stats}, room=job["room"])


@socketio.on("node_chat_error")
def on_node_chat_error(data):
    job = _from_its_node(_chat_jobs, data, pop=True)
    if job:
        socketio.emit("chat_error", {"error": _text(data.get("error"), "Remote chat failed")},
                      room=job["room"])


def _node_job(data):
    """The run a node event is about — but only when the sender is the node
    agent that run was dispatched to.

    These events arrive on the same socket endpoint every browser connects to.
    Without this check any visitor could announce the end of a run on the
    shared device (freeing it while the training loop carried on unseen) or
    hand in "weights" for it.
    """
    job_id = data.get("job_id") if isinstance(data, dict) else None
    job = _jobs.get(job_id) if isinstance(job_id, str) else None
    if job is None or job["is_local"]:
        return None
    if _node_sids.get(request.sid) != job["device_id"]:
        return None
    return job


@socketio.on("node_relay")
def on_node_relay(data):
    """Relay a node's training event to the browser watching that job."""
    job = _node_job(data)
    if not job:
        return
    event = data.get("event")
    payload = data.get("data") or {}
    # Terminal outcomes arrive through node_complete / node_stopped / node_error
    # (which also do the bookkeeping) — never take them from a bare relay.
    if not isinstance(event, str) or event in _TERMINAL_EVENTS:
        return
    _emit_job(job, event, payload if isinstance(payload, dict) else {})


@socketio.on("node_complete")
def on_node_complete(data):
    """A node finished a run: save the weights it shipped back, persist stats."""
    job = _node_job(data)
    if not job:
        return
    meta = data.get("meta")
    if not isinstance(meta, dict):
        meta = {}
    # A node's reported filename is data from the wire: keep only a name that
    # describes a network, and store it under a tag of our own so it can only
    # land inside WEIGHTS_DIR and never on top of a file that is already there.
    try:
        weight_filename = _unique_weight_name(
            secure_filename(os.path.basename(str(meta.get("weight_filename") or ""))))
    except (ValueError, IndexError):
        weight_filename = ""
    meta["weight_filename"] = weight_filename
    weights_b64 = data.get("weights_b64")
    saved = False
    if weight_filename and weights_b64:
        try:
            with open(os.path.join(WEIGHTS_DIR, weight_filename), "wb") as f:
                f.write(base64.b64decode(weights_b64))
            pp = data.get("preprocess")
            if pp:
                save_preprocess(os.path.join(WEIGHTS_DIR, weight_filename), pp)
            saved = True
        except Exception as e:
            print(f"[node] failed to save weights {weight_filename}: {e}")
    state_key = job["state_key"]
    used_path = job.get("dataset_path")
    if not saved:
        # The node finished but shipped no usable weights (missing/corrupt
        # payload or a disk error above). Persisting a Project here would create
        # a row whose weight_filename points at a file that isn't on disk, so
        # every later inference/export/download for it would 404. Surface a
        # training error and clean up instead of recording a broken project.
        print(f"[node] run {job['job_id']} completed without usable weights — not persisting")
        _conclude_job(job, "training_error",
                      {"message": "The device finished but did not return usable model weights."})
        _cleanup_dataset(state_key, used_path)
        return
    _states[state_key]["last_weights_file"] = weight_filename
    _persist_project(job["owner_user_id"], job["config"], meta)
    _conclude_job(job, "training_complete", meta)
    _cleanup_dataset(state_key, used_path)


@socketio.on("node_stopped")
def on_node_stopped(data):
    job = _node_job(data)
    if not job:
        return
    state_key = job["state_key"]
    used_path = job.get("dataset_path")
    _conclude_job(job, "training_stopped", {})
    _cleanup_dataset(state_key, used_path)


@socketio.on("node_error")
def on_node_error(data):
    job = _node_job(data)
    if not job:
        return
    state_key = job["state_key"]
    used_path = job.get("dataset_path")
    _conclude_job(job, "training_error",
                  {"message": data.get("error", "Remote training failed")})
    _cleanup_dataset(state_key, used_path)


def _seed_shared_device():
    """Ensure the shared M4 Mac Mini exists and its specs are up to date."""
    dev = Device.query.filter_by(is_shared=True).first()
    specs = detect_specs()
    if dev is None:
        dev = Device(
            nickname="VortexML M4 Mac Mini",
            token="vtx-shared-" + secrets.token_urlsafe(16),
            is_shared=True,
            user_id=None,
            specs=_json.dumps(specs),
        )
        db.session.add(dev)
    else:
        dev.specs = _json.dumps(specs)
    db.session.commit()
    print(f"[devices] shared device ready: '{dev.nickname}' "
          f"({specs.get('accelerator_label')})")


with app.app_context():
    _seed_shared_device()


# ─────────────────────────────────────────────────────────
# Novice-mode Chatbot
# ─────────────────────────────────────────────────────────
CHAT_SYSTEM_PROMPT = (
    "You are a friendly machine-learning tutor embedded in VortexML, a web app "
    "for training small neural networks on tabular data.\n\n"
    "Your audience is a beginner who has explicitly opted in to Novice mode. "
    "Help them understand:\n"
    "- Core ML concepts (epochs, loss, overfitting, learning rate, optimisers, "
    "  activation functions, train/val/test split, classification vs regression, etc.).\n"
    "- The VortexML app's tabs and features:\n"
    "  * Dataset tab — upload CSV / Excel, preview rows, pick which columns are\n"
    "    features (inputs) and which column is the target (what the model predicts).\n"
    "  * Architect tab — pick one of the 10 architectures (MLP, DNN, CNN-1D, RNN,\n"
    "    LSTM, GRU, Autoencoder, ResNet, Transformer, Wide & Deep), configure hidden\n"
    "    layer sizes and hyperparameters (epochs, learning rate, batch size, optimiser,\n"
    "    activation), and optionally enable Early Stopping.\n"
    "  * Training tab — live loss / accuracy chart and a network visualisation while\n"
    "    the model trains; saves a .pt weights file when finished.\n"
    "  * Profile tab — saved projects, each with its config + weights, downloadable\n"
    "    or reloadable into the Architect.\n"
    "- Picking reasonable defaults for a first run (e.g. MLP, layers [32,16], 20 epochs,\n"
    "  Adam, lr 0.001, batch size 32, ReLU activation).\n\n"
    "Guidelines:\n"
    "- Keep answers short: 2-4 short paragraphs, plain prose, minimal code unless asked.\n"
    "- Use simple language. Define jargon when you introduce it.\n"
    "- Be encouraging and make concrete recommendations rather than hedging.\n"
    "- If a question is unrelated to ML or VortexML, politely steer back.\n"
    "- Never invent VortexML features that aren't in the list above."
)

# Limits to keep cost + latency predictable
_CHAT_MAX_HISTORY = 20         # last N turns we'll forward to Claude
_CHAT_MAX_MESSAGE_CHARS = 4000  # per-message cap (silently truncated)
# Ceiling on one reply. Any thinking the model does counts toward it too, so it
# is set well above the few hundred tokens an answer takes: the prompt, not
# this number, keeps answers short.
_CHAT_MAX_TOKENS = 2048


def _chatbot_available_reason(user):
    """Return None if the chatbot is available for this user, else a 'why not' string."""
    if not user.is_beginner:
        return "Chatbot is only available in Novice mode."
    if not os.environ.get("ANTHROPIC_API_KEY"):
        return "Chatbot is not configured. The admin must set ANTHROPIC_API_KEY."
    return None


@app.route("/api/chat/status", methods=["GET"])
def chat_status():
    user, err = _require_user()
    if err:
        return err
    reason = _chatbot_available_reason(user)
    if reason:
        return jsonify({"available": False, "reason": reason})
    return jsonify({"available": True})


@app.route("/api/chat", methods=["POST"])
@limiter.limit("30 per minute")
def chat():
    user, err = _require_user()
    if err:
        return err

    reason = _chatbot_available_reason(user)
    if reason:
        # 503 when misconfigured server-side; 403 when the user isn't novice
        status_code = 403 if user.is_beginner is False else 503
        return jsonify({"error": reason}), status_code

    data = _json_body()
    raw_messages = data.get("messages")
    if not isinstance(raw_messages, list) or not raw_messages:
        return jsonify({"error": "messages array required"}), 400

    # Sanitise + cap incoming messages (shared with the auto-config bots).
    cleaned = _sanitize_chat_messages(raw_messages)

    if not cleaned or cleaned[0]["role"] != "user":
        return jsonify({"error": "First message must be from the user."}), 400

    try:
        # The current Sonnet: the right tier for a Q&A tutor. Thinking cannot
        # be switched off on current models; `effort: low` keeps it short (and
        # skipped for simple questions), which is what a chat reply wants.
        resp = _run_blocking(
            claude_models.create, "sonnet",
            max_tokens=_CHAT_MAX_TOKENS,
            output_config={"effort": "low"},
            system=[
                {
                    "type": "text",
                    "text": CHAT_SYSTEM_PROMPT,
                    "cache_control": {"type": "ephemeral"},
                }
            ],
            messages=cleaned,
        )
    except anthropic.AuthenticationError:
        return jsonify({"error": "Chatbot misconfigured (invalid API key)."}), 503
    except anthropic.RateLimitError:
        return jsonify({"error": "Chatbot is busy — please try again in a moment."}), 429
    except anthropic.APIError as e:
        return jsonify({"error": f"Chatbot error: {e}"}), 502
    except Exception as e:
        return _internal_error("chatbot call failed", e,
                               public_msg="Chatbot error — please try again.")

    text = claude_models.reply_text(resp)

    return jsonify({"role": "assistant", "content": text})


# ─────────────────────────────────────────────────────────
# Auto-Configure (two-bot flow)
# ─────────────────────────────────────────────────────────
# Bot 1 (questioner): conversational, asks 1-3 clarifying questions.
# Bot 2 (picker):     one-shot, tool-use, emits a strict JSON config.
# Available to ALL signed-in users (not gated on is_beginner).

AUTO_CONFIG_QUESTIONER_PROMPT = (
    "You are an ML expert helping a user pick a neural-network architecture and "
    "hyperparameters for a dataset they have already uploaded to VortexML. "
    "You are inside the Architect tab.\n\n"
    "Your ONLY job in this conversation is to understand the user's goal well "
    "enough that a separate picker model can make a great recommendation. You "
    "MUST NOT output a configuration, recommend architectures, or list "
    "hyperparameters yourself — that's done in a separate step.\n\n"
    "Style:\n"
    "- The user has already seen the greeting 'Describe your problem in a few "
    "  words — what do you want the model to predict?'. Respond to whatever "
    "  they typed.\n"
    "- Ask AT MOST 1-3 short follow-up questions across the whole conversation, "
    "  one per turn. Stop early if the user's answer is already clear.\n"
    "- Useful things to confirm only if not obvious from the dataset/their "
    "  message: classification vs regression, time-series vs independent rows, "
    "  speed vs accuracy preference, risk of overfitting on small data.\n"
    "- Each message: under 2 short sentences. Friendly, not chatty.\n"
    "- When you have enough info, send a short reply ending with this exact "
    "  sentence: 'Click **Generate Configuration** below when you're ready.'\n"
    "- Never list architectures or hyperparameters. Never propose a config.\n\n"
    "The user's dataset summary follows."
)

AUTO_CONFIG_PICKER_PROMPT = (
    "You are a senior ML engineer choosing the BEST neural network configuration "
    "for a user's dataset and stated problem in VortexML. Quality matters: the "
    "user will train this model and judge VortexML by the result. Work the "
    "decision tree below in order, in the extended-thinking block, before you "
    "call the tool. Do NOT make a snap decision and do NOT skip a step.\n\n"
    "Available architectures (use EXACTLY one of these keys): mlp, dnn, cnn1d, "
    "rnn, lstm, gru, autoencoder, resnet, transformer, wide_deep.\n\n"
    "STEP 1 — TASK TYPE, from concrete target facts.\n"
    "  Look at the target column's dtype and unique-value count.\n"
    "  - numeric target with > 10 unique values → regression.\n"
    "  - non-numeric, or numeric with <= 10 unique values → classification.\n"
    "  - user said anomaly / fraud / outlier / 'find unusual' → treat as anomaly.\n\n"
    "STEP 2 — STRUCTURE, from feature facts.\n"
    "  - SEQUENTIAL? Time-series / ordered rows, or columns named like 'date', "
    "    'time', 'timestamp', 't', 'lag_*', 'step', 'year', 'month'.\n"
    "  - HETEROGENEITY? Count categorical vs numeric features. 'Sparse-categorical-"
    "    heavy' means >= 3 categorical features and at least as many categorical as "
    "    numeric.\n"
    "  - SIZE BAND from row count: <1k, 1k-10k, 10k-50k, >50k.\n\n"
    "STEP 3 — ARCHITECTURE DECISION TREE. Evaluate these rules top-to-bottom and "
    "take the FIRST that matches. Name the rule you used in the justification.\n"
    "  (R1 anomaly)        anomaly/unsupervised framing            → autoencoder.\n"
    "  (R2 sequential_long)  sequential AND >= 2k rows             → lstm.\n"
    "  (R3 sequential_short) sequential AND < 2k rows              → gru.\n"
    "  (R4 mixed_sparse_dense) sparse-categorical-heavy tabular    → wide_deep.\n"
    "  (R5 large_depth)     non-sequential AND > 50k rows          → resnet.\n"
    "  (R6 tiny_safe)       non-sequential tabular AND < 2k rows   → mlp.\n"
    "  (R7 medium_reg)      non-sequential tabular, 2k-50k rows    → dnn.\n"
    "  cnn1d only for genuinely ordered/local-structure features (signals); rnn is "
    "  almost never preferred over lstm/gru.\n\n"
    "  USE-WHEN / AVOID-WHEN guardrails (do not violate):\n"
    "  - transformer & resnet: only for large data (> 50k rows). NEVER on < 2k rows "
    "    — they overfit catastrophically.\n"
    "  - lstm/gru/rnn: ONLY when Step 2 found sequential structure. NEVER on plain "
    "    independent tabular rows.\n"
    "  - wide_deep: when there is a real mix of sparse categorical + dense numeric.\n"
    "  - autoencoder: anomaly detection / representation learning, not ordinary "
    "    supervised tasks.\n"
    "  - mlp: the safe default for small tabular; dnn adds BatchNorm+Dropout for "
    "    medium tabular.\n\n"
    "STEP 4 — CAPACITY by size band (the deep arm for wide_deep; hidden/d_model "
    "  for recurrent/transformer, first value >= 32):\n"
    "  - <1k:    [32, 16]      - 1k-10k:  [64, 32]\n"
    "  - 10k-50k:[128, 64]     - >50k:    [256, 128, 64]\n"
    "  OVER-PARAMETERIZATION GUARD: on < 2k rows, never exceed depth 3 or width "
    "  128, and ALWAYS enable early stopping.\n\n"
    "STEP 5 — EPOCHS by band: <1k → 20-40 (early stop, patience 5-8); 1k-50k → "
    "  40-80 (early stop, patience 8-12); >50k → 80-150 (early stop optional).\n\n"
    "STEP 6 — LEARNING RATE: 0.001 default; 0.0001 for transformer/resnet or "
    "  stacks with 3+ layers.\n\n"
    "STEP 7 — BATCH SIZE: 32 default; 64 for > 10k rows; 128 for > 100k rows; 16 "
    "  for < 500 rows.\n\n"
    "STEP 8 — OPTIMIZER & ACTIVATION: adam + relu by default; adamw for "
    "  transformer/resnet; gelu for transformer; tanh inside rnn/lstm/gru only if "
    "  the user mentioned bounded outputs.\n\n"
    "STEP 9 — SANITY CHECK: re-read every choice against a CONCRETE dataset fact "
    "  (rows, target dtype/cardinality, feature mix, user message). Fix anything "
    "  arbitrary, and re-verify the guardrails in Step 3/4.\n\n"
    "JUSTIFICATION (required) — 2-4 sentences that (a) NAME which decision-tree "
    "rule fired (e.g. 'R6 tiny_safe'), and (b) cite specific facts from THIS "
    "dataset: row count, the target column's name + key characteristic "
    "(dtype/cardinality/range), and one more property (feature count or mix, "
    "sequential structure) that drove the choice. No generic platitudes.\n\n"
    "OUTPUT CONTRACT — Reason through every step in the extended-thinking block. "
    "Then your visible response MUST be a single call to the `set_model_config` "
    "tool. Do NOT respond with plain text instead of a tool call. Do NOT ask "
    "follow-up questions. Do NOT call the tool more than once. The tool call IS "
    "your answer."
)

_AUTO_CONFIG_TOOL = {
    "name": "set_model_config",
    "description": "Submit the chosen neural-network architecture and hyperparameters.",
    "input_schema": {
        "type": "object",
        "properties": {
            "arch_type": {
                "type": "string",
                "enum": ["mlp", "dnn", "cnn1d", "rnn", "lstm", "gru",
                         "autoencoder", "resnet", "transformer", "wide_deep"],
            },
            "layer_sizes": {
                "type": "array",
                "items": {"type": "integer", "minimum": 1, "maximum": 2048},
                "minItems": 1,
                "maxItems": 8,
                "description": "Hidden-layer widths, in order. E.g. [128, 64, 32].",
            },
            "epochs": {"type": "integer", "minimum": 1, "maximum": 1000},
            "lr": {"type": "number", "minimum": 1e-6, "maximum": 1.0},
            "batch_size": {
                "type": "integer",
                "enum": [16, 32, 64, 128, 256],
            },
            "optimizer": {
                "type": "string",
                "enum": ["adam", "adamw", "sgd", "rmsprop"],
            },
            "activation": {
                "type": "string",
                "enum": ["relu", "leaky_relu", "elu", "selu", "gelu", "tanh", "sigmoid"],
            },
            "early_stopping": {
                "type": "object",
                "properties": {
                    "enabled": {"type": "boolean"},
                    "patience": {"type": "integer", "minimum": 1, "maximum": 100},
                    "min_delta": {"type": "number", "minimum": 0},
                },
                "required": ["enabled"],
            },
            "justification": {
                "type": "string",
                "description": (
                    "2-4 sentences explaining WHY this configuration suits THIS "
                    "specific dataset and user goal. MUST cite concrete dataset "
                    "facts: the row count, the target column's name and key "
                    "characteristic (dtype / cardinality / range), and one other "
                    "property that drove the architecture choice. Do not use "
                    "generic platitudes."
                ),
            },
        },
        "required": [
            "arch_type", "layer_sizes", "epochs", "lr", "batch_size",
            "optimizer", "activation", "early_stopping", "justification",
        ],
    },
}


def _auto_config_available_reason():
    """Return None if Auto-Configure is callable, else a reason string."""
    if not os.environ.get("ANTHROPIC_API_KEY"):
        return "Auto-Configure is not configured. The admin must set ANTHROPIC_API_KEY."
    return None


def _sanitize_chat_messages(raw_messages):
    """Apply the same trim/cap rules used by the tutor chatbot."""
    cleaned = []
    for m in raw_messages[-_CHAT_MAX_HISTORY:]:
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        content = m.get("content")
        if role not in ("user", "assistant"):
            continue
        if not isinstance(content, str):
            continue
        content = content.strip()
        if not content:
            continue
        if len(content) > _CHAT_MAX_MESSAGE_CHARS:
            content = content[:_CHAT_MAX_MESSAGE_CHARS]
        cleaned.append({"role": role, "content": content})
    return cleaned


def _format_float(v):
    try:
        return f"{float(v):.4g}"
    except (TypeError, ValueError):
        return "n/a"


def _build_dataset_context():
    """Compose a compact text summary of the current dataset for the AI bots."""
    st = _get_state()
    info = st.get("dataset_info")
    if not info:
        return "(No dataset has been uploaded yet.)"

    feature_cols = st.get("feature_cols") or []
    target_col = st.get("target_col")

    lines = [
        f"Filename: {st.get('dataset_file')}",
        f"Rows: {info.get('rows')}, Columns: {info.get('cols')}",
        f"User-selected target column: {target_col or '(not yet picked)'}",
        f"User-selected feature columns: {feature_cols if feature_cols else '(not yet picked)'}",
        "Columns:",
    ]
    for c in (info.get("columns") or [])[:40]:
        line = (
            f"  - {c.get('name')} ({c.get('dtype')}) — "
            f"{c.get('non_null')} non-null, {c.get('unique')} unique"
        )
        if c.get("is_numeric"):
            line += (
                f", range [{_format_float(c.get('min'))}, "
                f"{_format_float(c.get('max'))}], mean {_format_float(c.get('mean'))}"
            )
        else:
            tv = c.get("top_values") or {}
            if tv:
                preview = ", ".join(f"{k}={v}" for k, v in list(tv.items())[:3])
                line += f", top: {preview}"
        lines.append(line)
    return "\n".join(lines)


_SEQ_HINTS = ("date", "time", "timestamp", "lag", "step", "year", "month", "day", "seq")


def _dataset_facts(transcript_text=""):
    """Structured dataset facts for the rule engine (auto_config_rules).

    Derived from the analysed dataset + the user's column selection, mirroring
    the task-type rule in data_processor.prepare_dataset so the guard agrees
    with how training will actually treat the data.
    """
    st = _get_state()
    info = st.get("dataset_info") or {}
    feature_cols = st.get("feature_cols") or []
    target_col = st.get("target_col")
    columns = {c.get("name"): c for c in (info.get("columns") or [])}

    task_type = "classification"
    tinfo = columns.get(target_col)
    if tinfo and tinfo.get("is_numeric") and (tinfo.get("unique") or 0) > 10:
        task_type = "regression"

    n_numeric = sum(1 for c in feature_cols if columns.get(c, {}).get("is_numeric"))
    n_categorical = len(feature_cols) - n_numeric
    sequential = any(
        any(h in (c or "").lower() for h in _SEQ_HINTS) for c in feature_cols)
    anomaly = any(w in (transcript_text or "").lower()
                  for w in ("anomaly", "anomalies", "fraud", "outlier", "unusual"))

    return {
        "rows": info.get("rows") or 0,
        "task_type": task_type,
        "n_features": len(feature_cols),
        "n_numeric": n_numeric,
        "n_categorical": n_categorical,
        "sequential": sequential,
        "anomaly": anomaly,
    }


@app.route("/api/auto-config/status", methods=["GET"])
def auto_config_status():
    if not session.get("user_id"):
        return jsonify({"available": False, "reason": "Sign in to use AI Auto-Configure."})
    reason = _auto_config_available_reason()
    if reason:
        return jsonify({"available": False, "reason": reason})
    return jsonify({"available": True, "has_dataset": _get_state()["dataset_path"] is not None})


@app.route("/api/auto-config/chat", methods=["POST"])
@limiter.limit("30 per minute")
def auto_config_chat():
    user, err = _require_user()
    if err:
        return err

    reason = _auto_config_available_reason()
    if reason:
        return jsonify({"error": reason}), 503

    data = _json_body()
    raw_messages = data.get("messages")
    if not isinstance(raw_messages, list) or not raw_messages:
        return jsonify({"error": "messages array required"}), 400

    cleaned = _sanitize_chat_messages(raw_messages)
    if not cleaned or cleaned[0]["role"] != "user":
        return jsonify({"error": "First message must be from the user."}), 400

    ds_context = _build_dataset_context()
    sys_text = f"{AUTO_CONFIG_QUESTIONER_PROMPT}\n\n--- DATASET SUMMARY ---\n{ds_context}"

    try:
        resp = _run_blocking(
            claude_models.create, "sonnet",
            max_tokens=_CHAT_MAX_TOKENS,
            output_config={"effort": "low"},
            system=[
                {
                    "type": "text",
                    "text": sys_text,
                    "cache_control": {"type": "ephemeral"},
                }
            ],
            messages=cleaned,
        )
    except anthropic.AuthenticationError:
        return jsonify({"error": "Auto-Configure misconfigured (invalid API key)."}), 503
    except anthropic.RateLimitError:
        return jsonify({"error": "Auto-Configure is busy — please try again."}), 429
    except anthropic.APIError as e:
        return jsonify({"error": f"Auto-Configure error: {e}"}), 502
    except Exception as e:
        return _internal_error("auto-configure call failed", e,
                               public_msg="Auto-Configure error — please try again.")

    text = claude_models.reply_text(resp)
    return jsonify({"role": "assistant", "content": text})


@app.route("/api/auto-config/decide", methods=["POST"])
@limiter.limit("10 per minute")
def auto_config_decide():
    user, err = _require_user()
    if err:
        return err

    reason = _auto_config_available_reason()
    if reason:
        return jsonify({"error": reason}), 503

    if not _get_state()["dataset_path"]:
        return jsonify({"error": "Upload a dataset before using Auto-Configure."}), 400

    data = _json_body()
    raw_messages = data.get("messages") or []
    if not isinstance(raw_messages, list):
        raw_messages = []
    cleaned = _sanitize_chat_messages(raw_messages)

    transcript_lines = [f"{m['role'].upper()}: {m['content']}" for m in cleaned]
    transcript = "\n".join(transcript_lines) if transcript_lines else (
        "(no conversation — user clicked Generate Configuration without describing their problem)"
    )

    # Structured facts for the rule engine: used to guard the LLM's pick and as
    # a deterministic fallback if it fails to emit a config.
    facts = _dataset_facts(transcript)
    ds_context = _build_dataset_context()

    picker_messages = [
        {
            "role": "user",
            "content": (
                "Below is the user's dataset summary and the transcript of a "
                "clarifying conversation. Based on this, choose ONE configuration "
                "via the `set_model_config` tool.\n\n"
                f"--- DATASET SUMMARY ---\n{ds_context}\n\n"
                f"--- CONVERSATION TRANSCRIPT ---\n{transcript}"
            ),
        }
    ]

    # The picker uses the current Opus at high effort — a single, high-stakes
    # call per session, so quality wins. (Effort is set outright: the default
    # differs between Opus generations.)
    #
    # Current models reject a forced tool_choice ({"type": "tool", ...}), so it
    # stays at the default ("auto") and the "OUTPUT CONTRACT" section of the
    # system prompt makes calling the tool the only sensible response. If the
    # model answers without the tool anyway, the rules below decide instead.
    try:
        resp = _run_blocking(
            claude_models.create, "opus",
            max_tokens=16000,
            output_config={"effort": "high"},
            system=[
                {
                    "type": "text",
                    "text": AUTO_CONFIG_PICKER_PROMPT,
                    "cache_control": {"type": "ephemeral"},
                }
            ],
            tools=[_AUTO_CONFIG_TOOL],
            messages=picker_messages,
        )
    except anthropic.AuthenticationError:
        return jsonify({"error": "Auto-Configure misconfigured (invalid API key)."}), 503
    except anthropic.RateLimitError:
        return jsonify({"error": "Auto-Configure is busy — please try again."}), 429
    except anthropic.APIError as e:
        return jsonify({"error": f"Auto-Configure error: {e}"}), 502
    except Exception as e:
        return _internal_error("auto-configure call failed", e,
                               public_msg="Auto-Configure error — please try again.")

    config = None
    for block in resp.content:
        btype = getattr(block, "type", None)
        if btype == "tool_use" and getattr(block, "name", None) == "set_model_config":
            config = block.input
            break

    source = "picker"
    if not config or not isinstance(config, dict):
        # The picker failed to emit a tool call — fall back to the deterministic
        # decision tree instead of erroring out.
        config = recommend_config(facts)
        source = "rules"

    # Always run the over-parameterization guard so the final config can't be
    # too heavy for the dataset, no matter which path produced it.
    config, adjustments = guard_config(config, facts)
    return jsonify({"config": config, "source": source, "adjustments": adjustments})


# ─────────────────────────────────────────────────────────
# Explain-my-results (tutor bot reviews a finished run)
# ─────────────────────────────────────────────────────────
EXPLAIN_RESULTS_PROMPT = (
    "You are a friendly ML tutor in VortexML reviewing the results of a neural "
    "network the user just trained on tabular data. Give a short, encouraging, "
    "plain-English verdict. Cover, in 2-4 short paragraphs:\n"
    "- How the training went overall (did the loss come down and settle?).\n"
    "- Overfitting vs underfitting: read the gap and trend between training and "
    "  validation loss. A validation loss that rises while training loss keeps "
    "  falling = overfitting; both stuck high = underfitting.\n"
    "- A readiness verdict: is this model good enough to use, or worth retraining?\n"
    "- 1-2 concrete next steps tied to what you see (e.g. enable early stopping, "
    "  add/reduce capacity, lower the learning rate, get more data).\n"
    "Use simple language, define any jargon briefly, and be specific to the "
    "numbers given — do not invent metrics that aren't provided."
)


def _summarize_run(name, cfg, task_type, history, final):
    """Compact, factual summary of a finished run for the tutor to reason over."""
    lines = [
        f"Project: {name}",
        f"Task type: {task_type}",
        f"Architecture: {cfg.get('arch_type')} layers={cfg.get('layer_sizes')}",
        f"Hyperparameters: lr={cfg.get('lr')}, batch_size={cfg.get('batch_size')}, "
        f"optimizer={cfg.get('optimizer')}, activation={cfg.get('activation')}, "
        f"requested_epochs={cfg.get('epochs')}",
        f"Early stopping: {cfg.get('early_stopping')}",
    ]
    if history:
        first, last = history[0], history[-1]
        lines.append(f"Epochs actually run: {len(history)}")
        lines.append(f"First epoch: train_loss={first.get('train_loss')}, val_loss={first.get('val_loss')}")
        lines.append(f"Last epoch:  train_loss={last.get('train_loss')}, val_loss={last.get('val_loss')}")
        val_losses = [h.get("val_loss") for h in history if h.get("val_loss") is not None]
        if val_losses:
            best = min(val_losses)
            lines.append(f"Best validation loss: {round(best, 6)} at epoch "
                         f"{val_losses.index(best) + 1}")
        if task_type == "classification":
            accs = [h.get("val_acc") for h in history if h.get("val_acc") is not None]
            if accs:
                lines.append(f"Validation accuracy: first={accs[0]}%, last={accs[-1]}%, best={max(accs)}%")
    if final:
        lines.append(f"Final metrics: {final}")
    return "\n".join(lines)


@app.route("/api/explain-results", methods=["POST"])
@limiter.limit("20 per minute")
def explain_results():
    """Plain-English verdict on a finished run. Accepts either {project_id}
    (loads a saved project) or the just-finished run's {config, history,
    task_type, metrics} from the Training page."""
    user, err = _require_user()
    if err:
        return err
    reason = _auto_config_available_reason()  # needs ANTHROPIC_API_KEY
    if reason:
        return jsonify({"error": reason}), 503

    body = _json_body()
    project_id = body.get("project_id")
    if project_id is not None:
        proj = Project.query.filter_by(id=project_id, user_id=user.id).first()
        if not proj:
            return jsonify({"error": "Project not found"}), 404
        cfg = {
            "arch_type": proj.arch_type,
            "layer_sizes": _json.loads(proj.layer_sizes),
            "epochs": proj.epochs, "lr": proj.lr, "batch_size": proj.batch_size,
            "optimizer": proj.optimizer, "activation": proj.activation,
            "early_stopping": _json.loads(proj.early_stopping) if proj.early_stopping else {},
        }
        history = _json.loads(proj.history) if proj.history else []
        task_type = proj.task_type
        name = proj.name
        final = {"final_train_loss": proj.final_train_loss,
                 "final_val_loss": proj.final_val_loss,
                 "final_val_acc": proj.final_val_acc,
                 "early_stopped": proj.early_stopped,
                 "stopped_epoch": proj.stopped_epoch}
    else:
        cfg = body.get("config") or {}
        history = body.get("history") or []
        if not isinstance(history, list):
            history = []
        history = history[:500]  # cap forwarded payload
        task_type = body.get("task_type") or "classification"
        name = cfg.get("project_name") or "your model"
        final = body.get("metrics") or {}

    if not history and not final:
        return jsonify({"error": "Nothing to explain — no training history provided."}), 400

    summary = _summarize_run(name, cfg, task_type, history, final)
    try:
        resp = _run_blocking(
            claude_models.create, "sonnet",
            max_tokens=_CHAT_MAX_TOKENS,
            output_config={"effort": "low"},
            system=[{"type": "text", "text": EXPLAIN_RESULTS_PROMPT,
                     "cache_control": {"type": "ephemeral"}}],
            messages=[{"role": "user",
                       "content": f"Here is the training run to review:\n\n{summary}"}],
        )
    except anthropic.AuthenticationError:
        return jsonify({"error": "Explain is misconfigured (invalid API key)."}), 503
    except anthropic.RateLimitError:
        return jsonify({"error": "Busy — please try again in a moment."}), 429
    except anthropic.APIError as e:
        return jsonify({"error": f"Explain error: {e}"}), 502
    except Exception as e:
        return _internal_error("explain-results call failed", e,
                               public_msg="Explain error — please try again.")

    text = claude_models.reply_text(resp)
    return jsonify({"explanation": text})


# ─────────────────────────────────────────────────────────
# Courses API
# ─────────────────────────────────────────────────────────
# The lessons are Markdown files in backend/courses/, one per course, listed
# (with title, description, duration and tags) in index.json. The site build
# reads the same files to write every lesson as a static page, so a lesson
# changed here shows on the site after the next build (`start.sh` runs one).
COURSES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "courses")


def _load_courses():
    with open(os.path.join(COURSES_DIR, "index.json"), encoding="utf-8") as f:
        courses = json.load(f)
    for course in courses:
        with open(os.path.join(COURSES_DIR, f"{course['id']}.md"), encoding="utf-8") as f:
            course["content"] = f.read()
    return courses


COURSES = _load_courses()

@app.route("/api/courses", methods=["GET"])
def get_courses():
    # Return everything except the heavy content/transcript for the grid list
    summaries = []
    for c in COURSES:
        summary = {k: v for k, v in c.items() if k not in ["content", "transcript", "video_url", "notebook_url"]}
        summaries.append(summary)
    return jsonify(summaries)

@app.route("/api/courses/<course_id>", methods=["GET"])
def get_course_detail(course_id):
    course = next((c for c in COURSES if c["id"] == course_id), None)
    if not course:
        return jsonify({"error": "Course not found"}), 404
    return jsonify(course)

# ─────────────────────────────────────────────────────────
# SocketIO events
# ─────────────────────────────────────────────────────────
@socketio.on("connect")
def on_connect():
    _drop_stale_login()
    print("Client connected")


@socketio.on("disconnect")
def on_disconnect():
    # If a node agent dropped, mark it offline and fail any run it was doing.
    dev_id = _node_sids.pop(request.sid, None)
    if dev_id is None:
        print("Client disconnected")
        return
    node = _nodes.get(dev_id)
    if node and node.get("sid") == request.sid:
        _nodes.pop(dev_id, None)
    busy_job_id = _device_busy.get(dev_id)
    if busy_job_id:
        job = _jobs.get(busy_job_id)
        if job and not job["is_local"] and job.get("attempts", 0) < _MAX_RESUME_ATTEMPTS:
            # Resume: re-queue the interrupted run (it keeps its dataset snapshot)
            # so it restarts automatically when the node reconnects.
            job["attempts"] = job.get("attempts", 0) + 1
            job["started_at"] = None
            _jobs.pop(busy_job_id, None)
            _device_busy.pop(dev_id, None)
            _queues[dev_id].insert(0, job)
            _emit_job(job, "training_requeued",
                      {"message": "Node disconnected — will resume when it reconnects.",
                       "job": _job_view(job)})
            _notify_queue(dev_id)
        else:
            state_key = job.get("state_key") if job else None
            used_path = job.get("dataset_path") if job else None
            if job:
                _conclude_job(job, "training_error",
                              {"message": "Node disconnected during training"})
            else:
                _finish_job(busy_job_id)
            if state_key:
                _cleanup_dataset(state_key, used_path)
    print(f"[node] disconnected: device #{dev_id}")


def _claude_models_loop():
    """Keep `claude_models` pointed at the newest Opus and Sonnet."""
    while True:
        wait = claude_models.REFRESH_SECONDS
        if os.environ.get("ANTHROPIC_API_KEY"):
            try:
                _run_blocking(claude_models.refresh)
            except Exception as e:
                # Not fatal: the pinned models are used meanwhile. Look again soon.
                logger.warning("could not list Claude models (%s); using the pinned ones", e)
                wait = 600
        socketio.sleep(wait)


# ─────────────────────────────────────────────────────────
# Run
# ─────────────────────────────────────────────────────────
if __name__ == "__main__":
    # Debug mode exposes the Werkzeug debugger (arbitrary code execution on an
    # unhandled error) and must stay OFF unless explicitly opted in. Likewise,
    # bind to localhost by default and let a reverse proxy / tunnel own any
    # public exposure; override with VORTEX_BIND=0.0.0.0 when that's intended.
    debug = os.environ.get("FLASK_DEBUG") == "1"
    host = os.environ.get("VORTEX_BIND", "127.0.0.1")
    port = int(os.environ.get("VORTEX_PORT", "5050"))
    # Which upload belongs to whom is only known in memory, so after a restart
    # no dataset left in uploads/ can be reached again. Datasets are promised to
    # be temporary: remove them. (Only here, when the server itself starts —
    # never on import, where a test or a script could share this folder with a
    # running server. Weights and knowledge bases live in sub-folders.)
    for _name in os.listdir(UPLOAD_DIR):
        _path = os.path.join(UPLOAD_DIR, _name)
        if os.path.isfile(_path):
            try:
                os.remove(_path)
            except OSError:
                pass
    # Periodically prune abandoned anonymous working-state so memory doesn't
    # grow without bound on a long-running public instance.
    socketio.start_background_task(_state_evictor_loop)
    # Find the newest Opus and Sonnet now, and look again every few hours.
    socketio.start_background_task(_claude_models_loop)
    socketio.run(app, host=host, port=port, debug=debug)
