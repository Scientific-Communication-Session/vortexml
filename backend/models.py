import json
from datetime import datetime, timezone

from flask_sqlalchemy import SQLAlchemy
from werkzeug.security import generate_password_hash, check_password_hash

db = SQLAlchemy()


def _utcnow():
    """Return current UTC time as a naive datetime.

    Replaces the deprecated `datetime.utcnow()` (removed in a future Python).
    We strip tzinfo so it stays compatible with `db.DateTime` columns that
    don't enable `timezone=True` and with the existing `isoformat() + 'Z'`
    serialization in `to_dict`.
    """
    return datetime.now(timezone.utc).replace(tzinfo=None)

class User(db.Model):
    __tablename__ = 'users'

    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(120), unique=True, nullable=False, index=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    password_hash = db.Column(db.String(256), nullable=False)
    is_beginner = db.Column(db.Boolean, nullable=True) # Null until survey is completed
    # Part of every session's mark (see app._session_mark). Raising it signs out
    # every cookie issued before, including copies of it kept somewhere else.
    session_version = db.Column(db.Integer, nullable=False, default=0, server_default="0")

    projects = db.relationship('Project', backref='user', lazy='dynamic',
                               cascade='all, delete-orphan')
    devices = db.relationship('Device', backref='user', lazy='dynamic',
                              cascade='all, delete-orphan')
    knowledge_bases = db.relationship('KnowledgeBase', backref='user', lazy='dynamic',
                                      cascade='all, delete-orphan')
    conversations = db.relationship('Conversation', backref='user', lazy='dynamic',
                                    cascade='all, delete-orphan')

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)

    def to_dict(self):
        return {
            "id": self.id,
            "email": self.email,
            "username": self.username,
            "is_beginner": self.is_beginner
        }


class Project(db.Model):
    __tablename__ = 'projects'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'),
                        nullable=False, index=True)
    name = db.Column(db.String(120), nullable=False)
    arch_type = db.Column(db.String(40), nullable=False)
    # JSON-encoded configuration
    layer_sizes = db.Column(db.String(200), nullable=False)
    epochs = db.Column(db.Integer, nullable=False)
    lr = db.Column(db.Float, nullable=False)
    batch_size = db.Column(db.Integer, nullable=False)
    optimizer = db.Column(db.String(40), nullable=False)
    activation = db.Column(db.String(40), nullable=False)
    early_stopping = db.Column(db.String(200), nullable=True)  # JSON
    # Outcome
    task_type = db.Column(db.String(20), nullable=False)  # classification / regression
    input_dim = db.Column(db.Integer, nullable=True)
    output_dim = db.Column(db.Integer, nullable=True)
    final_train_loss = db.Column(db.Float, nullable=True)
    final_val_loss = db.Column(db.Float, nullable=True)
    final_val_acc = db.Column(db.Float, nullable=True)
    early_stopped = db.Column(db.Boolean, nullable=False, default=False)
    stopped_epoch = db.Column(db.Integer, nullable=True)
    history = db.Column(db.Text, nullable=True)  # JSON-encoded list of per-epoch dicts
    weight_filename = db.Column(db.String(255), nullable=False)
    created_at = db.Column(db.DateTime, default=_utcnow, nullable=False)

    def to_dict(self, include_history=False):
        d = {
            "id": self.id,
            "name": self.name,
            "arch_type": self.arch_type,
            "layer_sizes": json.loads(self.layer_sizes),
            "epochs": self.epochs,
            "lr": self.lr,
            "batch_size": self.batch_size,
            "optimizer": self.optimizer,
            "activation": self.activation,
            "early_stopping": json.loads(self.early_stopping) if self.early_stopping else None,
            "task_type": self.task_type,
            "input_dim": self.input_dim,
            "output_dim": self.output_dim,
            "final_train_loss": self.final_train_loss,
            "final_val_loss": self.final_val_loss,
            "final_val_acc": self.final_val_acc,
            "early_stopped": self.early_stopped,
            "stopped_epoch": self.stopped_epoch,
            "weight_filename": self.weight_filename,
            "created_at": self.created_at.isoformat() + "Z",
        }
        if include_history and self.history:
            d["history"] = json.loads(self.history)
        return d


