"""Feed lifecycle regressions: annual episodes, retention aging, retry safety.

Needs a throwaway Postgres (never production):
    TEST_DATABASE_URL=postgresql://user@host/scratch python -m unittest tests.test_feed_lifecycle
"""
import os
import unittest
import uuid
from datetime import datetime, timedelta
from xml.etree import ElementTree as ET

import pytz

TEST_DB = os.environ.get('TEST_DATABASE_URL')
TOKEN = 'x' * 40
HOST = 'audio.example.test'
PACIFIC = pytz.timezone('America/Los_Angeles')

if TEST_DB:
    os.environ['DATABASE_URL'] = TEST_DB
    os.environ.pop('SUPABASE_DB_PASSWORD', None)
    os.environ['PODCASTPAL_INTEGRATION_TOKEN'] = TOKEN
    os.environ['PODCASTPAL_INTEGRATION_USER_EMAIL'] = 'owner@example.test'
    os.environ['PODCASTPAL_MEDIA_HOSTS'] = HOST
    os.environ['PODCASTPAL_INTEGRATION_FEED_SCOPE'] = 'all_owned'


def freeze(year, month, day, hour, minute=0):
    """A datetime subclass whose now() is fixed Pacific time (feed_generator only)."""
    fixed = PACIFIC.localize(datetime(year, month, day, hour, minute))

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed.astimezone(tz) if tz else fixed.replace(tzinfo=None)

    return Frozen


