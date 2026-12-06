"""Reserve Neon spend before forwarding requests from disposable Pi workers."""
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
from pathlib import Path
import re
import secrets
import socket
import sqlite3
import time
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field


CAP_EXTENSION_HEADER = "X-Factory-Neon-Cap-Extension"
CAP_EXTENSION_VERSION = "per-lease-v1"
# Quotes count recently expired holds for this long. Admitted streams may settle and refund later.
SETTLEMENT_GRACE_SECONDS = 60


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    context_tokens: int = Field(ge=1024, le=2_000_000)
    output_tokens: int = Field(ge=128, le=32768)
    input_microdollars_per_million: int = Field(gt=0, le=1_000_000_000)
    output_microdollars_per_million: int = Field(gt=0, le=1_000_000_000)

    def price(self, input_tokens, output_tokens):
        total = (input_tokens * self.input_microdollars_per_million
                 + output_tokens * self.output_microdollars_per_million)
        return (total + 999_999) // 1_000_000


class GatewayConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    worker_origin: str
    upstream_origin: str
    socket_path: str | None = None
    models: dict[str, Model] = Field(min_length=1, max_length=24)


class BudgetDenied(ValueError):
    """No model request was admitted."""


class NeonGatewayUnavailable(BudgetDenied):
    """The matching gateway did not attest the required lease protocol."""


@dataclass(frozen=True)
class NeonBalance:
    """One ledger observation in microdollars."""

    reserved: int
    pending: int

    def cap_requirements(self, spec):
        needed = self.reserved + spec.price(spec.context_tokens, spec.output_tokens)
        return (needed + 9_999) // 10_000, (needed - self.pending + 9_999) // 10_000


@dataclass(frozen=True)
class Lease:
    model: str
    worker_origin: str
    key: str
    context_tokens: int
    output_tokens: int
    gateway_retries_429: bool = False

    def worker_config(self):
        grant = asdict(self)
        if not self.gateway_retries_429:
            del grant["gateway_retries_429"]
        return grant