class Device(db.Model):
    """A training device the user can pick from.

    Two kinds:
      * the shared M4 Mac Mini — `is_shared=True`, `user_id=None`, visible to
        everyone and trained on by the central server itself, and
      * personal nodes — `is_shared=False`, owned by one user, reachable via a
        downloaded node agent that pairs using `token`.
    """
    __tablename__ = 'devices'

    id = db.Column(db.Integer, primary_key=True)
    # NULL for the shared device; otherwise the owning user.
    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'),
                        nullable=True, index=True)
    nickname = db.Column(db.String(80), nullable=False)
    # Pairing secret baked into the node agent bundle. Also acts as the
    # device's API key — it links a node to exactly one account.
    token = db.Column(db.String(96), unique=True, nullable=False, index=True)
    is_shared = db.Column(db.Boolean, nullable=False, default=False)
    # JSON: {platform, chip, ram_gb, cpu_cores, gpu_cores, accelerator, ...}
    specs = db.Column(db.Text, nullable=True)
    last_seen = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=_utcnow, nullable=False)

    def to_dict(self, runtime=None, include_token=False):
        """Serialise for the API.

        `runtime` carries live, non-persisted fields (online/status/job + ETA)
        that the app server computes from in-memory state.
        """
        d = {
            "id": self.id,
            "nickname": self.nickname,
            "is_shared": self.is_shared,
            "owned": self.user_id is not None,
            "specs": json.loads(self.specs) if self.specs else None,
            "last_seen": self.last_seen.isoformat() + "Z" if self.last_seen else None,
            "created_at": self.created_at.isoformat() + "Z",
        }
        if include_token:
            d["token"] = self.token
        if runtime:
            d.update(runtime)
        return d


class KnowledgeBase(db.Model):
    """A RAG knowledge base: a named collection of a user's documents whose
    chunks + embeddings live on disk under uploads/rag/<id> (see rag.KBStore)."""
    __tablename__ = 'knowledge_bases'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'),
                        nullable=False, index=True)
    name = db.Column(db.String(120), nullable=False)
    embedder = db.Column(db.String(40), nullable=False, default='tfidf')
    chunk_size = db.Column(db.Integer, nullable=False, default=900)
    overlap = db.Column(db.Integer, nullable=False, default=150)
    n_docs = db.Column(db.Integer, nullable=False, default=0)
    n_chunks = db.Column(db.Integer, nullable=False, default=0)
    created_at = db.Column(db.DateTime, default=_utcnow, nullable=False)

    documents = db.relationship('Document', backref='knowledge_base', lazy='dynamic',
                                cascade='all, delete-orphan')

    def to_dict(self, include_docs=False):
        d = {
            "id": self.id,
            "name": self.name,
            "embedder": self.embedder,
            "chunk_size": self.chunk_size,
            "overlap": self.overlap,
            "n_docs": self.n_docs,
            "n_chunks": self.n_chunks,
            "created_at": self.created_at.isoformat() + "Z",
        }
        if include_docs:
            d["documents"] = [doc.to_dict() for doc in
                              self.documents.order_by(Document.created_at).all()]
        return d


class Document(db.Model):
    """One ingested file within a knowledge base (text is not stored verbatim;
    only its chunks live in the on-disk vector store)."""
    __tablename__ = 'rag_documents'

    id = db.Column(db.Integer, primary_key=True)
    kb_id = db.Column(db.Integer, db.ForeignKey('knowledge_bases.id', ondelete='CASCADE'),
                      nullable=False, index=True)
    filename = db.Column(db.String(255), nullable=False)
    char_count = db.Column(db.Integer, nullable=False, default=0)
    chunk_count = db.Column(db.Integer, nullable=False, default=0)
    created_at = db.Column(db.DateTime, default=_utcnow, nullable=False)

    def to_dict(self):
        return {
            "id": self.id,
            "filename": self.filename,
            "char_count": self.char_count,
            "chunk_count": self.chunk_count,
            "created_at": self.created_at.isoformat() + "Z",
        }