@unittest.skipUnless(TEST_DB, 'TEST_DATABASE_URL not set')
class FeedLifecycleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from app import app, db
        from models import User, Feed
        cls.app, cls.db = app, db
        cls.ctx = app.app_context()
        cls.ctx.push()
        cls.owner = User(email='owner@example.test', name='Owner')
        db.session.add(cls.owner)
        db.session.flush()
        # Ordinary-episode feed: 30-day retention, NOT all_recurring.
        cls.feed = Feed(user_id=cls.owner.id, name='Lifecycle', description='d', retention_period=30,
                        all_recurring=False, url_slug=f'life-{uuid.uuid4().hex[:6]}')
        db.session.add(cls.feed)
        db.session.commit()
        cls.client = app.test_client()

    @classmethod
    def tearDownClass(cls):
        from models import User, Feed, Episode
        cls.db.session.rollback()
        Episode.query.filter_by(feed_id=cls.feed.id).delete()
        Feed.query.filter_by(id=cls.feed.id).delete()
        User.query.filter_by(id=cls.owner.id).delete()
        cls.db.session.commit()
        cls.ctx.pop()

    def setUp(self):
        from models import Episode
        Episode.query.filter_by(feed_id=self.feed.id).delete()
        self.db.session.commit()
        self.invalidate()

    def invalidate(self):
        from routes import _invalidate_feed_caches
        _invalidate_feed_caches(self.feed.id)

    def api_create(self, **kw):
        pid = kw.pop('publishing_id', str(uuid.uuid4()))
        body = dict(publishing_id=pid, feed_id=self.feed.id, title='Ep', description='d',
                    media_url=f'https://{HOST}/podcasts/{pid}.mp3', file_size=5000,
                    release_at='2026-07-04T09:30:00-07:00', is_recurring=False)
        body.update(kw)
        return body, self.client.post('/api/integration/v1/episodes', json=body,
                                      headers={'Authorization': f'Bearer {TOKEN}'})

    def items(self, now=None):
        """Render the RSS at a frozen Pacific time and return its <item>s."""
        import feed_generator
        self.invalidate()
        original = feed_generator.datetime
        if now:
            feed_generator.datetime = freeze(*now)
        try:
            xml = self.client.get(f'/feed/{self.feed.url_slug}/rss').get_data(as_text=True)
        finally:
            feed_generator.datetime = original
            self.invalidate()
        return ET.fromstring(xml).findall('.//item')

    def titles(self, items):
        return [i.findtext('title') for i in items]

    def row_count(self):
        from models import Episode
        return Episode.query.filter_by(feed_id=self.feed.id).count()

    # ---- annual episode: one record, one MP3, prior occurrence then new one ----
    def test_annual_episode_rolls_over_with_one_record_and_one_mp3(self):
        from models import Episode
        # Anchor: July 4 09:30 Pacific, first released in 2025.
        body, r = self.api_create(title='Independence Day', is_recurring=True,
                                  release_at='2025-07-04T09:30:00-07:00')
        self.assertEqual(r.status_code, 201)
        ep_id = r.get_json()['episode']['id']

        before = self.items(now=(2026, 7, 4, 8, 0))     # before this year's release
        self.assertEqual(self.titles(before), ['Independence Day'])           # only ONE item
        self.assertEqual(before[0].findtext('guid'), f'episode_{ep_id}_2025')  # prior occurrence
        self.assertIn('04 Jul 2025 09:30:00 -0700', before[0].findtext('pubDate'))

        after = self.items(now=(2026, 7, 4, 10, 0))     # first refresh after release
        self.assertEqual(self.titles(after), ['Independence Day'])            # still ONE item
        self.assertEqual(after[0].findtext('guid'), f'episode_{ep_id}_2026')   # new year's GUID
        self.assertIn('04 Jul 2026 09:30:00 -0700', after[0].findtext('pubDate'))

        # Same row, same R2 MP3, same size, same ID in both renders; nothing re-created.
        for item in (before[0], after[0]):
            enc = item.find('enclosure')
            self.assertEqual((enc.get('url'), enc.get('length'), enc.get('type')),
                             (body['media_url'], '5000', 'audio/mpeg'))
        self.assertEqual(self.row_count(), 1)
        row = self.db.session.get(Episode, ep_id)
        self.assertEqual((row.audio_url, row.file_size), (body['media_url'], 5000))
        self.assertEqual((row.release_date.year, row.release_date.month), (2025, 7))  # anchor untouched

    def test_annual_episode_survives_many_years_outside_retention(self):
        _, r = self.api_create(title='Old Annual', is_recurring=True,
                               release_at='2020-12-25T08:00:00-08:00')
        ep_id = r.get_json()['episode']['id']
        items = self.items(now=(2026, 12, 26, 9, 0))     # retention is only 30 days
        self.assertEqual(self.titles(items), ['Old Annual'])
        self.assertEqual(items[0].findtext('guid'), f'episode_{ep_id}_2026')
        items = self.items(now=(2026, 12, 24, 9, 0))
        self.assertEqual(items[0].findtext('guid'), f'episode_{ep_id}_2025')
        self.assertEqual(self.row_count(), 1)

    def test_dst_offset_follows_wall_time_between_occurrences(self):
        self.api_create(title='Winter Anchor', is_recurring=True, release_at='2025-12-25T08:00:00-08:00')
        item = self.items(now=(2026, 12, 25, 9, 0))[0]
        self.assertIn('25 Dec 2026 08:00:00 -0800', item.findtext('pubDate'))
        self.api_create(title='Summer Anchor', is_recurring=True, release_at='2025-07-04T09:30:00-07:00')
        item = [i for i in self.items(now=(2026, 7, 5, 9, 0)) if i.findtext('title') == 'Summer Anchor'][0]
        self.assertIn('04 Jul 2026 09:30:00 -0700', item.findtext('pubDate'))

    # ---- ordinary episodes keep the feed's retention window ----
    def test_ordinary_episode_ages_out_but_row_and_audio_remain(self):
        from models import Episode
        now = datetime.now(PACIFIC).replace(tzinfo=None)

        def mk(title, days):
            body, r = self.api_create(title=title, is_recurring=False, file_size=1234 + days,
                                      release_at=PACIFIC.localize(now - timedelta(days=days)).isoformat())
            self.assertEqual(r.status_code, 201)
            return body

        fresh, edge_in, edge_out, old = mk('fresh', 10), mk('edge-in', 28), mk('edge-out', 32), mk('old', 90)
        future = self.api_create(title='future', release_at=PACIFIC.localize(now + timedelta(days=3)).isoformat())[0]
        titles = self.titles(self.items())
        self.assertCountEqual(titles, ['fresh', 'edge-in'])          # 30-day window; future not yet shown
        self.assertEqual(self.row_count(), 5)                         # aging out never deletes rows
        for body in (edge_out, old, future):
            row = Episode.query.filter_by(publishing_id=body['publishing_id']).one()
            self.assertEqual(row.audio_url, body['media_url'])        # audio URL/record intact

    def test_dropbox_episode_unchanged_and_still_in_feed(self):
        from models import Episode
        url = 'https://dl.dropboxusercontent.com/s/abc/old.mp3?rlkey=k'
        ep = Episode(feed_id=self.feed.id, title='Dropbox', description='x', audio_url=url,
                     release_date=datetime.now(PACIFIC).replace(tzinfo=None) - timedelta(days=5), file_size=999)
        self.db.session.add(ep)
        self.db.session.commit()
        self.api_create(title='New R2')
        items = {i.findtext('title'): i for i in self.items()}
        enc = items['Dropbox'].find('enclosure')
        self.assertEqual((enc.get('url'), enc.get('length')), (url, '999'))
        self.assertEqual(self.db.session.get(Episode, ep.id).audio_url, url)

    # ---- retries never duplicate ----
    def test_retry_never_duplicates_even_for_annual_episodes(self):
        from models import Episode
        body, first = self.api_create(is_recurring=True, release_at='2025-07-04T09:30:00-07:00')
        for _ in range(3):
            _, again = self.api_create(**body)
            self.assertEqual(again.status_code, 200)
            self.assertEqual(again.get_json()['episode']['id'], first.get_json()['episode']['id'])
        self.assertEqual(self.row_count(), 1)
        self.assertEqual(len(self.items(now=(2026, 7, 4, 10, 0))), 1)
        # A replay carrying a different release time must not move the anchor.
        _, moved = self.api_create(**dict(body, release_at='2030-01-01T00:00:00-08:00'))
        self.assertEqual(moved.status_code, 200)
        row = Episode.query.filter_by(publishing_id=body['publishing_id']).one()
        self.assertEqual((row.release_date.year, row.release_date.month), (2025, 7))

    def test_hourly_cache_refresh_picks_up_the_release(self):
        """No manual invalidation: the first hourly refresh after the release serves the new GUID."""
        import feed_generator
        from models import Feed
        _, r = self.api_create(is_recurring=True, release_at='2025-07-04T09:30:00-07:00')
        ep_id = r.get_json()['episode']['id']
        self.invalidate()
        original = feed_generator.datetime
        try:
            with self.app.test_request_context('/'):
                feed = self.db.session.get(Feed, self.feed.id)
                feed_generator.datetime = freeze(2026, 7, 4, 9, 10)     # release is at 09:30
                self.assertIn(f'episode_{ep_id}_2025', feed_generator.generate_rss_feed(feed))
                feed_generator.datetime = freeze(2026, 7, 4, 9, 50)     # release passed, no refresh boundary yet
                self.assertIn(f'episode_{ep_id}_2025', feed_generator.generate_rss_feed(feed))  # cached
                feed_generator.datetime = freeze(2026, 7, 4, 10, 0)     # first hourly refresh
                xml = feed_generator.generate_rss_feed(feed)
            self.assertIn(f'episode_{ep_id}_2026', xml)
            self.assertNotIn(f'episode_{ep_id}_2025', xml)
            self.assertEqual(xml.count('<item>'), 1)
        finally:
            feed_generator.datetime = original
            self.invalidate()


if __name__ == '__main__':
    unittest.main()
