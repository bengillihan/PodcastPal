"""Integration API tests. Need a throwaway Postgres: set TEST_DATABASE_URL.

    TEST_DATABASE_URL=postgresql://user@127.0.0.1:5432/scratch python -m unittest tests.test_integration_api

The tests create/drop rows in the database they are pointed at; never point
them at production.
"""
import os
import unittest
import uuid
from xml.etree import ElementTree as ET

TEST_DB = os.environ.get('TEST_DATABASE_URL')
TOKEN = 'x' * 40
HOST = 'audio.example.test'

if TEST_DB:
    os.environ['DATABASE_URL'] = TEST_DB
    os.environ.pop('SUPABASE_DB_PASSWORD', None)
    os.environ['PODCASTPAL_INTEGRATION_TOKEN'] = TOKEN
    os.environ['PODCASTPAL_INTEGRATION_USER_EMAIL'] = 'owner@example.test'
    os.environ['PODCASTPAL_MEDIA_HOSTS'] = HOST
    os.environ['PODCASTPAL_INTEGRATION_FEED_SCOPE'] = 'all_owned'


def media_url(pid=None):
    return f'https://{HOST}/podcasts/1/{pid or uuid.uuid4()}.mp3'


@unittest.skipUnless(TEST_DB, 'TEST_DATABASE_URL not set')
class IntegrationApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from app import app, db
        from models import User, Feed, Episode
        cls.app, cls.db = app, db
        cls.ctx = app.app_context()
        cls.ctx.push()
        owner = User(email='owner@example.test', name='Owner')
        other = User(email='other@example.test', name='Other')
        db.session.add_all([owner, other])
        db.session.flush()
        cls.feed = Feed(user_id=owner.id, name='Test Feed', description='d', url_slug=f'test-{uuid.uuid4().hex[:6]}')
        cls.other_feed = Feed(user_id=other.id, name='Not Mine', description='d', url_slug=f'other-{uuid.uuid4().hex[:6]}')
        db.session.add_all([cls.feed, cls.other_feed])
        db.session.flush()
        cls.dropbox_ep = Episode(
            feed_id=cls.feed.id, title='Old Dropbox', description='x',
            audio_url='https://dl.dropboxusercontent.com/s/abc/old.mp3?rlkey=k',
            release_date=__import__('datetime').datetime(2026, 1, 1, 8, 0), file_size=1234)
        db.session.add(cls.dropbox_ep)
        db.session.commit()
        cls.ids = (owner.id, other.id)
        cls.client = app.test_client()

    @classmethod
    def tearDownClass(cls):
        from models import User, Feed
        cls.db.session.rollback()
        for f in Feed.query.filter(Feed.id.in_([cls.feed.id, cls.other_feed.id])).all():
            cls.db.session.delete(f)
        User.query.filter(User.id.in_(cls.ids)).delete(synchronize_session=False)
        cls.db.session.commit()
        cls.ctx.pop()

    def auth(self, token=TOKEN):
        return {'Authorization': f'Bearer {token}'}

    def payload(self, **kw):
        pid = str(uuid.uuid4())
        body = dict(publishing_id=pid, feed_id=self.feed.id, title='Ep', description='desc',
                    media_url=media_url(pid), file_size=4096,
                    release_at='2026-07-04T09:30:00-07:00', is_recurring=False)
        body.update(kw)
        return body

    def post(self, body, headers=None):
        return self.client.post('/api/integration/v1/episodes', json=body,
                                headers=self.auth() if headers is None else headers)

    # --- auth / scope ---
    def test_requires_valid_token(self):
        self.assertEqual(self.client.get('/api/integration/v1/feeds').status_code, 401)
        self.assertEqual(self.client.get('/api/integration/v1/feeds', headers=self.auth('y' * 40)).status_code, 401)
        self.assertEqual(self.post(self.payload(), headers={}).status_code, 401)

    def test_lists_only_owned_feeds(self):
        r = self.client.get('/api/integration/v1/feeds', headers=self.auth())
        self.assertEqual(r.status_code, 200)
        ids = {f['id'] for f in r.get_json()['feeds']}
        self.assertIn(self.feed.id, ids)
        self.assertNotIn(self.other_feed.id, ids)
        self.assertEqual(set(r.get_json()['feeds'][0]), {'id', 'name'})  # no slugs/secrets

    def test_cannot_publish_to_foreign_feed(self):
        r = self.post(self.payload(feed_id=self.other_feed.id))
        self.assertEqual(r.status_code, 404)

    def test_restricted_mode_narrows_scope(self):
        os.environ['PODCASTPAL_INTEGRATION_FEED_SCOPE'] = 'restricted'
        os.environ['PODCASTPAL_INTEGRATION_FEED_IDS'] = '999999'
        try:
            r = self.client.get('/api/integration/v1/feeds', headers=self.auth())
            self.assertEqual(r.get_json()['feeds'], [])
            self.assertEqual(self.post(self.payload()).status_code, 404)
        finally:
            del os.environ['PODCASTPAL_INTEGRATION_FEED_IDS']
            os.environ['PODCASTPAL_INTEGRATION_FEED_SCOPE'] = 'all_owned'

    def test_disabled_without_token(self):
        saved = os.environ.pop('PODCASTPAL_INTEGRATION_TOKEN')
        try:
            self.assertEqual(self.client.get('/api/integration/v1/feeds', headers=self.auth()).status_code, 503)
        finally:
            os.environ['PODCASTPAL_INTEGRATION_TOKEN'] = saved

    # --- creation ---
    def test_create_stores_size_and_pacific_wall_time(self):
        from models import Episode
        body = self.payload(release_at='2026-12-25T17:00:00+00:00', is_recurring=True)  # 09:00 PST
        r = self.post(body)
        self.assertEqual(r.status_code, 201, r.get_data(as_text=True))
        ep = Episode.query.filter_by(publishing_id=body['publishing_id']).one()
        self.assertEqual(ep.file_size, 4096)
        self.assertEqual(ep.audio_url, body['media_url'])
        self.assertTrue(ep.is_recurring)
        self.assertEqual((ep.release_date.hour, ep.release_date.minute), (9, 0))
        self.assertEqual(ep.release_date.tzinfo, None)

    def test_summer_offset_converts_to_pdt_wall_time(self):
        from models import Episode
        body = self.payload(release_at='2026-07-04T09:30:00-07:00')
        self.post(body)
        ep = Episode.query.filter_by(publishing_id=body['publishing_id']).one()
        self.assertEqual((ep.release_date.month, ep.release_date.hour, ep.release_date.minute), (7, 9, 30))

    def test_retry_returns_same_episode(self):
        from models import Episode
        body = self.payload()
        first = self.post(body)
        second = self.post(body)
        self.assertEqual((first.status_code, second.status_code), (201, 200))
        self.assertEqual(first.get_json()['episode']['id'], second.get_json()['episode']['id'])
        self.assertFalse(second.get_json()['created'])
        self.assertEqual(Episode.query.filter_by(publishing_id=body['publishing_id']).count(), 1)

    def test_publishing_id_cannot_move_feeds(self):
        body = self.payload()
        self.post(body)
        # Another feed the owner has would be 409; a foreign one is 404 first.
        self.assertEqual(self.post(dict(body, feed_id=self.other_feed.id)).status_code, 404)

    # --- validation ---
    def test_rejects_bad_input(self):
        bad = [
            dict(file_size=0), dict(file_size=-5), dict(file_size='100'), dict(file_size=True),
            dict(file_size=2**31), dict(title=''), dict(title='x' * 201),
            dict(publishing_id='not-a-uuid'), dict(release_at='2026-07-04T09:30:00'),
            dict(release_at='nonsense'), dict(is_recurring='yes'),
            dict(media_url='http://' + HOST + '/a.mp3'),
            dict(media_url='https://evil.example.test/a.mp3'),
            dict(media_url=f'https://{HOST}.evil.test/a.mp3'),
            dict(media_url=f'https://user@{HOST}/a.mp3'),
            dict(media_url=f'https://{HOST}/a.mp3?x=1'),
            dict(media_url=f'https://{HOST}/../a.mp3'),
            dict(media_url='https://www.dropbox.com/s/abc/a.mp3'),
            dict(media_url=f'https://{HOST}/a.wav'),
        ]
        for override in bad:
            with self.subTest(override=override):
                self.assertEqual(self.post(self.payload(**override)).status_code, 400)

    def test_media_host_must_be_configured(self):
        saved = os.environ.pop('PODCASTPAL_MEDIA_HOSTS')
        try:
            self.assertEqual(self.post(self.payload()).status_code, 400)
        finally:
            os.environ['PODCASTPAL_MEDIA_HOSTS'] = saved

    # --- feed output ---
    def test_rss_uses_supplied_size_and_cache_is_invalidated(self):
        from cache_manager import RSSCacheManager
        slug = self.feed.url_slug
        warm = self.client.get(f'/feed/{slug}/rss')
        self.assertEqual(warm.status_code, 200)
        self.assertIsNotNone(RSSCacheManager.get_feed_cache(self.feed.id))

        body = self.payload(title='Fresh R2 Episode', file_size=7654321,
                            release_at='2020-01-02T08:00:00-08:00')
        self.assertEqual(self.post(body).status_code, 201)
        self.assertIsNone(RSSCacheManager.get_feed_cache(self.feed.id))  # invalidated

        recurring = self.payload(title='Annual R2', file_size=111, is_recurring=True,
                                 release_at='2020-01-02T08:00:00-08:00')
        self.post(recurring)
        xml = self.client.get(f'/feed/{slug}/rss').get_data(as_text=True)
        items = {i.findtext('title'): i for i in ET.fromstring(xml).iter('item')}
        enc = items['Annual R2'].find('enclosure')
        self.assertEqual((enc.get('length'), enc.get('type'), enc.get('url')),
                         ('111', 'audio/mpeg', recurring['media_url']))
        # Existing Dropbox episode (non-recurring, outside window) is untouched in DB:
        from models import Episode
        old = self.db.session.get(Episode, self.dropbox_ep.id)
        self.assertEqual(old.audio_url, 'https://dl.dropboxusercontent.com/s/abc/old.mp3?rlkey=k')
        self.assertEqual(old.file_size, 1234)

    def test_dropbox_hosts_not_widened(self):
        from feed_generator import _is_url_allowed
        self.assertTrue(_is_url_allowed('https://dl.dropboxusercontent.com/x'))
        self.assertFalse(_is_url_allowed(media_url()))

    def test_migration_is_idempotent(self):
        from sqlalchemy import inspect, text
        cols = {c['name'] for c in inspect(self.db.engine).get_columns('episode')}
        self.assertIn('publishing_id', cols)
        idx = self.db.session.execute(text(
            "SELECT count(*) FROM pg_indexes WHERE tablename='episode' AND indexname='ix_episode_publishing_id'")).scalar()
        self.assertEqual(idx, 1)


if __name__ == '__main__':
    unittest.main()
