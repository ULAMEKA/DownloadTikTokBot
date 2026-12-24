import tempfile
import unittest
from pathlib import Path
from services import campaigns

class CampaignTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.previous = campaigns.DB_PATH
        campaigns.DB_PATH = Path(self.tmp.name) / 'ads.db'
    def tearDown(self):
        campaigns.DB_PATH = self.previous
        self.tmp.cleanup()
    def test_rotation_limits_and_metrics(self):
        a = campaigns.create_campaign('Первый', cta_text='Открыть', cta_url='https://example.com', limit=1)
        b = campaigns.create_campaign('Второй')
        campaigns.set_enabled(a, True)
        campaigns.set_enabled(b, True)
        self.assertEqual(campaigns.next_campaign()['id'], a)
        campaigns.record_impression(a)
        self.assertEqual(campaigns.next_campaign()['id'], b)
        campaigns.record_click(a)
        self.assertEqual(campaigns.get_campaign(a)['clicks'], 1)
        campaigns.set_enabled(b, False)
        self.assertIsNone(campaigns.next_campaign())
    def test_reservations_respect_limit(self):
        a = campaigns.create_campaign('Реклама', limit=1)
        campaigns.set_enabled(a, True)
        self.assertIsNone(campaigns.next_campaign({a: 1}))
        self.assertEqual(campaigns.next_campaign({})['id'], a)
    def test_edit_preserves_counters_and_ctr(self):
        a = campaigns.create_campaign('До')
        campaigns.record_impression(a)
        campaigns.record_impression(a)
        campaigns.record_click(a)
        campaigns.set_enabled(a, True)
        campaigns.update_campaign(a, 'После', limit=10)
        ad = campaigns.get_campaign(a)
        self.assertEqual((ad['text'], ad['impressions'], ad['clicks'], ad['enabled']), ('После', 2, 1, 1))
        self.assertEqual(campaigns.ctr(ad), 50.0)
        self.assertIsNone(campaigns.ctr({'impressions': 0, 'clicks': 0}))
    def test_cta_requires_one_live_impression_token(self):
        import promo
        from unittest.mock import patch
        a = campaigns.create_campaign("A", cta_text="Открыть", cta_url="https://example.org")
        campaigns.set_enabled(a, True)
        with patch.object(promo, "campaigns_enabled", True):
            ad = promo.select_campaign()
            token = promo.campaign_markup(ad).inline_keyboard[0][0].callback_data.split(":")[-1]
            promo.count_campaign_impression(ad)
            self.assertIsNone(promo.consume_cta(str(a)))
            self.assertEqual(promo.consume_cta(token)["id"], a)
            self.assertIsNone(promo.consume_cta(token))
        campaigns.delete_campaign(a)
        self.assertNotEqual(campaigns.create_campaign("B"), a)

    def test_future_campaign_not_selected(self):
        a = campaigns.create_campaign('Будущее', starts='2999-01-01')
        campaigns.set_enabled(a, True)
        self.assertIsNone(campaigns.next_campaign())

if __name__ == '__main__': unittest.main()