class NeonBudget:
    def __init__(self, root, config):
        self.config = GatewayConfig.model_validate(config)
        worker = urlsplit(self.config.worker_origin)
        if (worker.scheme != "http" or not re.fullmatch(r"[0-9.]+:[1-9][0-9]{0,4}", worker.netloc)
                or worker.port > 65535 or worker.path or worker.query or worker.fragment):
            raise ValueError("Configure a private HTTP worker gateway origin with an explicit port")
        if not re.fullmatch(r"https://br-[a-z0-9-]+-api\.ai\.[a-z0-9.-]+\.neon\.tech", self.config.upstream_origin):
            raise ValueError("Configure the approved Neon branch gateway HTTPS origin")
        path = self.config.socket_path
        if path and (not Path(path).is_absolute() or len(path.encode()) > 100 or any(char in path for char in "\0\n\r")):
            raise ValueError("Set an absolute private Neon gateway socket path")
        if any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,118}", key) for key in self.config.models):
            raise ValueError("Configure exact Neon chat completions model IDs")
        self.path = Path(root) / "neon-spend.sqlite3"
        self.config_digest = sha256(json.dumps(self.config.model_dump(mode="json"), sort_keys=True).encode()).hexdigest()
        with self.write() as db:
            db.execute("CREATE TABLE IF NOT EXISTS budget(scope TEXT PRIMARY KEY, cap INTEGER, reserved INTEGER DEFAULT 0)")
            db.execute("""CREATE TABLE IF NOT EXISTS leases(
                token TEXT PRIMARY KEY, scope TEXT, model TEXT, expires REAL, config_digest TEXT,
                requests INTEGER DEFAULT 0, usage_reports INTEGER NOT NULL DEFAULT 0,
                input_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0,
                cached_reports INTEGER NOT NULL DEFAULT 0, cached_tokens INTEGER NOT NULL DEFAULT 0,
                pending INTEGER NOT NULL DEFAULT 0)""")
            columns = {row[1] for row in db.execute("PRAGMA table_info(leases)")}
            if "approved_cap" not in columns:
                db.execute("ALTER TABLE leases ADD COLUMN approved_cap INTEGER")
            for column in ("usage_reports", "input_tokens", "output_tokens", "cached_reports", "cached_tokens", "pending"):
                if column not in columns:
                    db.execute(f"ALTER TABLE leases ADD COLUMN {column} INTEGER NOT NULL DEFAULT 0")

    @contextmanager
    def write(self):
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    def has_model(self, model):
        return model.startswith("neon/") and model[5:] in self.config.models

    def gateway_health(self):
        """Return readiness, retry support, and cap extension support."""
        if not self.config.socket_path:
            return True, False, False  # In-process fixtures have no gateway attestation.
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                connection.settimeout(0.5)
                connection.connect(self.config.socket_path)
                connection.sendall(b"GET /healthz HTTP/1.0\r\nHost: factory-neon\r\n\r\n")
                with connection.makefile("rb") as response:
                    status = response.readline(128).split()
                    if len(status) < 2 or status[1] != b"204":
                        return False, False, False
                    expected = b"x-factory-neon-config: " + self.config_digest.encode()
                    cap_extension = f"{CAP_EXTENSION_HEADER.lower()}: {CAP_EXTENSION_VERSION}".encode()
                    matched = retries = extension = False
                    for _ in range(16):
                        line = response.readline(512)
                        if line == b"\r\n":
                            return matched, matched and retries, matched and extension
                        if not line or not line.endswith(b"\r\n"):
                            break
                        name, separator, value = line.rstrip().partition(b":")
                        header = name.lower() + separator + value
                        if header == expected:
                            matched = True
                        elif header == b"x-factory-neon-retry: pre-stream-429-v1":
                            retries = True
                        elif header == cap_extension:
                            extension = True
        except OSError:
            pass
        return False, False, False

    def ready(self):
        return self.gateway_health()[0]

    def supports_cap_extension(self):
        return self.gateway_health()[2]

    def signature(self, roles, routes):
        if any(not self.has_model(item["model"]) for item in roles.values() if routes[item["route"]].provider == "neon"):
            raise ValueError("The selected Neon model is outside the gateway allowlist")
        return self.config_digest

    def affords(self, scope, model, cents, *, original_cap_cents=None):
        original = cents if original_cap_cents is None else original_cap_cents
        required = self.required_cap_cents(scope, model, original_cap_cents=original)
        return required is not None and required <= cents

    def required_cap_cents(self, scope, model, *, original_cap_cents):
        requirements = self.cap_requirements(scope, model, original_cap_cents=original_cap_cents)
        return requirements[0] if requirements is not None else None

    def cap_requirements(self, scope, model, *, original_cap_cents):
        """Quote the cap needed now and if outstanding holds could be fully refunded."""
        spec = self.config.models[model[5:]]
        balance = self.balance_snapshot(scope, original_cap_cents=original_cap_cents)
        return balance.cap_requirements(spec) if balance is not None else None

    def balance_snapshot(self, scope, *, original_cap_cents):
        """Read the shared scope once before pricing several approved models."""
        with closing(sqlite3.connect(self.path, timeout=10)) as db:
            budget = db.execute("""SELECT cap,reserved,(SELECT COALESCE(SUM(pending),0) FROM leases
                                  WHERE leases.scope=budget.scope AND config_digest=? AND expires>?)
                                  FROM budget WHERE scope=?""",
                                (self.config_digest, time.time() - SETTLEMENT_GRACE_SECONDS, scope)).fetchone()
        if budget is not None and budget[0] != original_cap_cents * 10_000:
            return None
        reserved, pending = budget[1:] if budget else (0, 0)
        return NeonBalance(reserved, pending)

    @contextmanager
    def lease(self, scope, model, cents, expires, *, original_cap_cents=None):
        ready, retries, extension = self.gateway_health()
        if not ready or (original_cap_cents is not None and not extension):
            raise NeonGatewayUnavailable("The managed Neon gateway does not support the requested lease")
        if not self.affords(scope, model, cents, original_cap_cents=original_cap_cents):
            raise BudgetDenied("The approved Neon budget cannot cover another model request")
        raw_key = secrets.token_urlsafe(32)
        digest = sha256(raw_key.encode()).hexdigest()
        model_id = model[5:]
        spec = self.config.models[model_id]
        with self.write() as db:
            now = time.time()
            db.execute("DELETE FROM leases WHERE expires<=? AND (pending=0 OR expires<=?)",
                       (now, now - SETTLEMENT_GRACE_SECONDS))
            base_cap = (original_cap_cents if original_cap_cents is not None else cents) * 10_000
            db.execute("INSERT OR IGNORE INTO budget(scope,cap) VALUES (?,?)", (scope, base_cap))
            if db.execute("SELECT cap FROM budget WHERE scope=?", (scope,)).fetchone()[0] != base_cap:
                raise BudgetDenied("The original Neon budget changed before issuing the lease")
            db.execute("INSERT INTO leases(token,scope,model,expires,config_digest,approved_cap) VALUES (?,?,?,?,?,?)",
                       (digest, scope, model_id, expires, self.config_digest, cents * 10_000))
        try:
            yield Lease(model_id, self.config.worker_origin, raw_key, spec.context_tokens, spec.output_tokens, retries)
        finally:
            with self.write() as db:
                db.execute("DELETE FROM leases WHERE token=? AND pending=0", (digest,))
                db.execute("UPDATE leases SET expires=MIN(expires,?) WHERE token=?", (time.time(), digest))

    def reserve(self, key, model, requested_output):
        digest = sha256(key.encode()).hexdigest()
        spec = self.config.models.get(model)
        if spec is None:
            raise BudgetDenied("This model is outside the Neon gateway policy")
        maximum = min(spec.output_tokens, requested_output)
        charge = spec.price(spec.context_tokens, maximum)
        with self.write() as db:
            lease = db.execute("""SELECT scope,approved_cap FROM leases WHERE token=? AND model=? AND expires>?
                                  AND config_digest=?""", (digest, model, time.time(), self.config_digest)).fetchone()
            if not lease:
                raise BudgetDenied("This Neon worker lease is missing, expired or for a different model")
            scope = lease[0]
            updated = db.execute("UPDATE budget SET reserved=reserved+? WHERE scope=? AND reserved+?<=COALESCE(?,cap)",
                                 (charge, scope, charge, lease[1]))
            if not updated.rowcount:
                raise BudgetDenied("The approved Neon budget cannot cover this request")
            db.execute("UPDATE leases SET requests=requests+1,pending=pending+? WHERE token=?", (charge, digest))
        return scope, charge, maximum

    def used(self, lease):
        return bool(self.lease_usage(lease).get("model_requests"))

    def lease_is_active(self, key, model):
        digest = sha256(key.encode()).hexdigest()
        try:
            with closing(sqlite3.connect(self.path, timeout=0)) as db:
                active = db.execute("""SELECT 1 FROM leases WHERE token=? AND model=? AND expires>?
                                       AND config_digest=?""", (digest, model, time.time(), self.config_digest)).fetchone()
                return active is not None
        except sqlite3.OperationalError:
            return False

    def lease_usage(self, lease):
        """Read confirmed usage across all requests on one worker's exact lease."""
        digest = sha256(lease.key.encode()).hexdigest()
        with closing(sqlite3.connect(self.path, timeout=10)) as db:
            row = db.execute("""SELECT requests,usage_reports,input_tokens,output_tokens,cached_reports,cached_tokens
                FROM leases WHERE token=? AND model=? AND config_digest=?""",
                (digest, lease.model, self.config_digest)).fetchone()
        if not row:
            return {}
        requests, reports, input_tokens, output_tokens, cached_reports, cached_tokens = row
        usage = {"model_requests": requests, "usage_reports": reports}
        if reports:
            usage.update(input_tokens=input_tokens, output_tokens=output_tokens, total_tokens=input_tokens + output_tokens)
        if cached_reports and cached_reports == reports:
            usage["cached_input_tokens"] = cached_tokens
        return usage

    def settle(self, scope, charge, model, maximum, usage, *, lease_key):
        """Finish a hold, keeping the full charge if there is no valid usage report."""
        usage = usage if isinstance(usage, dict) else {}
        input_tokens, output_tokens = usage.get("prompt_tokens"), usage.get("completion_tokens")
        spec = self.config.models[model]
        digest = sha256(lease_key.encode()).hexdigest()
        with self.write() as db:
            db.execute("""UPDATE leases SET pending=MAX(0,pending-?)
                          WHERE token=? AND scope=? AND model=? AND config_digest=?""",
                       (charge, digest, scope, model, self.config_digest))
            if not (type(input_tokens) is int and 0 <= input_tokens <= spec.context_tokens
                    and type(output_tokens) is int and 0 <= output_tokens <= maximum and input_tokens + output_tokens > 0):
                return
            refund = charge - spec.price(input_tokens, output_tokens)
            details = usage.get("prompt_tokens_details")
            cached = details.get("cached_tokens") if isinstance(details, dict) else None
            cached_reported = type(cached) is int and 0 <= cached <= input_tokens
            if refund:
                db.execute("UPDATE budget SET reserved=reserved-? WHERE scope=?", (refund, scope))
            db.execute("""UPDATE leases SET usage_reports=usage_reports+1,input_tokens=input_tokens+?,
                output_tokens=output_tokens+?,cached_reports=cached_reports+?,cached_tokens=cached_tokens+?
                WHERE token=? AND scope=? AND model=? AND config_digest=?""",
                (input_tokens, output_tokens, int(cached_reported), cached if cached_reported else 0,
                 digest, scope, model, self.config_digest))

    def remaining(self, scope, cents):
        with closing(sqlite3.connect(self.path, timeout=10)) as db:
            row = db.execute("SELECT ?-reserved FROM budget WHERE scope=?", (cents * 10_000, scope)).fetchone()
        return max(0, row[0]) if row else cents * 10_000
