"""Feed discovery scope modes and API feed creation.

Needs a throwaway Postgres (never production):
    TEST_DATABASE_URL=postgresql://user@host/scratch python -m unittest tests.test_feed_discovery
"""
import os
import threading
import unittest
import uuid
from contextlib import contextmanager
from xml.etree import ElementTree as ET

TEST_DB = os.environ.get('TEST_DATABASE_URL')
TOKEN = 'x' * 40
HOST = 'audio.example.test'
OWNER_EMAIL = 'owner@example.test'

if TEST_DB:
    os.environ['DATABASE_URL'] = TEST_DB
    os.environ.pop('SUPABASE_DB_PASSWORD', None)
    os.environ['PODCASTPAL_INTEGRATION_TOKEN'] = TOKEN
    os.environ['PODCASTPAL_INTEGRATION_USER_EMAIL'] = OWNER_EMAIL
    os.environ['PODCASTPAL_MEDIA_HOSTS'] = HOST

SCOPE, IDS, CREATE = ('PODCASTPAL_INTEGRATION_FEED_SCOPE', 'PODCASTPAL_INTEGRATION_FEED_IDS',
                      'PODCASTPAL_INTEGRATION_ALLOW_FEED_CREATION')


@contextmanager
def env(**values):
    """Temporarily set (or unset, with None) integration env vars."""
    saved = {k: os.environ.get(k) for k in values}
    try:
        for k, v in values.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


