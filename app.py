import socket

def force_ipv4():
    old_getaddrinfo = socket.getaddrinfo
    def new_getaddrinfo(*args, **kwargs):
        responses = old_getaddrinfo(*args, **kwargs)
        return [response for response in responses if response[0] == socket.AF_INET]
    socket.getaddrinfo = new_getaddrinfo

force_ipv4()

import os
import logging
import pytz
from flask import Flask
from flask_sqlalchemy import SQLAlchemy
from flask_login import LoginManager
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.pool import NullPool

# Configure logging
logging.basicConfig(level=logging.DEBUG)
logger = logging.getLogger(__name__)

# Configure timezone
TIMEZONE = pytz.timezone('America/Los_Angeles')
logger.info(f"Configured timezone: {TIMEZONE}")

class Base(DeclarativeBase):
    pass

db = SQLAlchemy(model_class=Base)
app = Flask(__name__)

# Configuration
app.secret_key = os.environ.get("FLASK_SECRET_KEY", "dev_key")

def _build_database_url():
    """Build database URL, handling special characters in password"""
    from urllib.parse import quote
    db_password = os.environ.get("SUPABASE_DB_PASSWORD")
    if db_password:
        db_user = os.environ.get("SUPABASE_DB_USER", "postgres.ivvjtyetycfaykavkymm")
        db_host = os.environ.get("SUPABASE_DB_HOST", "aws-0-us-west-1.pooler.supabase.com")
        db_port = os.environ.get("SUPABASE_DB_PORT", "6543")
        db_name = os.environ.get("SUPABASE_DB_NAME", "postgres")
        encoded_password = quote(db_password, safe='')
        return f"postgresql://{db_user}:{encoded_password}@{db_host}:{db_port}/{db_name}"
    return os.environ.get("DATABASE_URL")

app.config["SQLALCHEMY_DATABASE_URI"] = _build_database_url()
app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {
    "pool_pre_ping": True,
    "poolclass": NullPool,
    "connect_args": {
        "connect_timeout": 15,
        "application_name": "PodcastPal"
    }
}
app.config['TIMEZONE'] = TIMEZONE

# Initialize extensions
db.init_app(app)
login_manager = LoginManager()
login_manager.init_app(app)
login_manager.login_view = "google_auth.login"

