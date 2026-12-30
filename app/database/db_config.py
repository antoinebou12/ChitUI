# db_config.py
from pathlib import Path

from sqlalchemy import create_engine, event
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker, scoped_session
from sqlalchemy.pool import QueuePool
from sqlalchemy.exc import SQLAlchemyError
from loguru import logger
import time
import os

ROOT = Path(__file__).resolve().parents[2]


def get_database_url(config):
    """
    The database from the config or environment, for the server, the backups and the commands alike.

    A SQLite file without a full path is in instance/. Left to themselves, Flask looks there and
    SQLAlchemy in the current folder, where it silently creates an empty one.
    """
    url = make_url(config.get('database_uri') or os.environ.get('DATABASE_URI') or 'sqlite:///chitui.db')
    if url.get_backend_name() == 'sqlite' and url.database and url.database != ':memory:':
        file = ROOT / 'instance' / url.database  # a full path stays as it is
        file.parent.mkdir(parents=True, exist_ok=True)
        url = url.set(database=file.as_posix())
    return url.render_as_string(hide_password=False)

def setup_db_engine(config, pool_size=10, max_overflow=20, timeout=30):
    """Set up database engine with connection pooling."""
    db_url = get_database_url(config)
    
    connect_args = {}
    if db_url.startswith('sqlite:'):
        # SQLite-specific configuration
        connect_args = {'check_same_thread': False}
    
    engine = create_engine(
        db_url,
        poolclass=QueuePool,
        pool_size=pool_size,
        max_overflow=max_overflow,
        pool_timeout=timeout,
        pool_pre_ping=True,  # Verify connections before using them
        connect_args=connect_args
    )
    
    # Set up connection event listeners
    @event.listens_for(engine, 'connect')
    def on_connect(dbapi_connection, connection_record):
        logger.debug("Database connection established")
    
    @event.listens_for(engine, 'checkout')
    def on_checkout(dbapi_connection, connection_record, connection_proxy):
        connection_record.info['checkout_time'] = time.time()
    
    @event.listens_for(engine, 'checkin')
    def on_checkin(dbapi_connection, connection_record):
        checkout_time = connection_record.info.get('checkout_time')
        if checkout_time is not None:
            connection_record.info.pop('checkout_time')
            elapsed = time.time() - checkout_time
            if elapsed > 10:
                logger.warning(f"Connection held for {elapsed:.2f}s")
    
    # Create session factory
    session_factory = sessionmaker(bind=engine)
    Session = scoped_session(session_factory)
    
    return engine, Session

def get_db_session(config):
    """Get a database session."""
    _, Session = setup_db_engine(config)
    return Session()

def close_db_session(session):
    """Close a database session."""
    try:
        session.close()
    except SQLAlchemyError as e:
        logger.error(f"Error closing database session: {e}")