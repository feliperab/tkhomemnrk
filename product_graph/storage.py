"""Persist complete evidence from discovery runs."""

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

from sqlalchemy import DateTime, JSON, String, create_engine, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

DEFAULT_DATABASE = "sqlite:///data/catalog.sqlite"


def write_atomic(path, contents):
    temporary = None
    try:
        with NamedTemporaryFile(mode="wb", dir=path.parent, delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(contents)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


class Base(DeclarativeBase):
    pass


class DiscoveryRun(Base):
    __tablename__ = "discovery_run"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    site: Mapped[str] = mapped_column(String(512), index=True)
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    inventory: Mapped[dict] = mapped_column(JSON().with_variant(JSONB(), "postgresql"))


def site_origin(url):
    location = urlsplit(url)
    if location.scheme not in {"http", "https"} or not location.hostname or location.username:
        raise ValueError("Expected an HTTP(S) site without credentials")
    host = location.hostname
    address = f"[{host}]" if ":" in host else host
    if location.port and location.port != {"https": 443, "http": 80}[location.scheme]:
        address = f"{address}:{location.port}"
    return f"{location.scheme}://{address}"


def save_inventory(database, inventory):
    site = site_origin(inventory["start"])
    raw = json.dumps(inventory, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    run_id = hashlib.sha256(raw.encode()).hexdigest()
    engine = create_engine(database)
    try:
        with Session(engine) as session:
            session.add(DiscoveryRun(id=run_id, site=site, inventory=inventory,
                                     captured_at=datetime.now(timezone.utc)))
            try:
                session.commit()
            except IntegrityError:
                session.rollback()
                if session.get(DiscoveryRun, run_id) is None:
                    raise
    finally:
        engine.dispose()
    return run_id


def _latest_run_query(site):
    return (select(DiscoveryRun)
            .where(DiscoveryRun.site == site_origin(site))
            .order_by(DiscoveryRun.captured_at.desc(), DiscoveryRun.id)
            .limit(1))


def latest_run(session, site):
    return session.scalar(_latest_run_query(site))


def latest_run_id(session, site):
    return session.scalar(_latest_run_query(site).with_only_columns(DiscoveryRun.id))
