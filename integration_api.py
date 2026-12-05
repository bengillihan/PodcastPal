"""Small server-to-server API used by TextToMP3Speech to publish episodes.

Security model
--------------
* One bearer token (``PODCASTPAL_INTEGRATION_TOKEN``) read from the
  environment. It is only ever sent server-to-server, never to a browser.
* The token is bound to a single PodcastPal user
  (``PODCASTPAL_INTEGRATION_USER_EMAIL``). The server only lists or writes to
  feeds that user owns. The caller never chooses the owner.
* Which of the owner's feeds are reachable is an explicit server-side mode
  (``PODCASTPAL_INTEGRATION_FEED_SCOPE``):
  - unset / ``restricted`` (default): only the IDs in
    ``PODCASTPAL_INTEGRATION_FEED_IDS``. An empty, malformed or all-invalid
    list is a configuration error and *denies everything* (never full access).
  - ``all_owned``: every feed the owner has, including feeds created later.
    ``PODCASTPAL_INTEGRATION_FEED_IDS`` is ignored in this mode.
  Any other value is a configuration error and denies everything.
* Creating feeds is a separate opt-in (``PODCASTPAL_INTEGRATION_ALLOW_FEED_CREATION``)
  and only works in ``all_owned`` mode, since a created feed would otherwise be
  unreachable. Feeds are always created under the owner, with a client
  ``creation_id`` as idempotency key.
* The API can create feeds (when enabled) and episodes. It cannot read
  episodes, edit or delete anything, or change existing feed settings.
* Media URLs must be https on a host listed in ``PODCASTPAL_MEDIA_HOSTS``. The
  server never fetches them (no SSRF surface); the caller supplies the exact
  byte size, which is stored in ``Episode.file_size`` and used in the RSS
  enclosure.
"""
import hmac
import logging
import os
import re
import uuid
from datetime import datetime
from urllib.parse import urlparse

import pytz
from slugify import slugify
from flask import Blueprint, jsonify, request
from sqlalchemy.exc import IntegrityError

from app import db
from models import Episode, Feed, User

logger = logging.getLogger(__name__)

integration_api = Blueprint('integration_api', __name__, url_prefix='/api/integration/v1')

TIMEZONE = pytz.timezone('America/Los_Angeles')
MIN_TOKEN_LENGTH = 32
MAX_FILE_SIZE = 2**31 - 1  # Episode.file_size is a 32-bit INTEGER column
MAX_TITLE_LENGTH = 200
MAX_URL_LENGTH = 500
MEDIA_PATH_RE = re.compile(r'^/[A-Za-z0-9._~/-]+\.mp3$')