# Import routes after app initialization to avoid circular imports
with app.app_context():
    from models import User, Feed, Episode
    db.create_all()
    
    # Run database migrations
    def run_migrations():
        """Run database migrations for schema updates"""
        try:
            # Add last_rss_access column if it doesn't exist
            db.session.execute(db.text("""
                DO $$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM information_schema.columns 
                        WHERE table_name = 'feed' AND column_name = 'last_rss_access'
                    ) THEN
                        ALTER TABLE feed ADD COLUMN last_rss_access TIMESTAMP;
                        RAISE NOTICE 'Added last_rss_access column to feed table';
                    END IF;
                END $$;
            """))
            
            # Add retention_period column if it doesn't exist
            db.session.execute(db.text("""
                DO $$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM information_schema.columns 
                        WHERE table_name = 'feed' AND column_name = 'retention_period'
                    ) THEN
                        ALTER TABLE feed ADD COLUMN retention_period INTEGER DEFAULT 90;
                        RAISE NOTICE 'Added retention_period column to feed table';
                    END IF;
                END $$;
            """))
            # Add all_recurring column if it doesn't exist
            db.session.execute(db.text("""
                DO $$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM information_schema.columns
                        WHERE table_name = 'feed' AND column_name = 'all_recurring'
                    ) THEN
                        ALTER TABLE feed ADD COLUMN all_recurring BOOLEAN DEFAULT FALSE;
                        RAISE NOTICE 'Added all_recurring column to feed table';
                    END IF;
                END $$;
            """))

            # Add file_size column to episode if it doesn't exist
            db.session.execute(db.text("""
                DO $$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM information_schema.columns
                        WHERE table_name = 'episode' AND column_name = 'file_size'
                    ) THEN
                        ALTER TABLE episode ADD COLUMN file_size INTEGER;
                        RAISE NOTICE 'Added file_size column to episode table';
                    END IF;
                END $$;
            """))

            # Add publishing_id (idempotency key for the integration API).
            # The unique index allows many NULLs, so existing episodes are fine.
            db.session.execute(db.text("""
                DO $$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM information_schema.columns
                        WHERE table_name = 'episode' AND column_name = 'publishing_id'
                    ) THEN
                        ALTER TABLE episode ADD COLUMN publishing_id VARCHAR(64);
                        RAISE NOTICE 'Added publishing_id column to episode table';
                    END IF;
                END $$;
            """))
            db.session.execute(db.text(
                "CREATE UNIQUE INDEX IF NOT EXISTS ix_episode_publishing_id "
                "ON episode (publishing_id)"
            ))

            # Add feed.creation_id (idempotency key for API-created feeds).
            db.session.execute(db.text("""
                DO $$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM information_schema.columns
                        WHERE table_name = 'feed' AND column_name = 'creation_id'
                    ) THEN
                        ALTER TABLE feed ADD COLUMN creation_id VARCHAR(64);
                        RAISE NOTICE 'Added creation_id column to feed table';
                    END IF;
                END $$;
            """))
            db.session.execute(db.text(
                "CREATE UNIQUE INDEX IF NOT EXISTS ix_feed_creation_id "
                "ON feed (creation_id)"
            ))

            # One-time migration: set all_recurring=TRUE for all feeds except
            # "other summaries" and "other ccfw/awan" feeds, but only if no
            # feed has been set to TRUE yet (guards against re-applying).
            db.session.execute(db.text("""
                DO $$
                BEGIN
                    IF NOT EXISTS (SELECT 1 FROM feed WHERE all_recurring = TRUE)
                       AND EXISTS (SELECT 1 FROM feed) THEN
                        UPDATE feed
                        SET all_recurring = TRUE
                        WHERE LOWER(name) NOT LIKE '%other summaries%'
                          AND LOWER(name) NOT LIKE '%other ccfw%'
                          AND LOWER(name) NOT LIKE '%other awan%';
                        RAISE NOTICE 'Applied initial all_recurring migration';
                    END IF;
                END $$;
            """))

            # Drop the redundant ix_feed_url_slug index — the unique constraint
            # feed_url_slug_key already creates an index on url_slug.
            db.session.execute(db.text("""
                DO $$
                BEGIN
                    IF EXISTS (
                        SELECT 1 FROM pg_indexes
                        WHERE schemaname = 'public' AND indexname = 'ix_feed_url_slug'
                    ) THEN
                        DROP INDEX ix_feed_url_slug;
                        RAISE NOTICE 'Dropped redundant ix_feed_url_slug index';
                    END IF;
                END $$;
            """))

            db.session.commit()
            logger.info("Database migrations completed successfully")
        except Exception as e:
            logger.error(f"Error running migrations: {e}")
            db.session.rollback()
    
    run_migrations()

    from google_auth import google_auth
    app.register_blueprint(google_auth)

    @login_manager.user_loader
    def load_user(user_id):
        return User.query.get(int(user_id))

    import routes

    from integration_api import integration_api
    app.register_blueprint(integration_api)
    
    # Add connection cleanup middleware
    @app.teardown_appcontext
    def cleanup_db_connections(error):
        """Clean up database connections after each request"""
        db.session.remove()
        
    # Setup periodic maintenance (Flask 2.2+ compatible)
    def setup_maintenance():
        """Setup periodic database maintenance"""
        from query_optimizer import MaintenanceQueries
        import threading
        import time
        
        def maintenance_worker():
            """Background maintenance worker"""
            while True:
                time.sleep(3600)  # Run every hour
                try:
                    with app.app_context():
                        MaintenanceQueries.analyze_tables()
                except Exception as e:
                    logger.error(f"Maintenance error: {e}")
        
        # Start maintenance in background thread
        maintenance_thread = threading.Thread(target=maintenance_worker, daemon=True)
        maintenance_thread.start()
    
    # Initialize maintenance on startup
    setup_maintenance()
    
    # Start periodic cleanup
    from session_manager import periodic_cleanup
    periodic_cleanup()