class Conversation(db.Model):
    """A ChatGPT-style conversation with one of the user's models. The generation
    settings (backend/model/device, optional knowledge base for RAG grounding)
    are pinned on the conversation."""
    __tablename__ = 'conversations'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'),
                        nullable=False, index=True)
    title = db.Column(db.String(200), nullable=False, default='New chat')
    backend = db.Column(db.String(40), nullable=False, default='cloud')
    model = db.Column(db.String(200), nullable=True)
    device_id = db.Column(db.Integer, nullable=True)   # null = shared M4
    kb_id = db.Column(db.Integer, nullable=True)        # optional RAG grounding
    reasoning = db.Column(db.Boolean, nullable=False, default=False)  # extended thinking
    created_at = db.Column(db.DateTime, default=_utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=_utcnow, onupdate=_utcnow, nullable=False)

    messages = db.relationship('ChatMessage', backref='conversation', lazy='dynamic',
                               cascade='all, delete-orphan')

    def to_dict(self, include_messages=False):
        d = {
            "id": self.id,
            "title": self.title,
            "backend": self.backend,
            "model": self.model,
            "device_id": self.device_id,
            "kb_id": self.kb_id,
            "reasoning": self.reasoning,
            "created_at": self.created_at.isoformat() + "Z",
            "updated_at": self.updated_at.isoformat() + "Z",
        }
        if include_messages:
            d["messages"] = [m.to_dict() for m in
                             self.messages.order_by(ChatMessage.id).all()]
        return d


class ChatMessage(db.Model):
    __tablename__ = 'chat_messages'

    id = db.Column(db.Integer, primary_key=True)
    conversation_id = db.Column(db.Integer, db.ForeignKey('conversations.id', ondelete='CASCADE'),
                                nullable=False, index=True)
    role = db.Column(db.String(16), nullable=False)  # user / assistant
    content = db.Column(db.Text, nullable=False)
    tokens = db.Column(db.Integer, nullable=True)
    tokens_per_second = db.Column(db.Float, nullable=True)
    model = db.Column(db.String(200), nullable=True)
    citations = db.Column(db.Text, nullable=True)  # JSON list (RAG grounding)
    reasoning = db.Column(db.Text, nullable=True)  # extended-thinking content
    created_at = db.Column(db.DateTime, default=_utcnow, nullable=False)

    def to_dict(self):
        return {
            "id": self.id,
            "role": self.role,
            "content": self.content,
            "tokens": self.tokens,
            "tokens_per_second": self.tokens_per_second,
            "model": self.model,
            "citations": json.loads(self.citations) if self.citations else None,
            "reasoning": self.reasoning,
            "created_at": self.created_at.isoformat() + "Z",
        }


class SalesInquiry(db.Model):
    """An enterprise / sales enquiry submitted from the "Talk to sales" form.

    `user_id` is set when the sender was signed in, but the form is open to
    anyone, so the contact details are stored on the row itself.
    """
    __tablename__ = 'sales_inquiries'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='SET NULL'),
                        nullable=True, index=True)
    name = db.Column(db.String(120), nullable=False)
    email = db.Column(db.String(200), nullable=False)
    company = db.Column(db.String(160), nullable=True)
    interest = db.Column(db.String(60), nullable=True)
    message = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=_utcnow, nullable=False)

    def to_dict(self):
        return {
            "id": self.id,
            "name": self.name,
            "email": self.email,
            "company": self.company,
            "interest": self.interest,
            "message": self.message,
            "created_at": self.created_at.isoformat() + "Z",
        }