@unittest.skipUnless(TEST_DB, 'TEST_DATABASE_URL not set')
class FeedDiscoveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from app import app, db
        from models import User, Feed
        cls.app, cls.db = app, db
        cls.ctx = app.app_context()
        cls.ctx.push()
        cls.owner = User(email=OWNER_EMAIL, name='Owner')
        cls.other = User(email='other@example.test', name='Other')
        db.session.add_all([cls.owner, cls.other])
        db.session.flush()
        tag = uuid.uuid4().hex[:6]
        cls.feed_a = Feed(user_id=cls.owner.id, name='Existing A', description='a', url_slug=f'a-{tag}',
                          all_recurring=True, retention_period=90)   # settings that must never change
        cls.feed_b = Feed(user_id=cls.owner.id, name='Existing B', description='b', url_slug=f'b-{tag}',
                          all_recurring=False, retention_period=60)
        cls.foreign = Feed(user_id=cls.other.id, name='Someone Elses', description='x', url_slug=f'f-{tag}')
        db.session.add_all([cls.feed_a, cls.feed_b, cls.foreign])
        db.session.commit()
        cls.client = app.test_client()

    @classmethod
    def tearDownClass(cls):
        from models import User, Feed, Episode
        cls.db.session.rollback()
        ids = [f.id for f in Feed.query.filter(Feed.user_id.in_([cls.owner.id, cls.other.id])).all()]
        Episode.query.filter(Episode.feed_id.in_(ids)).delete(synchronize_session=False)
        Feed.query.filter(Feed.id.in_(ids)).delete(synchronize_session=False)
        User.query.filter(User.id.in_([cls.owner.id, cls.other.id])).delete(synchronize_session=False)
        cls.db.session.commit()
        cls.ctx.pop()

    # helpers ---------------------------------------------------------------
    def auth(self):
        return {'Authorization': f'Bearer {TOKEN}'}

    def feeds(self):
        return self.client.get('/api/integration/v1/feeds', headers=self.auth())

    def names(self):
        return {f['name'] for f in self.feeds().get_json()['feeds']}

    def create(self, **kw):
        body = dict(creation_id=str(uuid.uuid4()), name=f'New {uuid.uuid4().hex[:6]}')
        body.update(kw)
        return body, self.client.post('/api/integration/v1/feeds', json=body, headers=self.auth())

    def episode_body(self, feed_id):
        pid = str(uuid.uuid4())
        return dict(publishing_id=pid, feed_id=feed_id, title='Ep', description='d',
                    media_url=f'https://{HOST}/podcasts/{pid}.mp3', file_size=4096,
                    release_at='2026-07-04T09:30:00-07:00', is_recurring=False)

    def feed_count(self):
        from models import Feed
        return Feed.query.filter_by(user_id=self.owner.id).count()

    def settings_snapshot(self):
        from models import Feed, Episode
        self.db.session.expire_all()
        rows = Feed.query.filter(Feed.id.in_([self.feed_a.id, self.feed_b.id, self.foreign.id])).order_by(Feed.id).all()
        return ([(f.id, f.name, f.url_slug, f.all_recurring, f.retention_period, f.image_url) for f in rows],
                Episode.query.count())

    # ---- discovery (all_owned) ----------------------------------------------
    def test_discovery_lists_all_owned_including_feeds_created_later(self):
        from models import Feed
        with env(**{SCOPE: 'all_owned', IDS: None}):
            self.assertTrue({'Existing A', 'Existing B'} <= self.names())
            self.assertNotIn('Someone Elses', self.names())
            late = Feed(user_id=self.owner.id, name='Made Directly In PodcastPal',
                        url_slug=f'late-{uuid.uuid4().hex[:6]}', retention_period=30, all_recurring=False)
            self.db.session.add(late)
            self.db.session.commit()
            self.assertIn('Made Directly In PodcastPal', self.names())   # no restart/config change
            body = self.feeds().get_json()
            self.assertEqual(body['mode'], 'all_owned')
            # and it is publishable
            r = self.client.post('/api/integration/v1/episodes', json=self.episode_body(late.id), headers=self.auth())
            self.assertEqual(r.status_code, 201)

    def test_discovery_still_enforces_ownership_on_publish(self):
        with env(**{SCOPE: 'all_owned'}):
            r = self.client.post('/api/integration/v1/episodes', json=self.episode_body(self.foreign.id),
                                 headers=self.auth())
            self.assertEqual(r.status_code, 404)
            from models import Episode
            self.assertEqual(Episode.query.filter_by(feed_id=self.foreign.id).count(), 0)
            # a nonexistent id looks identical (no probing)
            r2 = self.client.post('/api/integration/v1/episodes', json=self.episode_body(99999999), headers=self.auth())
            self.assertEqual(r2.status_code, 404)

    def test_discovery_ignores_feed_ids_variable(self):
        with env(**{SCOPE: 'all_owned', IDS: str(self.feed_a.id)}):
            self.assertTrue({'Existing A', 'Existing B'} <= self.names())

    # ---- restricted (default) ---------------------------------------------------
    def test_restricted_is_the_default_and_only_lists_allowed_ids(self):
        with env(**{SCOPE: None, IDS: str(self.feed_a.id)}):
            body = self.feeds().get_json()
            self.assertEqual([f['name'] for f in body['feeds']], ['Existing A'])
            self.assertEqual(body['mode'], 'restricted')
            r = self.client.post('/api/integration/v1/episodes', json=self.episode_body(self.feed_b.id), headers=self.auth())
            self.assertEqual(r.status_code, 404)
            r = self.client.post('/api/integration/v1/episodes', json=self.episode_body(self.feed_a.id), headers=self.auth())
            self.assertEqual(r.status_code, 201)
        with env(**{SCOPE: 'restricted', IDS: f'{self.feed_a.id}, {self.feed_b.id} '}):
            self.assertEqual(self.names() & {'Existing A', 'Existing B'}, {'Existing A', 'Existing B'})

    def test_restricted_never_treats_empty_or_malformed_allowlist_as_full_access(self):
        bad = [None, '', '   ', ',', f'{self.feed_a.id},', f'{self.feed_a.id},abc', 'abc', '0', '-1',
               f'{self.feed_a.id};{self.feed_b.id}', f'{self.feed_a.id} {self.feed_b.id}', '1.5', '٣']
        for value in bad:
            for scope in (None, 'restricted'):
                with self.subTest(ids=value, scope=scope), env(**{SCOPE: scope, IDS: value}):
                    self.assertEqual(self.feeds().status_code, 503)
                    r = self.client.post('/api/integration/v1/episodes',
                                         json=self.episode_body(self.feed_a.id), headers=self.auth())
                    self.assertEqual(r.status_code, 503)

    def test_unknown_scope_value_denies_everything(self):
        for value in ('all', 'ALL_FEEDS', 'owner', 'true', 'all-owned'):
            with self.subTest(scope=value), env(**{SCOPE: value, IDS: str(self.feed_a.id), CREATE: 'true'}):
                self.assertEqual(self.feeds().status_code, 503)
                _, r = self.create()
                self.assertEqual(r.status_code, 503)

    def test_scope_value_is_case_insensitive_but_exact(self):
        with env(**{SCOPE: ' ALL_OWNED '}):
            self.assertEqual(self.feeds().status_code, 200)

    # ---- feed creation ------------------------------------------------------------
    def test_creation_requires_its_own_opt_in(self):
        before = self.feed_count()
        with env(**{SCOPE: 'all_owned', CREATE: None}):
            _, r = self.create()
            self.assertEqual(r.status_code, 403)
            self.assertFalse(self.feeds().get_json()['can_create_feeds'])
        with env(**{SCOPE: 'all_owned', CREATE: 'nope'}):
            self.assertEqual(self.create()[1].status_code, 403)
        self.assertEqual(self.feed_count(), before)

    def test_creation_not_allowed_in_restricted_mode(self):
        before = self.feed_count()
        with env(**{SCOPE: 'restricted', IDS: str(self.feed_a.id), CREATE: 'true'}):
            self.assertEqual(self.create()[1].status_code, 403)
            self.assertFalse(self.feeds().get_json()['can_create_feeds'])
        self.assertEqual(self.feed_count(), before)

    def test_creation_requires_the_bearer_token(self):
        with env(**{SCOPE: 'all_owned', CREATE: 'true'}):
            r = self.client.post('/api/integration/v1/feeds', json={'creation_id': str(uuid.uuid4()), 'name': 'x'})
            self.assertEqual(r.status_code, 401)

    def test_create_defaults_owner_and_does_not_publish_anything(self):
        from models import Feed, Episode
        with env(**{SCOPE: 'all_owned', CREATE: 'true'}):
            self.assertTrue(self.feeds().get_json()['can_create_feeds'])
            body, r = self.create(name='Advent Test Feed', description='Daily readings')
            self.assertEqual(r.status_code, 201, r.get_data(as_text=True))
            payload = r.get_json()
            self.assertTrue(payload['created'])
            feed = self.db.session.get(Feed, payload['feed']['id'])
            self.assertEqual((feed.user_id, feed.name, feed.description), (self.owner.id, 'Advent Test Feed', 'Daily readings'))
            self.assertEqual((feed.retention_period, feed.all_recurring), (30, False))   # defaults
            self.assertEqual(feed.creation_id, body['creation_id'])
            self.assertEqual(Episode.query.filter_by(feed_id=feed.id).count(), 0)         # nothing published
            self.assertIn('/feed/', payload['feed']['rss_url'])
            self.assertIn('Advent Test Feed', self.names())                                # discoverable at once
            rss = self.client.get(f'/feed/{feed.url_slug}/rss')
            self.assertEqual(rss.status_code, 200)
            self.assertEqual(len(ET.fromstring(rss.get_data(as_text=True)).findall('.//item')), 0)

    def test_create_accepts_explicit_retention(self):
        from models import Feed
        with env(**{SCOPE: 'all_owned', CREATE: 'true'}):
            _, r = self.create(retention_period=365)
            self.assertEqual(self.db.session.get(Feed, r.get_json()['feed']['id']).retention_period, 365)

    def test_retry_with_same_creation_id_never_duplicates(self):
        with env(**{SCOPE: 'all_owned', CREATE: 'true'}):
            body, first = self.create()
            before = self.feed_count()
            for _ in range(3):
                again = self.client.post('/api/integration/v1/feeds', json=body, headers=self.auth())
                self.assertEqual(again.status_code, 200)
                self.assertFalse(again.get_json()['created'])
                self.assertEqual(again.get_json()['feed']['id'], first.get_json()['feed']['id'])
            self.assertEqual(self.feed_count(), before)
            # replay even if other fields differ (first request wins)
            changed = self.client.post('/api/integration/v1/feeds', json=dict(body, name='Different', retention_period=5),
                                       headers=self.auth())
            self.assertEqual(changed.get_json()['feed']['name'], body['name'])

    def test_simultaneous_double_submit_creates_one_feed(self):
        from models import Feed
        with env(**{SCOPE: 'all_owned', CREATE: 'true'}):
            body = dict(creation_id=str(uuid.uuid4()), name=f'Race {uuid.uuid4().hex[:6]}')
            results, barrier = [], threading.Barrier(2)

            def go():
                client = self.app.test_client()
                barrier.wait()
                r = client.post('/api/integration/v1/feeds', json=body, headers=self.auth())
                results.append((r.status_code, r.get_json()['feed']['id']))

            threads = [threading.Thread(target=go) for _ in range(2)]
            [t.start() for t in threads]
            [t.join() for t in threads]
            self.assertEqual(sorted(s for s, _ in results)[0] in (200, 201), True)
            self.assertEqual(len({fid for _, fid in results}), 1)
            self.db.session.expire_all()
            self.assertEqual(Feed.query.filter_by(creation_id=body['creation_id']).count(), 1)

    def test_same_name_with_new_creation_id_is_rejected_not_duplicated(self):
        with env(**{SCOPE: 'all_owned', CREATE: 'true'}):
            _, first = self.create(name='Unique Name Test')
            before = self.feed_count()
            r = self.client.post('/api/integration/v1/feeds',
                                 json=dict(creation_id=str(uuid.uuid4()), name='  unique name TEST '), headers=self.auth())
            self.assertEqual(r.status_code, 409)
            self.assertEqual(r.get_json()['feed']['id'], first.get_json()['feed']['id'])
            self.assertEqual(self.feed_count(), before)
            # an existing feed's name is also protected
            r = self.client.post('/api/integration/v1/feeds',
                                 json=dict(creation_id=str(uuid.uuid4()), name='existing a'), headers=self.auth())
            self.assertEqual(r.status_code, 409)

    def test_same_name_as_another_users_feed_is_allowed_and_slug_is_unique(self):
        from models import Feed
        with env(**{SCOPE: 'all_owned', CREATE: 'true'}):
            _, r = self.create(name='Someone Elses')
            self.assertEqual(r.status_code, 201)
            slugs = [f.url_slug for f in Feed.query.filter_by(name='Someone Elses').all()]
            self.assertEqual(len(slugs), len(set(slugs)))
            self.assertEqual(len(slugs), 2)

    def test_create_rejects_invalid_input(self):
        before = self.feed_count()
        bad = [dict(name=''), dict(name='   '), dict(name=None), dict(name='x' * 201), dict(name=5),
               dict(description='x' * 4001), dict(description=5),
               dict(retention_period=0), dict(retention_period=-1), dict(retention_period=3651),
               dict(retention_period='30'), dict(retention_period=True), dict(retention_period=1.5),
               dict(all_recurring='yes'), dict(all_recurring=1), dict(creation_id='nope'), dict(creation_id=None)]
        with env(**{SCOPE: 'all_owned', CREATE: 'true'}):
            for override in bad:
                with self.subTest(override=override):
                    body = dict(creation_id=str(uuid.uuid4()), name=f'Bad {uuid.uuid4().hex[:6]}')
                    body.update(override)
                    r = self.client.post('/api/integration/v1/feeds', json=body, headers=self.auth())
                    self.assertEqual(r.status_code, 400)
            r = self.client.post('/api/integration/v1/feeds', data='not json', headers=self.auth())
            self.assertEqual(r.status_code, 400)
        self.assertEqual(self.feed_count(), before)

    def test_creating_feeds_never_touches_existing_feeds_or_episodes(self):
        snapshot = self.settings_snapshot()
        with env(**{SCOPE: 'all_owned', CREATE: 'true'}):
            self.create()
            self.create(retention_period=7)
            self.feeds()
        snap = self.settings_snapshot()
        self.assertEqual(snap[0], snapshot[0])      # name, slug (RSS URL), all_recurring, retention, image unchanged

    def test_api_cannot_reassign_owner(self):
        from models import Feed
        with env(**{SCOPE: 'all_owned', CREATE: 'true'}):
            _, r = self.create(user_id=self.other.id, owner='other@example.test')
            self.assertEqual(self.db.session.get(Feed, r.get_json()['feed']['id']).user_id, self.owner.id)

    def test_migration_adds_creation_id_with_unique_index(self):
        from sqlalchemy import inspect, text
        cols = {c['name'] for c in inspect(self.db.engine).get_columns('feed')}
        self.assertIn('creation_id', cols)
        n = self.db.session.execute(text(
            "SELECT count(*) FROM pg_indexes WHERE tablename='feed' AND indexname='ix_feed_creation_id' "
            "AND indexdef LIKE 'CREATE UNIQUE%'")).scalar()
        self.assertEqual(n, 1)


if __name__ == '__main__':
    unittest.main()