class ApiError(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


@integration_api.errorhandler(ApiError)
def _handle_api_error(err):
    return jsonify({'error': err.code, 'message': err.message}), err.status


def _configured_token():
    token = os.environ.get('PODCASTPAL_INTEGRATION_TOKEN', '')
    return token if len(token) >= MIN_TOKEN_LENGTH else ''


def _authenticate():
    """Return the User the integration acts as, or raise ApiError."""
    token = _configured_token()
    if not token:
        # Fail closed: an unset/short token disables the API entirely.
        raise ApiError(503, 'integration_disabled', 'Integration API is not configured.')

    header = request.headers.get('Authorization', '')
    scheme, _, supplied = header.partition(' ')
    if scheme.lower() != 'bearer' or not supplied or not hmac.compare_digest(
        supplied.strip().encode(), token.encode()
    ):
        raise ApiError(401, 'unauthorized', 'Missing or invalid credentials.')

    email = os.environ.get('PODCASTPAL_INTEGRATION_USER_EMAIL', '').strip().lower()
    user = User.query.filter(db.func.lower(User.email) == email).first() if email else None
    if user is None:
        raise ApiError(503, 'integration_disabled', 'Integration owner is not configured.')
    return user


SCOPE_RESTRICTED = 'restricted'
SCOPE_ALL_OWNED = 'all_owned'


def _misconfigured(detail):
    # Fail closed: a bad scope setting must never widen access.
    logger.error('Integration scope misconfigured: %s', detail)
    return ApiError(503, 'integration_misconfigured', 'Integration feed scope is not configured correctly.')


def _scope_mode():
    raw = os.environ.get('PODCASTPAL_INTEGRATION_FEED_SCOPE', '').strip().lower()
    if raw in ('', SCOPE_RESTRICTED):
        return SCOPE_RESTRICTED
    if raw == SCOPE_ALL_OWNED:
        return SCOPE_ALL_OWNED
    raise _misconfigured('unknown PODCASTPAL_INTEGRATION_FEED_SCOPE value')


def _allowed_feed_ids():
    """Strictly parse the restricted-mode allowlist, or raise (deny all)."""
    raw = os.environ.get('PODCASTPAL_INTEGRATION_FEED_IDS', '').strip()
    if not raw:
        raise _misconfigured('restricted mode needs PODCASTPAL_INTEGRATION_FEED_IDS')
    ids = set()
    for part in raw.split(','):
        part = part.strip()
        if not part.isdigit() or not part.isascii() or int(part) < 1:
            raise _misconfigured('malformed PODCASTPAL_INTEGRATION_FEED_IDS')
        ids.add(int(part))
    return ids


def _scoped_feeds_query(user):
    """Feeds this integration may touch. Ownership is always enforced here."""
    query = Feed.query.filter(Feed.user_id == user.id)
    if _scope_mode() == SCOPE_RESTRICTED:
        query = query.filter(Feed.id.in_(_allowed_feed_ids()))
    return query


def _feed_creation_enabled():
    flag = os.environ.get('PODCASTPAL_INTEGRATION_ALLOW_FEED_CREATION', '').strip().lower()
    return flag in ('1', 'true', 'yes', 'on') and _scope_mode() == SCOPE_ALL_OWNED


def _allowed_media_hosts():
    return {
        h.strip().lower()
        for h in os.environ.get('PODCASTPAL_MEDIA_HOSTS', '').split(',')
        if h.strip()
    }


def validate_media_url(url):
    """Return an error string, or None if the URL is an acceptable media URL."""
    hosts = _allowed_media_hosts()
    if not hosts:
        return 'No media hostname is configured on the server.'
    if not isinstance(url, str) or len(url) > MAX_URL_LENGTH:
        return 'media_url must be a string of at most %d characters.' % MAX_URL_LENGTH
    try:
        parsed = urlparse(url)
        hostname = (parsed.hostname or '').lower()
        port = parsed.port
    except ValueError:
        return 'media_url is not a valid URL.'
    if parsed.scheme != 'https':
        return 'media_url must use https.'
    if parsed.username or parsed.password or port not in (None, 443):
        return 'media_url must not contain credentials or a custom port.'
    if hostname not in hosts:
        return 'media_url host is not an approved media host.'
    if parsed.query or parsed.fragment or parsed.params:
        return 'media_url must not contain a query string or fragment.'
    if not MEDIA_PATH_RE.match(parsed.path) or '..' in parsed.path or '//' in parsed.path:
        return 'media_url must be a plain .mp3 path.'
    return None


def _parse_release_at(value):
    """Parse an offset-aware ISO 8601 timestamp into naive Pacific wall time.

    PodcastPal stores ``Episode.release_date`` as naive Pacific wall time (see
    the dashboard form and feed_generator), so the stored value must match.
    """
    if not isinstance(value, str):
        raise ApiError(400, 'invalid_release_at', 'release_at must be an ISO 8601 string.')
    try:
        parsed = datetime.fromisoformat(value.strip().replace('Z', '+00:00'))
    except ValueError:
        raise ApiError(400, 'invalid_release_at', 'release_at is not a valid ISO 8601 timestamp.')
    if parsed.tzinfo is None:
        raise ApiError(400, 'invalid_release_at', 'release_at must include a UTC offset.')
    return parsed.astimezone(TIMEZONE).replace(tzinfo=None)


def _episode_payload(episode, created):
    return {
        'created': created,
        'episode': {
            'id': episode.id,
            'feed_id': episode.feed_id,
            'publishing_id': episode.publishing_id,
            'title': episode.title,
            'audio_url': episode.audio_url,
            'file_size': episode.file_size,
            'release_date': episode.release_date.strftime('%Y-%m-%dT%H:%M'),
            'release_timezone': 'America/Los_Angeles',
            'is_recurring': bool(episode.is_recurring),
        },
    }


@integration_api.route('/feeds', methods=['GET'])
def list_feeds():
    user = _authenticate()
    # Queried fresh on every call, so feeds created after deployment appear.
    feeds = _scoped_feeds_query(user).order_by(Feed.name).all()
    return jsonify({
        'feeds': [{'id': f.id, 'name': f.name} for f in feeds],
        'mode': _scope_mode(),
        'can_create_feeds': _feed_creation_enabled(),
    })


MAX_FEED_NAME_LENGTH = 200
MAX_FEED_DESCRIPTION_LENGTH = 4000
DEFAULT_RETENTION_DAYS = 30
MAX_RETENTION_DAYS = 3650


def _feed_payload(feed, created):
    return {
        'created': created,
        'feed': {
            'id': feed.id,
            'name': feed.name,
            'retention_period': feed.retention_period,
            'all_recurring': bool(feed.all_recurring),
            'rss_url': request.host_url.rstrip('/') + f'/feed/{feed.url_slug}/rss',
        },
    }


def _unique_slug(name, attempt):
    base = slugify(name) or 'feed'
    if attempt == 0:
        candidate, counter = base, 1
        while Feed.query.filter_by(url_slug=candidate).first() is not None:
            candidate = f'{base}-{counter}'
            counter += 1
        return candidate
    return f'{base}-{uuid.uuid4().hex[:6]}'


@integration_api.route('/feeds', methods=['POST'])
def create_feed():
    user = _authenticate()
    if not _feed_creation_enabled():
        raise ApiError(403, 'feed_creation_disabled', 'Feed creation is not enabled for this integration.')
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise ApiError(400, 'invalid_json', 'Request body must be a JSON object.')

    try:
        creation_id = str(uuid.UUID(str(data.get('creation_id'))))
    except (ValueError, AttributeError, TypeError):
        raise ApiError(400, 'invalid_creation_id', 'creation_id must be a UUID.')

    # Idempotent replay first: a retry of the same request must return the same
    # feed even though its name now "already exists".
    existing = Feed.query.filter_by(creation_id=creation_id).first()
    if existing is not None:
        return _feed_replay(existing, user)

    name = data.get('name')
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > MAX_FEED_NAME_LENGTH:
        raise ApiError(400, 'invalid_name', 'name is required (max %d characters).' % MAX_FEED_NAME_LENGTH)
    name = name.strip()
    description = data.get('description') or ''
    if not isinstance(description, str) or len(description) > MAX_FEED_DESCRIPTION_LENGTH:
        raise ApiError(400, 'invalid_description', 'description must be a string of at most %d characters.' % MAX_FEED_DESCRIPTION_LENGTH)
    retention = data.get('retention_period', DEFAULT_RETENTION_DAYS)
    if isinstance(retention, bool) or not isinstance(retention, int) or not 1 <= retention <= MAX_RETENTION_DAYS:
        raise ApiError(400, 'invalid_retention_period', 'retention_period must be 1-%d days.' % MAX_RETENTION_DAYS)
    all_recurring = data.get('all_recurring', False)
    if not isinstance(all_recurring, bool):
        raise ApiError(400, 'invalid_all_recurring', 'all_recurring must be a boolean.')

    same_name = Feed.query.filter(
        Feed.user_id == user.id, db.func.lower(Feed.name) == name.lower()
    ).first()
    if same_name is not None:
        response = jsonify({
            'error': 'feed_name_exists',
            'message': 'A feed with that name already exists.',
            'feed': {'id': same_name.id, 'name': same_name.name},
        })
        response.status_code = 409
        return response

    for attempt in range(5):
        feed = Feed(
            user_id=user.id, name=name, description=description,
            url_slug=_unique_slug(name, attempt), retention_period=retention,
            all_recurring=all_recurring, creation_id=creation_id,
        )
        db.session.add(feed)
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            # Lost a race on creation_id (concurrent retry) -> replay; else slug clash -> retry.
            existing = Feed.query.filter_by(creation_id=creation_id).first()
            if existing is not None:
                return _feed_replay(existing, user)
            continue
        except Exception:
            db.session.rollback()
            logger.exception('Failed to create feed via integration API')
            raise ApiError(500, 'save_failed', 'Feed could not be saved.')
        _invalidate_dashboard_counts()
        logger.info('Integration API created feed %s', feed.id)
        response = jsonify(_feed_payload(feed, created=True))
        response.status_code = 201
        return response
    raise ApiError(500, 'save_failed', 'Feed could not be saved.')


def _feed_replay(existing, user):
    if existing.user_id != user.id:
        raise ApiError(409, 'creation_id_conflict', 'creation_id was already used.')
    return jsonify(_feed_payload(existing, created=False)), 200


def _invalidate_dashboard_counts():
    from query_optimizer import QueryOptimizer
    QueryOptimizer.cleanup_query_cache()


@integration_api.route('/episodes', methods=['POST'])
def create_episode():
    user = _authenticate()
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise ApiError(400, 'invalid_json', 'Request body must be a JSON object.')

    # --- publishing id (idempotency key) ---
    raw_pid = data.get('publishing_id')
    try:
        publishing_id = str(uuid.UUID(str(raw_pid)))
    except (ValueError, AttributeError, TypeError):
        raise ApiError(400, 'invalid_publishing_id', 'publishing_id must be a UUID.')

    # --- feed ownership (enforced server-side, before anything else) ---
    feed_id = data.get('feed_id')
    if isinstance(feed_id, bool) or not isinstance(feed_id, int):
        raise ApiError(400, 'invalid_feed_id', 'feed_id must be an integer.')
    feed = _scoped_feeds_query(user).filter(Feed.id == feed_id).first()
    if feed is None:
        # Same answer for "does not exist" and "not yours" to avoid probing.
        raise ApiError(404, 'feed_not_found', 'Feed not found.')

    # --- idempotent replay ---
    existing = Episode.query.filter_by(publishing_id=publishing_id).first()
    if existing is not None:
        return _replay(existing, feed)

    # --- field validation ---
    title = data.get('title')
    if not isinstance(title, str) or not title.strip() or len(title.strip()) > MAX_TITLE_LENGTH:
        raise ApiError(400, 'invalid_title', 'title is required (max %d characters).' % MAX_TITLE_LENGTH)
    description = data.get('description') or ''
    if not isinstance(description, str):
        raise ApiError(400, 'invalid_description', 'description must be a string.')

    media_url = data.get('media_url')
    problem = validate_media_url(media_url)
    if problem:
        raise ApiError(400, 'invalid_media_url', problem)

    file_size = data.get('file_size')
    if isinstance(file_size, bool) or not isinstance(file_size, int) or not 0 < file_size <= MAX_FILE_SIZE:
        raise ApiError(400, 'invalid_file_size', 'file_size must be a positive integer number of bytes.')

    is_recurring = data.get('is_recurring', False)
    if not isinstance(is_recurring, bool):
        raise ApiError(400, 'invalid_is_recurring', 'is_recurring must be a boolean.')

    release_date = _parse_release_at(data.get('release_at'))

    episode = Episode(
        feed_id=feed.id,
        title=title.strip(),
        description=description,
        audio_url=media_url,
        release_date=release_date,
        is_recurring=is_recurring,
        file_size=file_size,
        publishing_id=publishing_id,
    )
    db.session.add(episode)
    try:
        db.session.commit()
    except IntegrityError:
        # A concurrent retry won the race on the unique publishing_id.
        db.session.rollback()
        existing = Episode.query.filter_by(publishing_id=publishing_id).first()
        if existing is None:
            logger.exception('Integrity error creating episode via integration API')
            raise ApiError(500, 'save_failed', 'Episode could not be saved.')
        return _replay(existing, feed)
    except Exception:
        db.session.rollback()
        logger.exception('Failed to save episode via integration API')
        raise ApiError(500, 'save_failed', 'Episode could not be saved.')

    _invalidate(feed.id)
    logger.info('Integration API created episode %s in feed %s', episode.id, feed.id)
    response = jsonify(_episode_payload(episode, created=True))
    response.status_code = 201
    return response


def _replay(existing, feed):
    if existing.feed_id != feed.id:
        raise ApiError(409, 'publishing_id_conflict',
                       'publishing_id was already used for a different feed.')
    # Make sure a replay after a crash between commit and invalidation still
    # refreshes the feed.
    _invalidate(feed.id)
    return jsonify(_episode_payload(existing, created=False)), 200


def _invalidate(feed_id):
    # Imported lazily: routes imports app, and app imports this module.
    from routes import _invalidate_feed_caches
    from query_optimizer import QueryOptimizer
    _invalidate_feed_caches(feed_id)
    QueryOptimizer.cleanup_query_cache()
